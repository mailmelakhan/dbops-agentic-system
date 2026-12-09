"""The alert worker (spec 7.8): CloudWatch alarm state changes for `dbops-*` alarms, from SQS to the panel and SNS.

Each SQS message is the raw EventBridge event (spec 15, item 2). `handle` does, in one transaction: record the
`alerts` row (idempotent on the SQS message id), update the alarm's `health_current` row (and its Aurora cluster's)
so the panel turns red before the next poll, write the audit row, and publish to SNS unless the
(database, metric, level) key published within the cooldown. The message is deleted only after that commits.

Ordering (R18): events can arrive out of order, so "latest" always means the latest event time (`at`), never the
insertion order. The panel applies a state only if it is at least as new as the alarm's `since`; a publish only
goes out for the key's latest event, and only when it differs from what subscribers were last told (nothing sent
yet counts as OK, so a new alarm's INSUFFICIENT_DATA -> OK is recorded but not announced).

Suppressed transitions are not lost: `flush_pending` revisits keys with unsettled rows once their cooldown ends and
publishes the latest state once if it differs from the last one sent. `published` means "settled" (sent, or
superseded); `published_at` is set only on rows that were actually sent. On Postgres each key is serialised with a
transaction-scoped advisory lock and pending rows are claimed `FOR UPDATE SKIP LOCKED`, so replicas never publish
a key twice.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import sqlalchemy as sa
from dbops_core.audit import write_audit
from dbops_core.db import iso
from dbops_core.schema import alerts, health_current
from sqlalchemy.dialects import postgresql

from health_analytics import rows
from health_analytics.checks import alarm_level, alarms_check
from health_analytics.model import CheckResult
from health_analytics.poller import open_alarm_count
from health_analytics.scoring import rescore_row

log = logging.getLogger(__name__)

AUDIT_USER = "health-analytics"
STATES = ("ALARM", "OK")
WAIT_SECONDS = 20
MAX_MESSAGES = 10
SUBJECT_MAX = 100  # SNS limit
GIB = 1024**3
# alarm-name metric token -> CloudWatch metric name (the form health_current.alarms carries)
NAME_METRICS = {"cpu": "CPUUtilization", "memory": "FreeableMemory", "connections": "DatabaseConnections",
                "read-latency": "ReadLatency", "write-latency": "WriteLatency", "commit-latency": "CommitLatency",
                "storage": "FreeStorageSpace"}
_NAME = re.compile(
    r"^dbops-(?P<region>[a-z]{2}(?:-[a-z]+)+-\d+)-(?P<kind>instance|cluster)-(?P<ident>.+)-"
    rf"(?P<metric>{'|'.join(re.escape(m) for m in sorted(NAME_METRICS, key=len, reverse=True))})-"
    r"(?P<level>warning|critical|anomaly)$")
_DIMENSIONS = ("DBInstanceIdentifier", "DBClusterIdentifier")
_VALUE = re.compile(r"datapoints? \[(-?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?) \(")
_LABELS = {"CPUUtilization": "CPU", "FreeableMemory": "Freeable memory", "DatabaseConnections": "Connections",
           "ReadLatency": "Read latency", "WriteLatency": "Write latency", "CommitLatency": "Commit latency",
           "FreeStorageSpace": "Free storage"}
_RANK = {"unknown": 0, "ok": 1, "warning": 2, "critical": 3}


# --- the event ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AlarmEvent:
    region: str
    alarm_name: str
    state: str
    previous_state: str
    at: datetime
    reason: str
    metric: str
    level: str
    database: str = ""


def _utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def _metric_stat(detail: dict) -> dict:
    """The alarm's metric: the `metrics[]` entry that has a metricStat (anomaly alarms also hold an expression)."""
    metrics = (detail.get("configuration") or {}).get("metrics") or []
    for m in metrics if isinstance(metrics, list) else []:
        if isinstance(m, dict) and isinstance(m.get("metricStat"), dict):
            return m["metricStat"].get("metric") or {}
    return {}


def parse_event(body: str) -> AlarmEvent | None:
    """The alarm state change in an SQS body. None for a valid event whose state isn't ALARM/OK (e.g. a new alarm's
    INSUFFICIENT_DATA); ValueError for anything malformed. `metric`/`level`/`database` come from the alarm name
    (`dbops-<region>-<kind>-<identifier>-<metric>-<level>`), then the event's metric; `handle` prefers the row's."""
    try:
        doc = json.loads(body)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"not JSON: {exc}") from exc
    detail = doc.get("detail") if isinstance(doc, dict) else None
    if not isinstance(detail, dict):
        raise ValueError("no detail object")  # noqa: TRY004 (callers treat every malformed body alike)
    name = detail.get("alarmName")
    state = detail.get("state")
    if not isinstance(name, str) or not name or not isinstance(state, dict) or not isinstance(state.get("value"), str):
        raise ValueError("no detail.alarmName or detail.state.value")
    if not name.startswith("dbops-"):
        raise ValueError(f"{name} is not a dbops-* alarm")
    if state["value"] not in STATES:
        return None
    try:
        at = _utc(datetime.fromisoformat(str(state.get("timestamp"))))
    except ValueError as exc:
        raise ValueError(f"detail.state.timestamp: {state.get('timestamp')!r} is not a timestamp") from exc
    previous = detail.get("previousState")
    previous_state = previous.get("value") if isinstance(previous, dict) else None

    metric = _metric_stat(detail)
    dims = metric.get("dimensions") if isinstance(metric.get("dimensions"), dict) else {}
    m = _NAME.match(name)
    parts = name.split("-")
    database = next((str(dims[d]) for d in _DIMENSIONS if dims.get(d)), None) or (m["ident"] if m else name)
    if m:
        metric_name, level = NAME_METRICS[m["metric"]], m["level"]
    else:
        metric_name = str(metric.get("name") or parts[-2])
        level = parts[-1] if parts[-1] in ("warning", "critical", "anomaly") else alarm_level({"name": name})
    return AlarmEvent(region=str(doc.get("region") or ""), alarm_name=name, state=state["value"],
                      previous_state=str(previous_state or ""), at=at, reason=str(state.get("reason") or ""),
                      metric=metric_name, level=level, database=database)


# --- messages -----------------------------------------------------------------------------------------------------


def _value(metric: str, reason: str) -> str:
    """The latest datapoint CloudWatch quotes in its reason, in the unit the panel uses ("" when there is none)."""
    m = _VALUE.search(reason)
    if not m:
        return ""
    v = float(m.group(1))
    if metric == "CPUUtilization":
        return f"{v:.0f}%"
    if metric in ("FreeableMemory", "FreeStorageSpace"):
        return f"{v / GIB:.1f} GiB"
    if metric in ("ReadLatency", "WriteLatency"):
        return f"{v * 1000:.0f} ms"  # seconds
    if metric == "CommitLatency":
        return f"{v:.0f} ms"
    return f"{v:g}"


def subject(tag: str, database: str, metric: str, level: str, reason: str) -> str:
    label = _LABELS.get(metric, metric) + (" anomaly" if level == "anomaly" else "")
    value = _value(metric, reason)
    text = f"[{tag}] {database} {label}" + (f" {value}" if value else "")
    return " ".join(text.split())[:SUBJECT_MAX]  # SNS: one line, at most 100 characters


def body(row: Any, panel_identifier: str, note: str | None = None) -> str:
    lines = [note, ""] if note else []
    lines += [row.reason or "(no reason given)", "",
              f"State: {row.previous_state or 'unknown'} -> {row.state} at {iso(_utc(row.at))}",
              f"Alarm: {row.alarm_name} ({row.region})", "",
              f"Open DB Ops → fleet panel → {panel_identifier}"]
    return "\n".join(lines)


# --- the worker ---------------------------------------------------------------------------------------------------


def _key_where(database: str, metric: str, level: str):
    return sa.and_(alerts.c.database == database, alerts.c.metric == metric, alerts.c.level == level)


class AlertWorker:
    def __init__(self, engine: sa.Engine, sqs: Callable[[str], Any], sns: Any, queue_urls: dict[str, str],
                 topic_arn: str, cooldown_minutes: int, clock: Callable[[], datetime]):
        self.engine, self.sqs, self.sns, self.clock = engine, sqs, sns, clock
        self.queue_urls = dict(queue_urls)
        self.topic_arn = topic_arn
        self.cooldown = timedelta(minutes=cooldown_minutes)
        self.loops: dict[str, threading.Thread] = {}
        self.error_backoff_s = 5.0

    @property
    def _pg(self) -> bool:
        return self.engine.dialect.name == "postgresql"

    # -- loops
    def start(self, stop: threading.Event) -> None:
        """One long-poll thread per configured queue; `loops` is what /healthz inspects."""
        for region in self.queue_urls:
            t = threading.Thread(target=self.run_loop, args=(region, stop), name=f"alert-worker-{region}",
                                 daemon=True)
            self.loops[region] = t
            t.start()

    def run_loop(self, region: str, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.run_once(region)
            except Exception:
                log.exception("alert worker %s: receive cycle failed", region)
                stop.wait(self.error_backoff_s)

    def run_once(self, region: str) -> int:
        """One long poll of the region's queue, then a flush. The number of messages deleted."""
        sqs, url = self.sqs(region), self.queue_urls[region]
        resp = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=MAX_MESSAGES, WaitTimeSeconds=WAIT_SECONDS)
        deleted = 0
        for message in resp.get("Messages", []):
            try:
                done = self.handle(region, message)
            except ValueError as exc:  # left on the queue: redelivered, then the DLQ
                log.error("alert worker %s: malformed message %s: %s", region, message.get("MessageId"), exc)
                continue
            if done:
                try:
                    sqs.delete_message(QueueUrl=url, ReceiptHandle=message["ReceiptHandle"])
                    deleted += 1
                except Exception:  # redelivered later; handle is idempotent on the message id
                    log.exception("alert worker %s: deleting %s failed", region, message.get("MessageId"))
        self.flush_pending()
        return deleted

    # -- one message
    def handle(self, region: str, message: dict) -> bool:
        """True when the message can be deleted. ValueError for a malformed body (keep it)."""
        ev = parse_event(message["Body"])
        if ev is None:
            log.info("alert worker %s: ignoring a non ALARM/OK state change", region)
            return True
        try:
            with self.engine.begin() as conn:
                self._handle(conn, region, str(message["MessageId"]), ev)
            return True
        except Exception:
            log.exception("alert worker %s: message %s failed; left for redelivery", region, message.get("MessageId"))
            return False

    def _handle(self, conn: sa.Connection, region: str, message_id: str, ev: AlarmEvent) -> None:
        now = self.clock()
        found = self._find(conn, region, ev.alarm_name)
        if found is not None:
            key, entry = found
            level = "anomaly" if ev.level == "anomaly" else (entry.get("level") or ev.level)
            ev = replace(ev, database=key.identifier, metric=entry.get("metric") or ev.metric, level=level)
        ev = replace(ev, region=region)

        # 1. record (a redelivery stops here)
        values = {"sqs_message_id": message_id, "region": region, "alarm_name": ev.alarm_name,
                  "database": ev.database, "metric": ev.metric, "level": ev.level, "state": ev.state,
                  "previous_state": ev.previous_state, "at": ev.at, "reason": ev.reason, "published": False,
                  "published_at": None, "created_at": now}
        if self._pg:
            stmt = postgresql.insert(alerts).values(**values).on_conflict_do_nothing(index_elements=["sqs_message_id"])
        else:
            stmt = sa.insert(alerts).values(**values).prefix_with("OR IGNORE")
        # RETURNING, not rowcount: with an autoincrement key SQLAlchemy's implicit RETURNING makes rowcount unreliable
        alert_id = conn.execute(stmt.returning(alerts.c.id)).scalar_one_or_none()
        if alert_id is None:
            log.info("alert worker %s: message %s already recorded", region, message_id)
            return
        self._lock_key(conn, ev.database, ev.metric, ev.level, wait=True)

        # 2. the panel
        if found is not None:
            self._update_panel(conn, found[0], ev, now)

        # 3. audit
        write_audit(conn, ts=now, user=AUDIT_USER, action="alert.fired" if ev.state == "ALARM" else "alert.resolved",
                    tool=ev.metric, database=ev.database, detail=ev.reason)

        # 4. publish unless the key is cooling down, or this isn't its latest event
        where = _key_where(ev.database, ev.metric, ev.level)
        last = self._last_sent(conn, where)
        if last is not None and _utc(last.published_at) > now - self.cooldown:
            return  # suppressed: flush_pending sends the latest state once the cooldown ends
        newer = conn.execute(sa.select(sa.func.count()).select_from(alerts)
                             .where(where, alerts.c.id != alert_id, alerts.c.at > ev.at)).scalar_one()
        if newer:
            return  # stale: a later event for the key decides what subscribers hear (flush settles this row)
        sent_at = None
        if ev.state != (last.state if last is not None else "OK"):
            tag = "RESOLVED" if ev.state == "OK" else ev.level.upper() if ev.level == "critical" else "WARNING"
            row = SimpleNamespace(**values)
            self._publish(subject(tag, ev.database, ev.metric, ev.level, ev.reason),
                          body(row, self._panel_identifier(conn, region, ev.database)))  # raises: all rolls back
            sent_at = now
        conn.execute(alerts.update().where(alerts.c.id == alert_id).values(published=True, published_at=sent_at))
        conn.execute(alerts.update().where(where, alerts.c.published.is_(False)).values(published=True))

    # -- flushing suppressed transitions
    def flush_pending(self) -> int:
        """Publish, once, the latest state of every key whose cooldown ended with unsettled rows, if it differs
        from the last state sent. The number of messages published."""
        with self.engine.connect() as conn:
            keys = conn.execute(sa.select(alerts.c.database, alerts.c.metric, alerts.c.level)
                                .where(alerts.c.published.is_(False)).distinct()).all()
        sent = 0
        for k in keys:
            try:
                with self.engine.begin() as conn:
                    sent += self._flush_key(conn, k.database, k.metric, k.level)
            except Exception:  # rolled back: the rows stay unsettled and are retried on the next flush
                log.exception("alert worker: flushing %s/%s/%s failed", k.database, k.metric, k.level)
        return sent

    def _flush_key(self, conn: sa.Connection, database: str, metric: str, level: str) -> int:
        now = self.clock()
        if not self._lock_key(conn, database, metric, level, wait=False):
            return 0  # another replica is on it
        where = _key_where(database, metric, level)
        last = self._last_sent(conn, where)
        if last is not None and _utc(last.published_at) > now - self.cooldown:
            return 0
        q = sa.select(alerts.c.id).where(where, alerts.c.published.is_(False)).order_by(alerts.c.at.desc(),
                                                                                         alerts.c.id.desc())
        if self._pg:
            q = q.with_for_update(skip_locked=True)
        claimed = [r.id for r in conn.execute(q)]
        if not claimed:
            return 0
        latest = conn.execute(sa.select(alerts).where(where).order_by(alerts.c.at.desc(), alerts.c.id.desc())
                              .limit(1)).one()
        if not latest.published and latest.id not in claimed:
            return 0  # its row is someone else's; leave the key for them
        n = 0
        if latest.id in claimed and latest.state != (last.state if last is not None else "OK"):
            tag = "STILL FIRING" if latest.state == "ALARM" else "RESOLVED"
            note = f"Latest state after changes suppressed by the {self.cooldown_minutes}-minute cooldown."
            self._publish(subject(tag, database, metric, level, latest.reason),
                          body(latest, self._panel_identifier(conn, latest.region, database), note))
            conn.execute(alerts.update().where(alerts.c.id == latest.id).values(published=True, published_at=now))
            n = 1
        conn.execute(alerts.update().where(alerts.c.id.in_(claimed)).values(published=True))
        return n

    @property
    def cooldown_minutes(self) -> int:
        return int(self.cooldown / timedelta(minutes=1))

    # -- helpers
    def _publish(self, subj: str, message: str) -> None:
        self.sns.publish(TopicArn=self.topic_arn, Subject=subj, Message=message)

    def _lock_key(self, conn: sa.Connection, database: str, metric: str, level: str, *, wait: bool) -> bool:
        """Serialise one (database, metric, level) key across replicas until commit (Postgres; sqlite: no-op)."""
        if not self._pg:
            return True
        k = f"dbops-alert:{database}|{metric}|{level}"
        if wait:
            conn.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": k})
            return True
        return bool(conn.execute(sa.text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"), {"k": k}).scalar())

    @staticmethod
    def _last_sent(conn: sa.Connection, where) -> Any:
        return conn.execute(sa.select(alerts.c.state, alerts.c.published_at)
                            .where(where, alerts.c.published_at.is_not(None))
                            .order_by(alerts.c.published_at.desc(), alerts.c.id.desc()).limit(1)).first()

    @staticmethod
    def _panel_identifier(conn: sa.Connection, region: str, database: str) -> str:
        """The fleet row to open: an Aurora member's cluster, else the database itself."""
        t = health_current
        parent = conn.execute(sa.select(t.c.parent_cluster).where(
            t.c.region == region, t.c.kind == "instance", t.c.identifier == database, rows._present())).scalar()
        return parent or database

    @staticmethod
    def _find(conn: sa.Connection, region: str, alarm_name: str) -> tuple[rows.RowKey, dict] | None:
        """The present row whose `alarms` holds the alarm: the instance's own row before a cluster that lists it."""
        t = health_current
        best: tuple[rows.RowKey, dict] | None = None
        q = sa.select(t.c.kind, t.c.identifier, t.c.payload, t.c.alarms).where(t.c.region == region,
                                                                               rows._present())
        for r in conn.execute(q.order_by(t.c.kind.desc(), t.c.identifier)):  # instances first
            if not r.payload:
                continue  # a reconciler placeholder
            entry = next((a for a in r.alarms or [] if a.get("name") == alarm_name), None)
            if entry is not None:
                best = (rows.RowKey(region, r.kind, r.identifier), entry)
                break
        return best

    def _lock_row(self, conn: sa.Connection, key: rows.RowKey) -> dict | None:
        q = sa.select(health_current).where(rows._where(key), rows._present())
        if self._pg:
            q = q.with_for_update()
        r = conn.execute(q).first()
        return dict(r._mapping) if r is not None and r.payload else None

    def _update_panel(self, conn: sa.Connection, key: rows.RowKey, ev: AlarmEvent, now: datetime) -> None:
        cluster_key: rows.RowKey | None = key if key.kind == "cluster" else None
        if cluster_key is None:
            parent = conn.execute(sa.select(health_current.c.parent_cluster).where(rows._where(key))).scalar()
            if parent:
                cluster_key = rows.RowKey(key.region, "cluster", parent)
        # lock order: cluster before member, everywhere
        cluster = self._lock_row(conn, cluster_key) if cluster_key is not None else None
        if key.kind != "cluster":
            row = self._lock_row(conn, key)
            if row is None or not _apply(row["alarms"], ev):
                return  # gone meanwhile, or the event is older than the alarm's current state (R18)
            checks = _with_alarms_check(row["checks"], alarms_check(SimpleNamespace(alarms=row["alarms"])))
            rows.upsert_row(conn, key, alarms=row["alarms"], checks=[c.to_dict() for c in checks],
                            payload=rescore_row(row["payload"], checks, open_alarm_count(row["alarms"])),
                            updated_at=now)
            if cluster is not None:
                _apply(cluster["alarms"], ev)
        elif cluster is None or not _apply(cluster["alarms"], ev):
            return
        if cluster is not None:
            self._rescore_cluster(conn, cluster_key, cluster, now)

    def _rescore_cluster(self, conn: sa.Connection, key: rows.RowKey, cluster: dict, now: datetime) -> None:
        """The cluster's alarms check: worst of its members' (prefixed with the member), or its own alarms' if
        worse, as the poller computes it."""
        t = health_current
        members = conn.execute(sa.select(t.c.identifier, t.c.checks, t.c.alarms).where(
            t.c.region == key.region, t.c.parent_cluster == key.identifier, rows._present())
            .order_by(t.c.identifier)).all()
        worst: tuple[str | None, CheckResult] | None = None
        member_alarms: set[str] = set()
        for m in members:
            member_alarms |= {a.get("name") for a in m.alarms or []}
            c = next((CheckResult.from_dict(x) for x in m.checks or [] if x.get("name") == "alarms"), None)
            if c is not None and (worst is None or _RANK[c.level] > _RANK[worst[1].level]):
                worst = (m.identifier, c)
        if worst is None:
            best = CheckResult("alarms", "unknown")
        elif worst[1].evidence:
            best = replace(worst[1], evidence=f"{worst[0]}: {worst[1].evidence}")
        else:
            best = worst[1]
        own = alarms_check(SimpleNamespace(alarms=[a for a in cluster["alarms"] if a.get("name") not in member_alarms]))
        if _RANK[own.level] > _RANK[best.level]:
            best = own
        checks = _with_alarms_check(cluster["checks"], best)
        rows.upsert_row(conn, key, alarms=cluster["alarms"], checks=[c.to_dict() for c in checks],
                        payload=rescore_row(cluster["payload"], checks, open_alarm_count(cluster["alarms"])),
                        updated_at=now)


def _apply(alarm_list: list[dict], ev: AlarmEvent) -> bool:
    """Set the alarm's state and `since` if the event is at least as new as its current state (R18)."""
    for a in alarm_list:
        if a.get("name") != ev.alarm_name:
            continue
        since = a.get("since")
        if since:
            try:
                if ev.at < _utc(datetime.fromisoformat(since)):
                    return False
            except ValueError:
                pass  # an unreadable since never blocks a real event
        a["state"] = ev.state
        a["since"] = iso(ev.at)
        return True
    return False


def _with_alarms_check(checks: list[dict], new: CheckResult) -> list[CheckResult]:
    out = [CheckResult.from_dict(c) for c in checks or []]
    for i, c in enumerate(out):
        if c.name == "alarms":
            out[i] = new
            return out
    return [*out, new]

"""The poller (spec 7.1): resolve the managed set, read AWS, evaluate every database, write `health_current`.

`evaluate` / `evaluate_cluster` are pure: they assemble one database's results and its `FleetDatabase` payload.
`Poller` does the I/O: one `health_polls` row per cycle, and every `health_current` row plus the poll's outcome
in a single transaction. Only one replica polls at a time (`cycle_lock`, spec 5).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import sqlalchemy as sa
from dbops_core.schema import health_current, health_polls, refresh_requests
from dbops_core.scope import ScopeResolver, ScopeUnavailable

from health_analytics import rows, slowq_store
from health_analytics.aws import PI_TOP, AwsReader, CredentialFailure, is_credential_error
from health_analytics.baseline import BaselineResult, baseline
from health_analytics.checks import alarms_check, cluster_alarms_check, cluster_checks, run_checks, sessions_entry
from health_analytics.config import HealthConfig
from health_analytics.denominators import GIB, storage_capacity_bytes
from health_analytics.forecast import ForecastResult, forecast
from health_analytics.model import CheckResult, DbReading, SlowStat
from health_analytics.recommend import merge_cluster, recommendations
from health_analytics.scoring import panel_status, reason, rescore_row, score
from health_analytics.settings import HealthSettings

log = logging.getLogger(__name__)

LOCK_NAME = "health-poller"
TICK_S = 5.0
_RANK = {"unknown": 0, "ok": 1, "warning": 2, "critical": 3}
_LATENCY = ("read_latency_ms", "write_latency_ms", "commit_latency_ms")
SLOW_HOUR = timedelta(hours=1)  # the period part 4's top statements and the slow_queries check look at
STATEMENT_TEXT_MAX = 500  # PiReading.statements text


@dataclass
class Evaluation:
    checks: list[CheckResult]
    baselines: dict[str, BaselineResult]
    forecast: ForecastResult
    recommendations: list[dict]
    payload: dict  # the contract FleetDatabase
    alarms: list[dict] = field(default_factory=list)  # R10 entries: name, metric, state, since, threshold, ...
    inputs: dict = field(default_factory=dict)  # R12: what the reconciler needs to build alarms


# --- evaluation (pure) ----------------------------------------------------------------------------------------


def _worst_hourly(hourly: dict[str, list[float]]) -> list[float]:
    """Latency's hourly series: the worse of read, write (and commit) per hour, aligned on the latest hour."""
    series = [hourly[k] for k in _LATENCY if hourly.get(k)]
    if not series:
        return []
    n = max(len(s) for s in series)
    out = []
    for i in range(n, 0, -1):
        out.append(max(s[-i] for s in series if len(s) >= i))
    return out


def baselines_for(reading: DbReading, cfg: HealthConfig) -> dict[str, BaselineResult]:
    h = reading.hourly
    return {"cpu": baseline(h.get("cpu", []), cfg), "connections": baseline(h.get("connections", []), cfg),
            "latency": baseline(_worst_hourly(h), cfg), "memory": baseline(h.get("memory_bytes", []), cfg)}


def _round(x: float | None, places: int = 2) -> float | None:
    return None if x is None else round(x, places)


def _storage(fc: ForecastResult) -> dict:
    return {"free_gb": _round(fc.free_gb), "trend_gb_per_day": _round(fc.trend_gb_per_day),
            "days_to_full": fc.days_to_full, "days_to_90_pct": fc.days_to_90_pct, "used_pct": _round(fc.used_pct)}


def open_alarm_count(alarms: list[dict]) -> int:
    return sum(1 for a in alarms if a.get("state") == "ALARM")


def _inputs(reading: DbReading) -> dict:
    db = reading.db
    aurora = reading.engine.startswith("aurora")
    allocated = reading.allocated_gib if reading.allocated_gib and not aurora else None
    return {"instance_class": reading.instance_class or None, "engine": reading.engine, "kind": db.kind,
            "class_memory_bytes": reading.class_memory_bytes, "max_connections": reading.max_connections,
            "allocated_bytes": allocated * GIB if allocated else None,
            "capacity_bytes": storage_capacity_bytes(allocated, reading.max_allocated_gib) if allocated else None,
            "aurora_member": db.kind == "instance" and db.cluster is not None}


def _payload(reading: DbReading, instance_class: str, checks: list[CheckResult], fc: ForecastResult,
             alarms: list[dict], data_incomplete: bool, baseline_hours: int | None,
             sessions: list[dict] | None = None) -> dict:
    s = score(checks)
    open_alarms = open_alarm_count(alarms)
    status = panel_status(s, fc.days_to_full, open_alarms)
    return {"identifier": reading.db.identifier, "kind": reading.db.kind, "engine": reading.engine,
            "instance_class": instance_class, "env": reading.env, "region": reading.db.region, "health_score": s,
            "storage": _storage(fc), "open_alarms": open_alarms, "status": status,
            "reason": reason(checks, status, fc.days_to_full, open_alarms), "data_incomplete": data_incomplete,
            "baseline_hours": baseline_hours, "sessions": sessions or None}


def evaluate(reading: DbReading, cfg: HealthConfig, now: datetime) -> Evaluation:
    """One instance (standalone or Aurora member)."""
    bases = baselines_for(reading, cfg)
    fc = forecast(reading, cfg)
    checks = run_checks(reading, bases, fc, cfg, now)
    recs = recommendations(reading, checks, bases, fc, cfg)
    cpu = bases["cpu"]
    alarms = [dict(a) for a in reading.alarms]
    entry = sessions_entry(reading, now)
    payload = _payload(reading, reading.instance_class or "", checks, fc, alarms, bool(reading.errors),
                       cpu.hours if cpu.state == "building" else None, [entry] if entry else None)
    return Evaluation(checks, bases, fc, recs, payload, alarms, _inputs(reading))


def evaluate_cluster(cluster: DbReading, members: dict[str, Evaluation], cfg: HealthConfig,
                     now: datetime) -> Evaluation:
    """An Aurora cluster row: the worst of its members' checks plus the cluster's own; members' alarms included."""
    checks = cluster_checks(cluster, {m: ev.checks for m, ev in members.items()}, cfg, now)
    own = alarms_check(cluster)  # alarms on the cluster's own dimension
    checks = [own if c.name == "alarms" and _RANK[own.level] > _RANK[c.level] else c for c in checks]
    alarms: dict[str, dict] = {a["name"]: dict(a) for a in cluster.alarms}
    for m in sorted(members):
        for a in members[m].alarms:
            alarms.setdefault(a["name"], dict(a))
    writer = next((m for m, is_writer in cluster.db.members if is_writer and m in members), None)
    instance_class = members[writer].payload["instance_class"] if writer else ""
    building = [ev.payload["baseline_hours"] for ev in members.values() if ev.payload["baseline_hours"] is not None]
    incomplete = bool(cluster.errors) or any(ev.payload["data_incomplete"] for ev in members.values())
    fc = ForecastResult()
    alarm_list = list(alarms.values())
    sessions = [e for m in sorted(members) for e in members[m].payload.get("sessions") or []]
    payload = _payload(cluster, instance_class, checks, fc, alarm_list, incomplete, min(building, default=None),
                       sessions)
    recs = merge_cluster({m: ev.recommendations for m, ev in members.items()})
    inputs = {"instance_class": instance_class or None, "engine": cluster.engine, "kind": "cluster",
              "class_memory_bytes": None, "max_connections": None, "allocated_bytes": None, "capacity_bytes": None,
              "aurora_member": False}
    return Evaluation(checks, {}, fc, recs, payload, alarm_list, inputs)


@dataclass(frozen=True)
class Placed:
    """Where an evaluation is stored: its row key, its parent cluster (members) and whether `/fleet` lists it."""

    key: rows.RowKey
    parent_cluster: str | None
    fleet_row: bool
    evaluation: Evaluation


def evaluate_all(readings: dict[tuple[str, str, str], DbReading], cfg: HealthConfig, now: datetime) -> list[Placed]:
    """Members first, then their clusters. An instance whose cluster isn't managed is its own fleet row."""
    out: list[Placed] = []
    by_cluster: dict[tuple[str, str], dict[str, Evaluation]] = {}
    for (region, kind, ident), r in readings.items():
        if kind != "instance":
            continue
        ev = evaluate(r, cfg, now)
        parent = r.db.cluster if r.db.cluster and (region, "cluster", r.db.cluster) in readings else None
        if parent:
            by_cluster.setdefault((region, parent), {})[ident] = ev
        out.append(Placed(rows.RowKey(region, kind, ident), parent, parent is None, ev))
    for (region, kind, ident), r in readings.items():
        if kind == "cluster":
            ev = evaluate_cluster(r, by_cluster.get((region, ident), {}), cfg, now)
            out.append(Placed(rows.RowKey(region, kind, ident), None, True, ev))
    return out


def top_statements(hour: list[SlowStat]) -> list[tuple[str, float]]:
    """Part 4's `PiReading.statements`: the `PI_TOP` most loaded statements of the hour, text cut to 500."""
    ranked = sorted(hour, key=lambda s: s.load_share or 0.0, reverse=True)[:PI_TOP]
    return [(s.text[:STATEMENT_TEXT_MAX], s.load_share or 0.0) for s in ranked]


# --- locking ---------------------------------------------------------------------------------------------------


@contextmanager
def cycle_lock(engine: sa.Engine, name: str) -> Iterator[bool]:
    """A session advisory lock on its own connection, held for the block: True when this replica got it.
    sqlite (tests) has no advisory locks and always yields True."""
    if engine.dialect.name != "postgresql":
        yield True
        return
    conn = engine.connect()
    try:
        got = bool(conn.execute(sa.text("SELECT pg_try_advisory_lock(hashtext(:n))"), {"n": name}).scalar())
        conn.commit()
        try:
            yield got
        finally:
            if got:
                try:
                    conn.execute(sa.text("SELECT pg_advisory_unlock(hashtext(:n))"), {"n": name})
                    conn.commit()
                except Exception:  # closing the session releases it; don't return a lock-holding connection
                    log.exception("couldn't release advisory lock %s; discarding the connection", name)
                    conn.invalidate()
    finally:
        conn.close()


# --- the poller ------------------------------------------------------------------------------------------------


def _utc(ts: datetime | None) -> datetime | None:
    if ts is None:
        return None
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts  # sqlite drops the zone


class Poller:
    def __init__(self, engine: sa.Engine, scope: ScopeResolver, reader: AwsReader, cfg: HealthConfig,
                 settings: HealthSettings, clock: Callable[[], datetime], on_polled: Callable[[int], None], *,
                 wait: Callable[[float], object] | None = None, tick_s: float = TICK_S):
        self.engine, self.scope, self.reader, self.cfg, self.settings = engine, scope, reader, cfg, settings
        self.clock, self.on_polled = clock, on_polled
        self.wait = wait  # None: the stop event's wait
        self.tick_s = tick_s

    # -- scheduling
    def due(self, conn: sa.Connection) -> bool:
        """No poll started within poll_seconds, or a /refresh came after the latest poll started."""
        latest = _utc(conn.execute(sa.select(sa.func.max(health_polls.c.started_at))).scalar())
        if latest is None:
            return True
        if self.clock() - latest >= timedelta(seconds=self.settings.poll_seconds):
            return True
        refreshed = _utc(conn.execute(sa.select(refresh_requests.c.last_at)).scalar())
        return refreshed is not None and refreshed > latest

    def run_once(self) -> int | None:
        """Poll now. The poll id, or None when another replica holds the lock."""
        return self._cycle(force=True)

    def run_forever(self, stop: threading.Event) -> None:
        wait = self.wait or stop.wait
        while not stop.is_set():
            try:
                poll_id = self._cycle(force=False)
                if poll_id is not None:
                    self.on_polled(poll_id)
            except Exception:
                log.exception("health poll failed")
            wait(self.tick_s)

    # -- one cycle
    def _cycle(self, force: bool) -> int | None:
        with cycle_lock(self.engine, LOCK_NAME) as got:
            if not got:
                return None
            if not force:  # re-checked under the lock: another replica may have just polled
                with self.engine.connect() as conn:
                    if not self.due(conn):
                        return None
            return self._poll()

    def _poll(self) -> int:
        started = self.clock()
        with self.engine.begin() as conn:
            poll_id = conn.execute(health_polls.insert().values(started_at=started)).inserted_primary_key[0]
        try:
            placed = self._read_and_evaluate(started, poll_id)
        except ScopeUnavailable as exc:
            if is_credential_error(exc):  # the resolver wraps the botocore error
                log.error("poll %s: AWS credential failure reading the managed set: %s", poll_id, exc.__cause__)
                self._fail(poll_id, f"AWS credential failure: {exc}")
                return poll_id
            log.error("poll %s: scope unavailable: %s", poll_id, exc)
            self._fail(poll_id, f"scope unavailable: {exc}")
            return poll_id
        except CredentialFailure as exc:
            log.error("poll %s: AWS credential failure: %s", poll_id, exc)
            self._fail(poll_id, f"AWS credential failure: {exc}")
            return poll_id
        except Exception as exc:
            log.exception("poll %s: failed", poll_id)
            self._fail(poll_id, f"internal error: {type(exc).__name__}")
            raise
        try:
            self._write(poll_id, started, placed)
        except Exception as exc:
            log.exception("poll %s: writing health_current failed", poll_id)
            self._fail(poll_id, f"internal error: {type(exc).__name__}")
            raise
        self._prune(poll_id, started)
        log.info("poll %s: %d databases", poll_id, len(placed))
        return poll_id

    def _read_and_evaluate(self, now: datetime, poll_id: int) -> list[Placed]:
        by_region: dict[str, list] = {}
        for db in self.scope.current().all():
            by_region.setdefault(db.region, []).append(db)
        with self.engine.connect() as conn:
            since = slowq_store.last_window_ends(conn)
        readings: dict[tuple[str, str, str], DbReading] = {}
        for region, dbs in by_region.items():
            readings.update(self.reader.read_region(region, dbs, now, pi_since=since))
        self._store_windows(readings, poll_id)
        self._last_hour(readings, now)
        for (region, kind, ident), r in readings.items():
            for err in r.errors:
                log.warning("%s/%s/%s: data incomplete: %s", region, kind, ident, err)
        return evaluate_all(readings, self.cfg, now)

    def _store_windows(self, readings: dict[tuple[str, str, str], DbReading], poll_id: int) -> None:
        """Store every window the reader produced this poll, in one transaction with a savepoint per instance: a
        failed instance is marked data_incomplete and the others are still stored (spec 6.5)."""
        with self.engine.begin() as conn:
            for (region, kind, ident), r in readings.items():
                if r.pi_window is None or r.resource_id is None:
                    continue
                try:
                    with conn.begin_nested():
                        slowq_store.write_window(conn, r, poll_id)
                except Exception as exc:
                    log.exception("%s/%s/%s: storing the PI window failed", region, kind, ident)
                    r.errors.append(f"pi: storing statement samples failed ({type(exc).__name__})")

    def _last_hour(self, readings: dict[tuple[str, str, str], DbReading], now: datetime) -> None:
        """The last hour of stored samples per PI instance: `slow_hour`, and part 4's top statements (spec 6.3)."""
        pi_dbs = [r for r in readings.values() if r.resource_id is not None]
        if not pi_dbs:
            return
        with self.engine.connect() as conn:
            hour = slowq_store.aggregate(conn, start=now - SLOW_HOUR, end=now,
                                         resource_ids=sorted({r.resource_id for r in pi_dbs if r.resource_id}))
        for r in pi_dbs:
            assert r.resource_id is not None
            r.slow_hour = hour.get(r.resource_id, [])
            if r.pi is not None and r.pi.enabled and not r.pi.unavailable:
                r.pi = replace(r.pi, statements=top_statements(r.slow_hour))

    def _prune(self, poll_id: int, now: datetime) -> None:
        """Retention (spec 7.3), after the poll is written and still under the lock. A failure is logged: the poll
        itself succeeded, and the next poll prunes again."""
        try:
            with self.engine.begin() as conn:
                n = slowq_store.prune(conn, now)
        except Exception:
            log.exception("poll %s: pruning slow-query samples failed", poll_id)
            return
        if n:
            log.info("poll %s: pruned %d slow-query rows", poll_id, n)

    def _fail(self, poll_id: int, error: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(health_polls.update().where(health_polls.c.id == poll_id)
                         .values(ok=False, error=error, ended_at=self.clock()))

    def _write(self, poll_id: int, started: datetime, placed: list[Placed]) -> None:
        present = {p.key for p in placed}
        with self.engine.begin() as conn:
            updated = self.clock()
            placed = keep_newer_alarms(placed, self._stored_alarms(conn))
            for p in placed:
                ev = p.evaluation
                rows.upsert_row(conn, p.key, parent_cluster=p.parent_cluster, fleet_row=p.fleet_row,
                                payload=ev.payload, checks=[c.to_dict() for c in ev.checks],
                                recommendations=ev.recommendations, alarms=ev.alarms, inputs=ev.inputs,
                                polled_at=started, missing_since_poll=None, updated_at=updated)
            t = health_current
            absent = conn.execute(sa.select(t.c.region, t.c.kind, t.c.identifier)
                                  .where(t.c.missing_since_poll.is_(None))).all()
            for r in absent:
                key = rows.RowKey(r.region, r.kind, r.identifier)
                if key not in present:
                    rows.upsert_row(conn, key, missing_since_poll=poll_id, updated_at=updated)
            conn.execute(health_polls.update().where(health_polls.c.id == poll_id)
                         .values(ok=True, error=None, db_count=len(placed), ended_at=self.clock()))

    def _stored_alarms(self, conn: sa.Connection) -> dict[rows.RowKey, list[dict]]:
        """Every row's alarm list as stored now, read in the transaction that writes the poll. On Postgres the rows
        are locked, clusters before members (the alert worker's order), so no alert lands between read and write."""
        t = health_current
        q = sa.select(t.c.region, t.c.kind, t.c.identifier, t.c.alarms).order_by(t.c.region, t.c.kind,
                                                                                    t.c.identifier)
        if self.engine.dialect.name == "postgresql":
            q = q.with_for_update()
        return {rows.RowKey(r.region, r.kind, r.identifier): list(r.alarms or []) for r in conn.execute(q)}


# --- alarms the alert worker updated while the poll ran (R18) ---------------------------------------------------


def _since(a: dict | None) -> datetime | None:
    if not a or not a.get("since"):
        return None
    try:
        return _utc(datetime.fromisoformat(str(a["since"])))
    except ValueError:
        return None


def merge_alarms(polled: list[dict], stored: list[dict]) -> list[dict]:
    """The poll's alarm list, except that an alarm whose stored state is newer than the poll's (its `since` is
    later: an alert handled after the poll read DescribeAlarms) keeps the stored state and `since` (R18)."""
    have = {a.get("name"): a for a in stored or []}
    out = []
    for a in polled:
        s, newer, older = have.get(a.get("name")), _since(have.get(a.get("name"))), _since(a)
        if s is not None and newer is not None and (older is None or newer > older):
            out.append({**a, "state": s.get("state"), "since": s.get("since")})
        else:
            out.append(a)
    return out


def _with_check(checks: list[CheckResult], new: CheckResult) -> list[CheckResult]:
    return [new if c.name == new.name else c for c in checks]


def _rescored(ev: Evaluation, alarms: list[dict], check: CheckResult) -> Evaluation:
    checks = _with_check(ev.checks, check)
    return replace(ev, alarms=alarms, checks=checks,
                   payload=rescore_row(ev.payload, checks, open_alarm_count(alarms)))


def keep_newer_alarms(placed: list[Placed], stored: dict[rows.RowKey, list[dict]]) -> list[Placed]:
    """Merge each evaluation's alarms with the stored ones (`merge_alarms`) and, where that changed anything,
    recompute the alarms check, score and status; a cluster also takes its members' merged alarms."""
    out: list[Placed] = []
    members: dict[tuple[str, str], dict[str, tuple[Evaluation, bool]]] = {}  # (evaluation, changed)
    for p in placed:  # evaluate_all places members before their clusters
        ev = p.evaluation
        alarms = merge_alarms(ev.alarms, stored.get(p.key, []))
        if p.key.kind == "cluster":
            mine = members.get((p.key.region, p.key.identifier), {})
            for m, _ in mine.values():
                alarms = merge_alarms(alarms, m.alarms)
            if alarms != ev.alarms or any(changed for _, changed in mine.values()):
                check = cluster_alarms_check(alarms, {k: (m.alarms, m.checks) for k, (m, _) in mine.items()})
                ev = _rescored(ev, alarms, check)
        elif alarms != ev.alarms:
            ev = _rescored(ev, alarms, alarms_check(SimpleNamespace(alarms=alarms)))
        if p.parent_cluster:
            members.setdefault((p.key.region, p.parent_cluster), {})[p.key.identifier] = (ev, ev is not p.evaluation)
        out.append(replace(p, evaluation=ev))
    return out

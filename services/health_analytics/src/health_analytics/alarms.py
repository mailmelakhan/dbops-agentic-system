"""The alarm reconciler (spec 7.7): makes the `dbops-*` CloudWatch alarms match the managed set after each poll.

The only place health-analytics writes alarms. Safety rules (spec 3, 7.7):
- every write names only `dbops-*` alarms (`_dbops_only` raises otherwise), and an alarm is deleted only when its
  tags (ListTagsForResource) say `dbops:managed-by=health-analytics` and carry this install's `dbops:scope` (R15);
- a failed scope read (the poll, or a later one, not `ok`) means no AWS call at all;
- a database's alarms go only after it was absent from two successful polls (`missing_since_poll < poll_id`); an
  alarm whose database has no row gets a placeholder row marked missing at this poll, so it waits too (R14);
- a present database keeps an existing alarm its unknown denominator stops us computing (R17);
- a data_incomplete database deletes none of its alarms, but the alarms its known inputs define are still
  created and updated (R22);
- a configured region with no present rows never deletes alarms unless `allow_empty` (`--allow-empty`); the
  incident is audited once per region (R16).
Anomaly alarms are created with PutMetricAlarm alone; the reconciler never calls Put/DeleteAnomalyDetector (R4).
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import math
import os
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from botocore.exceptions import BotoCoreError, ClientError
from dbops_core.audit import write_audit
from dbops_core.db import make_engine
from dbops_core.schema import health_current, health_polls

from health_analytics.aws import client_factory
from health_analytics.config import HealthConfig, load_config
from health_analytics.poller import cycle_lock
from health_analytics.settings import check_profiles, load_settings

log = logging.getLogger(__name__)

PREFIX = "dbops-"
LOCK_NAME = "dbops-health-reconcile"
MAX_NAME = 255
DELETE_BATCH = 100
MANAGED_BY = ("dbops:managed-by", "health-analytics")
DATABASE_TAG = "dbops:database"
SCOPE_TAG = "dbops:scope"
AUDIT_USER = "health-analytics"
LEVELS = ("warning", "critical")
_ACTIONS = ("AlarmActions", "OKActions", "InsufficientDataActions")
TICK_S = 1.0

Key = tuple[str, str, str]


# --- names and desired alarms (pure) ---------------------------------------------------------------------------


def alarm_name(region: str, kind: str, identifier: str, metric: str, level: str) -> str:
    """`dbops-<region>-<kind>-<identifier>-<metric>-<level>`; over 255 characters the identifier is cut and
    suffixed with a hash of the whole identifier, so names stay unique and stable."""
    name = f"{PREFIX}{region}-{kind}-{identifier}-{metric}-{level}"
    if len(name) <= MAX_NAME:
        return name
    digest = hashlib.sha256(identifier.encode()).hexdigest()[:16]
    room = MAX_NAME - (len(name) - len(identifier)) - len(digest) - 1
    return f"{PREFIX}{region}-{kind}-{identifier[:max(room, 0)]}-{digest}-{metric}-{level}"[:MAX_NAME]


def _positive(x: Any) -> bool:
    return isinstance(x, int | float) and not isinstance(x, bool) and x > 0


def scope_tag(key: str, value: str) -> str:
    """The `dbops:scope` tag value: this install's scope tag, so two installs never delete each other's alarms."""
    return f"{key}={value}"


def desired_alarms(key: Key, inputs: dict, cfg: HealthConfig, *, scope: str) -> dict[str, dict]:
    """name -> PutMetricAlarm kwargs for one database. Clusters get none; a missing or non-positive denominator
    skips that alarm (R9), as does a storage level that cannot breach before autoscaling grows the volume."""
    return _plan(key, inputs, cfg, scope)[0]


def _plan(key: Key, inputs: dict, cfg: HealthConfig, scope: str) -> tuple[dict[str, dict], set[str]]:
    """(desired alarms, names skipped only because a denominator is unknown or non-positive: R17 keeps those)."""
    region, kind, ident = key
    if kind != "instance":
        return {}, set()
    th = cfg.thresholds
    dims = [{"Name": "DBInstanceIdentifier", "Value": ident}]
    tags = [{"Key": MANAGED_BY[0], "Value": MANAGED_BY[1]}, {"Key": DATABASE_TAG, "Value": ident},
            {"Key": SCOPE_TAG, "Value": scope}]
    unknown: set[str] = set()
    common = {"Period": cfg.period_seconds, "EvaluationPeriods": cfg.evaluation_periods,
              "DatapointsToAlarm": cfg.datapoints_to_alarm, "TreatMissingData": "notBreaching"}
    out: dict[str, dict] = {}

    def add(metric: str, level: str, cw_metric: str, stat: str, op: str, threshold: float) -> None:
        name = alarm_name(region, kind, ident, metric, level)
        out[name] = {"AlarmName": name, "Namespace": "AWS/RDS", "MetricName": cw_metric, "Dimensions": dims,
                     "Statistic": stat, "ComparisonOperator": op, "Threshold": float(threshold), **common,
                     "Tags": tags}

    above, below = "GreaterThanOrEqualToThreshold", "LessThanOrEqualToThreshold"
    aurora_member = bool(inputs.get("aurora_member"))
    aurora = aurora_member or str(inputs.get("engine") or "").startswith("aurora")
    memory, max_conn = inputs.get("class_memory_bytes"), inputs.get("max_connections")
    allocated, capacity = inputs.get("allocated_bytes"), inputs.get("capacity_bytes")
    for level in LEVELS:
        add("cpu", level, "CPUUtilization", "Average", above, getattr(th["cpu_pct"], level))
        if _positive(memory):
            add("memory", level, "FreeableMemory", "Minimum", below,
                getattr(th["freeable_mem_pct"], level) / 100 * memory)
        else:
            unknown.add(alarm_name(region, kind, ident, "memory", level))
        if _positive(max_conn):
            add("connections", level, "DatabaseConnections", "Maximum", above,
                getattr(th["connections_pct"], level) / 100 * max_conn)
        else:
            unknown.add(alarm_name(region, kind, ident, "connections", level))
        ms = getattr(th["latency_ms"], level)
        add("read-latency", level, "ReadLatency", "Average", above, ms / 1000)
        add("write-latency", level, "WriteLatency", "Average", above, ms / 1000)
        if aurora_member:
            add("commit-latency", level, "CommitLatency", "Average", above, ms)  # CommitLatency is milliseconds
        if not aurora and _positive(allocated) and _positive(capacity):
            free = allocated - getattr(th["storage_used_pct"], level) / 100 * capacity
            if free > 0:  # else unreachable under autoscaling: a deliberate skip, so an existing one is stale
                add("storage", level, "FreeStorageSpace", "Minimum", below, free)
        elif not aurora:
            unknown.add(alarm_name(region, kind, ident, "storage", level))
    band = th["cpu_pct"].anomaly_band
    if band is not None:
        name = alarm_name(region, kind, ident, "cpu", "anomaly")
        out[name] = {
            "AlarmName": name,
            "Metrics": [
                {"Id": "m1", "ReturnData": True,
                 "MetricStat": {"Metric": {"Namespace": "AWS/RDS", "MetricName": "CPUUtilization", "Dimensions": dims},
                                "Period": cfg.period_seconds, "Stat": "Average"}},
                {"Id": "ad1", "ReturnData": True, "Expression": f"ANOMALY_DETECTION_BAND(m1, {band:g})"},
            ],
            "ThresholdMetricId": "ad1", "ComparisonOperator": "GreaterThanUpperThreshold",
            "EvaluationPeriods": cfg.evaluation_periods, "DatapointsToAlarm": cfg.datapoints_to_alarm,
            "TreatMissingData": "notBreaching", "Tags": tags,
        }
    return out, unknown


def _same(want: Any, got: Any) -> bool:
    """Every field `want` sets matches `got` (dicts compared on want's keys, numbers with isclose)."""
    if isinstance(want, dict):
        return isinstance(got, dict) and all(k in got and _same(v, got[k]) for k, v in want.items())
    if isinstance(want, list):
        return isinstance(got, list) and len(want) == len(got) and all(_same(a, b) for a, b in zip(want, got))
    if isinstance(want, float) and isinstance(got, int | float) and not isinstance(got, bool):
        return math.isclose(want, got, rel_tol=1e-9)
    return want == got


def needs_update(want: dict, described: dict) -> bool:
    fields = {k: v for k, v in want.items() if k != "Tags"}
    return not _same(fields, described) or any(described.get(k) for k in _ACTIONS)


def _dbops_only(names: Iterable[str]) -> list[str]:
    names = list(names)
    bad = [x for x in names if not x.startswith(PREFIX)]
    if bad:
        raise AssertionError(f"refusing an AWS write on alarms outside {PREFIX}*: {bad}")
    return names


# --- the reconciler --------------------------------------------------------------------------------------------


@dataclass
class ReconcileResult:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # "<alarm> (<why>)": delete candidates left in place
    reason: str = ""  # why the run did nothing, or was held back (scope failure, empty guard, lock)
    errors: list[str] = field(default_factory=list)  # "<region>: <error>" for regions that failed part-way

    def __str__(self) -> str:
        s = (f"created={len(self.created)} updated={len(self.updated)} deleted={len(self.deleted)} "
             f"skipped={len(self.skipped)}")
        return s + (f" reason={self.reason}" if self.reason else "") + "".join(f"\nerror: {e}" for e in self.errors)


@dataclass
class _Region:
    """One region's view of `health_current`."""

    desired: dict[str, dict] = field(default_factory=dict)
    keep: set[str] = field(default_factory=set)  # databases none of whose existing alarms is deleted (R22)
    unknown: set[str] = field(default_factory=set)  # alarm names a present db's unknown denominator leaves out
    instances: dict[str, int | None] = field(default_factory=dict)  # instance identifier -> missing_since_poll
    missing: list[tuple[str, str]] = field(default_factory=list)  # (kind, identifier) rows marked missing
    present: int = 0  # rows still in the managed set


class Reconciler:
    def __init__(self, engine: sa.Engine, cloudwatch: Callable[[str], Any], cfg: HealthConfig, regions: Iterable[str],
                 clock: Callable[[], datetime], scope: str):
        """`scope` is `scope_tag(settings.scope_tag_key, settings.scope_tag_value)`."""
        self.engine, self.cloudwatch, self.cfg, self.clock, self.scope = engine, cloudwatch, cfg, clock, scope
        self.regions = tuple(regions)
        self._empty_incidents: set[str] = set()  # regions whose empty-set incident is audited already

    def run_forever(self, stop: threading.Event, wake: threading.Event) -> None:
        """Reconcile whenever `wake` is set (the poller's on_polled sets it), until `stop`."""
        while not stop.is_set():
            if not wake.wait(TICK_S):
                continue
            wake.clear()
            if stop.is_set():
                break
            try:
                log.info("alarm reconcile: %s", self.run_once())
            except Exception:
                log.exception("alarm reconcile failed")

    def run_once(self, poll_id: int | None = None, allow_empty: bool = False) -> ReconcileResult:
        with cycle_lock(self.engine, LOCK_NAME) as got:
            if not got:
                return ReconcileResult(reason="another replica is reconciling")
            return self._run(poll_id, allow_empty)

    # -- one run
    def _run(self, poll_id: int | None, allow_empty: bool) -> ReconcileResult:
        with self.engine.connect() as conn:
            poll_id, why = self._usable_poll(conn, poll_id)
            if why:
                log.warning("alarm reconcile skipped: %s", why)
                return ReconcileResult(reason=why)
            views = {r: self._view(conn, r) for r in self.regions}
        result = ReconcileResult()
        held_in: list[str] = []
        for region in self.regions:
            v = views[region]
            if v.present:
                self._empty_incidents.discard(region)
            try:
                held = self._region(region, v, poll_id, v.present == 0 and not allow_empty, result)
            except (ClientError, BotoCoreError) as exc:
                log.exception("alarm reconcile: %s failed", region)
                result.errors.append(f"{region}: {exc}")
                continue
            if held:
                held_in.append(f"{region} ({held})")
                self._hold(region, held, poll_id)
        if held_in:
            result.reason = f"empty managed set, managed alarms not deleted in: {', '.join(held_in)}"
        return result

    def _hold(self, region: str, held: int, poll_id: int) -> None:
        log.error("alarm reconcile: no managed databases in %s but %d managed dbops-* alarm(s) exist there; deleting "
                  "nothing (check the scope tag, or run dbops-health-reconcile --allow-empty)", region, held)
        if region in self._empty_incidents:
            return
        with self.engine.begin() as conn:
            write_audit(conn, ts=self.clock(), user=AUDIT_USER, action="alarms.delete_skipped", result="ok",
                        detail=f"empty managed set in {region} at poll {poll_id}; {held} managed alarm(s) kept")
        self._empty_incidents.add(region)

    def _usable_poll(self, conn: sa.Connection, poll_id: int | None) -> tuple[int, str]:
        """The successful poll to act on, or why not: the poll, or the latest finished one, must be ok."""
        p = health_polls
        latest = conn.execute(sa.select(p.c.id, p.c.ok).where(p.c.ok.is_not(None)).order_by(p.c.id.desc())
                              .limit(1)).first()
        if latest is None:
            return 0, "no finished poll yet"
        if not latest.ok:
            return 0, f"scope read failed (poll {latest.id})"
        if poll_id is None:
            return latest.id, ""
        ok = conn.execute(sa.select(p.c.ok).where(p.c.id == poll_id)).scalar()
        if ok is not True:
            return 0, f"scope read failed (poll {poll_id})"
        return poll_id, ""

    def _view(self, conn: sa.Connection, region: str) -> _Region:
        t = health_current
        v = _Region()
        for r in conn.execute(sa.select(t.c.kind, t.c.identifier, t.c.payload, t.c.inputs, t.c.missing_since_poll)
                              .where(t.c.region == region)):
            if r.kind == "instance":
                v.instances[r.identifier] = r.missing_since_poll
            if r.missing_since_poll is not None:
                v.missing.append((r.kind, r.identifier))
                continue
            v.present += 1
            if not r.inputs or (r.payload or {}).get("data_incomplete"):
                v.keep.add(r.identifier)  # R22: none of its alarms is deleted; with inputs, it is still planned
                if not r.inputs:
                    continue
            desired, unknown = _plan((region, r.kind, r.identifier), r.inputs, self.cfg, self.scope)
            v.desired.update(desired)
            v.unknown |= unknown
        return v

    def _region(self, region: str, v: _Region, poll_id: int, guard: bool, result: ReconcileResult) -> int:
        """Reconcile one region; the number of managed alarms the empty-set guard held back."""
        cw = self.cloudwatch(region)
        existing = self._describe(cw)
        for name, want in v.desired.items():
            have = existing.get(name)
            if have is None:
                _dbops_only([want["AlarmName"]])
                cw.put_metric_alarm(**want)
                result.created.append(name)
            elif needs_update(want, have):
                _dbops_only([want["AlarmName"], have["AlarmArn"].rsplit(":alarm:", 1)[-1]])
                cw.put_metric_alarm(**want)
                cw.tag_resource(ResourceARN=have["AlarmArn"], Tags=want["Tags"])  # Tags on Put apply only on create
                result.updated.append(name)

        doomed: list[str] = []
        first_absent: set[str] = set()  # databases with alarms but no row: placeholder rows, deleted next poll
        by_db: dict[str, list[str]] = {}  # managed alarms per database, after this run
        for name, have in sorted(existing.items()):
            if name in v.desired:
                continue
            tags = {t["Key"]: t["Value"] for t in cw.list_tags_for_resource(ResourceARN=have["AlarmArn"])["Tags"]}
            if tags.get(MANAGED_BY[0]) != MANAGED_BY[1]:
                result.skipped.append(f"{name} (not managed by health-analytics)")
                continue
            if tags.get(SCOPE_TAG) != self.scope:
                result.skipped.append(f"{name} ({SCOPE_TAG} is not {self.scope}: another install's)")
                continue
            db = tags.get(DATABASE_TAG)
            if not db:
                result.skipped.append(f"{name} (no {DATABASE_TAG} tag)")
                continue
            by_db.setdefault(db, []).append(name)
            if db in v.keep:
                result.skipped.append(f"{name} (data incomplete for {db}: kept)")
            elif name in v.unknown:
                result.skipped.append(f"{name} (denominator unknown for {db}: kept)")
            elif db not in v.instances:
                first_absent.add(db)
                result.skipped.append(f"{name} ({db} has no row: first absence at poll {poll_id}, waiting)")
            elif v.instances[db] is None or v.instances[db] < poll_id:
                doomed.append(name)  # a stale metric/level, or absent in two successful polls
            else:
                result.skipped.append(f"{name} ({db} absent since poll {v.instances[db]}: waiting)")

        self._placeholders(region, sorted(first_absent), poll_id)
        if guard and by_db:
            result.skipped.extend(f"{x} (empty managed set)" for x in doomed)
            return sum(len(names) for names in by_db.values())
        for i in range(0, len(doomed), DELETE_BATCH):
            batch = _dbops_only(doomed[i:i + DELETE_BATCH])
            cw.delete_alarms(AlarmNames=batch)
            result.deleted.extend(batch)
        gone = set(doomed)
        remaining = {db for db, names in by_db.items() if any(x not in gone for x in names)}
        self._drop_rows(region, [(k, i) for k, i in v.missing if i not in remaining])
        return 0

    @staticmethod
    def _describe(cw: Any) -> dict[str, dict]:
        out: dict[str, dict] = {}
        token = None
        while True:
            page = cw.describe_alarms(AlarmNamePrefix=PREFIX, **({"NextToken": token} if token else {}))
            for a in page.get("MetricAlarms", []):
                if a["AlarmName"].startswith(PREFIX):  # the prefix filter is AWS's; check it anyway
                    out[a["AlarmName"]] = a
            token = page.get("NextToken")
            if not token:
                return out

    def _placeholders(self, region: str, idents: list[str], poll_id: int) -> None:
        """Rows for databases that have our alarms but no row (e.g. a fresh health_current): marked missing at this
        poll, so their alarms wait for the next successful poll like any other absence (R14). The poller clears
        the marker and fills the row if the database is in the managed set after all."""
        t = health_current
        now = self.clock()
        for ident in idents:
            try:
                with self.engine.begin() as conn:
                    if conn.execute(sa.select(t.c.identifier).where(t.c.region == region, t.c.kind == "instance",
                                                                    t.c.identifier == ident)).first() is None:
                        conn.execute(sa.insert(t).values(
                            region=region, kind="instance", identifier=ident, parent_cluster=None, fleet_row=False,
                            payload={}, checks=[], recommendations=[], alarms=[], inputs=None, polled_at=now,
                            missing_since_poll=poll_id, updated_at=now))
            except sa.exc.IntegrityError:  # the poller inserted it meanwhile: its row wins
                log.info("alarm reconcile: %s/instance/%s appeared while writing its placeholder", region, ident)

    def _drop_rows(self, region: str, keys: list[tuple[str, str]]) -> None:
        """Rows of databases that left the managed set, once none of their alarms remain."""
        if not keys:
            return
        t = health_current
        with self.engine.begin() as conn:
            for kind, ident in keys:
                conn.execute(sa.delete(t).where(t.c.region == region, t.c.kind == kind, t.c.identifier == ident,
                                                t.c.missing_since_poll.is_not(None)))


# --- CLI -------------------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """`dbops-health-reconcile [--allow-empty]`: one reconcile run against the latest successful poll."""
    parser = argparse.ArgumentParser(prog="dbops-health-reconcile", description=__doc__.splitlines()[0])
    parser.add_argument("--allow-empty", action="store_true",
                        help="delete managed alarms even when the managed set is empty")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    check_profiles(os.environ)
    settings = load_settings(os.environ)
    cfg = load_config(settings.config_path)
    engine = make_engine(settings.database_url)
    try:
        reconciler = Reconciler(engine, client_factory("cloudwatch"), cfg, settings.aws_regions,
                                lambda: datetime.now(UTC), scope_tag(settings.scope_tag_key, settings.scope_tag_value))
        print(reconciler.run_once(allow_empty=args.allow_empty))
    finally:
        engine.dispose()
    return 0

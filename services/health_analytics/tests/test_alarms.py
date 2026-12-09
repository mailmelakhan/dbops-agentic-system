import threading
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from dbops_core.schema import audit, health_current, health_polls
from dbops_core_testing.fakes_aws import FakeCloudWatch
from health_analytics import alarms
from health_analytics.alarms import Reconciler, alarm_name, desired_alarms

REGION = "us-east-1"
OTHER = "eu-west-1"
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
GIB = 1024**3
SCOPE = "dbops:managed=true"  # the settings' default scope tag key=value
MANAGED_TAGS = [{"Key": "dbops:managed-by", "Value": "health-analytics"}, {"Key": "dbops:scope", "Value": SCOPE}]

# --- every write in this module names only dbops-* alarms ----------------------------------------------------------

WRITE_OPS = {"put_metric_alarm", "delete_alarms", "tag_resource", "untag_resource", "set_alarm_state",
             "put_composite_alarm", "enable_alarm_actions", "disable_alarm_actions", "put_anomaly_detector",
             "delete_anomaly_detector"}
_FAKES: list[FakeCloudWatch] = []


def written_names(op: str, kw: dict) -> list[str]:
    if op in ("put_metric_alarm", "put_composite_alarm", "set_alarm_state"):
        return [kw["AlarmName"]]
    if op in ("delete_alarms", "enable_alarm_actions", "disable_alarm_actions"):
        return list(kw["AlarmNames"])
    if op in ("tag_resource", "untag_resource"):
        return [kw["ResourceARN"].split(":alarm:", 1)[1] if ":alarm:" in kw["ResourceARN"] else kw["ResourceARN"]]
    return ["<anomaly detector>"]  # R4: never called, and never a dbops-* alarm


def bad_writes(fake: FakeCloudWatch) -> list[tuple[str, str]]:
    return [(op, n) for op, kw in fake.calls if op in WRITE_OPS for n in written_names(op, kw)
            if not n.startswith("dbops-")]


@pytest.fixture(autouse=True)
def only_dbops_writes():
    """Scans every FakeCloudWatch a test made: every AWS write must name only dbops-* alarms (anti-goal, spec 3)."""
    _FAKES.clear()
    yield
    for fake in _FAKES:
        assert bad_writes(fake) == []


def test_write_scanner_catches_a_foreign_write():
    fake = FakeCloudWatch()
    fake.put_metric_alarm(AlarmName="prod-cpu-high")
    fake.tag_resource(ResourceARN="arn:aws:cloudwatch:us-east-1:1:alarm:dbops-x", Tags=[])
    fake.delete_alarms(AlarmNames=["dbops-y", "other"])
    fake.put_anomaly_detector(Namespace="AWS/RDS")
    assert bad_writes(fake) == [("put_metric_alarm", "prod-cpu-high"), ("delete_alarms", "other"),
                                ("put_anomaly_detector", "<anomaly detector>")]


# --- helpers --------------------------------------------------------------------------------------------------------


def inst(class_memory=8 * GIB, max_connections=112, allocated=100 * GIB, capacity=100 * GIB, aurora=False,
         engine="postgres", kind="instance"):
    return {"instance_class": "db.r6g.large", "engine": engine, "kind": kind, "class_memory_bytes": class_memory,
            "max_connections": max_connections, "allocated_bytes": allocated, "capacity_bytes": capacity,
            "aurora_member": aurora}


def aurora_member():
    return inst(allocated=None, capacity=None, aurora=True, engine="aurora-postgresql")


class World:
    def __init__(self, engine, cfg, regions=(REGION,)):
        self.engine, self.cfg = engine, cfg
        self.cw = {r: FakeCloudWatch(region=r) for r in regions}
        _FAKES.extend(self.cw.values())
        self.rec = Reconciler(engine, lambda r: self.cw[r], cfg, list(regions), lambda: NOW, SCOPE)

    def poll(self, pid: int, ok: bool = True):
        with self.engine.begin() as conn:
            conn.execute(health_polls.insert().values(id=pid, started_at=NOW, ended_at=NOW, ok=ok,
                                                      error=None if ok else "scope unavailable: boom"))

    def row(self, ident, inputs, *, kind="instance", missing=None, incomplete=False, region=REGION, parent=None):
        vals = {"parent_cluster": parent, "fleet_row": parent is None,
                "payload": {"identifier": ident, "data_incomplete": incomplete}, "checks": [], "recommendations": [],
                "alarms": [], "inputs": inputs, "polled_at": NOW, "missing_since_poll": missing, "updated_at": NOW}
        t = health_current
        where = sa.and_(t.c.region == region, t.c.kind == kind, t.c.identifier == ident)
        with self.engine.begin() as conn:
            if conn.execute(sa.update(t).where(where).values(**vals)).rowcount == 0:
                conn.execute(sa.insert(t).values(region=region, kind=kind, identifier=ident, **vals))

    def tagged(self, name, ident, region=REGION, tags=None):
        """A managed alarm for `ident` created directly in the fake (as an earlier deploy would have)."""
        self.cw[region].put_metric_alarm(AlarmName=name, Tags=(MANAGED_TAGS if tags is None else tags) + [
            {"Key": "dbops:database", "Value": ident}])

    def get(self, ident, kind="instance", region=REGION) -> dict | None:
        t = health_current
        with self.engine.connect() as conn:
            r = conn.execute(sa.select(t).where(t.c.region == region, t.c.kind == kind, t.c.identifier == ident)).first()
        return None if r is None else dict(r._mapping)

    def rows(self) -> list[tuple]:
        with self.engine.connect() as conn:
            return [tuple(r) for r in conn.execute(sa.select(health_current.c.region, health_current.c.kind,
                                                             health_current.c.identifier))]

    def audits(self) -> list:
        with self.engine.connect() as conn:
            return conn.execute(sa.select(audit)).all()

    def names(self, region=REGION) -> set[str]:
        return set(self.cw[region].alarms)

    def writes(self, region=REGION) -> list[tuple[str, dict]]:
        return [(op, kw) for op, kw in self.cw[region].calls if op in WRITE_OPS]

    def foreign(self, name, tags=None, region=REGION):
        """An alarm someone else made, put straight into the fake (not via calls)."""
        cw = self.cw[region]
        arn = f"arn:aws:cloudwatch:{region}:123456789012:alarm:{name}"
        cw.alarms[name] = {"AlarmName": name, "AlarmArn": arn, "Namespace": "AWS/RDS", "MetricName": "CPUUtilization",
                           "Threshold": 1.0, "StateValue": "OK"}
        if tags is not None:
            cw.tags[arn] = list(tags)


@pytest.fixture
def w(engine, cfg):
    return World(engine, cfg)


def n(ident, metric, level, kind="instance", region=REGION):
    return alarm_name(region, kind, ident, metric, level)


ALL_STANDALONE = {(m, lv) for m in ("cpu", "memory", "connections", "read-latency", "write-latency", "storage")
                  for lv in ("warning", "critical")} | {("cpu", "anomaly")}


# --- desired alarms -------------------------------------------------------------------------------------------------


def test_creates_on_new_database(w):
    w.poll(1)
    w.row("orders-db", inst())
    res = w.rec.run_once(1)
    expected = {n("orders-db", m, lv) for m, lv in ALL_STANDALONE}
    assert set(res.created) == expected == w.names()
    assert res.updated == [] and res.deleted == []
    a = w.cw[REGION].alarms
    assert n("orders-db", "cpu", "warning") == "dbops-us-east-1-instance-orders-db-cpu-warning"
    assert a[n("orders-db", "connections", "warning")]["Threshold"] == 84  # 0.75 x 112
    assert a[n("orders-db", "connections", "critical")]["Threshold"] == pytest.approx(0.9 * 112)
    assert a[n("orders-db", "read-latency", "critical")]["Threshold"] == pytest.approx(0.05)
    assert a[n("orders-db", "storage", "warning")]["Threshold"] == 20 * GIB  # 100 GiB - 80% of 100 GiB
    assert a[n("orders-db", "storage", "critical")]["Threshold"] == pytest.approx(10 * GIB)
    assert a[n("orders-db", "memory", "warning")]["Threshold"] == pytest.approx(0.2 * 8 * GIB)
    assert a[n("orders-db", "cpu", "critical")]["Threshold"] == 85
    cpu = a[n("orders-db", "cpu", "warning")]
    assert cpu["Namespace"] == "AWS/RDS" and cpu["MetricName"] == "CPUUtilization"
    assert cpu["Dimensions"] == [{"Name": "DBInstanceIdentifier", "Value": "orders-db"}]
    assert (cpu["Statistic"], cpu["ComparisonOperator"]) == ("Average", "GreaterThanOrEqualToThreshold")
    assert (cpu["Period"], cpu["EvaluationPeriods"], cpu["DatapointsToAlarm"]) == (60, 5, 3)
    assert cpu["TreatMissingData"] == "notBreaching"
    assert "AlarmActions" not in cpu and "OKActions" not in cpu
    assert w.cw[REGION].tags[cpu["AlarmArn"]] == [{"Key": "dbops:managed-by", "Value": "health-analytics"},
                                                  {"Key": "dbops:database", "Value": "orders-db"},
                                                  {"Key": "dbops:scope", "Value": "dbops:managed=true"}]
    mem = a[n("orders-db", "memory", "critical")]
    assert (mem["MetricName"], mem["Statistic"], mem["ComparisonOperator"]) == (
        "FreeableMemory", "Minimum", "LessThanOrEqualToThreshold")
    st = a[n("orders-db", "storage", "warning")]
    assert (st["MetricName"], st["Statistic"], st["ComparisonOperator"]) == (
        "FreeStorageSpace", "Minimum", "LessThanOrEqualToThreshold")
    conn = a[n("orders-db", "connections", "warning")]
    assert (conn["MetricName"], conn["Statistic"]) == ("DatabaseConnections", "Maximum")
    lat = a[n("orders-db", "write-latency", "warning")]
    assert (lat["MetricName"], lat["Statistic"], lat["Threshold"]) == ("WriteLatency", "Average", 0.02)
    # a second run changes nothing
    w.cw[REGION].calls.clear()
    res = w.rec.run_once(1)
    assert (res.created, res.updated, res.deleted) == ([], [], [])
    assert w.writes() == []


def test_anomaly_alarm_uses_put_metric_alarm_only(w):
    w.poll(1)
    w.row("orders-db", inst())
    w.rec.run_once(1)
    a = w.cw[REGION].alarms[n("orders-db", "cpu", "anomaly")]
    assert a["ThresholdMetricId"] == "ad1" and a["ComparisonOperator"] == "GreaterThanUpperThreshold"
    assert "MetricName" not in a and "Threshold" not in a
    m1, ad1 = a["Metrics"]
    assert m1["Id"] == "m1" and m1["MetricStat"] == {
        "Metric": {"Namespace": "AWS/RDS", "MetricName": "CPUUtilization",
                   "Dimensions": [{"Name": "DBInstanceIdentifier", "Value": "orders-db"}]},
        "Period": 60, "Stat": "Average"}
    assert ad1["Id"] == "ad1" and ad1["Expression"] == "ANOMALY_DETECTION_BAND(m1, 3)"
    assert (a["EvaluationPeriods"], a["DatapointsToAlarm"], a["TreatMissingData"]) == (5, 3, "notBreaching")
    ops = {op for op, _ in w.cw[REGION].calls}
    assert "put_anomaly_detector" not in ops and "delete_anomaly_detector" not in ops  # R4


def test_cluster_rows_get_no_alarms(w, cfg):
    assert desired_alarms((REGION, "cluster", "orders"), inst(kind="cluster"), cfg, scope=SCOPE) == {}


def test_unknown_memory_skips_memory_alarms(w, cfg):
    names = {k for k in desired_alarms((REGION, "instance", "db1"), inst(class_memory=None), cfg, scope=SCOPE)}
    assert not any("-memory-" in k for k in names) and n("db1", "cpu", "warning") in names
    # R9: a non-positive denominator is skipped too, never a threshold of 0
    d = desired_alarms((REGION, "instance", "db1"), inst(class_memory=0, max_connections=0), cfg, scope=SCOPE)
    names = set(d)
    assert not any("-memory-" in k or "-connections-" in k for k in names)
    d = desired_alarms((REGION, "instance", "db1"), inst(max_connections=None, allocated=None), cfg, scope=SCOPE)
    names = set(d)
    assert not any("-connections-" in k or "-storage-" in k for k in names)


def test_autoscaling_storage_level_skipped_when_unreachable(cfg):
    d = desired_alarms((REGION, "instance", "db1"), inst(allocated=100 * GIB, capacity=120 * GIB), cfg, scope=SCOPE)
    assert d[n("db1", "storage", "warning")]["Threshold"] == pytest.approx(4 * GIB)  # 100 - 0.8 x 120
    assert n("db1", "storage", "critical") not in d  # 100 - 0.9 x 120 < 0: AWS grows the volume first
    d = desired_alarms((REGION, "instance", "db1"), inst(allocated=100 * GIB, capacity=1000 * GIB), cfg,
                       scope=SCOPE)
    assert not any("-storage-" in k for k in d)


def test_aurora_member_gets_commit_latency_no_storage(w):
    w.poll(1)
    w.row("orders", inst(kind="cluster", allocated=None, capacity=None), kind="cluster")
    w.row("orders-1", aurora_member(), parent="orders")
    w.rec.run_once(1)
    names = w.names()
    assert not any("-storage-" in x for x in names) and not any("-cluster-" in x for x in names)
    a = w.cw[REGION].alarms
    c = a[n("orders-1", "commit-latency", "warning")]
    assert (c["MetricName"], c["Statistic"], c["Threshold"]) == ("CommitLatency", "Average", 20)
    assert a[n("orders-1", "commit-latency", "critical")]["Threshold"] == 50
    assert n("orders-1", "read-latency", "warning") in names
    # standalone instances get no commit latency
    w.row("billing", inst())
    w.rec.run_once(1)
    assert not any(x.startswith("dbops-us-east-1-instance-billing-commit-latency") for x in w.names())


# --- updates --------------------------------------------------------------------------------------------------------


def _puts(w) -> list[str]:
    return sorted(kw["AlarmName"] for op, kw in w.cw[REGION].calls if op == "put_metric_alarm")


def test_updates_after_resize(w):
    w.poll(1)
    w.row("orders-db", inst(class_memory=8 * GIB))
    w.rec.run_once(1)
    w.cw[REGION].calls.clear()
    w.row("orders-db", inst(class_memory=16 * GIB))
    res = w.rec.run_once(1)
    mem = sorted([n("orders-db", "memory", "critical"), n("orders-db", "memory", "warning")])
    assert sorted(res.updated) == mem == _puts(w) and res.created == [] and res.deleted == []
    assert w.cw[REGION].alarms[mem[1]]["Threshold"] == pytest.approx(0.2 * 16 * GIB)
    tagged = [kw["ResourceARN"].split(":alarm:")[1] for op, kw in w.cw[REGION].calls if op == "tag_resource"]
    assert sorted(tagged) == mem


def test_updates_after_storage_change(w):
    w.poll(1)
    w.row("orders-db", inst(allocated=100 * GIB, capacity=100 * GIB))
    w.rec.run_once(1)
    w.cw[REGION].calls.clear()
    w.row("orders-db", inst(allocated=200 * GIB, capacity=200 * GIB))
    res = w.rec.run_once(1)
    st = sorted([n("orders-db", "storage", "critical"), n("orders-db", "storage", "warning")])
    assert sorted(res.updated) == st == _puts(w)
    assert w.cw[REGION].alarms[st[1]]["Threshold"] == pytest.approx(40 * GIB)


def test_update_reverts_drift_and_actions(w):
    w.poll(1)
    w.row("orders-db", inst())
    w.rec.run_once(1)
    a = w.cw[REGION].alarms
    a[n("orders-db", "cpu", "warning")]["Threshold"] = 99.0
    a[n("orders-db", "cpu", "critical")]["AlarmActions"] = ["arn:aws:sns:us-east-1:1:someone"]
    a[n("orders-db", "cpu", "anomaly")]["Metrics"][1]["Expression"] = "ANOMALY_DETECTION_BAND(m1, 2)"
    a[n("orders-db", "memory", "warning")]["Threshold"] = 0.2 * 8 * GIB * (1 + 1e-12)  # float noise: equal
    res = w.rec.run_once(1)
    assert sorted(res.updated) == sorted(n("orders-db", "cpu", lv) for lv in ("warning", "critical", "anomaly"))
    assert "AlarmActions" not in a[n("orders-db", "cpu", "critical")]


# --- deletes --------------------------------------------------------------------------------------------------------


def test_deletes_after_two_polls(w):
    w.poll(4)
    w.row("orders-db", inst())
    w.row("billing-db", inst())
    w.rec.run_once(4)
    before = {x for x in w.names() if "-orders-db-" in x}
    assert len(before) == len(ALL_STANDALONE)
    w.poll(5)
    w.row("orders-db", inst(), missing=5)  # absent in poll 5
    res = w.rec.run_once(5)
    assert res.deleted == [] and before <= w.names()
    assert all(any(s.startswith(x) for s in res.skipped) for x in before)
    assert "delete_alarms" not in {op for op, _ in w.writes()}
    w.poll(6)  # still absent in poll 6
    res = w.rec.run_once(6)
    assert sorted(res.deleted) == sorted(before) and not (before & w.names())
    assert all(x.startswith("dbops-us-east-1-instance-billing-db-") for x in w.names())
    assert ("us-east-1", "instance", "orders-db") not in w.rows()  # row removed once its alarms are gone
    assert ("us-east-1", "instance", "billing-db") in w.rows()


def test_stale_metric_on_present_db_is_deleted(w):
    w.poll(1)
    w.row("orders-db", inst())
    w.rec.run_once(1)
    stale = n("orders-db", "old-metric", "warning")
    w.tagged(stale, "orders-db")
    res = w.rec.run_once(1)
    assert res.deleted == [stale] and (res.created, res.updated) == ([], [])


def test_unknown_denominator_keeps_existing_alarm(w):
    """R17: a present database whose memory/connections/storage denominator turns unknown keeps those alarms."""
    w.poll(1)
    w.row("orders-db", inst())
    w.rec.run_once(1)
    before = w.names()
    w.cw[REGION].calls.clear()
    w.row("orders-db", inst(class_memory=None, max_connections=0, allocated=None))
    res = w.rec.run_once(1)
    assert (res.created, res.updated, res.deleted) == ([], [], []) and w.writes() == []
    assert w.names() == before
    kept = {s.split(" ")[0] for s in res.skipped}
    assert n("orders-db", "memory", "warning") in kept and n("orders-db", "storage", "critical") in kept


def test_alarm_without_row_waits_two_polls(w):
    """R14: no health_current row is a first absence: a placeholder row is written, deletion waits a poll."""
    w.poll(1)
    w.row("orders-db", inst())
    ghost = n("ghost", "cpu", "warning")
    w.tagged(ghost, "ghost")
    res = w.rec.run_once(1)
    assert res.deleted == [] and ghost in w.names()
    row = w.get("ghost")
    assert row is not None and row["missing_since_poll"] == 1 and row["fleet_row"] is False
    assert (row["payload"], row["checks"], row["recommendations"], row["alarms"], row["inputs"]) == ({}, [], [], [],
                                                                                                       None)
    assert w.rec.run_once(1).deleted == []  # the same poll again: still waiting
    w.poll(2)
    res = w.rec.run_once(2)
    assert res.deleted == [ghost] and w.get("ghost") is None


def test_fresh_deploy_with_old_alarms_waits_two_polls(w):
    """An empty health_current (fresh database) with alarms from an earlier install: nothing goes on poll 1."""
    w.poll(1)
    w.row("orders-db", inst())
    old = {n("old-db", "cpu", lv) for lv in ("warning", "critical")}
    for x in old:
        w.tagged(x, "old-db")
    res = w.rec.run_once(1)
    assert not (old & set(res.deleted)) and old <= w.names()
    assert "delete_alarms" not in {op for op, _ in w.writes()}
    w.poll(2)
    res = w.rec.run_once(2)
    assert sorted(res.deleted) == sorted(old)


def test_reappearing_database_clears_the_placeholder(w):
    w.poll(1)
    w.row("orders-db", inst())
    w.tagged(n("back-db", "cpu", "warning"), "back-db")
    w.rec.run_once(1)
    assert w.get("back-db")["missing_since_poll"] == 1
    w.poll(2)
    w.row("back-db", inst())  # the poller saw it again: marker cleared, inputs written
    res = w.rec.run_once(2)
    assert res.deleted == [] and n("back-db", "cpu", "warning") in w.names()


def test_other_install_scope_is_never_deleted(w):
    """R15: managed-by alone is not enough; dbops:scope must match this install's scope tag."""
    w.poll(1)
    w.row("orders-db", inst())
    theirs = n("gone", "cpu", "warning")
    w.tagged(theirs, "gone", tags=[{"Key": "dbops:managed-by", "Value": "health-analytics"},
                                   {"Key": "dbops:scope", "Value": "dbops:managed=staging"}])
    unscoped = n("gone", "cpu", "critical")
    w.tagged(unscoped, "gone", tags=[{"Key": "dbops:managed-by", "Value": "health-analytics"}])
    assert w.rec.run_once(1).deleted == []
    for pid in (2, 3):
        w.poll(pid)
        assert w.rec.run_once(pid).deleted == []
    assert {theirs, unscoped} <= w.names()


def test_decisions_use_list_tags_not_describe(w):
    """The fake echoes Tags in describe output; real AWS doesn't. Only ListTagsForResource may decide."""
    w.poll(1)
    w.row("orders-db", inst())
    fake = w.cw[REGION]
    looks_managed = n("gone", "cpu", "warning")
    w.tagged(looks_managed, "gone")
    fake.tags[fake.alarms[looks_managed]["AlarmArn"]] = []  # real tags: none
    really_managed = n("gone2", "cpu", "warning")
    fake.put_metric_alarm(AlarmName=really_managed)  # describe shows no Tags
    fake.tags[fake.alarms[really_managed]["AlarmArn"]] = MANAGED_TAGS + [{"Key": "dbops:database", "Value": "gone2"}]
    w.rec.run_once(1)
    w.poll(2)
    res = w.rec.run_once(2)
    assert res.deleted == [really_managed] and looks_managed in w.names()


def test_delete_batches_of_at_most_100(w):
    w.poll(1)
    w.row("keep-db", inst())
    for i in range(130):
        w.cw[REGION].put_metric_alarm(AlarmName=f"dbops-us-east-1-instance-gone{i}-cpu-warning", Tags=MANAGED_TAGS + [
            {"Key": "dbops:database", "Value": f"gone{i}"}])
    assert w.rec.run_once(1).deleted == []  # first absence: placeholder rows
    w.poll(2)
    res = w.rec.run_once(2)
    assert len(res.deleted) == 130
    sizes = [len(kw["AlarmNames"]) for op, kw in w.cw[REGION].calls if op == "delete_alarms"]
    assert sizes == [100, 30]


def test_never_touches_non_dbops_alarms(w):
    w.poll(1)
    w.row("orders-db", inst())
    tags = MANAGED_TAGS + [{"Key": "dbops:database", "Value": "orders-db"}]
    w.foreign("prod-cpu-high", tags=tags)
    w.foreign("orders-db-dbops-cpu", tags=tags)
    w.foreign("DBOPS-us-east-1-instance-orders-db-cpu-warning", tags=tags)
    w.rec.run_once(1)
    w.row("orders-db", inst(), missing=1)
    w.poll(2)
    w.rec.run_once(2)
    foreign = {"prod-cpu-high", "orders-db-dbops-cpu", "DBOPS-us-east-1-instance-orders-db-cpu-warning"}
    assert foreign <= w.names()
    for op, kw in w.cw[REGION].calls:
        assert not any(f in repr(kw) for f in foreign), (op, kw)
    describes = [kw for op, kw in w.cw[REGION].calls if op == "describe_alarms"]
    assert describes and all(kw["AlarmNamePrefix"] == "dbops-" for kw in describes)


def test_untagged_dbops_alarm_is_left_alone(w):
    w.poll(1)
    w.row("orders-db", inst())
    w.foreign("dbops-us-east-1-instance-gone-cpu-warning")  # no tags at all
    w.foreign("dbops-us-east-1-instance-gone-cpu-critical", tags=[
        {"Key": "dbops:managed-by", "Value": "someone-else"}, {"Key": "dbops:database", "Value": "gone"}])
    w.foreign("dbops-spike-events", tags=MANAGED_TAGS)  # managed but no database tag
    res = w.rec.run_once(1)
    left = {"dbops-us-east-1-instance-gone-cpu-warning", "dbops-us-east-1-instance-gone-cpu-critical",
            "dbops-spike-events"}
    assert left <= w.names() and not (left & set(res.deleted))
    assert {s.split(" ")[0] for s in res.skipped} >= left


def test_scope_failure_does_nothing(w):
    w.poll(1)
    w.row("orders-db", inst())
    w.rec.run_once(1)
    w.cw[REGION].calls.clear()
    w.row("orders-db", inst(), missing=1)
    w.row("new-db", inst())
    w.poll(2, ok=False)
    for res in (w.rec.run_once(), w.rec.run_once(2)):
        assert (res.created, res.updated, res.deleted) == ([], [], [])
        assert "scope" in res.reason
    w.poll(3)
    w.poll(4, ok=False)  # a later failed poll also stops a run for an earlier good one
    assert w.rec.run_once(3).reason
    assert w.writes() == []


def test_empty_set_guard(w):
    w.poll(1)
    w.row("orders-db", inst())
    w.rec.run_once(1)
    w.cw[REGION].calls.clear()
    w.row("orders-db", inst(), missing=2)
    for pid in (2, 3, 4):
        w.poll(pid)
    for pid in (3, 4):
        res = w.rec.run_once(pid)
        assert res.deleted == [] and "empty" in res.reason
    assert w.writes() == []
    rows = w.audits()
    assert len(rows) == 1  # once per incident
    assert (rows[0].user, rows[0].action, rows[0].result) == ("health-analytics", "alarms.delete_skipped", "ok")
    assert str(len(ALL_STANDALONE)) in rows[0].detail
    assert ("us-east-1", "instance", "orders-db") in w.rows()
    # a non-empty run ends the incident; the next empty read is a new one
    w.poll(5)
    w.row("billing-db", inst())
    w.rec.run_once(5)
    w.row("billing-db", inst(), missing=6)
    w.poll(6)
    w.poll(7)
    w.rec.run_once(7)
    assert len(w.audits()) == 2


def test_allow_empty_deletes(w):
    w.poll(1)
    w.row("orders-db", inst())
    w.rec.run_once(1)
    w.row("orders-db", inst(), missing=2)
    w.poll(2)
    w.poll(3)
    res = w.rec.run_once(3, allow_empty=True)
    assert len(res.deleted) == len(ALL_STANDALONE) and w.names() == set()
    assert w.audits() == []
    assert w.rows() == []


def test_empty_guard_is_per_region(engine, cfg):
    """R16: one region going empty holds that region's deletes while the other keeps reconciling."""
    w = World(engine, cfg, regions=(REGION, OTHER))
    w.poll(1)
    w.row("orders-db", inst())
    w.row("eu-db", inst(), region=OTHER)
    w.row("stray", inst(), region="ap-south-1")  # an unconfigured region's row doesn't count as present
    w.rec.run_once(1)
    eu = w.names(OTHER)
    assert eu
    w.row("eu-db", inst(), missing=2, region=OTHER)
    w.tagged(n("old", "cpu", "warning"), "old")  # deletable in us-east-1 after two polls
    for pid in (2, 3, 4):
        w.poll(pid)
        res = w.rec.run_once(pid)
    assert w.names(OTHER) == eu and "delete_alarms" not in {op for op, _ in w.writes(OTHER)}
    assert OTHER in res.reason
    assert n("old", "cpu", "warning") not in w.names()  # us-east-1 still deletes
    audits = w.audits()
    assert len(audits) == 1 and audits[0].action == "alarms.delete_skipped" and OTHER in audits[0].detail
    res = w.rec.run_once(4, allow_empty=True)
    assert w.names(OTHER) == set() and len(w.audits()) == 1


def test_empty_set_with_no_managed_alarms_is_quiet(w):
    w.poll(1)
    w.foreign("dbops-us-east-1-instance-x-cpu-warning")  # untagged: not ours
    res = w.rec.run_once(1)
    assert res.deleted == [] and w.audits() == [] and w.writes() == []


def test_name_over_255_is_hashed():
    long1, long2 = "a" * 300, "a" * 299 + "b"
    n1, n2 = alarm_name(REGION, "instance", long1, "cpu", "warning"), alarm_name(REGION, "instance", long2, "cpu",
                                                                                  "warning")
    assert len(n1) <= 255 and len(n2) <= 255 and n1 != n2
    assert n1.startswith("dbops-us-east-1-instance-aaa") and n1.endswith("-cpu-warning")
    assert n1 == alarm_name(REGION, "instance", long1, "cpu", "warning")
    short = alarm_name(REGION, "instance", "orders-db", "commit-latency", "critical")
    assert short == "dbops-us-east-1-instance-orders-db-commit-latency-critical"


def test_hashed_name_round_trip(w):
    ident = "x" * 260
    w.poll(1)
    w.row(ident, inst())
    res = w.rec.run_once(1)
    assert len(res.created) == len(ALL_STANDALONE) and all(len(x) <= 255 for x in w.names())
    assert w.rec.run_once(1).created == []
    with w.engine.begin() as conn:
        conn.execute(sa.delete(health_current).where(health_current.c.identifier == ident))
    w.row("other-db", inst())
    assert w.rec.run_once(1).deleted == []
    w.poll(2)
    res = w.rec.run_once(2)
    assert sorted(res.deleted) == sorted(n(ident, m, lv) for m, lv in ALL_STANDALONE)


def test_incomplete_db_keeps_its_alarms(w):
    """R22: a data_incomplete row deletes nothing, and an alarm whose input it couldn't read isn't rewritten."""
    w.poll(1)
    w.row("orders-db", inst())
    w.rec.run_once(1)
    stale = n("orders-db", "old-metric", "warning")
    w.cw[REGION].put_metric_alarm(AlarmName=stale, Tags=MANAGED_TAGS + [{"Key": "dbops:database",
                                                                         "Value": "orders-db"}])
    w.cw[REGION].calls.clear()
    w.row("orders-db", inst(class_memory=None, max_connections=None), incomplete=True)  # inputs it couldn't read
    res = w.rec.run_once(1)
    assert (res.created, res.updated, res.deleted) == ([], [], []) and w.writes() == []
    assert stale in w.names()
    assert {n("orders-db", m, lv) for m in ("memory", "connections") for lv in ("warning", "critical")} <= w.names()
    w.row("orders-db", {}, incomplete=True)  # null inputs: nothing to plan from, nothing deleted
    res = w.rec.run_once(1)
    assert (res.created, res.updated, res.deleted) == ([], [], []) and w.writes() == []
    assert stale in w.names()


def test_incomplete_db_still_gets_new_alarms(w):
    """R22: alarms the row's known inputs define are created/updated even while its data is incomplete."""
    w.poll(1)
    w.row("orders-db", inst(max_connections=None), incomplete=True)
    res = w.rec.run_once(1)
    want = {n("orders-db", m, lv) for m, lv in ALL_STANDALONE if m != "connections"}
    assert set(res.created) == want and res.deleted == []
    w.row("orders-db", inst(class_memory=32 * GIB, max_connections=None), incomplete=True)
    res = w.rec.run_once(1)
    assert set(res.updated) == {n("orders-db", "memory", lv) for lv in ("warning", "critical")}
    assert res.deleted == []


def test_regions_are_reconciled_separately(engine, cfg):
    w = World(engine, cfg, regions=(REGION, OTHER))
    w.poll(1)
    w.row("orders-db", inst())
    w.row("eu-db", inst(), region=OTHER)
    w.rec.run_once(1)
    assert all("-us-east-1-" in x and "orders-db" in x for x in w.names(REGION))
    assert all(x.startswith("dbops-eu-west-1-instance-eu-db-") for x in w.names(OTHER))


def test_aws_error_in_one_region_does_not_stop_the_other(engine, cfg):
    w = World(engine, cfg, regions=(OTHER, REGION))
    w.poll(1)
    w.row("eu-gone", inst(), region=OTHER)
    w.rec.run_once(1)
    assert w.names(OTHER)
    w.row("eu-gone", inst(), missing=2, region=OTHER)  # deletable at poll 3
    w.row("eu-cluster", inst(kind="cluster"), kind="cluster", missing=2, region=OTHER)  # alarm-less: droppable
    w.row("eu-new", inst(), region=OTHER)  # its create fails
    w.row("orders-db", inst())
    w.poll(2)
    w.poll(3)
    w.cw[OTHER].calls.clear()
    w.cw[OTHER].fail_next("put_metric_alarm", "Throttling")
    res = w.rec.run_once(3)
    assert len(res.created) == len(ALL_STANDALONE) and res.errors and OTHER in res.errors[0]
    assert all(x.startswith("dbops-us-east-1-") for x in res.created)
    assert "delete_alarms" not in {op for op, _ in w.cw[OTHER].calls}
    assert w.get("eu-gone", region=OTHER) is not None and w.get("eu-cluster", "cluster", OTHER) is not None


def test_run_forever_reconciles_on_wake(w):
    w.poll(1)
    w.row("orders-db", inst())
    stop, wake = threading.Event(), threading.Event()
    t = threading.Thread(target=w.rec.run_forever, args=(stop, wake))
    t.start()
    wake.set()
    for _ in range(200):
        if w.names():
            break
        threading.Event().wait(0.01)
    stop.set()
    wake.set()
    t.join(5)
    assert not t.is_alive() and len(w.names()) == len(ALL_STANDALONE)


def test_main_runs_once(engine, settings, monkeypatch, capsys):
    fake = FakeCloudWatch()
    _FAKES.append(fake)
    with engine.begin() as conn:
        conn.execute(health_polls.insert().values(id=1, started_at=NOW, ended_at=NOW, ok=True))
    monkeypatch.setattr(alarms, "client_factory", lambda service: (lambda region: fake))
    env = {"DATABASE_URL": settings.database_url, "DBOPS_HEALTH_CONFIG": str(settings.config_path),
           "HEALTH_AWS_PROFILE": "health", "DBOPS_AWS_REGIONS": REGION}
    for k in ("AGENT_API_AWS_PROFILE", "EXECUTOR_AWS_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert alarms.main(["--allow-empty"]) == 0
    assert "created=0" in capsys.readouterr().out
    assert [op for op, _ in fake.calls] == ["describe_alarms"]

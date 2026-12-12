import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from dbops_core.schema import health_current, health_polls, refresh_requests
from dbops_core.scope import ScopeResolver
from dbops_core_testing.fakes_aws import FakeCloudWatch, FakePI
from dbops_core_testing.fakes_rds import FakeRds
from health_analytics import rows
from health_analytics.aws import AwsReader
from health_analytics.poller import Poller, cycle_lock

REGION = "us-east-1"
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
MANAGED = {"dbops:managed": "true", "env": "prod"}
GIB = 1024**3


class Clock:
    def __init__(self, t: datetime = NOW):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


class World:
    def __init__(self, engine, settings, cfg):
        self.rds, self.cw, self.pi = FakeRds(), FakeCloudWatch(), FakePI()
        self.clock = Clock()
        self.polled: list[int] = []
        scope = ScopeResolver(lambda r: self.rds, [REGION], "dbops:managed", "true", ttl_s=0)
        reader = AwsReader(lambda r: self.rds, lambda r: self.cw, lambda r: self.pi, "env",
                           window_days=cfg.window_days, fit_days=cfg.fit_days)
        self.engine = engine
        self.poller = Poller(engine, scope, reader, cfg, settings, self.clock, self.polled.append)

    def cpu(self, ident: str, value: float):
        pts = [(self.clock.t - timedelta(minutes=m), value) for m in range(1, 61)]
        self.cw.put_series("AWS/RDS", "CPUUtilization", {"DBInstanceIdentifier": ident}, pts)

    def instance(self, ident: str, **kw):
        kw.setdefault("tags", dict(MANAGED))
        return self.rds.add_instance(ident, latest_restorable=NOW, **kw)

    def poll(self):
        return self.poller.run_once()

    def row(self, kind: str, ident: str) -> dict:
        with self.engine.connect() as conn:
            return rows.get_row(conn, rows.RowKey(REGION, kind, ident))

    def polls(self) -> list:
        with self.engine.connect() as conn:
            return conn.execute(sa.select(health_polls).order_by(health_polls.c.id)).all()

    def all_rows(self) -> list:
        with self.engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(sa.select(health_current).order_by(
                health_current.c.region, health_current.c.kind, health_current.c.identifier))]

    def fleet(self) -> list[dict]:
        with self.engine.connect() as conn:
            return rows.fleet_rows(conn)


@pytest.fixture
def w(engine, settings, cfg):
    return World(engine, settings, cfg)


def test_poll_writes_rows_and_poll(w):
    w.instance("orders-db", instance_class="db.r6g.large")
    w.instance("billing-db")
    w.cpu("orders-db", 91.0)
    w.cpu("billing-db", 10.0)
    pid = w.poll()
    assert pid == 1
    (poll,) = w.polls()
    assert poll.ok is True and poll.db_count == 2 and poll.error is None
    assert poll.started_at is not None and poll.ended_at is not None
    row = w.row("instance", "orders-db")
    p = row["payload"]
    assert (p["status"], p["reason"], p["health_score"]) == ("CRITICAL", "CPU p95 91% (critical ≥ 85%)", 25)
    assert (p["identifier"], p["kind"], p["engine"], p["instance_class"], p["env"], p["region"]) == (
        "orders-db", "instance", "postgres", "db.r6g.large", "prod", REGION)
    assert p["open_alarms"] == 0 and p["data_incomplete"] is False and p["baseline_hours"] == 1  # one hourly bucket so far
    assert set(p["storage"]) == {"free_gb", "trend_gb_per_day", "days_to_full", "days_to_90_pct", "used_pct"}
    assert row["fleet_row"] is True and row["parent_cluster"] is None and row["missing_since_poll"] is None
    assert any(c["name"] == "cpu" and c["level"] == "critical" for c in row["checks"])
    assert any(r["title"] == "Investigate high CPU" for r in row["recommendations"])
    assert row["inputs"] == {"instance_class": "db.r6g.large", "engine": "postgres", "kind": "instance",
                             "class_memory_bytes": 16 * GIB, "max_connections": None,
                             "allocated_bytes": 100 * GIB, "capacity_bytes": 100 * GIB, "aurora_member": False}
    assert w.row("instance", "billing-db")["payload"]["status"] == "OK"
    assert {p["identifier"] for p in w.fleet()} == {"orders-db", "billing-db"}


def test_alarms_counted_and_open_alarms(w):
    w.instance("orders-db")
    w.cw.put_metric_alarm(AlarmName="dbops-us-east-1-instance-orders-db-cpu-critical", MetricName="CPUUtilization",
                          Namespace="AWS/RDS", Dimensions=[{"Name": "DBInstanceIdentifier", "Value": "orders-db"}],
                          Threshold=85.0, ComparisonOperator="GreaterThanOrEqualToThreshold", Statistic="Average",
                          Period=60, EvaluationPeriods=5)
    w.cw.set_alarm_state(AlarmName="dbops-us-east-1-instance-orders-db-cpu-critical", StateValue="ALARM",
                         StateReason="x")
    w.poll()
    row = w.row("instance", "orders-db")
    assert row["payload"]["open_alarms"] == 1
    (alarm,) = row["alarms"]
    assert set(alarm) == {"name", "metric", "state", "since", "threshold", "description", "level"}
    assert (alarm["state"], alarm["level"]) == ("ALARM", "critical")


def test_cluster_row_and_members(w):
    w.rds.add_cluster("prod-orders", tags=dict(MANAGED), latest_restorable=NOW)
    w.instance("prod-orders-db-1", engine="aurora-postgresql", cluster="prod-orders", tags={},
               instance_class="db.r6g.large")
    w.instance("prod-orders-db-2", engine="aurora-postgresql", cluster="prod-orders", tags={},
               instance_class="db.r6g.xlarge")
    w.cpu("prod-orders-db-1", 10.0)
    w.cpu("prod-orders-db-2", 91.0)
    w.cw.put_metric_alarm(AlarmName="user-cpu", MetricName="CPUUtilization", Namespace="AWS/RDS",
                          Dimensions=[{"Name": "DBInstanceIdentifier", "Value": "prod-orders-db-2"}], Threshold=90.0,
                          ComparisonOperator="GreaterThanThreshold", Statistic="Average", Period=60,
                          EvaluationPeriods=1)
    w.cw.set_alarm_state(AlarmName="user-cpu", StateValue="ALARM", StateReason="x")
    pid = w.poll()
    assert w.polls()[0].db_count == 3
    (fleet,) = w.fleet()
    assert (fleet["identifier"], fleet["kind"], fleet["instance_class"]) == ("prod-orders", "cluster", "db.r6g.large")
    assert fleet["status"] == "CRITICAL" and fleet["reason"] == "prod-orders-db-2: CPU p95 91% (critical ≥ 85%)"
    assert fleet["open_alarms"] == 1 and fleet["storage"]["used_pct"] is None
    cluster = w.row("cluster", "prod-orders")
    assert [a["name"] for a in cluster["alarms"]] == ["user-cpu"]
    assert cluster["inputs"]["kind"] == "cluster" and cluster["inputs"]["aurora_member"] is False
    assert any("prod-orders-db-2: " in e for r in cluster["recommendations"] for e in r["evidence"])
    for ident in ("prod-orders-db-1", "prod-orders-db-2"):
        m = w.row("instance", ident)
        assert m["fleet_row"] is False and m["parent_cluster"] == "prod-orders" and m["missing_since_poll"] is None
        assert m["inputs"]["aurora_member"] is True and m["inputs"]["capacity_bytes"] is None
    assert w.row("instance", "prod-orders-db-2")["payload"]["open_alarms"] == 1
    assert w.row("instance", "prod-orders-db-1")["alarms"] == []
    assert pid == 1


def _untag(w, ident):
    arn = w.rds.instances[ident]["DBInstanceArn"]
    w.rds.remove_tags_from_resource(ResourceName=arn, TagKeys=["dbops:managed"])


def test_untag_sets_missing_marker(w):
    w.instance("orders-db")
    w.instance("billing-db")
    w.poll()
    _untag(w, "orders-db")
    second = w.poll()
    assert w.row("instance", "orders-db")["missing_since_poll"] == second
    assert w.row("instance", "billing-db")["missing_since_poll"] is None
    assert [p["identifier"] for p in w.fleet()] == ["billing-db"]
    third = w.poll()
    assert third == second + 1
    assert w.row("instance", "orders-db")["missing_since_poll"] == second
    assert w.polls()[-1].db_count == 1


def test_retag_clears_marker(w):
    w.instance("orders-db")
    w.poll()
    _untag(w, "orders-db")
    w.poll()
    arn = w.rds.instances["orders-db"]["DBInstanceArn"]
    w.rds.add_tags_to_resource(ResourceName=arn, Tags=[{"Key": "dbops:managed", "Value": "true"}])
    w.poll()
    assert w.row("instance", "orders-db")["missing_since_poll"] is None
    assert [p["identifier"] for p in w.fleet()] == ["orders-db"]


def test_scope_failure_leaves_rows(w):
    w.instance("orders-db")
    w.cpu("orders-db", 91.0)
    w.poll()
    before = w.all_rows()
    w.rds.fail_next("describe_db_instances", "Throttling")
    w.clock.t = NOW + timedelta(minutes=5)
    pid = w.poll()
    poll = w.polls()[-1]
    assert poll.id == pid and poll.ok is False and poll.ended_at is not None and poll.db_count is None
    assert "database list" in poll.error
    assert w.all_rows() == before


def test_credential_failure_logged_as_such(w, caplog):
    w.instance("orders-db")
    w.poll()
    before = w.all_rows()
    w.cw.fail_next("get_metric_data", "ExpiredToken")
    with caplog.at_level(logging.ERROR, logger="health_analytics.poller"):
        w.poll()
    poll = w.polls()[-1]
    assert poll.ok is False and "credential" in poll.error.lower() and "ExpiredToken" in poll.error
    assert any("credential" in r.getMessage().lower() for r in caplog.records)
    assert w.all_rows() == before


def test_credential_failure_in_scope_read(w, caplog):
    w.instance("orders-db")
    w.rds.fail_next("describe_db_instances", "ExpiredToken")
    with caplog.at_level(logging.ERROR, logger="health_analytics.poller"):
        w.poll()
    (poll,) = w.polls()
    assert poll.ok is False and poll.error.startswith("AWS credential failure")
    assert any("credential" in r.getMessage().lower() for r in caplog.records)
    assert w.all_rows() == []


def test_data_incomplete_flag(w):
    w.rds.add_cluster("prod-orders", tags=dict(MANAGED), latest_restorable=NOW)
    w.instance("prod-orders-db-1", engine="aurora-postgresql", cluster="prod-orders", tags={})
    orders = w.instance("orders-db", pi_enabled=True)
    w.pi.set_load(orders["DbiResourceId"], 1.0, [])
    w.pi.fail_next("describe_dimension_keys", "ThrottlingException")  # PI read fails for this one only
    w.instance("billing-db")
    w.poll()
    assert w.row("instance", "orders-db")["payload"]["data_incomplete"] is True
    assert w.row("instance", "billing-db")["payload"]["data_incomplete"] is False
    assert w.row("cluster", "prod-orders")["payload"]["data_incomplete"] is False
    w.cw.fail_next("describe_alarms", "Throttling")
    w.poll()
    assert w.polls()[-1].ok is True
    assert w.row("cluster", "prod-orders")["payload"]["data_incomplete"] is True
    assert w.row("instance", "billing-db")["payload"]["data_incomplete"] is True


def test_pi_not_authorized_is_not_data_incomplete(w):
    """R23: PI NotAuthorizedException (PI on, but unreadable, e.g. a customer-managed KMS key) isn't an error."""
    w.instance("orders-db", pi_enabled=True)  # FakePI has no load for it: NotAuthorizedException
    w.cpu("orders-db", 75.0)
    w.poll()
    row = w.row("instance", "orders-db")
    assert row["payload"]["data_incomplete"] is False
    cpu = next(r for r in row["recommendations"] if r["title"] == "Investigate high CPU")
    assert cpu["evidence"][-1] == "Performance Insights unavailable (read failed)"


class Ticks:
    """A fake wait: advances the clock each tick and stops the loop after `n` ticks."""

    def __init__(self, w, stop: threading.Event, n: int, step=timedelta(seconds=5)):
        self.w, self.stop, self.n, self.step, self.calls = w, stop, n, step, 0

    def __call__(self, seconds: float) -> bool:
        assert seconds == 5
        self.calls += 1
        self.w.clock.t += self.step
        if self.calls >= self.n:
            self.stop.set()
        return self.stop.is_set()


def test_run_forever_polls_when_due_and_on_schedule(w, settings):
    w.instance("orders-db")
    stop = threading.Event()
    w.poller.wait = Ticks(w, stop, n=3)
    w.poller.run_forever(stop)
    assert len(w.polls()) == 1 and w.polled == [1]  # first tick polls; the next two are within poll_seconds
    stop.clear()
    w.clock.t += timedelta(seconds=settings.poll_seconds)
    w.poller.wait = Ticks(w, stop, n=1)
    w.poller.run_forever(stop)
    assert w.polled == [1, 2]


def test_refresh_triggers_poll(w):
    w.instance("orders-db")
    w.poll()
    stop = threading.Event()
    w.clock.t = NOW + timedelta(seconds=30)
    w.poller.wait = Ticks(w, stop, n=2)
    w.poller.run_forever(stop)
    assert len(w.polls()) == 1 and w.polled == []
    with w.engine.begin() as conn:
        conn.execute(refresh_requests.insert().values(id=1, last_at=NOW + timedelta(seconds=40)))
    stop.clear()
    w.poller.wait = Ticks(w, stop, n=2)
    w.poller.run_forever(stop)
    assert len(w.polls()) == 2 and w.polled == [2]
    assert w.polls()[1].started_at.replace(tzinfo=UTC) >= NOW + timedelta(seconds=40)


def test_lock_held_elsewhere_skips(w, monkeypatch):
    from contextlib import contextmanager

    from health_analytics import poller as poller_mod

    @contextmanager
    def held(engine, name):
        yield False

    monkeypatch.setattr(poller_mod, "cycle_lock", held)
    w.instance("orders-db")
    assert w.poll() is None and w.polls() == []


def test_cycle_lock_sqlite_always_true(engine):
    with cycle_lock(engine, "x") as a, cycle_lock(engine, "x") as b:
        assert a is True and b is True



def test_write_failure_rolls_back_everything(w, monkeypatch):
    w.instance("orders-db")
    w.instance("billing-db")
    w.cpu("orders-db", 91.0)
    w.poll()
    before = w.all_rows()
    _untag(w, "billing-db")  # this poll would also set a missing marker
    w.cpu("orders-db", 10.0)
    w.clock.t = NOW + timedelta(minutes=5)
    real, calls = rows.upsert_row, []

    def flaky(conn, key, **cols):
        calls.append(key)
        if len(calls) == 2:
            raise RuntimeError("disk on fire")
        return real(conn, key, **cols)

    monkeypatch.setattr(rows, "upsert_row", flaky)
    with pytest.raises(RuntimeError):
        w.poll()
    assert len(calls) == 2
    assert w.all_rows() == before
    poll = w.polls()[-1]
    assert poll.ok is False and poll.ended_at is not None and poll.error == "internal error: RuntimeError"
    assert poll.db_count is None


def test_run_forever_survives_exceptions(w, settings, monkeypatch):
    w.instance("orders-db")
    real_current = w.poller.scope.current
    state = {"scope_calls": 0}

    def current():
        state["scope_calls"] += 1
        if state["scope_calls"] == 1:
            raise RuntimeError("boom")
        return real_current()

    monkeypatch.setattr(w.poller.scope, "current", current)
    seen = []

    def on_polled(pid):
        seen.append(pid)
        if len(seen) == 1:
            raise RuntimeError("reconciler down")

    w.poller.on_polled = on_polled
    stop = threading.Event()
    step = timedelta(seconds=settings.poll_seconds)  # every tick is due

    class Waits:
        n = 0

        def __call__(self, seconds):
            Waits.n += 1
            w.clock.t += step
            if Waits.n >= 3:
                stop.set()
            return stop.is_set()

    w.poller.wait = Waits()
    w.poller.run_forever(stop)
    polls = w.polls()
    # tick 1: scope raises (poll 1 failed, loop continues); tick 2: poll 2 ok, on_polled raises; tick 3: poll 3 ok
    assert [p.ok for p in polls] == [False, True, True]
    assert polls[0].error == "internal error: RuntimeError"
    assert seen == [2, 3]
    assert w.row("instance", "orders-db")["missing_since_poll"] is None


# --- an alert handled mid-poll (between the AWS read and the write) survives the poll's commit --------------------


def _alert_body(name: str, ident: str, state: str, at: datetime) -> str:
    import json
    stamp = at.strftime("%Y-%m-%dT%H:%M:%S.000+0000")
    return json.dumps({"region": REGION, "detail": {
        "alarmName": name, "state": {"value": state, "reason": "Threshold Crossed", "timestamp": stamp},
        "previousState": {"value": "OK"},
        "configuration": {"metrics": [{"metricStat": {"metric": {
            "namespace": "AWS/RDS", "name": "CPUUtilization", "dimensions": {"DBInstanceIdentifier": ident}}}}]}}})


def _cpu_alarm(w, ident: str, since: datetime) -> str:
    from health_analytics.alarms import alarm_name
    name = alarm_name(REGION, "instance", ident, "cpu", "critical")
    w.cw.put_metric_alarm(AlarmName=name, MetricName="CPUUtilization", Namespace="AWS/RDS",
                          Dimensions=[{"Name": "DBInstanceIdentifier", "Value": ident}], Threshold=85.0,
                          ComparisonOperator="GreaterThanOrEqualToThreshold", Statistic="Average", Period=60,
                          EvaluationPeriods=5)
    w.cw.set_alarm_state(AlarmName=name, StateValue="OK", StateReason="x")
    w.cw.alarms[name]["StateUpdatedTimestamp"] = since
    return name


def _alert_mid_poll(w, monkeypatch, name: str, ident: str, at: datetime):
    from dbops_core_testing.fakes_aws import FakeSNS, FakeSQS
    from health_analytics.alerts import AlertWorker
    worker = AlertWorker(w.engine, lambda r: FakeSQS(), FakeSNS(), {REGION: "q"}, "arn:aws:sns:x", 10, w.clock)
    real = w.poller.reader.read_region

    def read_then_alert(region, dbs, now, **kw):
        out = real(region, dbs, now, **kw)  # the poll has read the alarm as OK
        assert worker.handle(REGION, {"MessageId": "m1", "ReceiptHandle": "h", "Body": _alert_body(
            name, ident, "ALARM", at)})
        return out

    monkeypatch.setattr(w.poller.reader, "read_region", read_then_alert)


def test_alert_mid_poll_is_not_reverted(w, monkeypatch):
    w.instance("orders-db")
    w.cpu("orders-db", 10.0)
    name = _cpu_alarm(w, "orders-db", NOW - timedelta(hours=1))
    w.poll()
    assert w.row("instance", "orders-db")["payload"]["status"] == "OK"
    w.clock.t = NOW + timedelta(minutes=5)
    _alert_mid_poll(w, monkeypatch, name, "orders-db", NOW + timedelta(minutes=4))
    w.poll()
    row = w.row("instance", "orders-db")
    (alarm,) = row["alarms"]
    assert alarm["state"] == "ALARM"
    assert row["payload"]["status"] != "OK" and row["payload"]["open_alarms"] == 1
    assert next(c for c in row["checks"] if c["name"] == "alarms")["level"] == "critical"


def test_alert_mid_poll_on_member_keeps_cluster_red(w, monkeypatch):
    w.rds.add_cluster("prod-orders", tags=dict(MANAGED), latest_restorable=NOW)
    w.instance("prod-orders-db-1", engine="aurora-postgresql", cluster="prod-orders", tags={})
    w.cpu("prod-orders-db-1", 10.0)
    name = _cpu_alarm(w, "prod-orders-db-1", NOW - timedelta(hours=1))
    w.poll()
    assert w.row("cluster", "prod-orders")["payload"]["status"] == "OK"
    w.clock.t = NOW + timedelta(minutes=5)
    _alert_mid_poll(w, monkeypatch, name, "prod-orders-db-1", NOW + timedelta(minutes=4))
    w.poll()
    member, cluster = w.row("instance", "prod-orders-db-1"), w.row("cluster", "prod-orders")
    assert member["alarms"][0]["state"] == "ALARM" and member["payload"]["status"] != "OK"
    assert cluster["alarms"][0]["state"] == "ALARM"
    assert cluster["payload"]["status"] != "OK" and cluster["payload"]["open_alarms"] == 1
    alarms = next(c for c in cluster["checks"] if c["name"] == "alarms")
    assert alarms["level"] == "critical" and alarms["evidence"].startswith("prod-orders-db-1: ")


def test_poll_newer_than_alert_wins(w):
    w.instance("orders-db")
    w.cpu("orders-db", 10.0)
    name = _cpu_alarm(w, "orders-db", NOW - timedelta(hours=1))
    w.cw.set_alarm_state(AlarmName=name, StateValue="ALARM", StateReason="x")
    w.cw.alarms[name]["StateUpdatedTimestamp"] = NOW - timedelta(minutes=30)
    w.poll()
    assert w.row("instance", "orders-db")["alarms"][0]["state"] == "ALARM"
    w.cw.set_alarm_state(AlarmName=name, StateValue="OK", StateReason="x")
    w.cw.alarms[name]["StateUpdatedTimestamp"] = NOW - timedelta(minutes=1)
    w.poll()
    row = w.row("instance", "orders-db")
    assert row["alarms"][0]["state"] == "OK" and row["payload"]["status"] == "OK"


# --- sessions on the fleet payload (part 5) ------------------------------------------------------------------------


def _pure_reading(ident: str, kind: str = "instance", cluster: str | None = None, members=(), **kw):
    from dbops_core.scope import ScopedDb
    from health_analytics.model import DbReading
    db = ScopedDb(REGION, ident, kind, "aurora-postgresql", "db.r6g.large", "available", cluster, tuple(members),
                  "arn", True)
    return DbReading(db=db, status="available", instance_class="db.r6g.large", engine="aurora-postgresql",
                     env="prod", backup_retention=7, **kw)


def test_cluster_payload_sessions_one_per_member(cfg):
    from health_analytics.model import PiReading, SessionReading
    from health_analytics.poller import evaluate_all
    pi = PiReading(enabled=True)
    readings = {
        (REGION, "cluster", "prod-orders"): _pure_reading("prod-orders", "cluster",
                                                          members=(("prod-orders-db-1", True),
                                                                   ("prod-orders-db-2", False))),
        (REGION, "instance", "prod-orders-db-1"): _pure_reading(
            "prod-orders-db-1", cluster="prod-orders", pi=pi,
            sessions=SessionReading(blocked=[9] * 5, blocked_source="counter", idle=[10] * 5, total=[20] * 5)),
        (REGION, "instance", "prod-orders-db-2"): _pure_reading(
            "prod-orders-db-2", cluster="prod-orders", pi=pi, sessions=SessionReading(blocked=[1] * 5,
                                                                                      blocked_source="counter")),
    }
    placed = {p.key.identifier: p.evaluation for p in evaluate_all(readings, cfg, NOW)}
    member = placed["prod-orders-db-1"].payload["sessions"]
    assert [e["instance"] for e in member] == ["prod-orders-db-1"] and member[0]["idle_share"] == 0.5
    cluster = placed["prod-orders"].payload
    assert [e["instance"] for e in cluster["sessions"]] == ["prod-orders-db-1", "prod-orders-db-2"]
    assert [e["blocked"] for e in cluster["sessions"]] == [9, 1]
    assert cluster["reason"] == "prod-orders-db-1: Blocked sessions: 9 (median, last 5 min; warning ≥ 5)"


def test_sessions_none_without_pi(w, cfg):
    from health_analytics.poller import evaluate
    assert evaluate(_pure_reading("orders-db"), cfg, NOW).payload["sessions"] is None
    w.instance("orders-db")
    w.poll()
    assert w.row("instance", "orders-db")["payload"]["sessions"] is None


# --- slow-query samples: the PI window, storage, the last hour and retention (part 5) -----------------------------


def _pi_db(w, ident: str = "orders-db", stmts: list[dict] | None = None) -> str:
    rid = w.instance(ident, pi_enabled=True)["DbiResourceId"]
    w.pi.set_statements(rid, stmts if stmts is not None else [_stmt("s-1", "SELECT 1", 1.0)])
    return rid


def _stmt(sid: str, text: str, load: float, stats: dict | None = None, users: dict | None = None) -> dict:
    return {"id": sid, "text": text, "load": load, "stats": stats, "users": users or {}, "waits": {}}


def _windows(w, rid: str) -> list[tuple[datetime, datetime]]:
    from dbops_core.schema import slow_query_windows as sw
    with w.engine.connect() as conn:
        got = conn.execute(sa.select(sw.c.window_start, sw.c.window_end).where(sw.c.resource_id == rid)
                           .order_by(sw.c.window_end)).all()
    return [(a.replace(tzinfo=UTC), b.replace(tzinfo=UTC)) for a, b in got]


def _dimension_starts(w) -> list[datetime]:
    return [kw["StartTime"] for op, kw in w.pi.calls
            if op == "describe_dimension_keys" and kw["PartitionBy"]["Group"] == "db.user"]


def test_second_poll_window_starts_where_first_ended(w):
    rid = _pi_db(w)
    w.poll()
    w.clock.t = NOW + timedelta(minutes=5)
    w.poll()
    assert _windows(w, rid) == [(NOW - timedelta(hours=1), NOW), (NOW, NOW + timedelta(minutes=5))]
    assert _dimension_starts(w) == [NOW - timedelta(hours=1), NOW]
    assert all(p.ok for p in w.polls())


def test_window_capped_after_gap(w):
    rid = _pi_db(w)
    w.poll()
    w.clock.t = NOW + timedelta(hours=3)  # the clock jumps: the window is the last hour, not three
    w.poll()
    assert _windows(w, rid)[-1] == (NOW + timedelta(hours=2), NOW + timedelta(hours=3))


def test_zero_length_window_skipped(w):
    rid = _pi_db(w)
    w.poll()
    w.poll()  # same instant: nothing new to read or store
    assert _windows(w, rid) == [(NOW - timedelta(hours=1), NOW)]
    assert [p.ok for p in w.polls()] == [True, True]
    assert w.row("instance", "orders-db")["payload"]["data_incomplete"] is False


def test_high_cpu_evidence_uses_last_hour_statements(w):
    heavy = "SELECT * FROM orders WHERE id = ? " + "x" * 600  # longer than 500: cut
    rid = _pi_db(w, stmts=[_stmt("s-old", heavy, 3.0)])
    for i in range(11):  # 11 windows dominated by one statement
        w.clock.t = NOW + timedelta(minutes=5 * i)
        w.poll()
    w.pi.set_statements(rid, [_stmt(f"s{n}", f"SELECT s{n}", load) for n, load in
                              enumerate([0.6, 0.5, 0.4, 0.3, 0.2, 0.1], start=1)])
    w.clock.t = NOW + timedelta(minutes=55)  # the 12th window carries only the new statements
    w.cpu("orders-db", 91.0)
    w.poll()
    assert len(_windows(w, rid)) == 12
    row = w.row("instance", "orders-db")
    cpu = next(r for r in row["recommendations"] if r["title"] == "Investigate high CPU")
    tops = [e for e in cpu["evidence"] if e.startswith("Top statement: ")]
    assert [e.split(": ", 2)[2] for e in tops] == [heavy[:500], "SELECT s1", "SELECT s2", "SELECT s3", "SELECT s4"]
    assert tops[0].startswith("Top statement: 97% of DB load")


def test_slow_statement_flags_panel(w):
    slow = _stmt("s-slow", "SELECT * FROM orders WHERE customer = ?", 1.0,
                 stats={"calls_per_sec": 0.1, "avg_latency_per_call": 2000.0, "rows_per_call": 1.0},
                 users={"orders_svc": 1.0})
    rid = _pi_db(w, stmts=[slow])
    w.poll()  # the slow statement is stored with this window
    w.pi.set_statements(rid, [_stmt("s-fast", "SELECT 1", 1.0, stats={"calls_per_sec": 1.0,
                                                                        "avg_latency_per_call": 1.0})])
    w.clock.t = NOW + timedelta(minutes=5)
    w.poll()  # this window is fast, but the hour still holds the slow statement
    p = w.row("instance", "orders-db")["payload"]
    assert p["status"] == "WARNING"
    # 360 calls over the first 1 h window and none in the 5-min one: 360 / 3900 s x 3600 = 332 per hour, not the
    # summed 360 (the first window only overlaps the last hour by 55 min)
    assert p["reason"].startswith("Slow statement: 2.0 s per call, 332 calls in the last hour, user orders_svc: "
                                  "SELECT * FROM orders WHERE customer = ?")


def test_prune_runs_after_poll(w, monkeypatch):
    from dbops_core.schema import slow_query_samples, slow_query_statements
    from health_analytics import slowq_store
    rid = _pi_db(w)
    w.poll()
    w.clock.t = NOW + timedelta(days=7, minutes=5)  # the first window (ended at NOW) is now older than 7 days
    order: list[str] = []
    real_write, real_prune = w.poller._write, slowq_store.prune
    monkeypatch.setattr(w.poller, "_write", lambda *a: (order.append("write"), real_write(*a))[1])
    monkeypatch.setattr(slowq_store, "prune", lambda conn, now: (order.append("prune"), real_prune(conn, now))[1])
    w.poll()
    assert order == ["write", "prune"]
    assert _windows(w, rid) == [(NOW + timedelta(days=7, minutes=5) - timedelta(hours=1),
                                 NOW + timedelta(days=7, minutes=5))]
    with w.engine.connect() as conn:
        ends = {e.replace(tzinfo=UTC) for e in conn.execute(sa.select(slow_query_samples.c.window_end)).scalars()}
        assert ends == {NOW + timedelta(days=7, minutes=5)}
        assert conn.execute(sa.select(sa.func.count()).select_from(slow_query_statements)).scalar() == 1


def test_prune_failure_does_not_fail_the_poll(w, monkeypatch):
    from health_analytics import slowq_store
    _pi_db(w)

    def boom(conn, now):
        raise RuntimeError("prune failed")

    monkeypatch.setattr(slowq_store, "prune", boom)
    w.poll()
    assert [p.ok for p in w.polls()] == [True]


def test_window_write_failure_marks_only_that_instance_incomplete(w, monkeypatch):
    from health_analytics import slowq_store
    orders = _pi_db(w, "orders-db")
    billing = _pi_db(w, "billing-db")
    real = slowq_store.write_window

    def flaky(conn, reading, poll_id):
        real(conn, reading, poll_id)  # rows written, then the failure: the savepoint undoes them
        if reading.resource_id == orders:
            raise sa.exc.IntegrityError("INSERT", {}, Exception("duplicate window"))

    monkeypatch.setattr(slowq_store, "write_window", flaky)
    w.poll()
    assert [p.ok for p in w.polls()] == [True]
    assert w.row("instance", "orders-db")["payload"]["data_incomplete"] is True
    assert w.row("instance", "billing-db")["payload"]["data_incomplete"] is False
    assert _windows(w, orders) == [] and _windows(w, billing) == [(NOW - timedelta(hours=1), NOW)]

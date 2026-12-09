"""The alert worker (spec 7.8): record, update the panel, audit, publish with a cooldown, delete after commit."""

import json
import threading
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from dbops_core.schema import alerts, audit, health_current
from dbops_core_testing.fakes_aws import FakeSNS, FakeSQS
from health_analytics.alarms import alarm_name
from health_analytics.alerts import AlarmEvent, AlertWorker, parse_event

REGION = "us-east-1"
QUEUE = "https://sqs.us-east-1.amazonaws.com/123456789012/dbops-alerts"
TOPIC = "arn:aws:sns:us-east-1:123456789012:dbops-alerts"
T0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
DB = "prod-orders-db"
CPU_CRIT = alarm_name(REGION, "instance", DB, "cpu", "critical")
CPU_WARN = alarm_name(REGION, "instance", DB, "cpu", "warning")


def ts(at: datetime) -> str:
    """CloudWatch's `detail.state.timestamp` form."""
    return at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}+0000"


def reason_for(state: str, value: float = 91.2, threshold: float = 85.0) -> str:
    if state == "ALARM":
        return (f"Threshold Crossed: 3 out of the last 3 datapoints [{value} (08/12/26 11:59:00), 90.1 "
                f"(08/12/26 11:58:00)] were greater than or equal to the threshold ({threshold}) "
                "(minimum 3 datapoints for OK -> ALARM transition).")
    return (f"Threshold Crossed: 1 out of the last 3 datapoints [{value} (08/12/26 12:09:00)] was not greater than "
            f"or equal to the threshold ({threshold}) (minimum 1 datapoint for ALARM -> OK transition).")


def event(name: str, state: str, at: datetime, *, previous: str | None = None, ident: str = DB,
          metric: str = "CPUUtilization", reason: str | None = None, region: str = REGION) -> str:
    """The raw EventBridge event as the SQS body (spec 15, item 2)."""
    previous = previous or {"ALARM": "OK", "OK": "ALARM"}.get(state, "OK")
    return json.dumps({
        "version": "0", "id": "acad8aa6-0000", "detail-type": "CloudWatch Alarm State Change",
        "source": "aws.cloudwatch", "account": "123456789012", "time": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "region": region, "resources": [f"arn:aws:cloudwatch:{region}:123456789012:alarm:{name}"],
        "detail": {
            "alarmName": name,
            "state": {"value": state, "reason": reason if reason is not None else reason_for(state),
                      "timestamp": ts(at)},
            "previousState": {"value": previous, "reason": "before", "timestamp": ts(at - timedelta(minutes=5))},
            "configuration": {"metrics": [{
                "id": "a4d12c19-0000",
                "metricStat": {"metric": {"namespace": "AWS/RDS", "name": metric,
                                          "dimensions": {"DBInstanceIdentifier": ident}},
                               "period": 60, "stat": "Average"},
                "returnData": True}]}}})


def alarm_entry(name: str, level: str, state: str = "OK", since: datetime = T0 - timedelta(hours=1),
                metric: str = "CPUUtilization") -> dict:
    return {"name": name, "metric": metric, "state": state, "since": since.isoformat().replace("+00:00", "Z"),
            "threshold": 85.0 if level == "critical" else 70.0, "description": "", "level": level}


def ok_checks() -> list[dict]:
    names = ("cpu", "memory", "connections", "latency", "storage", "status", "backups", "maintenance", "alarms",
             "anomaly")
    return [{"name": n, "level": "ok", "evidence": None, "value": None, "threshold": None} for n in names]


def payload(ident: str, kind: str = "instance") -> dict:
    return {"identifier": ident, "kind": kind, "engine": "postgres", "instance_class": "db.r6g.large",
            "env": "prod", "region": REGION, "health_score": 100,
            "storage": {"free_gb": 50.0, "trend_gb_per_day": 0.0, "days_to_full": None, "days_to_90_pct": None,
                        "used_pct": 50.0},
            "open_alarms": 0, "status": "OK", "reason": None, "data_incomplete": False, "baseline_hours": None}


class World:
    def __init__(self, engine, cooldown: int = 10):
        self.engine = engine
        self.now = T0
        self.sqs = FakeSQS()
        self.sns = FakeSNS()
        self.worker = AlertWorker(engine, lambda region: self.sqs, self.sns, {REGION: QUEUE}, TOPIC, cooldown,
                                  lambda: self.now)

    def row(self, ident: str, alarms: list[dict], *, kind: str = "instance", parent: str | None = None,
            fleet_row: bool | None = None, missing: int | None = None, row_payload: dict | None = None,
            checks: list[dict] | None = None):
        with self.engine.begin() as conn:
            conn.execute(sa.insert(health_current).values(
                region=REGION, kind=kind, identifier=ident, parent_cluster=parent,
                fleet_row=parent is None if fleet_row is None else fleet_row,
                payload=payload(ident, kind) if row_payload is None else row_payload,
                checks=ok_checks() if checks is None else checks, recommendations=[], alarms=alarms, inputs={}, polled_at=T0 - timedelta(minutes=1),
                missing_since_poll=missing, updated_at=T0 - timedelta(minutes=1)))

    def get(self, ident: str, kind: str = "instance") -> dict:
        with self.engine.connect() as conn:
            r = conn.execute(sa.select(health_current).where(health_current.c.identifier == ident,
                                                             health_current.c.kind == kind)).one()
            return dict(r._mapping)

    def send(self, body: str) -> str:
        return self.sqs.send(QUEUE, body)

    def deliver(self, body: str, at: datetime | None = None) -> str:
        """Send one message and run one receive cycle at `at` (default: now)."""
        if at is not None:
            self.now = at
        mid = self.send(body)
        self.worker.run_once(REGION)
        return mid

    def alerts(self) -> list:
        with self.engine.connect() as conn:
            return conn.execute(sa.select(alerts).order_by(alerts.c.id)).all()

    def audits(self) -> list:
        with self.engine.connect() as conn:
            return conn.execute(sa.select(audit).order_by(audit.c.id)).all()


@pytest.fixture
def w(engine):
    world = World(engine)
    world.row(DB, [alarm_entry(CPU_CRIT, "critical"), alarm_entry(CPU_WARN, "warning")])
    return world


# --- parse_event ------------------------------------------------------------------------------------------------


def test_parse_event_reads_the_raw_eventbridge_shape():
    ev = parse_event(event(CPU_CRIT, "ALARM", T0 + timedelta(milliseconds=587)))
    assert ev == AlarmEvent(region=REGION, alarm_name=CPU_CRIT, state="ALARM", previous_state="OK",
                            at=T0 + timedelta(milliseconds=587), reason=reason_for("ALARM"), metric="CPUUtilization",
                            level="critical", database=DB)
    assert ev.at.tzinfo is not None


def test_parse_event_name_fallbacks():
    name = alarm_name(REGION, "instance", "billing-db", "read-latency", "warning")
    body = json.loads(event(name, "OK", T0, ident="billing-db", metric="ReadLatency"))
    body["detail"].pop("configuration")
    ev = parse_event(json.dumps(body))
    assert (ev.database, ev.metric, ev.level) == ("billing-db", "ReadLatency", "warning")
    anomaly = alarm_name(REGION, "instance", DB, "cpu", "anomaly")
    assert parse_event(event(anomaly, "ALARM", T0)).level == "anomaly"


def test_parse_event_first_state_and_malformed():
    assert parse_event(event(CPU_CRIT, "INSUFFICIENT_DATA", T0)) is None
    first = parse_event(event(CPU_CRIT, "OK", T0, previous="INSUFFICIENT_DATA"))
    assert (first.state, first.previous_state) == ("OK", "INSUFFICIENT_DATA")
    for bad in ("not json", "[]", json.dumps({"detail": {}}), json.dumps({"detail": {"alarmName": CPU_CRIT}}),
                json.dumps({"detail": {"alarmName": CPU_CRIT, "state": {"value": "ALARM", "timestamp": "nope"}}})):
        with pytest.raises(ValueError):
            parse_event(bad)


# --- handle -----------------------------------------------------------------------------------------------------


def test_alarm_turns_row_red_immediately(w):
    w.deliver(event(CPU_CRIT, "ALARM", T0))
    row = w.get(DB)
    assert row["payload"]["status"] == "CRITICAL"
    assert CPU_CRIT in row["payload"]["reason"]
    assert row["payload"]["open_alarms"] == 1
    entry = next(a for a in row["alarms"] if a["name"] == CPU_CRIT)
    assert entry["state"] == "ALARM"
    assert entry["since"] == "2026-12-08T12:00:00.000Z"
    assert next(c for c in row["checks"] if c["name"] == "alarms")["level"] == "critical"
    assert len(w.sqs.deleted) == 1
    w.deliver(event(CPU_CRIT, "OK", T0 + timedelta(minutes=1)))
    row = w.get(DB)
    assert (row["payload"]["status"], row["payload"]["open_alarms"], row["payload"]["reason"]) == ("OK", 0, None)


def test_member_alarm_updates_cluster_row(engine):
    w = World(engine)
    m1 = alarm_name(REGION, "instance", "orders-1", "cpu", "critical")
    m2 = alarm_name(REGION, "instance", "orders-2", "cpu", "warning")
    w.row("orders", [alarm_entry(m1, "critical"), alarm_entry(m2, "warning")], kind="cluster")
    w.row("orders-1", [alarm_entry(m1, "critical")], parent="orders")
    w.row("orders-2", [alarm_entry(m2, "warning")], parent="orders")
    w.deliver(event(m2, "ALARM", T0, ident="orders-2"))
    cluster = w.get("orders", "cluster")
    assert cluster["payload"]["status"] == "WARNING"
    assert cluster["payload"]["reason"] == f"orders-2: Alarm {m2} in ALARM"
    assert cluster["payload"]["open_alarms"] == 1
    assert w.get("orders-2")["payload"]["open_alarms"] == 1
    w.deliver(event(m1, "ALARM", T0 + timedelta(seconds=5), ident="orders-1"))
    cluster = w.get("orders", "cluster")
    assert cluster["payload"]["status"] == "CRITICAL"
    assert cluster["payload"]["reason"] == f"orders-1: Alarm {m1} in ALARM"
    assert cluster["payload"]["open_alarms"] == 2
    assert {a["name"]: a["state"] for a in cluster["alarms"]} == {m1: "ALARM", m2: "ALARM"}
    w.deliver(event(m1, "OK", T0 + timedelta(seconds=10), ident="orders-1"))
    cluster = w.get("orders", "cluster")
    assert (cluster["payload"]["status"], cluster["payload"]["open_alarms"]) == ("WARNING", 1)
    assert w.get("orders-1")["payload"]["status"] == "OK"
    assert [a.database for a in w.alerts()] == ["orders-2", "orders-1", "orders-1"]


def test_audit_rows_written(w):
    w.deliver(event(CPU_CRIT, "ALARM", T0))
    w.deliver(event(CPU_CRIT, "OK", T0 + timedelta(minutes=3)))
    got = [(a.user, a.action, a.tool, a.database, a.detail) for a in w.audits()]
    assert got == [("health-analytics", "alert.fired", "CPUUtilization", DB, reason_for("ALARM")),
                   ("health-analytics", "alert.resolved", "CPUUtilization", DB, reason_for("OK"))]


def test_redelivery_is_idempotent(w):
    mid = w.send(event(CPU_CRIT, "ALARM", T0))
    message = w.sqs.receive_message(QueueUrl=QUEUE, MaxNumberOfMessages=10, WaitTimeSeconds=20)["Messages"][0]
    assert w.worker.handle(REGION, message) is True
    assert w.worker.handle(REGION, message) is True  # SQS redelivered it (e.g. the delete was lost)
    assert [a.sqs_message_id for a in w.alerts()] == [mid]
    assert len(w.sns.published) == 1
    assert len(w.audits()) == 1


def test_published_message_shape(w):
    w.deliver(event(CPU_CRIT, "ALARM", T0))
    msg = w.sns.published[0]
    assert msg["TopicArn"] == TOPIC
    assert msg["Subject"] == "[CRITICAL] prod-orders-db CPU 91%"
    assert reason_for("ALARM") in msg["Message"]
    assert "OK -> ALARM at 2026-12-08T12:00:00.000Z" in msg["Message"]
    assert "Open DB Ops → fleet panel → prod-orders-db" in msg["Message"]
    a = w.alerts()[0]
    assert (a.published, a.state, a.previous_state, a.metric, a.level) == (True, "ALARM", "OK", "CPUUtilization",
                                                                           "critical")
    w.deliver(event(CPU_CRIT, "OK", T0 + timedelta(minutes=11), reason=reason_for("OK", value=40.0)),
              at=T0 + timedelta(minutes=11))
    assert w.sns.published[1]["Subject"] == "[RESOLVED] prod-orders-db CPU 40%"


def test_member_link_hint_names_the_cluster(engine):
    w = World(engine)
    m1 = alarm_name(REGION, "instance", "orders-1", "cpu", "critical")
    w.row("orders", [alarm_entry(m1, "critical")], kind="cluster")
    w.row("orders-1", [alarm_entry(m1, "critical")], parent="orders")
    w.deliver(event(m1, "ALARM", T0, ident="orders-1"))
    assert w.sns.published[0]["Subject"] == "[CRITICAL] orders-1 CPU 91%"
    assert "Open DB Ops → fleet panel → orders" in w.sns.published[0]["Message"]


def test_cooldown_suppresses_and_flush_sends_latest(w):
    w.deliver(event(CPU_CRIT, "ALARM", T0), at=T0)
    w.deliver(event(CPU_CRIT, "OK", T0 + timedelta(minutes=2)), at=T0 + timedelta(minutes=2))
    w.deliver(event(CPU_CRIT, "ALARM", T0 + timedelta(minutes=4)), at=T0 + timedelta(minutes=4))
    assert [m["Subject"] for m in w.sns.published] == ["[CRITICAL] prod-orders-db CPU 91%"]
    assert [a.published for a in w.alerts()] == [True, False, False]
    assert len(w.sqs.deleted) == 3  # suppressed messages are still consumed
    w.now = T0 + timedelta(minutes=9)
    assert w.worker.flush_pending() == 0  # still cooling down
    assert [a.published for a in w.alerts()] == [True, False, False]
    w.now = T0 + timedelta(minutes=11)
    assert w.worker.flush_pending() == 0  # latest (ALARM) == last sent (ALARM)
    assert len(w.sns.published) == 1
    assert [a.published for a in w.alerts()] == [True, True, True]
    assert w.worker.flush_pending() == 0


def test_cooldown_flush_variant_ending_ok(w):
    for minutes, state in ((0, "ALARM"), (2, "OK"), (4, "ALARM"), (6, "OK")):
        w.deliver(event(CPU_CRIT, state, T0 + timedelta(minutes=minutes)), at=T0 + timedelta(minutes=minutes))
    assert len(w.sns.published) == 1
    w.now = T0 + timedelta(minutes=11)
    assert w.worker.flush_pending() == 1
    assert w.sns.published[1]["Subject"].startswith("[RESOLVED] prod-orders-db CPU")
    rows = w.alerts()
    assert [a.published for a in rows] == [True, True, True, True]
    assert rows[3].published_at is not None and rows[1].published_at is None
    assert w.worker.flush_pending() == 0
    # The cooldown now runs from the flush's publish.
    w.deliver(event(CPU_CRIT, "ALARM", T0 + timedelta(minutes=12)), at=T0 + timedelta(minutes=12))
    assert len(w.sns.published) == 2


def test_flush_still_firing_after_flap(w):
    w.deliver(event(CPU_CRIT, "ALARM", T0), at=T0)
    w.deliver(event(CPU_CRIT, "OK", T0 + timedelta(minutes=11)), at=T0 + timedelta(minutes=11))
    w.deliver(event(CPU_CRIT, "ALARM", T0 + timedelta(minutes=12)), at=T0 + timedelta(minutes=12))
    assert [m["Subject"].split()[0] for m in w.sns.published] == ["[CRITICAL]", "[RESOLVED]"]
    w.now = T0 + timedelta(minutes=21)
    assert w.worker.flush_pending() == 1
    assert w.sns.published[2]["Subject"] == "[STILL FIRING] prod-orders-db CPU 91%"
    assert "OK -> ALARM at 2026-12-08T12:12:00.000Z" in w.sns.published[2]["Message"]


def test_first_state_ok_is_recorded_not_published(w):
    """A new alarm's INSUFFICIENT_DATA -> OK resolves nothing: subscribers never heard of it."""
    mid = w.deliver(event(CPU_CRIT, "OK", T0, previous="INSUFFICIENT_DATA"))
    assert mid in w.sqs.deleted
    assert [(a.state, a.previous_state, a.published, a.published_at) for a in w.alerts()] == [
        ("OK", "INSUFFICIENT_DATA", True, None)]
    assert [a.action for a in w.audits()] == ["alert.resolved"]
    assert w.sns.published == []
    w.deliver(event(CPU_CRIT, "ALARM", T0 + timedelta(minutes=1)), at=T0 + timedelta(minutes=1))
    assert [m["Subject"] for m in w.sns.published] == ["[CRITICAL] prod-orders-db CPU 91%"]


def test_out_of_order_events(w):
    """R18: OK(t2) delivered before ALARM(t1 < t2): the panel ends OK, and flush publishes the latest by `at`."""
    t1, t2 = T0 + timedelta(minutes=1), T0 + timedelta(minutes=2)
    w.deliver(event(CPU_CRIT, "OK", t2), at=t2 + timedelta(seconds=5))
    w.deliver(event(CPU_CRIT, "ALARM", t1), at=t2 + timedelta(seconds=6))
    row = w.get(DB)
    assert (row["payload"]["status"], row["payload"]["open_alarms"]) == ("OK", 0)
    assert next(a for a in row["alarms"] if a["name"] == CPU_CRIT)["since"] == "2026-12-08T12:02:00.000Z"
    assert w.sns.published == []  # nothing was ever sent, so OK tells subscribers nothing new
    w.now = T0 + timedelta(minutes=20)
    assert w.worker.flush_pending() == 0  # the latest by event time (OK at t2) is what subscribers believe
    assert all(a.published for a in w.alerts())


def test_out_of_order_flush_sends_latest_by_event_time(w):
    w.deliver(event(CPU_CRIT, "ALARM", T0), at=T0)
    t1, t2 = T0 + timedelta(minutes=1), T0 + timedelta(minutes=2)
    w.deliver(event(CPU_CRIT, "OK", t2), at=t2)  # suppressed
    w.deliver(event(CPU_CRIT, "ALARM", t1), at=t2 + timedelta(seconds=1))  # suppressed, and older than OK(t2)
    assert w.get(DB)["payload"]["status"] == "OK"
    w.now = T0 + timedelta(minutes=11)
    assert w.worker.flush_pending() == 1
    assert w.sns.published[1]["Subject"].startswith("[RESOLVED]")


def test_stale_event_after_cooldown_is_not_published(w):
    t1, t2 = T0 + timedelta(minutes=1), T0 + timedelta(minutes=12)
    w.deliver(event(CPU_CRIT, "ALARM", T0), at=T0)
    w.deliver(event(CPU_CRIT, "OK", t2), at=t2)
    w.deliver(event(CPU_CRIT, "ALARM", t1), at=T0 + timedelta(minutes=40))  # late, cooldown long over
    assert [m["Subject"].split()[0] for m in w.sns.published] == ["[CRITICAL]", "[RESOLVED]"]
    assert w.worker.flush_pending() == 0
    assert all(a.published for a in w.alerts())
    assert w.get(DB)["payload"]["status"] == "OK"


def test_cooldown_is_per_metric_and_level(w):
    w.deliver(event(CPU_CRIT, "ALARM", T0))
    w.deliver(event(CPU_WARN, "ALARM", T0 + timedelta(seconds=1)))
    assert [m["Subject"] for m in w.sns.published] == ["[CRITICAL] prod-orders-db CPU 91%",
                                                       "[WARNING] prod-orders-db CPU 91%"]


def test_sns_failure_keeps_message(w):
    w.sns.fail_next("InternalError")
    mid = w.deliver(event(CPU_CRIT, "ALARM", T0))
    assert mid not in w.sqs.deleted
    assert w.alerts() == []
    assert w.audits() == []
    assert w.get(DB)["payload"]["status"] == "OK"  # rolled back with the rest
    w.sqs.make_visible()
    w.worker.run_once(REGION)
    assert mid in w.sqs.deleted
    assert len(w.alerts()) == 1 and len(w.sns.published) == 1
    assert w.get(DB)["payload"]["status"] == "CRITICAL"


def test_flush_sns_failure_retries_later(w):
    w.deliver(event(CPU_CRIT, "ALARM", T0), at=T0)
    w.deliver(event(CPU_CRIT, "OK", T0 + timedelta(minutes=1)), at=T0 + timedelta(minutes=1))
    w.now = T0 + timedelta(minutes=11)
    w.sns.fail_next("Throttling")
    assert w.worker.flush_pending() == 0
    assert [a.published for a in w.alerts()] == [True, False]
    assert w.worker.flush_pending() == 1
    assert w.sns.published[-1]["Subject"].startswith("[RESOLVED]")


def test_malformed_body_not_deleted(w):
    mid = w.deliver("{not json")
    bad = w.deliver(json.dumps({"detail": {"alarmName": CPU_CRIT}}))
    assert mid not in w.sqs.deleted and bad not in w.sqs.deleted
    assert w.alerts() == [] and w.sns.published == []


def test_insufficient_data_deleted_unrecorded(w):
    mid = w.deliver(event(CPU_CRIT, "INSUFFICIENT_DATA", T0))
    assert mid in w.sqs.deleted
    assert w.alerts() == [] and w.audits() == [] and w.sns.published == []
    assert next(a for a in w.get(DB)["alarms"] if a["name"] == CPU_CRIT)["state"] == "OK"


def test_unknown_database_still_published(w):
    name = alarm_name(REGION, "instance", "ghost-db", "connections", "critical")
    mid = w.deliver(event(name, "ALARM", T0, ident="ghost-db", metric="DatabaseConnections",
                          reason=reason_for("ALARM", value=480.0, threshold=450.0)))
    assert mid in w.sqs.deleted
    assert [(a.database, a.metric, a.level) for a in w.alerts()] == [("ghost-db", "DatabaseConnections", "critical")]
    assert w.sns.published[0]["Subject"] == "[CRITICAL] ghost-db Connections 480"
    assert [(a.action, a.database) for a in w.audits()] == [("alert.fired", "ghost-db")]
    assert w.get(DB)["payload"]["status"] == "OK"


def test_missing_and_placeholder_rows_are_skipped(engine):
    w = World(engine)
    w.row(DB, [alarm_entry(CPU_CRIT, "critical")], missing=3)
    w.deliver(event(CPU_CRIT, "ALARM", T0))
    assert w.get(DB)["payload"]["status"] == "OK"
    assert len(w.sns.published) == 1


def test_present_placeholder_row_is_skipped(engine):
    """A reconciler placeholder (fleet_row=False, payload {}) is never the alarm's row: no panel update, and its
    alarm data is not trusted for metric/level; the alert is still recorded, audited and published."""
    w = World(engine)
    bogus = {"name": CPU_CRIT, "metric": "Bogus", "state": "OK", "since": None, "level": "warning"}
    w.row(DB, [bogus], fleet_row=False, row_payload={}, checks=[])
    mid = w.deliver(event(CPU_CRIT, "ALARM", T0))
    assert mid in w.sqs.deleted
    assert [(a.database, a.metric, a.level) for a in w.alerts()] == [(DB, "CPUUtilization", "critical")]
    assert [a.action for a in w.audits()] == ["alert.fired"]
    assert [m["Subject"] for m in w.sns.published] == ["[CRITICAL] prod-orders-db CPU 91%"]
    row = w.get(DB)
    assert (row["payload"], row["checks"], row["alarms"]) == ({}, [], [bogus])


def test_run_loop_polls_until_stopped(w):
    stop = threading.Event()
    real = w.sqs.receive_message
    seen = []

    def receive(**kw):
        seen.append(kw)
        stop.set()
        return real(**kw)

    w.sqs.receive_message = receive
    mid = w.send(event(CPU_CRIT, "ALARM", T0))
    w.worker.run_loop(REGION, stop)
    assert seen == [{"QueueUrl": QUEUE, "MaxNumberOfMessages": 10, "WaitTimeSeconds": 20}]
    assert mid in w.sqs.deleted


def test_run_loop_survives_receive_errors(w):
    stop = threading.Event()
    calls = []

    def receive(**kw):
        calls.append(kw)
        if len(calls) == 1:
            raise RuntimeError("network")
        stop.set()
        return {}

    w.sqs.receive_message = receive
    w.worker.error_backoff_s = 0
    w.worker.run_loop(REGION, stop)
    assert len(calls) == 2


def test_start_runs_one_loop_per_queue(w):
    stop = threading.Event()
    stop.set()
    w.worker.start(stop)
    assert set(w.worker.loops) == {REGION}
    w.worker.loops[REGION].join(timeout=5)
    assert not w.worker.loops[REGION].is_alive()

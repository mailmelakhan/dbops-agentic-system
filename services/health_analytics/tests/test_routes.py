"""The API over `health_current`: rows and polls are inserted directly; every 200 body is checked against the
contract."""

import csv
import io
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from dbops_core.schema import health_polls, refresh_requests, report_files, reports
from fastapi.testclient import TestClient
from health_analytics import rows
from health_analytics.app import create_app
from health_analytics.rows import RowKey

TOKEN = "test-token"  # conftest's
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def _storage(free=None, trend=None, days=None, d90=None, used=None) -> dict:
    return {"free_gb": free, "trend_gb_per_day": trend, "days_to_full": days, "days_to_90_pct": d90, "used_pct": used}


def payload(ident, *, kind="instance", region="us-east-1", engine="postgres", env="prod", score=100, status="OK",
            reason=None, storage=None, open_alarms=0, baseline_hours=None) -> dict:
    return {"identifier": ident, "kind": kind, "engine": engine, "instance_class": "db.r6g.large", "env": env,
            "region": region, "health_score": score, "storage": storage or _storage(120.5, 1.25, 96, 80, 40.0),
            "open_alarms": open_alarms, "status": status, "reason": reason, "data_incomplete": False,
            "baseline_hours": baseline_hours}


def put(conn, key: RowKey, body: dict, *, recs=(), alarms=(), parent=None, fleet=True, missing=None):
    rows.upsert_row(conn, key, parent_cluster=parent, fleet_row=fleet, payload=body, checks=[],
                    recommendations=list(recs), alarms=list(alarms), inputs={}, polled_at=NOW,
                    missing_since_poll=missing, updated_at=NOW)


def poll(conn, *, ended: datetime, ok: bool = True, error: str = "scope unavailable: x") -> int:
    return conn.execute(sa.insert(health_polls).values(started_at=ended - timedelta(seconds=40), ended_at=ended,
                                                       ok=ok, error=None if ok else error,
                                                       db_count=3).returning(health_polls.c.id)).scalar_one()


def rec(title, severity) -> dict:
    return {"title": title, "severity": severity, "evidence": [f"{title} evidence (CloudWatch)"],
            "suggested_action": f"Do something about {title.lower()}"}


ALARMS = [
    {"name": "dbops-us-east-1-instance-orders-db-cpu-critical", "metric": "CPUUtilization", "state": "ALARM",
     "since": "2026-12-08T11:50:00.000Z", "threshold": 85.0, "description": "", "level": "critical"},
    {"name": "dbops-us-east-1-instance-orders-db-cpu-anomaly", "metric": "CPUUtilization", "state": "OK",
     "since": "2026-12-08T10:00:00.000Z", "threshold": None, "description": "outside the 3σ anomaly band",
     "level": "warning"},
]
RECS = [rec("Investigate high CPU", "warning"), rec("Enable automated backups", "critical"),
        rec("Note", "info"), rec("Increase storage or enable storage autoscaling", "critical")]


@pytest.fixture
def clock():
    return Clock(NOW)


@pytest.fixture
def app(settings, engine, cfg, clock):
    return create_app(settings, engine, cfg, clock=clock)


@pytest.fixture
def client(app):
    with TestClient(app, headers={"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN}) as c:
        yield c


@pytest.fixture
def seeded(engine):
    with engine.begin() as conn:
        put(conn, RowKey("us-east-1", "instance", "orders-db"),
            payload("orders-db", score=25, status="CRITICAL", reason="CPU 91% (CloudWatch)", open_alarms=1,
                    storage=_storage(20.0, 2.0, 10, 5, 92.5)),
            recs=RECS, alarms=ALARMS)
        put(conn, RowKey("us-east-1", "cluster", "prod-users"),
            payload("prod-users", kind="cluster", engine="aurora-postgresql", baseline_hours=12),
            recs=[rec("Investigate high CPU", "warning")])
        put(conn, RowKey("us-east-1", "instance", "prod-users-1"), {}, parent="prod-users", fleet=False)
        put(conn, RowKey("us-east-1", "instance", "billing"), payload("billing", env="staging", engine="mysql"))
        put(conn, RowKey("us-west-2", "instance", "billing"),
            payload("billing", region="us-west-2", env="staging", engine="mysql", score=65, status="WARNING",
                    reason="Storage full in 25 days", storage=_storage(50.0, 2.0, 25, 20, 70.0)),
            recs=[rec("Add a connection pooler (RDS Proxy or PgBouncer)", "warning")])
        put(conn, RowKey("us-east-1", "instance", "gone-db"), payload("gone-db"), missing=3)
        put(conn, RowKey("us-east-1", "instance", "ghost-db"), {}, fleet=False, missing=4)  # reconciler placeholder
        poll(conn, ended=NOW - timedelta(minutes=2))
    return engine


def test_every_endpoint_matches_contract(client, seeded, contract):
    fleet = client.get("/fleet")
    assert fleet.status_code == 200, fleet.text
    contract.check("get", "/fleet", 200, fleet.json())
    assert sorted((d["region"], d["identifier"]) for d in fleet.json()["databases"]) == [
        ("us-east-1", "billing"), ("us-east-1", "orders-db"), ("us-east-1", "prod-users"), ("us-west-2", "billing")]
    assert fleet.json()["as_of"] == "2026-12-08T11:58:00.000Z"

    summary = client.get("/fleet/summary")
    contract.check("get", "/fleet/summary", 200, summary.json())
    assert summary.json() == {"as_of": "2026-12-08T11:58:00.000Z", "total": 4, "unhealthy": 1,
                              "under_30_days_to_full": 2, "open_alarms": 1}

    alarms = client.get("/fleet/orders-db/alarms")
    contract.check("get", "/fleet/{identifier}/alarms", 200, alarms.json())
    assert [a["threshold"] for a in alarms.json()] == [85.0, None]
    assert all("level" not in a for a in alarms.json())

    recs = client.get("/fleet/orders-db/recommendations")
    contract.check("get", "/fleet/{identifier}/recommendations", 200, recs.json())

    refresh = client.post("/refresh")
    assert refresh.status_code == 202 and refresh.json() == {}
    contract.check("post", "/refresh", 202, refresh.json())

    report = client.post("/reports/fleet-health", json={"env": None})
    assert report.status_code == 202
    contract.check("post", "/reports/fleet-health", 202, report.json())


def test_fleet_filters(client, seeded):
    assert [d["identifier"] for d in client.get("/fleet", params={"env": "staging"}).json()["databases"]] == [
        "billing", "billing"]
    by_engine = client.get("/fleet", params={"engine": "aurora-postgresql"}).json()["databases"]
    assert [d["identifier"] for d in by_engine] == ["prod-users"]


def test_fleet_before_first_poll_is_stale(client, engine, contract):
    with engine.begin() as conn:
        put(conn, RowKey("us-east-1", "instance", "orders-db"), payload("orders-db"))
        poll(conn, ended=NOW - timedelta(minutes=1), ok=False)
    for path in ("/fleet", "/fleet/summary"):
        r = client.get(path)
        assert r.status_code == 503, r.text
        assert r.json() == {"error": {"code": "stale", "message": "no successful poll yet (last poll failed: "
                                                                 "scope unavailable: x)"}}
        contract.check("get", path, 503, r.json())


def test_no_poll_at_all_is_stale(client):
    r = client.get("/fleet")
    assert r.status_code == 503 and r.json()["error"] == {"code": "stale", "message": "no successful poll yet"}


def test_stale_says_why_the_last_poll_failed(client, seeded, clock):
    """README Part 4: a credential failure shows on the panel, not only in the log."""
    error = "AWS credential failure: get_metric_data: ExpiredToken"
    with seeded.begin() as conn:
        poll(conn, ended=NOW + timedelta(minutes=10), ok=False, error=error)
    clock.now = NOW + timedelta(minutes=12)  # the ok poll ended 14 min ago
    r = client.get("/fleet")
    assert r.status_code == 200  # still fresh: a failed poll alone doesn't hide the data
    clock.now = NOW + timedelta(minutes=14)  # 16 min ago
    r = client.get("/fleet")
    assert r.status_code == 503
    assert r.json()["error"]["message"] == ("Health data is older than 15 minutes (as of 2026-12-08T11:58:00.000Z) "
                                            f"(last poll failed: {error})")
    with seeded.begin() as conn:
        poll(conn, ended=NOW + timedelta(minutes=13), ok=None, error=None)  # a poll still running: no new failure
    assert client.get("/fleet").json()["error"]["message"].endswith(f"(last poll failed: {error})")


def test_stale_after_three_intervals(client, seeded, clock):
    assert client.app.state.settings.poll_seconds == 300
    clock.now = NOW + timedelta(minutes=14) - timedelta(minutes=2)  # the poll ended 14 min ago
    assert client.get("/fleet").status_code == 200
    assert client.get("/fleet/summary").status_code == 200
    clock.now = NOW + timedelta(minutes=16) - timedelta(minutes=2)  # 16 min ago
    for path in ("/fleet", "/fleet/summary"):
        r = client.get(path)
        assert r.status_code == 503
        assert r.json()["error"] == {
            "code": "stale", "message": "Health data is older than 15 minutes (as of 2026-12-08T11:58:00.000Z)"}


def test_as_of_is_latest_ok_poll_end(client, seeded):
    with seeded.begin() as conn:
        poll(conn, ended=NOW - timedelta(minutes=1))
        poll(conn, ended=NOW - timedelta(seconds=10), ok=False)
    assert client.get("/fleet").json()["as_of"] == "2026-12-08T11:59:00.000Z"


def test_recommendations_most_severe_first(client, seeded):
    body = client.get("/fleet/orders-db/recommendations").json()
    assert [(r["severity"], r["title"]) for r in body] == [
        ("critical", "Enable automated backups"), ("critical", "Increase storage or enable storage autoscaling"),
        ("warning", "Investigate high CPU"), ("info", "Note")]


def test_member_identifier_resolves_to_cluster(client, seeded):
    body = client.get("/fleet/PROD-USERS-1/recommendations").json()
    assert [r["title"] for r in body] == ["Investigate high CPU"]
    assert client.get("/fleet/prod-users-1/alarms", params={"kind": "instance"}).json() == []


def test_ambiguous_identifier_409(client, seeded, contract):
    for path in ("/fleet/billing/alarms", "/fleet/billing/recommendations"):
        r = client.get(path)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "ambiguous"
        assert "us-east-1/instance/billing" in r.json()["error"]["message"]


def test_region_param_disambiguates(client, seeded):
    body = client.get("/fleet/billing/recommendations", params={"region": "us-west-2"}).json()
    assert [r["title"] for r in body] == ["Add a connection pooler (RDS Proxy or PgBouncer)"]
    assert client.get("/fleet/billing/alarms", params={"region": "us-east-1", "kind": "instance"}).json() == []


@pytest.mark.parametrize("ident", ["nope", "gone-db", "ghost-db"])
def test_unmanaged_is_404(client, seeded, ident):
    for path in (f"/fleet/{ident}/alarms", f"/fleet/{ident}/recommendations"):
        r = client.get(path)
        assert r.status_code == 404
        assert r.json() == {"error": {"code": "not_found", "message": f"{ident} is not a managed database"}}


def test_refresh_rate_limited(client, seeded, clock):
    wake = client.app.state.poll_wake
    assert client.post("/refresh").status_code == 202
    assert wake.is_set()
    wake.clear()
    clock.advance(30)
    r = client.post("/refresh")
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "rate_limited"
    assert not wake.is_set()
    clock.advance(31)
    assert client.post("/refresh").status_code == 202
    assert wake.is_set()
    with seeded.connect() as conn:
        last = conn.execute(sa.select(refresh_requests.c.last_at).where(refresh_requests.c.id == 1)).scalar()
    assert last.replace(tzinfo=last.tzinfo or UTC) == NOW + timedelta(seconds=61)


def test_fleet_report_written_to_postgres(seeded, app):
    with TestClient(app, headers={"X-DBOps-User": "geeta", "X-DBOps-Service-Token": TOKEN}) as c:
        r = c.post("/reports/fleet-health", json={})
        assert r.status_code == 202
        report_id = r.json()["report_id"]
        for t in app.state.report_threads:
            t.join(timeout=10)
    with seeded.connect() as conn:
        row = conn.execute(sa.select(reports).where(reports.c.id == report_id)).one()
        files = dict(conn.execute(sa.select(report_files.c.format, report_files.c.content)
                                  .where(report_files.c.report_id == report_id)).all())
    assert (row.kind, row.status, row.created_by, row.title) == ("fleet_health", "ready", "geeta",
                                                                 "Fleet health (all envs)")
    assert sorted(files) == ["csv", "md"]
    assert "Enable automated backups" in files["md"] and "CPU 91% (CloudWatch)" in files["md"]
    table = list(csv.DictReader(io.StringIO(files["csv"])))
    assert [(d["region"], d["identifier"]) for d in table] == [
        ("us-east-1", "orders-db"), ("us-west-2", "billing"), ("us-east-1", "billing"), ("us-east-1", "prod-users")]
    assert table[0]["status"] == "CRITICAL" and table[0]["health_score"] == "25"
    assert table[0]["recommendations"].startswith("critical: Enable automated backups; ")
    assert "gone-db" not in files["csv"] and "ghost-db" not in files["csv"]


def test_fleet_report_env_filter_and_failure(seeded, app, monkeypatch):
    from health_analytics import reports as fleet_reports

    with TestClient(app, headers={"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN}) as c:
        ok_id = c.post("/reports/fleet-health", json={"env": "staging"}).json()["report_id"]
        for t in app.state.report_threads:
            t.join(timeout=10)
        monkeypatch.setattr(fleet_reports, "build_fleet_report", lambda conn, env: 1 / 0)
        bad_id = c.post("/reports/fleet-health").json()["report_id"]
        for t in app.state.report_threads:
            t.join(timeout=10)
    with seeded.connect() as conn:
        got = {r.id: (r.status, r.title, r.error) for r in conn.execute(sa.select(reports))}
        csv_text = conn.execute(sa.select(report_files.c.content).where(
            report_files.c.report_id == ok_id, report_files.c.format == "csv")).scalar()
    assert got[ok_id] == ("ready", "Fleet health (staging)", None)
    assert [d["identifier"] for d in csv.DictReader(io.StringIO(csv_text))] == ["billing", "billing"]
    assert got[bad_id] == ("failed", "Fleet health (all envs)", "internal error: ZeroDivisionError")


def test_startup_fails_leftover_generating_reports(settings, engine, cfg):
    from dbops_core.reports import create_report
    with engine.begin() as conn:
        rid = create_report(conn, kind="fleet_health", title="Fleet health (all envs)", created_by="amit", now=NOW)
        other = create_report(conn, kind="change_history", title="x", created_by="amit", now=NOW)
    with TestClient(create_app(settings, engine, cfg)):
        pass
    with engine.connect() as conn:
        got = {r.id: r.status for r in conn.execute(sa.select(reports))}
    assert got == {rid: "failed", other: "generating"}


@pytest.mark.parametrize("method,path", [
    ("get", "/fleet"), ("get", "/fleet/summary"), ("get", "/fleet/orders-db/alarms"),
    ("get", "/fleet/orders-db/recommendations"), ("post", "/refresh"), ("post", "/reports/fleet-health")])
def test_401_without_headers(app, seeded, method, path):
    with TestClient(app) as c:
        r = getattr(c, method)(path)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthenticated"

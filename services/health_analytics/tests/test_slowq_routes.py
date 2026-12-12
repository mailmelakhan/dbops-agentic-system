"""GET /slow-queries and GET /fleet/{identifier}/slow-queries (spec 9.1, 9.2): PI windows are stored through
slowq_store.write_window, health_current rows directly; every 200 body is checked against the contract."""

import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from dbops_core.scope import ScopedDb
from fastapi.testclient import TestClient
from health_analytics import rows, slowq_store
from health_analytics.app import create_app
from health_analytics.model import DbReading, StatementSample
from health_analytics.rows import RowKey

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_routes import NOW, TOKEN, Clock, payload, poll, put

S300 = timedelta(seconds=300)
INTERNAL = {"load_num", "load_den", "user_num", "wait_num", "calls"}
SESSIONS = [{"instance": "orders-db", "blocked": 1.0, "blocked_source": "counter", "idle_in_txn_max_seconds": 42.0,
             "idle_in_txn_count": 2.0, "idle_share": 0.25, "as_of": "2026-12-08T11:58:00.000Z",
             "unavailable_reasons": {}}]


@pytest.fixture
def app(settings, engine, cfg):
    return create_app(settings, engine, cfg, clock=Clock(NOW))


@pytest.fixture
def client(app):
    with TestClient(app, headers={"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN}) as c:
        yield c


def _s(sid, calls, avg_ms, load, *, rows=None, users=(), waits=(), text=None, shortened=False):
    return StatementSample(statement_id=sid, text=text or f"SELECT {sid} FROM t WHERE id = ?", shortened=shortened,
                           calls=calls, total_ms=None if calls is None else calls * avg_ms,
                           rows=rows if rows is not None else (None if calls is None else calls * 2.0),
                           load_aas=load, users=list(users), waits=list(waits))


def _window(conn, ident, rid, end, samples, *, engine="postgres", cluster=None, total=2.0, stats=True,
            region="us-east-1"):
    db = ScopedDb(region=region, identifier=ident, kind="instance", engine=engine, instance_class="db.r6g.large",
                  status="available", cluster=cluster, members=(), arn="arn:x", tagged=True)
    reading = DbReading(db=db, status="available", instance_class="db.r6g.large", engine=engine, env="ignored",
                        resource_id=rid, pi_window=(end - S300, end), pi_samples=list(samples),
                        pi_total_load=total, stats_available=stats)
    slowq_store.write_window(conn, reading, 1)


def _check(name, level, evidence=None):
    return {"name": name, "level": level, "evidence": evidence, "value": None, "threshold": None}


@pytest.fixture
def seeded(engine):
    recent = NOW - timedelta(minutes=25)
    with engine.begin() as conn:
        put(conn, RowKey("us-east-1", "instance", "orders-db"),
            {**payload("orders-db"), "sessions": SESSIONS})
        put(conn, RowKey("us-east-1", "cluster", "prod-users"),
            payload("prod-users", kind="cluster", engine="aurora-postgresql"))
        for m in ("prod-users-1", "prod-users-2"):  # members' payloads carry no env: it comes from the cluster
            put(conn, RowKey("us-east-1", "instance", m), {"engine": "aurora-postgresql"}, parent="prod-users",
                fleet=False)
        put(conn, RowKey("us-east-1", "instance", "billing"), payload("billing", env="staging", engine="mysql"))
        put(conn, RowKey("us-east-1", "instance", "gone-db"), payload("gone-db"), missing=3)
        put(conn, RowKey("us-east-1", "instance", "nopi-db"), payload("nopi-db"))
        put(conn, RowKey("us-east-1", "instance", "nostats-db"), payload("nostats-db", engine="sqlserver-se"))
        # checks: the stored slow_queries evidence gives an unavailable instance's reason
        rows.upsert_row(conn, RowKey("us-east-1", "instance", "nopi-db"),
                            checks=[_check("slow_queries", "unknown", "Performance Insights is off")])
        rows.upsert_row(conn, RowKey("us-east-1", "instance", "orders-db"),
                            checks=[_check("slow_queries", "warning", "Slow statement: ...")])

        _window(conn, "orders-db", "db-ORDERS", recent, [
            _s("o-slow", 600, 2000.0, 1.0, users=[{"user": "app", "aas": 0.8}],
               waits=[{"wait_event": "IO:DataFileRead", "aas": 0.6}]),
            _s("o-fast", 3000, 5.0, 0.2),
            _s("o-rare", 0.25, 9000.0, 0.3)])  # 3 calls per hour over its 300 s window
        _window(conn, "orders-db", "db-ORDERS", NOW - timedelta(hours=3), [_s("o-old", 200, 500.0, 0.4)])
        _window(conn, "prod-users-1", "db-PU1", recent, [_s("pu1-q", 1000, 100.0, 0.5)],
                engine="aurora-postgresql", cluster="prod-users")
        _window(conn, "prod-users-2", "db-PU2", recent, [_s("pu2-q", 500, 300.0, 0.5)],
                engine="aurora-postgresql", cluster="prod-users")
        _window(conn, "billing", "db-BILL", recent, [_s("b-q", 10000, 50.0, 1.5, shortened=True)], engine="mysql")
        _window(conn, "gone-db", "db-GONE", recent, [_s("g-q", 1000, 99999.0, 1.0)])
        _window(conn, "nostats-db", "db-NOSTATS", recent, [_s("n-q", None, 0.0, 0.5)], engine="sqlserver-se",
                stats=False, total=None)
        poll(conn, ended=NOW - timedelta(minutes=2))
    return engine


def _ids(body):
    return [r["statement_id"] for r in body["rows"]]


def test_list_default_window_24h_sorted_by_avg(client, seeded, contract):
    r = client.get("/slow-queries")
    assert r.status_code == 200, r.text
    body = r.json()
    contract.check("get", "/slow-queries", 200, body)
    assert body["as_of"] == "2026-12-08T11:58:00.000Z"
    assert body["window_end"] == "2026-12-08T12:00:00.000Z"
    assert body["window_start"] == "2026-12-07T12:00:00.000Z"
    assert _ids(body) == ["o-slow", "o-old", "pu2-q", "pu1-q", "b-q", "o-fast"]
    top = body["rows"][0]
    assert not INTERNAL & set(top)
    assert top["identifier"] == "orders-db" and top["cluster"] is None and top["region"] == "us-east-1"
    assert top["engine"] == "postgres" and top["env"] == "prod"
    assert top["avg_ms_per_call"] == pytest.approx(2000.0)
    assert top["calls_per_sec"] == pytest.approx(600 / 600)  # two windows of 300 s in the 24 h
    assert top["rows_per_call"] == pytest.approx(2.0)
    assert top["load_share"] == pytest.approx(300 / (2.0 * 300 * 2))
    assert top["users"] == [{"user": "app", "share": pytest.approx(0.8)}]
    assert top["waits"] == [{"wait_event": "IO:DataFileRead", "share": pytest.approx(0.6)}]
    assert top["first_seen"] == top["last_seen"] == "2026-12-08T11:35:00.000Z"


def test_list_sort_and_filters(client, seeded, contract):
    by_load = client.get("/slow-queries", params={"sort": "load_share"}).json()
    contract.check("get", "/slow-queries", 200, by_load)
    shares = [r["load_share"] for r in by_load["rows"]]
    assert shares == sorted(shares, reverse=True) and by_load["rows"][0]["statement_id"] == "b-q"
    by_rate = client.get("/slow-queries", params={"sort": "calls_per_sec"}).json()
    assert _ids(by_rate)[0] == "b-q"

    assert _ids(client.get("/slow-queries", params={"env": "staging"}).json()) == ["b-q"]
    aurora = client.get("/slow-queries", params={"engine": "aurora-postgresql"}).json()["rows"]
    assert [(r["identifier"], r["cluster"], r["env"]) for r in aurora] == [
        ("prod-users-2", "prod-users", "prod"), ("prod-users-1", "prod-users", "prod")]
    assert client.get("/slow-queries", params={"region": "us-west-2"}).json()["rows"] == []
    assert _ids(client.get("/slow-queries", params={"identifier": "prod-users"}).json()) == ["pu2-q", "pu1-q"]
    assert _ids(client.get("/slow-queries", params={"identifier": "ORDERS-DB"}).json()) == [
        "o-slow", "o-old", "o-fast"]


def test_list_min_calls_default_scales_with_window(client, seeded):
    """min_calls is compared with calls_per_sec x the window's seconds, not the summed calls (a window overlapping
    the period counts in full). The default, 5 x the window's hours, is so a rate of 5 calls per hour."""
    day = _ids(client.get("/slow-queries").json())
    assert "o-rare" not in day  # 3 calls per hour x 24 = 72 < 5 x 24 (and diluted by the older window)
    hour = _ids(client.get("/slow-queries", params={"window": "1h"}).json())
    assert "o-rare" not in hour and "o-old" not in hour  # 3 < 5 x 1; o-old is 3 h ago
    assert "o-rare" in _ids(client.get("/slow-queries", params={"window": "1h", "min_calls": 2}).json())
    assert "o-rare" not in _ids(client.get("/slow-queries", params={"window": "1h", "min_calls": 4}).json())
    assert "o-rare" in _ids(client.get("/slow-queries", params={"min_calls": 0}).json())
    week = _ids(client.get("/slow-queries", params={"window": "7d"}).json())
    assert week == ["o-slow", "o-old", "pu2-q", "pu1-q", "b-q", "o-fast"]  # each well above 5 calls per hour
    # o-slow: 1 call/s over orders-db's two windows = 604,800 in 7 d; summed calls are only 600
    assert "o-slow" in _ids(client.get("/slow-queries", params={"window": "7d", "min_calls": 600_000}).json())


def test_list_limit_applies(client, seeded, cfg):
    client.app.state.cfg = replace(cfg, list_limit=2)
    assert _ids(client.get("/slow-queries").json()) == ["o-slow", "o-old"]


def test_list_excludes_unmanaged_instances(client, seeded):
    body = client.get("/slow-queries", params={"min_calls": 0}).json()
    assert "g-q" not in _ids(body)
    assert all(r["identifier"] != "gone-db" for r in body["rows"])
    assert all(u["identifier"] != "gone-db" for u in body["unavailable"])


def test_list_reports_unavailable_instances(client, seeded):
    body = client.get("/slow-queries").json()
    assert body["unavailable"] == [
        {"identifier": "nopi-db", "region": "us-east-1", "reason": "Performance Insights is off"},
        {"identifier": "nostats-db", "region": "us-east-1", "reason": "statement statistics unavailable"},
    ]
    assert body["unavailable"] == client.get("/slow-queries", params={"env": "prod"}).json()["unavailable"]
    assert client.get("/slow-queries", params={"env": "staging"}).json()["unavailable"] == []
    assert "n-q" not in _ids(body)  # no calls: never meets min_calls


def test_list_stale_is_503(client):
    r = client.get("/slow-queries")
    assert r.status_code == 503 and r.json()["error"]["code"] == "stale"


def test_fleet_slow_queries_cluster_one_row_per_member(client, seeded, contract):
    r = client.get("/fleet/prod-users/slow-queries")
    assert r.status_code == 200, r.text
    body = r.json()
    contract.check("get", "/fleet/{identifier}/slow-queries", 200, body)
    assert [(x["identifier"], x["statement_id"]) for x in body["rows"]] == [
        ("prod-users-2", "pu2-q"), ("prod-users-1", "pu1-q")]
    member = client.get("/fleet/prod-users-1/slow-queries", params={"kind": "instance"}).json()
    assert _ids(member) == ["pu2-q", "pu1-q"]  # a member resolves to its cluster, like /alarms
    one = client.get("/fleet/orders-db/slow-queries", params={"region": "us-east-1", "window": "1h"}).json()
    assert _ids(one) == ["o-slow", "o-fast"]
    assert one["unavailable"] == []
    assert client.get("/fleet/nopi-db/slow-queries").json()["unavailable"] == [
        {"identifier": "nopi-db", "region": "us-east-1", "reason": "Performance Insights is off"}]


def test_fleet_slow_queries_unmanaged_404(client, seeded):
    for ident in ("gone-db", "nope"):
        r = client.get(f"/fleet/{ident}/slow-queries")
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_bad_window_400(client, seeded):
    for params in ({"window": "2h"}, {"sort": "calls"}):
        r = client.get("/slow-queries", params=params)
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
    r = client.get("/fleet/orders-db/slow-queries", params={"window": "30d"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"


def test_fleet_row_has_sessions(client, seeded, contract):
    body = client.get("/fleet").json()
    contract.check("get", "/fleet", 200, body)
    dbs = {d["identifier"]: d for d in body["databases"]}
    assert dbs["orders-db"]["sessions"] == SESSIONS
    fleet_db = contract.doc["components"]["schemas"]["FleetDatabase"]["properties"]
    assert fleet_db["sessions"]["items"] == {"$ref": "#/components/schemas/SessionsEntry"}
    bad = {**body, "databases": [{**dbs["orders-db"], "sessions": [{"instance": "x"}]}]}
    with pytest.raises(Exception, match="required"):
        contract.check("get", "/fleet", 200, bad)


def test_list_rows_carry_shortened_from_storage(client, seeded, contract):
    body = client.get("/slow-queries").json()
    contract.check("get", "/slow-queries", 200, body)
    shortened = {r["statement_id"]: r["shortened"] for r in body["rows"]}
    assert shortened["b-q"] is True
    assert {k for k, v in shortened.items() if v} == {"b-q"}


def test_invalid_parameters_are_422_validation_error_in_the_contract(client, seeded, contract):
    for path, spec in (("/slow-queries", "/slow-queries"),
                       ("/fleet/orders-db/slow-queries", "/fleet/{identifier}/slow-queries")):
        r = client.get(path, params={"min_calls": -1})
        assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
        contract.check("get", spec, 422, r.json())
    r = client.post("/reports/slow-queries", json={"identifier": ["orders-db"], "window": "24h"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    contract.check("post", "/reports/slow-queries", 422, r.json())


def test_idle_instance_is_not_listed_unavailable(client, seeded):
    """PI on, the instance ran nothing: windows with no samples and no stats. It isn't "statement statistics
    unavailable"; it has nothing to show."""
    with seeded.begin() as conn:
        put(conn, RowKey("us-east-1", "instance", "idle-db"), payload("idle-db"))
        rows.upsert_row(conn, RowKey("us-east-1", "instance", "idle-db"), checks=[_check("slow_queries", "ok")])
        _window(conn, "idle-db", "db-IDLE", NOW - timedelta(minutes=5), [], stats=False)
    body = client.get("/slow-queries").json()
    assert all(u["identifier"] != "idle-db" for u in body["unavailable"])
    assert client.get("/fleet/idle-db/slow-queries").json()["unavailable"] == []

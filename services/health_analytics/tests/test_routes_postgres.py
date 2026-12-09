"""The API on real Postgres: the /refresh row lock and the routes over jsonb (skipped unless DBOPS_TEST_PG_URL is set)."""

import os
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from dbops_core.db import make_engine
from dbops_core.migrate import upgrade
from dbops_core.schema import refresh_requests, reports
from fastapi.testclient import TestClient
from health_analytics.app import create_app
from health_analytics.rows import RowKey

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_routes import ALARMS, NOW, RECS, TOKEN, Clock, payload, poll, put

PG_URL = os.environ.get("DBOPS_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="DBOPS_TEST_PG_URL not set")


def _reset(engine):
    with engine.begin() as c:
        c.execute(sa.text("DROP SCHEMA public CASCADE"))
        c.execute(sa.text("CREATE SCHEMA public"))


@pytest.fixture
def pg():
    eng = make_engine(PG_URL)
    _reset(eng)
    upgrade(PG_URL)
    yield eng
    _reset(eng)
    eng.dispose()


@pytest.fixture
def clock():
    return Clock(NOW)


@pytest.fixture
def client(settings, pg, cfg, clock):
    app = create_app(settings, pg, cfg, clock=clock)
    with TestClient(app, headers={"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN}) as c:
        yield c


def test_refresh_rate_limited_on_postgres(client, pg, clock):
    assert client.post("/refresh").status_code == 202
    clock.advance(59)
    assert client.post("/refresh").status_code == 429
    clock.advance(2)
    assert client.post("/refresh").status_code == 202
    with pg.connect() as conn:
        assert conn.execute(sa.select(refresh_requests.c.last_at)).scalar_one() == NOW + timedelta(seconds=61)


def test_refresh_waits_for_the_row_lock(client, pg, clock):
    """A second replica's /refresh blocks on the locked row and then sees the first one's time: one wins."""
    assert client.post("/refresh").status_code == 202
    clock.advance(120)
    result = {}
    with pg.connect() as other:
        tx = other.begin()
        other.execute(sa.select(refresh_requests).where(refresh_requests.c.id == 1).with_for_update())
        t = threading.Thread(target=lambda: result.update(status=client.post("/refresh").status_code))
        t.start()
        t.join(timeout=0.5)
        assert t.is_alive(), "blocked on the row lock"
        other.execute(sa.update(refresh_requests).values(last_at=clock.now))  # the other replica's refresh
        tx.commit()
    t.join(timeout=5)
    assert result == {"status": 429}


def test_first_refreshes_race_on_an_empty_table(settings, pg, cfg, clock):
    apps = [create_app(settings, pg, cfg, clock=clock) for _ in range(2)]
    barrier, statuses = threading.Barrier(2), []

    def go(app):
        with TestClient(app, headers={"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN}) as c:
            barrier.wait()
            statuses.append(c.post("/refresh").status_code)

    threads = [threading.Thread(target=go, args=(a,)) for a in apps]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(statuses) == [202, 429]


def test_routes_and_report_on_postgres(client, pg, contract):
    with pg.begin() as conn:
        put(conn, RowKey("us-east-1", "instance", "orders-db"),
            payload("orders-db", score=25, status="CRITICAL", reason="CPU 91% (CloudWatch)", open_alarms=1),
            recs=RECS, alarms=ALARMS)
        put(conn, RowKey("us-east-1", "instance", "ghost-db"), {}, fleet=False, missing=4)
        poll(conn, ended=NOW - timedelta(minutes=2))
    fleet = client.get("/fleet").json()
    contract.check("get", "/fleet", 200, fleet)
    assert [d["identifier"] for d in fleet["databases"]] == ["orders-db"]
    recs = client.get("/fleet/orders-db/recommendations").json()
    contract.check("get", "/fleet/{identifier}/recommendations", 200, recs)
    assert recs[0]["severity"] == "critical"
    assert client.get("/fleet/ghost-db/alarms").status_code == 404
    report_id = client.post("/reports/fleet-health").json()["report_id"]
    for t in client.app.state.report_threads:
        t.join(timeout=10)
    with pg.connect() as conn:
        assert conn.execute(sa.select(reports.c.status).where(reports.c.id == report_id)).scalar_one() == "ready"

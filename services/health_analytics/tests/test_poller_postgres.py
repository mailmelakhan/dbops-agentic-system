"""The poller's advisory lock and write cycle on real Postgres (skipped unless DBOPS_TEST_PG_URL is set)."""

import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from dbops_core.db import make_engine
from dbops_core.migrate import upgrade
from health_analytics.poller import cycle_lock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_poller import NOW, World, _pi_db, _untag, _windows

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


def test_cycle_lock_second_acquisition_false(pg):
    with cycle_lock(pg, "health-poller") as a:
        assert a is True
        with cycle_lock(pg, "health-poller") as b:
            assert b is False
        with cycle_lock(pg, "health-reconciler") as c:
            assert c is True
    with cycle_lock(pg, "health-poller") as again:
        assert again is True


def test_poll_cycle_on_postgres(pg, settings, cfg):
    w = World(pg, settings, cfg)
    w.instance("orders-db")
    w.instance("billing-db")
    w.cpu("orders-db", 91.0)
    w.poll()
    assert w.row("instance", "orders-db")["payload"]["reason"] == "CPU p95 91% (critical ≥ 85%)"
    _untag(w, "orders-db")
    second = w.poll()
    w.poll()
    assert w.row("instance", "orders-db")["missing_since_poll"] == second
    assert [p["identifier"] for p in w.fleet()] == ["billing-db"]
    assert all(p.ok for p in w.polls())


def test_poll_writes_samples_on_postgres(pg, settings, cfg, monkeypatch):
    """One instance's failed window write (a savepoint) leaves the poll's other writes intact on Postgres."""
    from health_analytics import slowq_store
    w = World(pg, settings, cfg)
    orders, billing = _pi_db(w, "orders-db"), _pi_db(w, "billing-db")
    real = slowq_store.write_window

    def flaky(conn, reading, poll_id):
        if reading.resource_id == orders:
            real(conn, reading, poll_id)
            real(conn, reading, poll_id)  # the same window twice: IntegrityError aborts the savepoint only
        else:
            real(conn, reading, poll_id)

    monkeypatch.setattr(slowq_store, "write_window", flaky)
    w.poll()
    assert w.row("instance", "orders-db")["payload"]["data_incomplete"] is True
    assert w.row("instance", "billing-db")["payload"]["data_incomplete"] is False
    assert _windows(w, orders) == [] and _windows(w, billing) == [(NOW - timedelta(hours=1), NOW)]
    monkeypatch.setattr(slowq_store, "write_window", real)
    w.clock.t = NOW + timedelta(minutes=5)
    w.poll()
    assert _windows(w, billing)[-1] == (NOW, NOW + timedelta(minutes=5))
    assert _windows(w, orders) == [(NOW + timedelta(minutes=5) - timedelta(hours=1), NOW + timedelta(minutes=5))]
    assert w.row("instance", "orders-db")["payload"]["data_incomplete"] is False
    assert all(p.ok for p in w.polls())

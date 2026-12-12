"""Executor exclusivity on real Postgres (AWS deployment spec 5.2): only the executor holding the advisory lock
runs workers (skipped unless DBOPS_TEST_PG_URL is set)."""

import dataclasses
import os
import time

import pytest
import sqlalchemy as sa
from dbops_core.db import make_engine
from dbops_core.migrate import upgrade
from dbops_core_testing.fakes_rds import FakeRds
from executor.app import create_app
from executor.aws import RdsView
from executor.settings import load_settings
from executor.singleton import SingletonLock
from fastapi.testclient import TestClient

PG_URL = os.environ.get("DBOPS_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="DBOPS_TEST_PG_URL not set")
RETRY_S = 0.2
WAITING = {"ok": False, "workers": 0, "db": True, "reason": "waiting for executor lock"}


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
def make_executor(users_file, pg):
    """An executor app with its own engine (its own sessions), as a second process would have."""
    settings = load_settings({"DBOPS_USERS_FILE": str(users_file), "DBOPS_SERVICE_TOKEN": "t", "DATABASE_URL": PG_URL})
    settings = dataclasses.replace(settings, workers=2)
    engines = []

    def make():
        eng = make_engine(PG_URL)
        engines.append(eng)
        fake = FakeRds()
        return create_app(settings, eng, rds_view=RdsView(lambda r: fake), scope=None, clock=None,
                          factory=lambda r: fake, singleton=SingletonLock(eng, retry_s=RETRY_S))

    yield make
    for eng in engines:
        eng.dispose()


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _healthy(client) -> bool:
    return client.get("/healthz").status_code == 200


def _holder_pids(engine) -> list[int]:
    with engine.connect() as conn:
        return list(conn.execute(sa.text(
            "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted")).scalars())


def test_second_executor_waits_and_reports_503(make_executor):
    first, second = make_executor(), make_executor()
    with TestClient(first) as a:
        assert _wait_for(lambda: _healthy(a))
        assert a.get("/healthz").json() == {"ok": True, "workers": 2, "db": True}
        with TestClient(second) as b:
            time.sleep(RETRY_S * 5)  # several retries
            r = b.get("/healthz")
            assert r.status_code == 503 and r.json() == WAITING
            assert second.state.worker_threads == [] and second.state.worker_count == 0
            assert sum(t.is_alive() for t in first.state.worker_threads) == 2


def test_takes_over_when_first_closes(make_executor):
    first, second = make_executor(), make_executor()
    a = TestClient(first)
    a.__enter__()
    assert _wait_for(lambda: _healthy(a))
    with TestClient(second) as b:
        time.sleep(RETRY_S * 3)
        assert b.get("/healthz").status_code == 503
        old = list(first.state.worker_threads)
        a.__exit__(None, None, None)  # shutdown: workers stopped before the lock is released
        assert not any(t.is_alive() for t in old)
        assert _wait_for(lambda: _healthy(b))
        assert b.get("/healthz").json() == {"ok": True, "workers": 2, "db": True}


def test_lock_lost_stops_workers(make_executor, pg):
    app = make_executor()
    with TestClient(app) as client:
        assert _wait_for(lambda: _healthy(client))
        first_gen = list(app.state.worker_threads)
        pids = _holder_pids(pg)
        assert len(pids) == 1
        with pg.connect() as conn:
            assert conn.execute(sa.text("SELECT pg_terminate_backend(:p)"), {"p": pids[0]}).scalar()
        assert _wait_for(lambda: not any(t.is_alive() for t in first_gen))  # the workers stop
        assert _wait_for(lambda: _healthy(client))  # and restart once the lock is held again
        second_gen = app.state.worker_threads
        assert len(second_gen) == 2 and all(t.is_alive() for t in second_gen)
        assert not set(second_gen) & set(first_gen)
        new_pids = _holder_pids(pg)
        assert len(new_pids) == 1 and new_pids != pids

"""The executor singleton lock without Postgres: sqlite always gets it (like health-analytics' cycle_lock), and
/healthz reports 503 while the lock isn't held."""

import dataclasses
import threading
import time

from dbops_core_testing.fakes_rds import FakeRds
from executor.app import create_app
from executor.aws import RdsView
from executor.singleton import SingletonLock
from fastapi.testclient import TestClient


def test_sqlite_always_acquires_and_releases_on_stop(engine):
    events, stop = [], threading.Event()
    thread = threading.Thread(target=SingletonLock(engine).run,
                              args=(lambda: events.append("acquired"), lambda: events.append("lost"), stop))
    thread.start()
    deadline = time.monotonic() + 5
    while not events and time.monotonic() < deadline:
        time.sleep(0.01)
    assert events == ["acquired"]
    stop.set()
    thread.join(5)
    assert not thread.is_alive() and events == ["acquired", "lost"]


class NeverAcquires:
    """A lock another executor holds for the whole test."""

    def run(self, on_acquired, on_lost, stop):
        stop.wait()


def test_healthz_503_while_waiting_for_the_lock(settings, engine):
    fake = FakeRds()
    app = create_app(dataclasses.replace(settings, workers=2), engine, rds_view=RdsView(lambda r: fake),
                     scope=None, clock=None, factory=lambda r: fake, singleton=NeverAcquires())
    with TestClient(app) as client:
        r = client.get("/healthz")
        assert r.status_code == 503
        assert r.json() == {"ok": False, "workers": 0, "db": True, "reason": "waiting for executor lock"}
        assert app.state.worker_threads == []


def test_workers_stop_on_lost_and_restart_on_reacquire(settings, engine):
    fake = FakeRds()
    hooks = {}

    class Manual:
        def run(self, on_acquired, on_lost, stop):
            hooks.update(acquired=on_acquired, lost=on_lost)
            stop.wait()

    app = create_app(dataclasses.replace(settings, workers=2), engine, rds_view=RdsView(lambda r: fake),
                     scope=None, clock=None, factory=lambda r: fake, singleton=Manual())
    with TestClient(app) as client:
        deadline = time.monotonic() + 5
        while not hooks and time.monotonic() < deadline:
            time.sleep(0.01)
        hooks["acquired"]()
        assert client.get("/healthz").json() == {"ok": True, "workers": 2, "db": True}
        first = list(app.state.worker_threads)
        hooks["lost"]()
        assert not any(t.is_alive() for t in first)
        assert client.get("/healthz").status_code == 503
        hooks["acquired"]()
        assert client.get("/healthz").json() == {"ok": True, "workers": 2, "db": True}
        assert not set(app.state.worker_threads) & set(first)

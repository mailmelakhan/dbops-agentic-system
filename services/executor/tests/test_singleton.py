"""The executor singleton lock without Postgres: sqlite always gets it (like health-analytics' cycle_lock), and
/healthz reports 503 while the lock isn't held."""

import dataclasses
import threading
import time

from dbops_core_testing.fakes_rds import FakeRds
from executor import app as app_module
from executor.app import create_app
from executor.aws import RdsView
from executor.singleton import SingletonLock
from fastapi.testclient import TestClient


def test_sqlite_always_acquires_and_releases_on_stop(engine):
    events, stop, lock = [], threading.Event(), SingletonLock(engine)
    thread = threading.Thread(target=lock.run, args=(lambda: events.append(("acquired", lock.held.is_set())),
                                                     lambda: events.append(("lost", lock.held.is_set())), stop))
    thread.start()
    deadline = time.monotonic() + 5
    while not events and time.monotonic() < deadline:
        time.sleep(0.01)
    assert events == [("acquired", True)]  # held is set before on_acquired starts the workers
    stop.set()
    thread.join(5)
    assert not thread.is_alive() and events == [("acquired", True), ("lost", False)]  # cleared before on_lost


class NeverAcquires:
    """A lock another executor holds for the whole test."""

    def __init__(self):
        self.held = threading.Event()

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


class Manual:
    """A lock the test drives: acquire() and lose() call the app's hooks as SingletonLock would."""

    def __init__(self):
        self.held, self.hooks = threading.Event(), {}

    def run(self, on_acquired, on_lost, stop):
        self.hooks.update(acquired=on_acquired, lost=on_lost)
        stop.wait()

    def wait_started(self):
        deadline = time.monotonic() + 5
        while not self.hooks and time.monotonic() < deadline:
            time.sleep(0.01)

    def acquire(self):
        self.held.set()
        self.hooks["acquired"]()

    def lose(self):
        self.held.clear()
        self.hooks["lost"]()


def test_workers_stop_on_lost_and_restart_on_reacquire(settings, engine):
    fake = FakeRds()
    lock = Manual()
    hooks = {"acquired": lock.acquire, "lost": lock.lose}
    app = create_app(dataclasses.replace(settings, workers=2), engine, rds_view=RdsView(lambda r: fake),
                     scope=None, clock=None, factory=lambda r: fake, singleton=lock)
    with TestClient(app) as client:
        lock.wait_started()
        hooks["acquired"]()
        assert client.get("/healthz").json() == {"ok": True, "workers": 2, "db": True}
        first = list(app.state.worker_threads)
        hooks["lost"]()
        assert not any(t.is_alive() for t in first)
        assert client.get("/healthz").status_code == 503
        hooks["acquired"]()
        assert client.get("/healthz").json() == {"ok": True, "workers": 2, "db": True}
        assert not set(app.state.worker_threads) & set(first)


class Stubborn:
    """A worker that ignores its stop Event until the test opens `gate` (stuck in a long AWS call, say)."""

    gate = threading.Event()

    def __init__(self, *a, **kw):
        pass

    def run_forever(self, stop):
        Stubborn.gate.wait(20)


def test_on_lost_waits_for_workers_that_ignore_stop(settings, engine, monkeypatch):
    monkeypatch.setattr(app_module, "Worker", Stubborn)
    Stubborn.gate = threading.Event()
    fake, lock = FakeRds(), Manual()
    app = create_app(dataclasses.replace(settings, workers=2), engine, rds_view=RdsView(lambda r: fake),
                     scope=None, clock=None, factory=lambda r: fake, singleton=lock, drain_log_s=0.05)
    with TestClient(app) as client:
        lock.wait_started()
        lock.acquire()
        assert client.get("/healthz").status_code == 200
        losing = threading.Thread(target=lock.lose)
        losing.start()
        time.sleep(0.3)  # several drain_log_s rounds
        assert losing.is_alive()  # on_lost hasn't returned, so the lock is neither released nor taken again
        r = client.get("/healthz")
        assert r.status_code == 503
        assert r.json() == {"ok": False, "workers": 0, "db": True, "draining": 2, "reason": "stopping workers"}
        Stubborn.gate.set()
        losing.join(5)
        assert not losing.is_alive() and app.state.draining == []
        assert client.get("/healthz").json() == {"ok": False, "workers": 0, "db": True,
                                                 "reason": "waiting for executor lock"}

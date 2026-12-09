"""The lifespan's threads and /healthz, with dummy components whose loops block on the stop event."""

import threading

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from health_analytics import main
from health_analytics.app import create_app

TOKEN = "test-token"  # conftest's


class DummyPoller:
    def __init__(self, *, dies=False):
        self.dies = dies
        self.on_polled = None
        self.wait = None
        self.woken = threading.Event()

    def run_forever(self, stop):
        if self.dies:
            return
        self.on_polled(7)
        while not stop.is_set():
            self.wait(0.05)
            if self.refreshed():
                self.woken.set()

    def refreshed(self):
        return False


class DummyReconciler:
    def __init__(self, *, dies=False):
        self.dies = dies
        self.reconciled = threading.Event()

    def run_forever(self, stop, wake):
        if self.dies:
            return
        while not stop.is_set():
            if wake.wait(0.05):
                wake.clear()
                self.reconciled.set()


class DummyAlertWorker:
    def __init__(self, regions=("us-east-1", "eu-west-1"), dead=()):
        self.queue_urls = {r: f"https://sqs.{r}.amazonaws.com/1/q" for r in regions}
        self.dead = set(dead)
        self.loops = {}

    def start(self, stop):
        for region in self.queue_urls:
            t = threading.Thread(target=self.run_loop, args=(region, stop), daemon=True)
            self.loops[region] = t
            t.start()

    def run_loop(self, region, stop):
        if region not in self.dead:
            stop.wait()


def _app(settings, engine, cfg, **components):
    return create_app(settings, engine, cfg, **components)


def test_healthz_200_when_all_threads_alive(settings, engine, cfg):
    poller, reconciler, worker = DummyPoller(), DummyReconciler(), DummyAlertWorker()
    with TestClient(_app(settings, engine, cfg, poller=poller, reconciler=reconciler, alert_worker=worker)) as c:
        r = c.get("/healthz")
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True, "db": True, "threads": {
            "poller": True, "reconciler": True, "alert-us-east-1": True, "alert-eu-west-1": True}}
        assert reconciler.reconciled.wait(2), "the poller's on_polled wakes the reconciler"


@pytest.mark.parametrize("dead", ["poller", "reconciler", "alert"])
def test_healthz_503_when_a_thread_is_dead(settings, engine, cfg, dead):
    poller = DummyPoller(dies=dead == "poller")
    reconciler = DummyReconciler(dies=dead == "reconciler")
    worker = DummyAlertWorker(dead=("eu-west-1",) if dead == "alert" else ())
    app = _app(settings, engine, cfg, poller=poller, reconciler=reconciler, alert_worker=worker)
    with TestClient(app) as c:
        name = {"poller": "poller", "reconciler": "reconciler", "alert": "alert-eu-west-1"}[dead]
        thread = app.state.threads.get(name) or worker.loops["eu-west-1"]
        thread.join(timeout=2)
        r = c.get("/healthz")
        assert r.status_code == 503
        assert r.json()["ok"] is False and r.json()["db"] is True
        assert r.json()["threads"][name] is False
        assert sum(not v for v in r.json()["threads"].values()) == 1


def test_healthz_503_when_db_unreachable(settings, cfg, tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'missing' / 'x.db'}")
    with TestClient(_app(settings, engine, cfg)) as c:
        r = c.get("/healthz")
    assert r.status_code == 503 and r.json() == {"ok": False, "db": False, "threads": {}}


def test_healthz_needs_no_identity_and_no_components_means_db_only(settings, engine, cfg):
    with TestClient(_app(settings, engine, cfg)) as c:
        r = c.get("/healthz")
    assert r.status_code == 200 and r.json() == {"ok": True, "db": True, "threads": {}}


def test_refresh_wakes_the_poller_wait(settings, engine, cfg):
    poller = DummyPoller()
    app = _app(settings, engine, cfg, poller=poller)
    with TestClient(app, headers={"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN}) as c:
        assert poller.wait is not None
        assert c.post("/refresh").status_code == 202
        # the app's wait returns early and clears the event, so the poller ticks at once
        for _ in range(100):
            if not app.state.poll_wake.is_set():
                break
            threading.Event().wait(0.01)
        assert not app.state.poll_wake.is_set()
    assert not app.state.threads["poller"].is_alive(), "shutdown stops the poller"


def test_threads_stop_on_shutdown(settings, engine, cfg):
    worker = DummyAlertWorker()
    app = _app(settings, engine, cfg, poller=DummyPoller(), reconciler=DummyReconciler(), alert_worker=worker)
    with TestClient(app):
        pass
    assert not any(t.is_alive() for t in app.state.threads.values())
    assert not any(t.is_alive() for t in worker.loops.values())


def test_build_from_env_refuses_without_a_queue_per_region(monkeypatch, settings):
    env = {"HEALTH_AWS_PROFILE": "health", "AGENT_API_AWS_PROFILE": "agent", "EXECUTOR_AWS_PROFILE": "exec",
           "DATABASE_URL": settings.database_url, "DBOPS_USERS_FILE": str(settings.users_file),
           "DBOPS_SERVICE_TOKEN": TOKEN, "DBOPS_HEALTH_CONFIG": str(settings.config_path),
           "DBOPS_AWS_REGIONS": "us-east-1,eu-west-1",
           "HEALTH_ALERTS_QUEUE_URLS": "us-east-1=https://sqs.us-east-1.amazonaws.com/1/q",
           "HEALTH_ALERTS_TOPIC_ARN": "arn:aws:sns:us-east-1:1:dbops-health-alerts"}
    for k in list(__import__("os").environ):
        if k.startswith(("AWS_", "HEALTH_", "DBOPS_")) or k.endswith("_AWS_PROFILE"):
            monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(RuntimeError, match="no HEALTH_ALERTS_QUEUE_URLS entry for region eu-west-1"):
        main.build_from_env()
    monkeypatch.setenv("HEALTH_AWS_PROFILE", "agent")
    with pytest.raises(RuntimeError, match="its own AWS profile"):
        main.build_from_env()


def test_build_from_env_wires_components(monkeypatch, settings):
    """No AWS call: boto3 clients are created lazily per region and nothing is started outside the lifespan."""
    monkeypatch.setenv("HEALTH_AWS_PROFILE", "health")
    monkeypatch.delenv("AGENT_API_AWS_PROFILE", raising=False)
    monkeypatch.delenv("EXECUTOR_AWS_PROFILE", raising=False)
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    monkeypatch.setenv("DBOPS_USERS_FILE", str(settings.users_file))
    monkeypatch.setenv("DBOPS_SERVICE_TOKEN", TOKEN)
    monkeypatch.setenv("DBOPS_HEALTH_CONFIG", str(settings.config_path))
    monkeypatch.setenv("DBOPS_AWS_REGIONS", "us-east-1")
    monkeypatch.setenv("HEALTH_ALERTS_QUEUE_URLS", "us-east-1=https://sqs.us-east-1.amazonaws.com/1/q")
    monkeypatch.setenv("HEALTH_ALERTS_TOPIC_ARN", "arn:aws:sns:eu-west-1:1:dbops-health-alerts")
    built = {}
    monkeypatch.setattr(main, "create_app", lambda *a, **kw: built.update(args=a, kw=kw) or "app")
    monkeypatch.setattr(main, "client_factory", lambda service: (lambda region: (service, region)))
    assert main.build_from_env() == "app"
    kw = built["kw"]
    assert kw["alert_worker"].queue_urls == {"us-east-1": "https://sqs.us-east-1.amazonaws.com/1/q"}
    assert kw["alert_worker"].sns == ("sns", "eu-west-1")
    assert kw["reconciler"].scope == "dbops:managed=true"
    assert kw["poller"].scope._ttl == 0

"""The health-analytics FastAPI app: routes over `health_current`, the background threads and /healthz (spec 5, 9.5)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from dbops_core import reports as core_reports
from dbops_core.db import now as db_now
from dbops_core.errors import install_error_handlers
from dbops_core.identity import install_auth
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from health_analytics import routes, slowq_routes
from health_analytics.config import HealthConfig
from health_analytics.settings import HealthSettings

log = logging.getLogger(__name__)
JOIN_TIMEOUT_S = 5.0


def create_app(settings: HealthSettings, engine: sa.Engine, cfg: HealthConfig, *, poller: Any = None,
               reconciler: Any = None, alert_worker: Any = None,
               clock: Callable[[], datetime] | None = None) -> FastAPI:
    """With components, the lifespan runs them: the poller thread (woken early by /refresh), the reconciler thread
    (woken by the poller's `on_polled`) and the alert worker's loops, one per queue. The app sets the poller's
    `on_polled` and, when it has none, its `wait`."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _fail_leftover_reports()
        _start(app)
        try:
            yield
        finally:
            _stop(app)

    def _fail_leftover_reports() -> None:
        try:
            with engine.begin() as conn:
                n = core_reports.fail_generating(conn, routes.REPORT_KIND, "interrupted: health-analytics restarted")
            if n:
                log.warning("marked %d interrupted fleet report(s) failed", n)
        except sa.exc.SQLAlchemyError:
            log.exception("could not mark interrupted fleet reports failed")

    def _thread(app: FastAPI, name: str, target, *args) -> None:
        t = threading.Thread(target=target, args=args, name=f"health-{name}", daemon=True)
        app.state.threads[name] = t
        t.start()

    def _start(app: FastAPI) -> None:
        stop, poll_wake, reconcile_wake = app.state.stop, app.state.poll_wake, app.state.reconcile_wake
        if poller is not None:
            poller.on_polled = lambda _poll_id: reconcile_wake.set()  # the reconciler checks the poll's ok itself
            if poller.wait is None:
                def wait(seconds: float) -> None:
                    if poll_wake.wait(seconds):
                        poll_wake.clear()
                poller.wait = wait
            _thread(app, "poller", poller.run_forever, stop)
        if reconciler is not None:
            _thread(app, "reconciler", reconciler.run_forever, stop, reconcile_wake)
        if alert_worker is not None:
            alert_worker.start(stop)

    def _stop(app: FastAPI) -> None:
        app.state.stop.set()
        app.state.poll_wake.set()
        app.state.reconcile_wake.set()
        threads = list(app.state.threads.values()) + list(app.state.report_threads)
        if alert_worker is not None:
            threads += list(alert_worker.loops.values())
        for t in threads:
            t.join(timeout=JOIN_TIMEOUT_S)

    app = FastAPI(title="DB Ops health-analytics", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.cfg = cfg
    # the one internal path (agent-api's run worker, spec 5.4): internal token + X-DBOps-User + X-DBOps-Role
    install_auth(app, settings.auth, engine=engine, users_file=settings.users_file,
                 service_token=settings.service_token, accept_internal=True)
    app.state.clock = clock or db_now
    app.state.stop = threading.Event()
    app.state.poll_wake = threading.Event()  # /refresh sets it: the poller ticks now instead of after tick_s
    app.state.reconcile_wake = threading.Event()
    app.state.threads = {}  # name -> thread, for /healthz
    app.state.report_threads = []
    install_error_handlers(app)

    def _expected_threads() -> dict[str, bool]:
        alive: dict[str, bool] = {}
        for name, component in (("poller", poller), ("reconciler", reconciler)):
            if component is not None:
                t = app.state.threads.get(name)
                alive[name] = t is not None and t.is_alive()
        if alert_worker is not None:
            for region in alert_worker.queue_urls:
                t = alert_worker.loops.get(region)
                alive[f"alert-{region}"] = t is not None and t.is_alive()
        return alive

    @app.get("/healthz")
    def healthz():
        try:
            with engine.connect() as conn:
                conn.execute(sa.text("SELECT 1"))
            db_ok = True
        except sa.exc.SQLAlchemyError:
            db_ok = False
        threads = _expected_threads()
        ok = db_ok and all(threads.values())
        # 503 when not ok: compose's and ECS's health checks look at the status code, not the body
        return JSONResponse({"ok": ok, "db": db_ok, "threads": threads}, status_code=200 if ok else 503)

    app.include_router(routes.router)
    app.include_router(slowq_routes.router)
    return app

import logging
import os
import socket
import threading
from contextlib import asynccontextmanager

import sqlalchemy as sa
from dbops_core.db import now as db_now
from dbops_core.errors import install_error_handlers
from dbops_core.identity import install_auth
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from executor import admin_routes, routes
from executor.engine import Worker, startup_consistency_check
from executor.settings import ExecutorSettings
from executor.singleton import SingletonLock
from executor.steps import resize as _resize_steps  # noqa: F401  (registers the plans)
from executor.steps import restore as _restore_steps  # noqa: F401
from executor.steps import snapshot as _snapshot_steps  # noqa: F401
from executor.steps import tags as _tag_steps  # noqa: F401
from executor.users import Directory, UserAdmin

log = logging.getLogger(__name__)


def create_app(settings: ExecutorSettings, engine: sa.Engine, *, rds_view, scope, clock, factory=None,
               directory: Directory | None = None, singleton=None) -> FastAPI:
    """With an RDS client `factory`, the lifespan runs `settings.workers` worker threads, but only while this
    executor holds the singleton lock (`SingletonLock`, AWS deployment spec 5.2); the startup consistency check
    runs when the lock is first acquired. `singleton` replaces the lock in tests."""

    if settings.auth.mode == "cognito" and directory is None:
        raise RuntimeError("AUTH_MODE=cognito needs a user directory (CognitoDirectory)")
    if settings.auth.mode != "cognito" and directory is not None:
        raise RuntimeError("A user directory is only valid with AUTH_MODE=cognito")
    lock = singleton or SingletonLock(engine)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        lock_thread = None
        if factory is not None and settings.workers > 0:
            app.state.waiting_for_lock = True
            lock_thread = threading.Thread(target=lock.run, args=(_on_acquired, _on_lost, app.state.lock_stop),
                                           name="executor-singleton-lock", daemon=True)
            lock_thread.start()
        try:
            yield
        finally:
            app.state.lock_stop.set()
            if lock_thread is not None:
                lock_thread.join(timeout=40)
            _stop_workers(app)  # in case the lock thread didn't get to it

    checked = threading.Event()  # the startup consistency check ran

    def _on_acquired() -> None:
        if not checked.is_set():
            checked.set()
            try:
                startup_consistency_check(engine)
            except sa.exc.SQLAlchemyError:
                log.exception("startup consistency check failed")
        stop = threading.Event()  # one per generation: the workers can be stopped and started again
        prefix = f"{socket.gethostname()}:{os.getpid()}"
        threads = []
        for n in range(settings.workers):
            worker = Worker(engine, view=rds_view, factory=factory, settings=settings, owner=f"{prefix}:{n}",
                            clock=clock or db_now)
            thread = threading.Thread(target=worker.run_forever, args=(stop,), name=f"executor-worker-{n}",
                                      daemon=True)
            thread.start()
            threads.append(thread)
        app.state.worker_stop, app.state.worker_threads = stop, threads
        app.state.worker_count = settings.workers
        app.state.waiting_for_lock = False

    def _on_lost() -> None:
        app.state.waiting_for_lock = True
        _stop_workers(app)

    def _stop_workers(app: FastAPI) -> None:
        app.state.worker_stop.set()
        for thread in app.state.worker_threads:
            thread.join(timeout=30)
        app.state.worker_threads, app.state.worker_count = [], 0

    app = FastAPI(title="DB Ops executor", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    install_auth(app, settings.auth, engine=engine, users_file=settings.users_file,
                 service_token=settings.service_token, accept_internal=False)
    app.state.rds_view = rds_view
    app.state.scope = scope
    app.state.clock = clock
    app.state.worker_count = 0  # threads expected
    app.state.worker_threads = []
    app.state.worker_stop = threading.Event()
    app.state.lock_stop = threading.Event()
    app.state.waiting_for_lock = False  # True while workers should run but the singleton lock isn't held
    install_error_handlers(app)

    @app.get("/healthz")
    def healthz():
        try:
            with engine.connect() as conn:
                conn.execute(sa.text("SELECT 1"))
            db_ok = True
        except sa.exc.SQLAlchemyError:
            db_ok = False
        alive = sum(t.is_alive() for t in app.state.worker_threads)
        waiting = app.state.waiting_for_lock
        ok = db_ok and not waiting and alive == app.state.worker_count
        body = {"ok": ok, "workers": alive, "db": db_ok}
        if waiting:
            body["reason"] = "waiting for executor lock"
        # 503 when not ok: compose's and ECS's health checks look at the status code, not the body
        return JSONResponse(body, status_code=200 if ok else 503)

    if settings.auth.mode == "cognito":
        app.state.user_admin = UserAdmin(directory, engine, clock or db_now)
    app.include_router(routes.router)
    app.include_router(admin_routes.router)
    return app

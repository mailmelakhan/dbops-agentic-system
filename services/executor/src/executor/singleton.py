"""Executor exclusivity (AWS deployment spec 5.2): only the executor holding a session-level Postgres advisory lock
runs workers, whatever ECS does during a deploy, a rollback or a manual run-task."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

import sqlalchemy as sa

log = logging.getLogger(__name__)

LOCK_NAME = "dbops-executor-singleton"


class SingletonLock:
    def __init__(self, engine: sa.Engine, name: str = LOCK_NAME, retry_s: float = 5):
        self.engine, self.name, self.retry_s = engine, name, retry_s

    def run(self, on_acquired: Callable[[], None], on_lost: Callable[[], None], stop: threading.Event) -> None:
        """Until `stop`: take the lock on a dedicated connection (retrying every `retry_s`), call `on_acquired`, then
        check the connection every `retry_s`. On any error, or on `stop`, call `on_lost` before the lock is released
        and the connection closed, then (unless stopping) go back to waiting.
        sqlite (tests, local) has no advisory locks and always gets it, as health-analytics' `cycle_lock` does."""
        if self.engine.dialect.name != "postgresql":
            on_acquired()
            try:
                stop.wait()
            finally:
                on_lost()
            return
        while not stop.is_set():
            self._hold(on_acquired, on_lost, stop)
            stop.wait(self.retry_s)

    def _hold(self, on_acquired, on_lost, stop) -> None:
        """One attempt: returns when the lock wasn't free, was lost, or `stop` was set."""
        held, broken, conn = False, False, None
        try:
            conn = self.engine.connect()
            got = conn.execute(sa.text("SELECT pg_try_advisory_lock(hashtext(:n))"), {"n": self.name}).scalar()
            conn.commit()
            if not got:
                log.info("executor lock %s is held by another executor; waiting", self.name)
                return
            held = True
            log.info("executor lock %s acquired; starting workers", self.name)
            on_acquired()
            while not stop.wait(self.retry_s):
                conn.execute(sa.text("SELECT 1"))
                conn.commit()
        except Exception:
            broken = True
            log.exception("executor lock %s: %s", self.name, "lost; stopping workers" if held else "couldn't take it")
        finally:
            if held:
                try:
                    on_lost()  # the workers stop before the lock is released
                except Exception:
                    log.exception("executor lock %s: stopping the workers failed", self.name)
            if conn is not None:
                self._close(conn, held=held, broken=broken)

    def _close(self, conn: sa.Connection, *, held: bool, broken: bool) -> None:
        """Never return a connection that may still hold the lock to the pool: unlock it, or discard it."""
        try:
            if broken:
                conn.invalidate()
            elif held:
                conn.execute(sa.text("SELECT pg_advisory_unlock(hashtext(:n))"), {"n": self.name})
                conn.commit()
        except Exception:
            log.exception("executor lock %s: couldn't release it; discarding the connection", self.name)
            try:
                conn.invalidate()
            except Exception:
                log.exception("executor lock %s: couldn't discard the connection", self.name)
        finally:
            conn.close()

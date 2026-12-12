"""Executor exclusivity (AWS deployment spec 5.2): only the executor holding a session-level Postgres advisory lock
runs workers, whatever ECS does during a deploy, a rollback or a manual run-task."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

import sqlalchemy as sa
from sqlalchemy.pool import NullPool

log = logging.getLogger(__name__)

LOCK_NAME = "dbops-executor-singleton"
# The lock's own connection must notice a dead or unreachable server quickly (an RDS Multi-AZ failover, a network
# partition): a half-open TCP connection would otherwise block `SELECT 1` for ~15 minutes while another executor
# takes the lock on the new primary. Keepalives cover the idle connection, tcp_user_timeout a query in flight
# (milliseconds), statement_timeout a server that answers but stalls: a dead holder is noticed within ~15 s.
CONNECT_ARGS = {"connect_timeout": 5, "keepalives": 1, "keepalives_idle": 5, "keepalives_interval": 2,
                "keepalives_count": 2, "tcp_user_timeout": 10_000}
STATEMENT_TIMEOUT = "5s"


class SingletonLock:
    def __init__(self, engine: sa.Engine, name: str = LOCK_NAME, retry_s: float = 5):
        self.engine, self.name, self.retry_s = engine, name, retry_s
        # Set while the lock is held; cleared at the first sign of losing it, before on_lost. Workers check it
        # before claiming a job and before every AWS call (engine.Worker), so they stop even while on_lost waits.
        self.held = threading.Event()
        self._lock_engine: sa.Engine | None = None

    def _connect(self) -> sa.Connection:
        """A connection of its own (not from the app's pool), with the timeouts above."""
        if self._lock_engine is None:
            self._lock_engine = sa.create_engine(self.engine.url, poolclass=NullPool, connect_args=CONNECT_ARGS)
        conn = self._lock_engine.connect()
        conn.execute(sa.text(f"SET statement_timeout = '{STATEMENT_TIMEOUT}'"))
        conn.commit()
        return conn

    def run(self, on_acquired: Callable[[], None], on_lost: Callable[[], None], stop: threading.Event) -> None:
        """Until `stop`: take the lock on a dedicated connection (retrying every `retry_s`), call `on_acquired`, then
        check the connection every `retry_s`. On any error, or on `stop`, call `on_lost` before the lock is released
        and the connection closed, then (unless stopping) go back to waiting.
        sqlite (tests, local) has no advisory locks and always gets it, as health-analytics' `cycle_lock` does."""
        if self.engine.dialect.name != "postgresql":
            self.held.set()
            on_acquired()
            try:
                stop.wait()
            finally:
                self.held.clear()
                on_lost()
            return
        while not stop.is_set():
            self._hold(on_acquired, on_lost, stop)
            stop.wait(self.retry_s)

    def _hold(self, on_acquired, on_lost, stop) -> None:
        """One attempt: returns when the lock wasn't free, was lost, or `stop` was set."""
        held, broken, conn = False, False, None
        try:
            conn = self._connect()
            got = conn.execute(sa.text("SELECT pg_try_advisory_lock(hashtext(:n))"), {"n": self.name}).scalar()
            conn.commit()
            if not got:
                log.info("executor lock %s is held by another executor; waiting", self.name)
                return
            held = True
            self.held.set()
            log.info("executor lock %s acquired; starting workers", self.name)
            on_acquired()
            while not stop.wait(self.retry_s):
                conn.execute(sa.text("SELECT 1"))
                conn.commit()
        except Exception:
            self.held.clear()  # first: the workers stop claiming and calling AWS now, not after on_lost
            broken = True
            log.exception("executor lock %s: %s", self.name, "lost; stopping workers" if held else "couldn't take it")
        finally:
            self.held.clear()
            if held:
                try:
                    on_lost()  # returns once every worker has exited; only then is the lock released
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

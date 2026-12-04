"""The jobs queue (spec 7.1). Workers claim one due job at a time under a lease."""

import threading
from contextlib import nullcontext
from datetime import datetime, timedelta

import sqlalchemy as sa
from dbops_core.audit import utc
from dbops_core.db import now as db_now
from dbops_core.schema import jobs as t

_SQLITE_CLAIM = threading.Lock()  # sqlite has no SKIP LOCKED; serialise select-then-update in this process


def enqueue(conn: sa.Connection, cr_id: str, kind: str, *, now: datetime, step: int = 0, delay_s: float = 0,
            step_state: dict | None = None) -> int:
    at = utc(now)
    res = conn.execute(sa.insert(t).values(
        cr_id=cr_id, kind=kind, step=step, step_state=step_state or {}, next_run_at=at + timedelta(seconds=delay_s),
        lease_owner=None, lease_until=None, status="active", created_at=at, updated_at=at))
    return res.inserted_primary_key[0]


def claim(engine: sa.Engine, owner: str, now: datetime, lease_s: float = 120) -> dict | None:
    """Lease one due, active, unleased job to `owner`; None when there is none."""
    at = utc(now)
    pg = engine.dialect.name == "postgresql"
    q = (sa.select(t)
         .where(t.c.status == "active", t.c.next_run_at <= at,
                sa.or_(t.c.lease_until.is_(None), t.c.lease_until < at))
         .order_by(t.c.next_run_at, t.c.id).limit(1))
    if pg:
        q = q.with_for_update(skip_locked=True)
    guard = nullcontext() if pg else _SQLITE_CLAIM
    with guard, engine.begin() as conn:
        row = conn.execute(q).first()
        if row is None:
            return None
        until = at + timedelta(seconds=lease_s)
        conn.execute(sa.update(t).where(t.c.id == row.id).values(lease_owner=owner, lease_until=until,
                                                                  updated_at=at))
        return {**row._mapping, "lease_owner": owner, "lease_until": until, "updated_at": at}


def save(conn: sa.Connection, job_id: int, *, owner: str, step: int | None = None, step_state: dict | None = None,
         next_run_at: datetime | None = None, status: str | None = None, kind: str | None = None) -> bool:
    """Update the job only while `owner` holds its lease (fencing): False means another worker took it over (or a
    cancel revoked the lease)."""
    values = {"updated_at": db_now()}
    if step is not None:
        values["step"] = step
    if step_state is not None:
        values["step_state"] = step_state
    if next_run_at is not None:
        values["next_run_at"] = utc(next_run_at)
    if status is not None:
        values["status"] = status
    if kind is not None:
        values["kind"] = kind
    res = conn.execute(sa.update(t).where(t.c.id == job_id, t.c.lease_owner == owner).values(**values))
    return res.rowcount == 1


def release(conn: sa.Connection, job_id: int, *, owner: str) -> bool:
    """Drop the lease if `owner` still holds it."""
    res = conn.execute(sa.update(t).where(t.c.id == job_id, t.c.lease_owner == owner).values(
        lease_owner=None, lease_until=None, updated_at=db_now()))
    return res.rowcount == 1


def renew(conn: sa.Connection, job_id: int, owner: str, now: datetime, lease_s: float = 120) -> bool:
    """Extend the lease if `owner` still holds it."""
    res = conn.execute(sa.update(t).where(t.c.id == job_id, t.c.lease_owner == owner).values(
        lease_until=utc(now) + timedelta(seconds=lease_s), updated_at=db_now()))
    return res.rowcount == 1

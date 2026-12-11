"""Reads and writes of `health_current` and `health_polls`: the one place their SQL lives."""

from __future__ import annotations

from typing import Any, NamedTuple

import sqlalchemy as sa
from dbops_core.errors import ApiProblem
from dbops_core.schema import health_current, health_polls

t = health_current


class RowKey(NamedTuple):
    region: str
    kind: str
    identifier: str

    def __str__(self) -> str:
        return f"{self.region}/{self.kind}/{self.identifier}"


def _where(key: RowKey):
    return sa.and_(t.c.region == key.region, t.c.kind == key.kind, t.c.identifier == key.identifier)


def _present():
    return t.c.missing_since_poll.is_(None)


def fleet_rows(conn: sa.Connection) -> list[dict]:
    """The `/fleet` payloads: standalone instances and clusters still in the managed set."""
    q = (sa.select(t.c.payload).where(t.c.fleet_row.is_(True), _present())
         .order_by(t.c.region, t.c.kind, t.c.identifier))
    return [r.payload for r in conn.execute(q)]


def latest_ok_poll(conn: sa.Connection) -> sa.Row | None:
    q = sa.select(health_polls).where(health_polls.c.ok.is_(True)).order_by(
        health_polls.c.started_at.desc(), health_polls.c.id.desc()).limit(1)
    return conn.execute(q).first()


def latest_failure(conn: sa.Connection) -> str | None:
    """The error of the newest finished poll when that poll failed, else None."""
    q = sa.select(health_polls.c.ok, health_polls.c.error).where(health_polls.c.ok.is_not(None)).order_by(
        health_polls.c.started_at.desc(), health_polls.c.id.desc()).limit(1)
    r = conn.execute(q).first()
    return (r.error or "unknown error") if r is not None and not r.ok else None


def resolve(conn: sa.Connection, identifier: str, region: str | None = None, kind: str | None = None) -> RowKey:
    """The present row an identifier names (case-insensitive). A member instance resolves to its cluster's row;
    `kind` matches either the member's own kind ("instance") or the resolved row's ("cluster")."""
    q = sa.select(t.c.region, t.c.kind, t.c.identifier, t.c.parent_cluster).where(
        sa.func.lower(t.c.identifier) == identifier.strip().lower(), _present())
    if region is not None:
        q = q.where(sa.func.lower(t.c.region) == region.strip().lower())
    want = kind.strip().lower() if kind is not None else None
    keys: dict[RowKey, None] = {}
    for r in conn.execute(q.order_by(t.c.region, t.c.kind, t.c.identifier)):
        key = RowKey(r.region, "cluster", r.parent_cluster) if r.parent_cluster else RowKey(r.region, r.kind,
                                                                                           r.identifier)
        if want is None or want in (r.kind, key.kind):
            keys[key] = None
    if not keys:
        raise ApiProblem(404, "not_found", f"{identifier} is not a managed database")
    if len(keys) > 1:
        names = ", ".join(str(k) for k in keys)
        raise ApiProblem(409, "ambiguous", f"{identifier} matches more than one managed database ({names}); "
                                           "pass region and/or kind to choose one")
    return next(iter(keys))


def get_row(conn: sa.Connection, key: RowKey) -> dict:
    row = conn.execute(sa.select(t).where(_where(key))).first()
    if row is None:
        raise ApiProblem(404, "not_found", f"{key.identifier} is not a managed database")
    return dict(row._mapping)


def upsert_row(conn: sa.Connection, key: RowKey, **cols: Any) -> None:
    """Update the row's given columns, or insert it (an insert needs every non-null column)."""
    if conn.execute(sa.update(t).where(_where(key)).values(**cols)).rowcount == 0:
        conn.execute(sa.insert(t).values(region=key.region, kind=key.kind, identifier=key.identifier, **cols))


def fleet_details(conn: sa.Connection) -> list[tuple[dict, list[dict]]]:
    """`fleet_rows` with each row's recommendations, for the fleet-health report."""
    q = (sa.select(t.c.payload, t.c.recommendations).where(t.c.fleet_row.is_(True), _present())
         .order_by(t.c.region, t.c.kind, t.c.identifier))
    return [(r.payload, list(r.recommendations or [])) for r in conn.execute(q)]

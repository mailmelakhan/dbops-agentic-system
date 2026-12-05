"""Audit rows: append and keyset-paged query. Callers own the transaction."""

import base64
import json
from datetime import UTC, datetime

import sqlalchemy as sa

from dbops_core.db import iso
from dbops_core.errors import ApiProblem
from dbops_core.schema import audit, audit_number_seq

MAX_LIMIT = 200


def utc(ts: datetime) -> datetime:
    """UTC-normalised; naive values are taken as UTC (sqlite drops the zone)."""
    return (ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts).astimezone(UTC)


def _next_number(conn: sa.Connection) -> int:
    if conn.dialect.name == "postgresql":
        return conn.execute(sa.select(audit_number_seq.next_value())).scalar_one()
    # sqlite: serialised by the single-writer lock once this transaction writes.
    cur = conn.execute(sa.select(sa.func.max(sa.cast(sa.func.substr(audit.c.id, 5), sa.Integer)))).scalar()
    return (cur or 0) + 1


def _public(row) -> dict:
    return {"id": row.id, "ts": iso(row.ts), "user": row.user, "action": row.action, "tool": row.tool,
            "database": row.database, "result": row.result, "change_request_id": row.change_request_id,
            "detail": row.detail}


def write_audit(conn: sa.Connection, *, ts: datetime, user: str, action: str, result: str = "ok",
                tool: str | None = None, database: str | None = None, change_request_id: str | None = None,
                detail: str = "") -> dict:
    row_id = f"aud-{_next_number(conn):012d}"
    conn.execute(sa.insert(audit).values(
        id=row_id, ts=utc(ts), user=user, action=action, tool=tool, database=database, result=result,
        change_request_id=change_request_id, detail=detail))
    return {"id": row_id, "ts": iso(utc(ts)), "user": user, "action": action, "tool": tool, "database": database,
            "result": result, "change_request_id": change_request_id, "detail": detail}


def _bound(text: str | None, name: str) -> datetime | None:
    if text is None:
        return None
    try:
        return utc(datetime.fromisoformat(text))
    except ValueError as exc:
        raise ApiProblem(422, "validation_error", f"{name}: not an ISO-8601 timestamp") from exc


def _encode(ts: datetime, row_id: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([ts.isoformat(), row_id]).encode()).decode()


def _decode(cursor: str) -> tuple[datetime, str]:
    try:
        ts_text, row_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if not isinstance(row_id, str):
            raise TypeError
        return utc(datetime.fromisoformat(ts_text)), row_id
    except (ValueError, TypeError) as exc:  # binascii.Error and JSON errors are ValueErrors
        raise ApiProblem(422, "validation_error", "cursor: invalid") from exc


def query_audit(conn: sa.Connection, *, user: str | None = None, tool: str | None = None,
                database: str | None = None, from_: str | None = None, to: str | None = None, limit: int = 50,
                cursor: str | None = None) -> dict:
    limit = max(1, min(limit, MAX_LIMIT))
    lo, hi = _bound(from_, "from"), _bound(to, "to")
    q = sa.select(audit)
    for col, val in ((audit.c.user, user), (audit.c.tool, tool), (audit.c.database, database)):
        if val is not None:
            q = q.where(col == val)
    if lo is not None:
        q = q.where(audit.c.ts >= lo)
    if hi is not None:
        q = q.where(audit.c.ts <= hi)
    if cursor:
        c_ts, c_id = _decode(cursor)
        q = q.where(sa.or_(audit.c.ts < c_ts, sa.and_(audit.c.ts == c_ts, audit.c.id < c_id)))
    rows = conn.execute(q.order_by(audit.c.ts.desc(), audit.c.id.desc()).limit(limit + 1)).all()
    page = rows[:limit]
    more = len(rows) > limit
    return {"items": [_public(r) for r in page],
            "next_cursor": _encode(utc(page[-1].ts), page[-1].id) if more else None}


def audit_facets(conn: sa.Connection) -> dict:
    def distinct(col) -> list[str]:
        return [r[0] for r in conn.execute(
            sa.select(col).where(col.is_not(None)).distinct().order_by(col))]

    return {"users": distinct(audit.c.user), "tools": distinct(audit.c.tool),
            "databases": distinct(audit.c.database)}

"""auth_revocations: tokens issued at or before a user's revoked_at are rejected by every service."""

from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from dbops_core.schema import auth_revocations


def revoke(conn: sa.Connection, username: str, reason: str, now: datetime) -> None:
    """Upsert: a later revocation overwrites the earlier time and reason."""
    insert = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
    stmt = insert(auth_revocations).values(username=username, revoked_at=now, reason=reason)
    conn.execute(stmt.on_conflict_do_update(index_elements=["username"],
                                            set_={"revoked_at": stmt.excluded.revoked_at,
                                                  "reason": stmt.excluded.reason}))


def load_all(conn: sa.Connection) -> dict[str, datetime]:
    """username -> revoked_at, UTC-aware (sqlite hands back naive timestamps)."""
    out: dict[str, datetime] = {}
    for username, revoked_at in conn.execute(sa.select(auth_revocations.c.username, auth_revocations.c.revoked_at)):
        out[username] = revoked_at.replace(tzinfo=UTC) if revoked_at.tzinfo is None else revoked_at.astimezone(UTC)
    return out

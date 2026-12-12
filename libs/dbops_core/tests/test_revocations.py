from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from dbops_core import revocations
from dbops_core.schema import auth_revocations

T0 = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


def test_revoke_inserts_then_overwrites(conn):
    revocations.revoke(conn, "asha", "disabled", T0)
    revocations.revoke(conn, "ravi", "role changed", T0)
    later = T0 + timedelta(hours=1)
    revocations.revoke(conn, "asha", "role changed", later)
    rows = {r.username: r for r in conn.execute(sa.select(auth_revocations))}
    assert set(rows) == {"asha", "ravi"}
    assert rows["asha"].reason == "role changed"
    assert rows["asha"].revoked_at.replace(tzinfo=UTC) == later
    assert rows["ravi"].reason == "role changed"


def test_load_all_utc_aware(conn):
    assert revocations.load_all(conn) == {}
    revocations.revoke(conn, "asha", "disabled", T0)
    loaded = revocations.load_all(conn)
    assert loaded == {"asha": T0}
    assert loaded["asha"].tzinfo is not None and loaded["asha"].utcoffset() == timedelta(0)

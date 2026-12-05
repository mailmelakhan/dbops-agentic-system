from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from dbops_core.audit import audit_facets, query_audit, write_audit
from dbops_core.errors import ApiProblem

T0 = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


def test_write_audit_returns_row_and_numbers_ids(conn):
    row = write_audit(conn, ts=T0, user="alice", action="x", detail="d")
    assert row == {"id": "aud-000000000001", "ts": "2026-12-03T10:00:00.000Z", "user": "alice", "action": "x",
                   "tool": None, "database": None, "result": "ok", "change_request_id": None, "detail": "d"}
    assert write_audit(conn, ts=T0, user="alice", action="y")["id"] == "aud-000000000002"


def test_query_audit_keyset_pages_newest_first(conn):
    for i in range(5):
        write_audit(conn, ts=T0 + timedelta(seconds=i // 2), user="u", action=f"a{i}")  # tied timestamps
    seen, cursor, pages = [], None, 0
    while True:
        page = query_audit(conn, limit=2, cursor=cursor)
        pages += 1
        seen += [r["id"] for r in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert pages == 3 and len(seen) == len(set(seen)) == 5
    assert seen == sorted(seen, reverse=True)
    assert seen[0] == "aud-000000000005"


def test_query_audit_filters_and_limit_clamp(conn):
    write_audit(conn, ts=T0, user="a", action="x", tool="t1", database="d1")
    write_audit(conn, ts=T0 + timedelta(hours=1), user="b", action="x", tool="t2", database="d2")
    assert [r["user"] for r in query_audit(conn, user="b")["items"]] == ["b"]
    assert [r["tool"] for r in query_audit(conn, tool="t1")["items"]] == ["t1"]
    assert [r["database"] for r in query_audit(conn, database="d2")["items"]] == ["d2"]
    assert [r["user"] for r in query_audit(conn, from_="2026-12-03T10:30:00Z")["items"]] == ["b"]
    assert [r["user"] for r in query_audit(conn, to="2026-12-03T10:30:00Z")["items"]] == ["a"]
    assert len(query_audit(conn, limit=0)["items"]) == 1  # clamped up to 1


@pytest.mark.parametrize("kwargs", [{"cursor": "not-base64!"}, {"cursor": "e30="}, {"from_": "yesterday"},
                                    {"to": "nope"}])
def test_query_audit_bad_input_422(conn, kwargs):
    with pytest.raises(ApiProblem) as exc:
        query_audit(conn, **kwargs)
    assert exc.value.status == 422 and exc.value.code == "validation_error"


def test_audit_facets_distinct_sorted(conn):
    write_audit(conn, ts=T0, user="b", action="x", tool="t2", database="d2")
    write_audit(conn, ts=T0, user="a", action="x", tool="t1")
    write_audit(conn, ts=T0, user="b", action="x", database="d1")
    assert audit_facets(conn) == {"users": ["a", "b"], "tools": ["t1", "t2"], "databases": ["d1", "d2"]}


def test_audit_ids_sort_across_the_5_digit_boundary(conn):
    from dbops_core.schema import audit
    # a pre-existing high id forces the next allocations past 99999
    conn.execute(sa.insert(audit).values(id="aud-" + "99998".zfill(12), ts=T0, user="u", action="seed", result="ok",
                                         detail=""))
    if conn.dialect.name == "postgresql":  # the sequence does not follow a hand-inserted id
        conn.execute(sa.text("SELECT setval('audit_number_seq', 99998)"))
    ids = [write_audit(conn, ts=T0, user="u", action=f"a{i}")["id"] for i in range(4)]
    assert ids[0] < ids[1] < ids[2] < ids[3] and ids[-1].endswith("100002")
    seen, cursor = [], None
    while True:
        page = query_audit(conn, limit=2, cursor=cursor)
        seen += [r["id"] for r in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen[:4] == ids[::-1] and len(seen) == 5

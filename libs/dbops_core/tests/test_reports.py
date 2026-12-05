from datetime import UTC, datetime

import pytest
from dbops_core.errors import ApiProblem
from dbops_core.reports import (
    create_report,
    fail_report,
    finish_report,
    get_report,
    list_reports,
    report_file,
)

T0 = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


def test_report_lifecycle_generating_ready_download(conn):
    rid = create_report(conn, kind="audit", title="T", created_by="alice", now=T0)
    assert rid.startswith("rep-")
    assert get_report(conn, rid) == {"id": rid, "kind": "audit", "title": "T", "status": "generating",
                                     "error": None, "created_at": "2026-12-03T10:00:00.000Z",
                                     "created_by": "alice", "formats": []}
    finish_report(conn, rid, {"md": "# hi", "csv": "a,b"})
    rep = get_report(conn, rid)
    assert rep["status"] == "ready" and rep["formats"] == ["csv", "md"]
    assert report_file(conn, rid, "csv") == "a,b"
    assert [r["id"] for r in list_reports(conn)] == [rid]
    with pytest.raises(ApiProblem) as exc:
        report_file(conn, rid, "pdf")
    assert exc.value.status == 404


def test_report_file_not_ready_409(conn):
    rid = create_report(conn, kind="audit", title="T", created_by="alice", now=T0)
    with pytest.raises(ApiProblem) as exc:
        report_file(conn, rid, "md")
    assert exc.value.status == 409 and exc.value.code == "not_ready"
    fail_report(conn, rid, "boom")
    assert get_report(conn, rid)["status"] == "failed" and get_report(conn, rid)["error"] == "boom"
    with pytest.raises(ApiProblem) as exc:
        report_file(conn, "rep-missing", "md")
    assert exc.value.status == 404
    assert get_report(conn, "rep-missing") is None

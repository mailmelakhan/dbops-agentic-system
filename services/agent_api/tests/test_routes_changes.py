import logging
import time
from datetime import timedelta

from agent_api import history_reports
from agent_api.audit_sink import AuditSink
from cr_helpers import NOW, add_cr, snapshot_fields, tags_fields
from dbops_core import audit as audit_repo
from dbops_core import crs
from fastapi.testclient import TestClient


def test_list_and_get_change_requests_contract(client, store, contract):
    first = add_cr(store.engine, tags_fields())
    second = add_cr(store.engine, snapshot_fields(), status="succeeded")
    c = client("amit")
    listed = c.get("/change-requests")
    assert listed.status_code == 200
    contract.check("agent-api", "get", "/change-requests", 200, listed.json())
    assert [r["id"] for r in listed.json()] == [second["id"], first["id"]]
    only = c.get("/change-requests", params={"status": "pending,failed"}).json()
    assert [r["id"] for r in only] == [first["id"]]
    both = c.get("/change-requests", params={"status": "pending,succeeded"}).json()
    assert len(both) == 2
    assert [r["id"] for r in c.get("/change-requests", params={"database": "nope"}).json()] == []
    got = c.get(f"/change-requests/{first['id']}")
    assert got.status_code == 200
    contract.check("agent-api", "get", "/change-requests/{id}", 200, got.json())
    assert "lock_key" not in got.json() and "version" not in got.json()


def test_get_unknown_cr_404(client):
    r = client("amit").get("/change-requests/CR-9999")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_requires_caller(app):
    assert TestClient(app).get("/change-requests").status_code == 401
    assert TestClient(app).get("/audit").status_code == 401


def test_audit_paging_and_facets_contract(client, store, contract):
    with store.engine.begin() as conn:
        for i in range(5):
            audit_repo.write_audit(conn, ts=NOW + timedelta(seconds=i), user="geeta" if i % 2 else "amit",
                                   action="chat.tool_call", tool=f"rds.t{i}", database="pg-1" if i else None)
    c = client("amit")
    page1 = c.get("/audit", params={"limit": 2})
    contract.check("agent-api", "get", "/audit", 200, page1.json())
    assert [r["tool"] for r in page1.json()["items"]] == ["rds.t4", "rds.t3"]
    page2 = c.get("/audit", params={"limit": 2, "cursor": page1.json()["next_cursor"]}).json()
    assert [r["tool"] for r in page2["items"]] == ["rds.t2", "rds.t1"]
    page3 = c.get("/audit", params={"limit": 2, "cursor": page2["next_cursor"]}).json()
    assert [r["tool"] for r in page3["items"]] == ["rds.t0"] and page3["next_cursor"] is None
    only = c.get("/audit", params={"user": "geeta", "from": (NOW + timedelta(seconds=2)).isoformat()}).json()
    assert [r["tool"] for r in only["items"]] == ["rds.t3"]
    assert c.get("/audit", params={"from": "garbage"}).status_code == 422
    facets = c.get("/audit/facets")
    contract.check("agent-api", "get", "/audit/facets", 200, facets.json())
    assert facets.json() == {"users": ["amit", "geeta"], "tools": ["rds.t0", "rds.t1", "rds.t2", "rds.t3", "rds.t4"],
                             "databases": ["pg-1"]}


def _wait_report(c, report_id, want="ready"):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        meta = c.get(f"/reports/{report_id}").json()
        if meta["status"] == want:
            return meta
        time.sleep(0.02)
    raise AssertionError(f"report {report_id} never became {want}: {meta}")


def test_change_history_report_generates_then_downloads(client, store, contract):
    with store.engine.begin() as conn:
        audit_repo.write_audit(conn, ts=NOW, user="geeta", action="change.proposed", database="pg-1",
                               change_request_id="CR-0001", detail="a|b")
        audit_repo.write_audit(conn, ts=NOW, user="amit", action="chat.message")
    c = client("amit")
    r = c.post("/reports/change-history", json={"user": "geeta"})
    assert r.status_code == 202
    contract.check("agent-api", "post", "/reports/change-history", 202, r.json())
    meta = _wait_report(c, r.json()["report_id"])
    contract.check("agent-api", "get", "/reports/{id}", 200, meta)
    assert meta["kind"] == "change_history" and meta["formats"] == ["csv", "md"] and meta["created_by"] == "amit"
    csv_resp = c.get(f"/reports/{meta['id']}/download", params={"format": "csv"})
    assert csv_resp.status_code == 200 and csv_resp.headers["content-type"].startswith("text/csv")
    assert csv_resp.headers["content-disposition"] == f'attachment; filename="{meta["id"]}.csv"'
    lines = csv_resp.text.splitlines()
    assert lines[0] == "ts,user,action,tool,database,result,change_request_id"
    assert len(lines) == 2 and lines[1].split(",")[1:3] == ["geeta", "change.proposed"]
    md = c.get(f"/reports/{meta['id']}/download", params={"format": "md"})
    assert md.headers["content-type"].startswith("text/markdown")
    assert md.text.startswith("# Change history") and "Filters: user=geeta" in md.text
    assert "geeta" in md.text and "amit" not in md.text
    assert c.get(f"/reports/{meta['id']}/download", params={"format": "pdf"}).status_code == 404
    listed = c.get("/reports").json()
    assert [x["id"] for x in listed] == [meta["id"]]
    contract.check("agent-api", "get", "/reports", 200, listed)


def test_change_history_bad_filter_is_422_without_a_report(client):
    c = client("amit")
    assert c.post("/reports/change-history", json={"from": "garbage"}).status_code == 422
    assert c.get("/reports").json() == []


def test_change_history_failure_marks_report_failed(client, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("secret internal detail " + "x" * 500)

    monkeypatch.setattr(history_reports, "build_files", boom)
    c = client("amit")
    rid = c.post("/reports/change-history", json={}).json()["report_id"]
    meta = _wait_report(c, rid, want="failed")
    assert meta["error"] and len(meta["error"]) <= 200
    assert c.get(f"/reports/{rid}/download", params={"format": "csv"}).status_code == 409


def test_download_not_ready_409(client, store):
    with store.engine.begin() as conn:
        from dbops_core import reports
        rid = reports.create_report(conn, kind="change_history", title="t", created_by="amit", now=NOW)
    r = client("amit").get(f"/reports/{rid}/download", params={"format": "csv"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_ready"


def test_audit_sink_writes_a_row(store):
    sink = AuditSink(store.engine)
    sink({"user": "geeta", "action": "chat.tool_call", "tool": "x.y", "database": "pg-1", "result": "refused",
          "detail": "d"})
    with store.engine.connect() as conn:
        row = audit_repo.query_audit(conn)["items"][0]
    assert (row["user"], row["action"], row["tool"], row["database"], row["result"], row["detail"]) == (
        "geeta", "chat.tool_call", "x.y", "pg-1", "refused", "d")
    assert row["change_request_id"] is None


def test_audit_sink_never_raises(store, caplog):
    sink = AuditSink(store.engine)
    with caplog.at_level(logging.WARNING):
        assert sink({"user": "geeta"}) is None  # missing action: the insert fails
        store.engine.dispose()
        broken = AuditSink(None)
        assert broken({"user": "geeta", "action": "a"}) is None
    assert "audit write failed" in caplog.text
    with store.engine.connect() as conn:
        assert crs.list_crs(conn) == []

import json
import logging

import httpx
from agent_api.app import create_app
from cr_helpers import NOW, TOKEN, Unreachable
from dbops_core import reports
from fastapi.testclient import TestClient

FLEET = {"id": "rep-fleet001", "kind": "fleet_health", "title": "Fleet health", "status": "ready", "error": None,
         "created_at": "2026-11-21T00:00:00.000Z", "created_by": "lakhan", "formats": ["csv", "md"]}
OTHER = {**FLEET, "id": "rep-mock0002", "kind": "restore_test", "created_at": "2026-11-22T00:00:00.000Z"}


class FakeMockBackend(httpx.BaseTransport):
    def __init__(self):
        self.requests: list[httpx.Request] = []

    def handle_request(self, request):
        self.requests.append(request)
        path = request.url.path
        if path == "/reports":
            return httpx.Response(200, json=[OTHER, FLEET])
        if path == "/reports/rep-fleet001":
            return httpx.Response(200, json=FLEET)
        if path == "/reports/rep-fleet001/download":
            return httpx.Response(200, content=b"a,b\n1,2\n",
                                  headers={"content-type": "text/csv",
                                           "content-disposition": 'attachment; filename="rep-fleet001.csv"'})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "No report"}})


def make(settings, store, fake_runner, transport):
    app = create_app(settings, store, fake_runner, mock_transport=transport)
    return TestClient(app, headers={"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN})


def pg_report(store, created):
    with store.engine.begin() as conn:
        rid = reports.create_report(conn, kind="change_history", title="Change history", created_by="amit",
                                    now=created)
        reports.finish_report(conn, rid, {"csv": "x\n", "md": "# x\n"})
    return rid


def test_fleet_bridge_merges_mock_fleet_reports(settings, store, fake_runner, contract):
    from datetime import timedelta
    mock = FakeMockBackend()
    c = make(settings, store, fake_runner, mock)
    mine = pg_report(store, NOW + timedelta(days=365))
    r = c.get("/reports")
    assert r.status_code == 200
    contract.check("agent-api", "get", "/reports", 200, r.json())
    assert [x["id"] for x in r.json()] == [mine, "rep-fleet001"]  # restore_test report from the mock is not bridged
    sent = mock.requests[0]
    assert sent.headers["x-dbops-user"] == "amit" and sent.headers["x-dbops-service-token"] == TOKEN


def test_fleet_bridge_get_and_download_fall_through_only_for_unknown_ids(settings, store, fake_runner):
    mock = FakeMockBackend()
    c = make(settings, store, fake_runner, mock)
    mine = pg_report(store, NOW)
    assert c.get(f"/reports/{mine}").json()["id"] == mine
    assert c.get(f"/reports/{mine}/download", params={"format": "csv"}).text == "x\n"
    assert mock.requests == []  # Postgres answered; the mock was never asked
    got = c.get("/reports/rep-fleet001")
    assert got.status_code == 200 and got.json() == FLEET
    dl = c.get("/reports/rep-fleet001/download", params={"format": "csv"})
    assert dl.content == b"a,b\n1,2\n" and dl.headers["content-type"].startswith("text/csv")
    assert dl.headers["content-disposition"] == 'attachment; filename="rep-fleet001.csv"'
    assert json.loads(json.dumps(c.get("/reports/rep-nope").json()))["error"]["code"] == "not_found"
    assert mock.requests[-1].headers["x-dbops-user"] == "amit"


def test_fleet_bridge_mock_down_still_lists_postgres_reports(settings, store, fake_runner, caplog):
    c = make(settings, store, fake_runner, Unreachable())
    mine = pg_report(store, NOW)
    with caplog.at_level(logging.WARNING):
        r = c.get("/reports")
    assert r.status_code == 200 and [x["id"] for x in r.json()] == [mine]
    assert "mock-backend" in caplog.text
    unknown = c.get("/reports/rep-fleet001")
    assert unknown.status_code == 502 and unknown.json()["error"]["code"] == "upstream_unavailable"
    assert c.get(f"/reports/{mine}").status_code == 200


def test_fleet_bridge_mock_error_status_is_ignored_in_list(settings, store, fake_runner):
    class Broken(httpx.BaseTransport):
        def handle_request(self, request):
            return httpx.Response(500, text="boom")

    c = make(settings, store, fake_runner, Broken())
    mine = pg_report(store, NOW)
    assert [x["id"] for x in c.get("/reports").json()] == [mine]

from agent_api.app import create_app
from cr_helpers import NOW, TOKEN
from dbops_core import reports
from fastapi.testclient import TestClient


def test_fleet_health_reports_are_ordinary_postgres_rows(settings, store, fake_runner, contract):
    c = TestClient(create_app(settings, store, fake_runner),
                   headers={"X-DBOps-User": "amit", "X-DBOps-Service-Token": TOKEN})
    with store.engine.begin() as conn:
        rid = reports.create_report(conn, kind="fleet_health", title="Fleet health", created_by="health-analytics",
                                    now=NOW)
        reports.finish_report(conn, rid, {"csv": "a,b\n1,2\n", "md": "# fleet\n"})
    listed = c.get("/reports")
    assert listed.status_code == 200
    contract.check("agent-api", "get", "/reports", 200, listed.json())
    assert [(x["id"], x["kind"]) for x in listed.json()] == [(rid, "fleet_health")]
    assert c.get(f"/reports/{rid}").json()["id"] == rid
    dl = c.get(f"/reports/{rid}/download", params={"format": "csv"})
    assert dl.text == "a,b\n1,2\n" and dl.headers["content-type"].startswith("text/csv")
    assert dl.headers["content-disposition"] == f'attachment; filename="{rid}.csv"'
    assert c.get("/reports/rep-nope").json()["error"]["code"] == "not_found"
    assert c.get("/reports/rep-nope/download", params={"format": "csv"}).status_code == 404

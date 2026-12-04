import sys
from pathlib import Path

import pytest
from dbops_core import audit, crs

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent_api" / "tests"))
from cr_helpers import add_cr, resize_fields, restore_fields, tags_fields


def _audit(engine, cr_id):
    with engine.connect() as conn:
        return [r for r in audit.query_audit(conn, limit=200)["items"] if r["change_request_id"] == cr_id]


def _cr(engine, cr_id):
    with engine.connect() as conn:
        return crs.get_cr(conn, cr_id)


def test_reject_pending_by_other_privileged_200_contract(client, engine, contract):
    cr = add_cr(engine, tags_fields())
    r = client("lakhan").post(f"/change-requests/{cr['id']}/reject", json={"reason": "not now"})
    assert r.status_code == 200
    contract.check("post", "/change-requests/{id}/reject", 200, r.json())
    assert r.json() == {"status": "rejected"}
    row = _cr(engine, cr["id"])
    assert row["status"] == "rejected" and row["status_reason"] == "not now"
    assert row["approval"]["decision"] == "rejected" and row["approval"]["decided_by"] == "lakhan"
    assert row["approval"]["reason"] == "not now"
    assert [(a["action"], a["result"]) for a in _audit(engine, cr["id"])
            if a["action"] != "change.proposed"] == [("change.rejected", "ok")]


def test_reject_own_request_403_self_approval_and_audited_denied(client, engine):
    cr = add_cr(engine, tags_fields(requested_by="lakhan"))
    r = client("lakhan").post(f"/change-requests/{cr['id']}/reject", json={"reason": "x"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "self_approval"
    assert _cr(engine, cr["id"])["status"] == "pending"
    denied = [a for a in _audit(engine, cr["id"]) if a["action"] == "change.reject_denied"]
    assert len(denied) == 1 and denied[0]["result"] == "denied" and denied[0]["user"] == "lakhan"


def test_reject_low_by_read_role_403(client, engine):
    cr = add_cr(engine, tags_fields())
    r = client("amit").post(f"/change-requests/{cr['id']}/reject", json={"reason": "x"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden_role"
    assert [a["result"] for a in _audit(engine, cr["id"]) if a["action"] == "change.reject_denied"] == ["denied"]


def test_reject_high_by_safe_write_403(client, engine):
    cr = add_cr(engine, resize_fields(requested_by="amit"))
    r = client("geeta").post(f"/change-requests/{cr['id']}/reject", json={"reason": "x"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden_role"


def test_withdraw_by_requester_200(client, engine, contract):
    cr = add_cr(engine, tags_fields())
    r = client("geeta").post(f"/change-requests/{cr['id']}/withdraw")
    assert r.status_code == 200 and r.json() == {"status": "withdrawn"}
    contract.check("post", "/change-requests/{id}/withdraw", 200, r.json())
    assert _cr(engine, cr["id"])["status"] == "withdrawn"
    assert "change.withdrawn" in [a["action"] for a in _audit(engine, cr["id"])]


def test_withdraw_by_other_403_not_requester(client, engine):
    cr = add_cr(engine, tags_fields())
    r = client("lakhan").post(f"/change-requests/{cr['id']}/withdraw")
    assert r.status_code == 403 and r.json()["error"]["code"] == "not_requester"
    assert _cr(engine, cr["id"])["status"] == "pending"
    assert [a["result"] for a in _audit(engine, cr["id"]) if a["action"] == "change.withdraw_denied"] == ["denied"]


def test_reject_non_pending_409_invalid_state(client, engine):
    cr = add_cr(engine, restore_fields(), status="executing")
    r = client("lakhan").post(f"/change-requests/{cr['id']}/reject", json={"reason": "x"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "invalid_state"


def test_withdraw_non_pending_409(client, engine):
    cr = add_cr(engine, tags_fields(), status="rejected")
    r = client("geeta").post(f"/change-requests/{cr['id']}/withdraw")
    assert r.status_code == 409 and r.json()["error"]["code"] == "invalid_state"


def test_unknown_cr_404(client):
    assert client("lakhan").post("/change-requests/CR-9999/withdraw").status_code == 404


def test_reject_needs_reason_422(client, engine):
    cr = add_cr(engine, tags_fields())
    assert client("lakhan").post(f"/change-requests/{cr['id']}/reject", json={"reason": ""}).status_code == 422


def test_unauthenticated_401(app, engine):
    from fastapi.testclient import TestClient
    cr = add_cr(engine, tags_fields())
    r = TestClient(app).post(f"/change-requests/{cr['id']}/withdraw")
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"


@pytest.mark.parametrize("path,body", [("approve", {"mode": "now"}), ("cancel", {"reason": "x"}),
                                       ("retry-cleanup", None)])
def test_unimplemented_routes_501(client, engine, path, body):
    cr = add_cr(engine, tags_fields())
    r = client("lakhan").post(f"/change-requests/{cr['id']}/{path}", **({"json": body} if body else {}))
    assert r.status_code == 501 and r.json()["error"]["code"] == "not_implemented"


def test_healthz(client):
    r = client("lakhan").get("/healthz")
    assert r.status_code == 200 and r.json() == {"ok": True, "workers": 0, "db": True}

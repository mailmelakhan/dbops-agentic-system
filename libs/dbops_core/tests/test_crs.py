from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from dbops_core.audit import query_audit
from dbops_core.crs import (
    NEXT_WINDOW_STEPS,
    RISK_TIER,
    STEPS,
    StaleCR,
    get_cr,
    insert_pending,
    list_crs,
    public_cr,
    required_role,
    update_cr,
)
from dbops_core.identity import Role
from jsonschema import Draft202012Validator

CONTRACT = yaml.safe_load((Path(__file__).resolve().parents[3] / "contracts" / "agent-api.yaml").read_text())
T0 = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


def fields(db="prod-orders-db", change_type="modify_tags", **over):
    base = {
        "change_type": change_type,
        "database": {"identifier": db, "kind": "instance", "engine": "postgres", "region": "us-east-1"},
        "requested_by": "alice", "conversation_id": "conv-1", "summary": f"{change_type} on {db}",
        "params": {}, "diff": [{"field": "tag:owner", "before": "a", "after": "b"}], "impact": "none",
        "rollback_plan": ["undo"],
        "maintenance_window": {"required": False, "window": None, "inside_now": None, "next_start": None},
    }
    return {**base, **over}


def test_constants():
    assert RISK_TIER["delete_snapshot"] == "LOW" and STEPS["delete_snapshot"] == ["deleting", "deleted"]
    assert NEXT_WINDOW_STEPS == ["pre_snapshot", "scheduled", "applied"]
    assert required_role("LOW") == Role.SAFE_WRITE and required_role("HIGH") == Role.PRIVILEGED


def test_insert_pending_assigns_id_tier_progress_and_audits(conn):
    cr = insert_pending(conn, fields(), now=T0)
    assert cr["id"] == "CR-0001"
    assert cr["risk_tier"] == "LOW" and cr["status"] == "pending" and cr["approval"] is None
    assert cr["progress"] == [{"step": "applying", "state": "pending", "at": None},
                              {"step": "done", "state": "pending", "at": None}]
    assert cr["result"] is None and cr["status_reason"] is None and cr["rollback_of"] is None
    assert cr["created_at"] == "2026-12-03T10:00:00.000Z" and cr["requested_via"] == "chat"
    assert "lock_key" not in cr and "version" not in cr
    assert insert_pending(conn, fields(), now=T0)["id"] == "CR-0002"
    rows = query_audit(conn, tool=None)["items"]
    proposed = [r for r in rows if r["action"] == "change.proposed" and r["change_request_id"] == "CR-0001"]
    assert len(proposed) == 1 and proposed[0]["user"] == "alice" and proposed[0]["database"] == "prod-orders-db"


def test_get_cr_includes_internal_keys(conn):
    insert_pending(conn, fields(), now=T0)
    cr = get_cr(conn, "CR-0001", for_update=True)
    assert cr["version"] == 1 and cr["lock_key"] is None
    assert get_cr(conn, "CR-9999") is None


def test_update_cr_bumps_version_and_stale_raises(conn):
    insert_pending(conn, fields(), now=T0)
    cr = update_cr(conn, "CR-0001", {"status": "approved", "lock_key": "k"}, expect_version=1)
    assert cr["version"] == 2 and cr["status"] == "approved" and cr["lock_key"] == "k"
    with pytest.raises(StaleCR):
        update_cr(conn, "CR-0001", {"status": "failed"}, expect_version=1)


def test_list_crs_filters_status_and_database(conn):
    insert_pending(conn, fields(db="a-db"), now=T0)
    insert_pending(conn, fields(db="b-db"), now=T0 + timedelta(minutes=1))
    insert_pending(conn, fields(db="a-db"), now=T0 + timedelta(minutes=2))
    update_cr(conn, "CR-0001", {"status": "rejected"}, expect_version=1)
    assert [c["id"] for c in list_crs(conn)] == ["CR-0003", "CR-0002", "CR-0001"]
    assert [c["id"] for c in list_crs(conn, database="a-db")] == ["CR-0003", "CR-0001"]
    assert [c["id"] for c in list_crs(conn, status="rejected", database="a-db")] == ["CR-0001"]
    assert list_crs(conn, status="succeeded") == []


def test_public_cr_matches_contract(conn):
    insert_pending(conn, fields(), now=T0)
    cr = public_cr(get_cr(conn, "CR-0001"))
    Draft202012Validator({"$ref": "#/components/schemas/ChangeRequest", "components": CONTRACT["components"]}
                         ).validate(cr)

import boto3
import pytest
from agent_api.rollback import propose_rollback
from botocore.stub import Stubber
from cr_helpers import NOW, add_cr, resize_fields, restore_fields, snapshot_fields, tags_fields
from dbops_core import audit as audit_repo
from dbops_core import crs
from dbops_core.errors import ApiProblem
from dbops_core.identity import Caller, Role

PRIV = Caller("lakhan", Role.PRIVILEGED)
SAFE = Caller("geeta", Role.SAFE_WRITE)
READ = Caller("amit", Role.READ)


@pytest.fixture(autouse=True)
def aws_env(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")


@pytest.fixture
def aws():
    client = boto3.client("rds", region_name="us-east-1")
    with Stubber(client) as stub:
        yield client, stub


def roll(store, aws, cr_id, caller=PRIV):
    with store.engine.begin() as conn:
        return propose_rollback(conn, cr_id, caller, rds_client_factory=lambda region: aws[0], now=NOW)


def test_rollback_tags_creates_pending_rollback(store, aws):
    cr = add_cr(store.engine, tags_fields(), status="succeeded")
    rb = roll(store, aws, cr["id"], SAFE)
    assert rb["status"] == "pending" and rb["rollback_of"] == cr["id"] and rb["requested_via"] == "approvals"
    assert rb["change_type"] == "modify_tags" and rb["risk_tier"] == "LOW" and rb["requested_by"] == "geeta"
    assert rb["params"] == {"before": {"env": "prod"}, "after": {"env": "dev"}}
    assert rb["diff"] == [{"field": "tag:env", "before": "prod", "after": "dev"}]
    assert rb["summary"] == f"Roll back {cr['id']}: re-apply the previous tags on pg-1"
    assert rb["rollback_plan"] == ["Re-apply the previous tag set"]
    assert rb["maintenance_window"]["required"] is False
    with store.engine.connect() as conn:
        actions = [(r["action"], r["change_request_id"]) for r in audit_repo.query_audit(conn)["items"]]
    assert (("change.proposed", rb["id"])) in actions


def test_rollback_snapshot_requires_executor_tag(store, aws):
    snap = "dbops-pg-1-202611201005"
    cr = add_cr(store.engine, snapshot_fields(), status="succeeded")
    _client, stub = aws
    stub.add_response("describe_db_snapshots", {"DBSnapshots": [
        {"DBSnapshotIdentifier": snap, "TagList": [{"Key": "dbops:created-by", "Value": "someone"}]}]},
        {"DBSnapshotIdentifier": snap})
    with pytest.raises(ApiProblem) as e:
        roll(store, aws, cr["id"])
    assert e.value.status == 409 and e.value.code == "invalid_state"
    assert snap in e.value.message
    with store.engine.connect() as conn:
        assert [c["id"] for c in crs.list_crs(conn)] == [cr["id"]]
    stub.add_response("describe_db_snapshots", {"DBSnapshots": [
        {"DBSnapshotIdentifier": snap, "TagList": [{"Key": "dbops:created-by", "Value": "executor"}]}]},
        {"DBSnapshotIdentifier": snap})
    rb = roll(store, aws, cr["id"])
    assert rb["change_type"] == "delete_snapshot" and rb["risk_tier"] == "LOW"
    assert rb["params"] == {"snapshot_identifier": snap, "snapshot_kind": "instance"}
    assert rb["diff"] == [{"field": "snapshot", "before": snap, "after": None}]
    assert rb["summary"] == f"Roll back {cr['id']}: delete snapshot {snap}"
    stub.assert_no_pending_responses()


def test_rollback_cluster_snapshot_reads_cluster_snapshot_tags(store, aws):
    snap = "dbops-aur-1-202611201005"
    cr = add_cr(store.engine, snapshot_fields("cluster", "aur-1"), status="succeeded")
    _client, stub = aws
    stub.add_response("describe_db_cluster_snapshots", {"DBClusterSnapshots": [
        {"DBClusterSnapshotIdentifier": snap, "TagList": [{"Key": "dbops:created-by", "Value": "executor"}]}]},
        {"DBClusterSnapshotIdentifier": snap})
    rb = roll(store, aws, cr["id"])
    assert rb["params"]["snapshot_kind"] == "cluster"
    stub.assert_no_pending_responses()


def test_rollback_snapshot_gone_or_aws_error(store, aws):
    cr = add_cr(store.engine, snapshot_fields(), status="succeeded")
    _client, stub = aws
    stub.add_response("describe_db_snapshots", {"DBSnapshots": []},
                      {"DBSnapshotIdentifier": "dbops-pg-1-202611201005"})
    with pytest.raises(ApiProblem) as e:
        roll(store, aws, cr["id"])
    assert e.value.status == 409
    stub.add_client_error("describe_db_snapshots", "AccessDenied", "secret detail")
    with pytest.raises(ApiProblem) as e:
        roll(store, aws, cr["id"])
    assert e.value.status == 502 and "secret" not in e.value.message


def test_rollback_resize_reads_live_window(store, aws):
    cr = add_cr(store.engine, resize_fields(), status="succeeded")
    _client, stub = aws
    stub.add_response("describe_db_instances", {"DBInstances": [
        {"DBInstanceIdentifier": "pg-1", "DBInstanceClass": "db.t3.small",
         "PreferredMaintenanceWindow": "fri:10:00-fri:11:00"}]}, {"DBInstanceIdentifier": "pg-1"})
    rb = roll(store, aws, cr["id"])
    assert rb["change_type"] == "modify_instance_class" and rb["risk_tier"] == "HIGH"
    assert rb["params"] == {"from_class": "db.t3.small", "to_class": "db.t3.micro"}
    assert rb["maintenance_window"] == {"required": True, "window": "fri:10:00-fri:11:00", "inside_now": True,
                                        "next_start": "2026-11-27T10:00:00Z"}
    assert rb["summary"] == f"Roll back {cr['id']}: resize pg-1 back to db.t3.micro"
    assert rb["impact"] == cr["impact"]
    assert rb["rollback_plan"][-1] == "Modify back to db.t3.small"
    stub.assert_no_pending_responses()


def test_rollback_resize_keeps_cluster_identifier(store, aws):
    fields = resize_fields()
    fields["params"] = {**fields["params"], "cluster_identifier": "aur-1"}
    cr = add_cr(store.engine, fields, status="succeeded")
    _client, stub = aws
    stub.add_response("describe_db_instances", {"DBInstances": [
        {"DBInstanceIdentifier": "pg-1", "PreferredMaintenanceWindow": "sun:03:00-sun:03:30"}]},
        {"DBInstanceIdentifier": "pg-1"})
    assert roll(store, aws, cr["id"])["params"]["cluster_identifier"] == "aur-1"


def test_rollback_twice_409(store, aws):
    cr = add_cr(store.engine, tags_fields(), status="succeeded")
    roll(store, aws, cr["id"])
    with pytest.raises(ApiProblem) as e:
        roll(store, aws, cr["id"])
    assert e.value.status == 409 and e.value.code == "invalid_state" and "already pending" in e.value.message


@pytest.mark.parametrize("fields,status,text", [
    (tags_fields(), "pending", "expected succeeded"),
    (tags_fields(), "failed", "expected succeeded"),
    (restore_fields(), "succeeded", "have no rollback"),
])
def test_rollback_wrong_state_409(store, aws, fields, status, text):
    cr = add_cr(store.engine, fields, status=status)
    with pytest.raises(ApiProblem) as e:
        roll(store, aws, cr["id"])
    assert e.value.status == 409 and e.value.code == "invalid_state" and text in e.value.message


def test_rollback_unknown_404(store, aws):
    with pytest.raises(ApiProblem) as e:
        roll(store, aws, "CR-9999")
    assert e.value.status == 404


def test_rollback_denied_by_role_is_audited(store, aws):
    cr = add_cr(store.engine, resize_fields(), status="succeeded")
    with store.engine.connect() as conn:
        with pytest.raises(ApiProblem) as e:
            propose_rollback(conn, cr["id"], SAFE, rds_client_factory=lambda region: aws[0], now=NOW)
        assert e.value.status == 403 and e.value.code == "forbidden_role"
        row = audit_repo.query_audit(conn)["items"][0]
        assert (row["action"], row["result"], row["user"], row["change_request_id"]) == (
            "change.rollback_denied", "denied", "geeta", cr["id"])
    tags = add_cr(store.engine, tags_fields(), status="succeeded")
    with store.engine.connect() as conn, pytest.raises(ApiProblem) as e:
        propose_rollback(conn, tags["id"], READ, rds_client_factory=lambda region: aws[0], now=NOW)
    assert e.value.code == "forbidden_role"


def test_rollback_cr_failing_validation_is_422_and_not_inserted(store, aws):
    bad = tags_fields(params={"before": {"env": "dev"}, "after": {"env": "prod", "dbops:managed": "x"}})
    cr = add_cr(store.engine, bad, status="succeeded")
    with pytest.raises(ApiProblem) as e:
        roll(store, aws, cr["id"])
    assert e.value.status == 422
    with store.engine.connect() as conn:
        assert [c["id"] for c in crs.list_crs(conn)] == [cr["id"]]


def test_rollback_route(client, store, contract):
    cr = add_cr(store.engine, tags_fields(), status="succeeded")
    r = client("geeta").post(f"/change-requests/{cr['id']}/rollback")
    assert r.status_code == 201
    contract.check("agent-api", "post", "/change-requests/{id}/rollback", 201, r.json())
    got = client("geeta").get(f"/change-requests/{r.json()['change_request_id']}").json()
    assert got["rollback_of"] == cr["id"]
    again = client("geeta").post(f"/change-requests/{cr['id']}/rollback")
    assert again.status_code == 409 and again.json()["error"]["code"] == "invalid_state"
    assert client("geeta").post("/change-requests/CR-9999/rollback").status_code == 404


def test_rollback_route_denial_persists_audit_row(client, store):
    cr = add_cr(store.engine, resize_fields(), status="succeeded")
    r = client("geeta").post(f"/change-requests/{cr['id']}/rollback")
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden_role"
    rows = client("geeta").get("/audit", params={"user": "geeta"}).json()["items"]
    assert [x["action"] for x in rows if x["change_request_id"] == cr["id"]] == [
        "change.rollback_denied", "change.proposed"]

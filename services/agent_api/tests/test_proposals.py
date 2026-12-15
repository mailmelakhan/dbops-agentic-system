from datetime import UTC, datetime

import boto3
import pytest
from agent_api.proposals import ProposalError, Proposer
from botocore.stub import Stubber
from dbops_core import audit as audit_repo
from dbops_core import crs
from dbops_core.identity import Caller, Role
from dbops_core.scope import ScopedDb, ScopeSet
from dbops_core.validate import restore_identifier
from jsonschema import Draft202012Validator

NOW = datetime(2026, 11, 20, 10, 5, 30, tzinfo=UTC)  # a Friday
PRICES = {"aurora-postgresql": {"us-east-1": {"db.t4g.medium": 0.073}},
          "postgres": {"us-east-1": {"db.t4g.micro": 0.016}}}
ARN = "arn:aws:rds:us-east-1:123:"


def sdb(ident, kind="instance", engine="postgres", cls="db.t3.micro", cluster=None, members=(), tagged=True):
    return ScopedDb("us-east-1", ident, kind, engine, cls, "available", cluster, tuple(members),
                    f"{ARN}{'db' if kind == 'instance' else 'cluster'}:{ident}", tagged)


SCOPE = ScopeSet([
    sdb("pg-1"),
    sdb("aur-1", "cluster", "aurora-postgresql", None, members=[("aur-1-w", True), ("aur-1-r", False)]),
    sdb("aur-1-w", engine="aurora-postgresql", cls="db.r6g.large", cluster="aur-1"),
    sdb("aur-1-r", engine="aurora-postgresql", cls="db.r6g.large", cluster="aur-1"),
    sdb("both"), sdb("both", "cluster", "aurora-postgresql", None),
])


class FakeResolver:
    def current(self):
        return SCOPE


class Rows:
    """The CR rows in Postgres (here sqlite), oldest first: what the old FakeMock called `bodies`."""

    def __init__(self, engine):
        self._engine = engine

    @property
    def bodies(self):
        with self._engine.connect() as conn:
            return list(reversed(crs.list_crs(conn)))


@pytest.fixture(autouse=True)
def aws_env(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")


@pytest.fixture
def aws():
    client = boto3.client("rds", region_name="us-east-1")
    with Stubber(client) as stub:
        yield client, stub


@pytest.fixture
def mock(store):
    return Rows(store.engine)


@pytest.fixture
def proposer(aws, store):
    return Proposer(FakeResolver(), lambda region: aws[0], store.engine, PRICES, clock=lambda: NOW)


PRIV = Caller("lakhan", Role.PRIVILEGED)
SAFE = Caller("geeta", Role.SAFE_WRITE)
READ = Caller("amit", Role.READ)


def test_tags_diff_from_real_tags(proposer, aws, mock):
    aws[1].add_response("list_tags_for_resource",
                        {"TagList": [{"Key": "env", "Value": "prod"}, {"Key": "owner", "Value": "a"}]},
                        {"ResourceName": f"{ARN}db:pg-1"})
    proposer.modify_tags(SAFE, "c1", "pg-1", {"owner": "b", "team": "dba"}, ["env"])
    body = mock.bodies[0]
    assert body["change_type"] == "modify_tags" and body["conversation_id"] == "c1"
    assert body["requested_by"] == "geeta"
    assert [d["field"] for d in body["diff"]] == ["tag:env", "tag:owner", "tag:team"]
    assert body["diff"][1] == {"field": "tag:owner", "before": "a", "after": "b"}
    assert body["params"]["before"] == {"env": "prod", "owner": "a"}
    assert body["params"]["after"] == {"owner": "b", "team": "dba"}
    assert body["rollback_plan"] == ["Re-apply the previous tag set"]
    assert body["maintenance_window"] == {"required": False, "window": None, "inside_now": None,
                                          "next_start": None}
    assert body["database"] == {"identifier": "pg-1", "kind": "instance", "engine": "postgres",
                                "region": "us-east-1"}


@pytest.mark.parametrize("ident,kind", [("pg-1", "instance"), ("aur-1", "cluster")])
def test_snapshot_kind(proposer, mock, ident, kind):
    proposer.create_snapshot(SAFE, None, ident)
    p = mock.bodies[0]["params"]
    assert p["snapshot_kind"] == kind
    assert p["snapshot_identifier"] == f"dbops-{ident}-202611201005"
    assert mock.bodies[0]["database"]["kind"] == kind


def test_resize_cluster_lists_members(proposer, mock):
    with pytest.raises(ProposalError) as e:
        proposer.modify_instance_class(PRIV, None, "aur-1", "db.r6g.xlarge")
    assert "aur-1 is an Aurora cluster; resize one instance:" in str(e.value)
    assert "aur-1-w (writer, db.r6g.large)" in str(e.value)
    assert "aur-1-r (reader, db.r6g.large)" in str(e.value)
    assert mock.bodies == []


def describe_instance(stub, ident, cls, window, cluster=None):
    inst = {"DBInstanceIdentifier": ident, "DBInstanceClass": cls, "PreferredMaintenanceWindow": window}
    stub.add_response("describe_db_instances", {"DBInstances": [inst]},
                      {"DBInstanceIdentifier": ident})


def test_resize_aurora_reader_impact(proposer, aws, mock):
    describe_instance(aws[1], "aur-1-r", "db.r6g.large", "sun:03:00-sun:03:30")
    describe_cluster(aws[1], "aur-1", [("aur-1-w", True), ("aur-1-r", False)])
    proposer.modify_instance_class(PRIV, "c1", "aur-1-r", "db.r6g.xlarge")
    b = mock.bodies[0]
    assert b["params"] == {"from_class": "db.r6g.large", "to_class": "db.r6g.xlarge",
                           "cluster_identifier": "aur-1"}
    assert b["impact"].startswith("Reader instance")
    assert b["maintenance_window"] == {"required": True, "window": "sun:03:00-sun:03:30",
                                       "inside_now": False, "next_start": "2026-11-22T03:00:00Z"}
    assert b["rollback_plan"] == ["Snapshot taken automatically before the change",
                                  "Modify back to db.r6g.large"]
    assert b["database"]["kind"] == "instance"


def test_resize_writer_and_plain_impact(proposer, aws, mock):
    describe_instance(aws[1], "aur-1-w", "db.r6g.large", "sun:03:00-sun:03:30")
    describe_cluster(aws[1], "aur-1", [("aur-1-w", True), ("aur-1-r", False)])
    describe_instance(aws[1], "pg-1", "db.t3.micro", "sun:03:00-sun:03:30")
    proposer.modify_instance_class(PRIV, None, "aur-1-w", "db.r6g.xlarge")
    proposer.modify_instance_class(PRIV, None, "pg-1", "db.t3.small")
    assert mock.bodies[0]["impact"] == "Writer instance: ~1–2 min failover to a reader during the change"
    assert mock.bodies[1]["impact"] == "~5–10 min downtime (Multi-AZ failover)"
    assert "cluster_identifier" not in mock.bodies[1]["params"]


def test_resize_same_class_refused(proposer, aws, mock):
    describe_instance(aws[1], "pg-1", "db.t3.micro", "sun:03:00-sun:03:30")
    with pytest.raises(ProposalError, match="pg-1 is already db.t3.micro"):
        proposer.modify_instance_class(PRIV, None, "pg-1", "db.t3.micro")
    assert mock.bodies == []


SCOPE_TAG = [{"Key": "dbops:managed", "Value": "true"}]
EXECUTOR_TAG = [{"Key": "dbops:created-by", "Value": "executor"}]


def snaps(stub, op, key, rows, params, tag=True):
    """Snapshot rows; by default each carries the scope tag (a restorable source) unless it sets TagList."""
    stub.add_response(op, {key: [{"TagList": SCOPE_TAG, **r} if tag else r for r in rows]}, params)


def orderable(stub, engine, classes):
    stub.add_response("describe_orderable_db_instance_options",
                      {"OrderableDBInstanceOptions": [{"DBInstanceClass": c, "Engine": engine} for c in classes]},
                      {"Engine": engine})


def test_restore_test_aurora(proposer, aws, mock):
    rows = [{"DBClusterSnapshotIdentifier": "old", "SnapshotCreateTime": datetime(2026, 11, 1, tzinfo=UTC),
             "Status": "available"},
            {"DBClusterSnapshotIdentifier": "new", "SnapshotCreateTime": datetime(2026, 11, 18, tzinfo=UTC),
             "Status": "available"}]
    snaps(aws[1], "describe_db_cluster_snapshots", "DBClusterSnapshots", rows, {"DBClusterIdentifier": "aur-1"})
    orderable(aws[1], "aurora-postgresql", ["db.r6g.large", "db.t4g.medium"])
    proposer.restore_test(PRIV, "c1", "aur-1")
    b = mock.bodies[0]
    assert b["database"]["kind"] == "cluster"
    d = {x["field"]: x["after"] for x in b["diff"]}
    assert d["temporary_cluster"] == "restoretest-aur-1-202611201005"
    assert d["temporary_instance"] == "restoretest-aur-1-202611201005"
    assert d["instance_class"] == "db.t4g.medium"
    assert d["source_snapshot"] == "new"
    assert d["estimated_cost_per_hour"] == "≈ $0.07/h (approx.)"


def test_restore_test_plain_instance(proposer, aws, mock):
    snaps(aws[1], "describe_db_snapshots", "DBSnapshots",
          [{"DBSnapshotIdentifier": "s1", "SnapshotCreateTime": NOW, "Status": "available"}],
          {"DBInstanceIdentifier": "pg-1"})
    orderable(aws[1], "postgres", ["db.t4g.micro", "db.t4g.medium"])
    proposer.restore_test(PRIV, None, "pg-1")
    d = {x["field"]: x["after"] for x in mock.bodies[0]["diff"]}
    assert "temporary_cluster" not in d and d["instance_class"] == "db.t4g.micro"
    assert d["estimated_cost_per_hour"] == "≈ $0.02/h (approx.)"


def test_restore_test_no_snapshot(proposer, aws, mock):
    snaps(aws[1], "describe_db_snapshots", "DBSnapshots", [], {"DBInstanceIdentifier": "pg-1"})
    with pytest.raises(ProposalError, match="pg-1 has no snapshot to restore from"):
        proposer.restore_test(PRIV, None, "pg-1")
    assert mock.bodies == []


def test_restore_unknown_price(proposer, aws, mock):
    snaps(aws[1], "describe_db_snapshots", "DBSnapshots",
          [{"DBSnapshotIdentifier": "s1", "SnapshotCreateTime": NOW, "Status": "available"}],
          {"DBInstanceIdentifier": "pg-1"})
    orderable(aws[1], "postgres", ["db.t3.micro"])
    proposer.restore_test(PRIV, None, "pg-1")
    d = {x["field"]: x["after"] for x in mock.bodies[0]["diff"]}
    assert d["estimated_cost_per_hour"] == "cost estimate unavailable"


def test_role_rechecked(proposer, mock):
    with pytest.raises(ProposalError, match=r"Your role \(SAFE-WRITE\) can't propose restore_test"):
        proposer.restore_test(SAFE, None, "pg-1")
    with pytest.raises(ProposalError, match=r"Your role \(READ\) can't propose modify_tags"):
        proposer.modify_tags(READ, None, "pg-1", {"a": "b"}, [])
    assert mock.bodies == []


def test_out_of_scope_refused(proposer, mock):
    for call in (lambda: proposer.create_snapshot(SAFE, None, "nope"),
                 lambda: proposer.modify_instance_class(PRIV, None, "nope", "db.t3.small")):
        with pytest.raises(ProposalError, match="unknown database"):
            call()
    assert mock.bodies == []


def test_ambiguous_id_refused(proposer):
    with pytest.raises(ProposalError, match="both is both an instance and a cluster; say which"):
        proposer.create_snapshot(SAFE, None, "both")


def test_aws_error_becomes_proposal_error(proposer, aws, mock):
    aws[1].add_client_error("list_tags_for_resource", "AccessDenied", "secret detail")
    with pytest.raises(ProposalError) as e:
        proposer.modify_tags(SAFE, None, "pg-1", {"a": "b"}, [])
    assert str(e.value) == "Couldn't read tags for pg-1 from AWS"
    aws[1].add_response("describe_db_snapshots", {"DBSnapshots": [
        {"DBSnapshotIdentifier": "s1", "SnapshotCreateTime": NOW, "Status": "available", "TagList": SCOPE_TAG}]},
        {"DBInstanceIdentifier": "pg-1"})
    aws[1].add_client_error("describe_orderable_db_instance_options", "Throttling", "secret detail")
    with pytest.raises(ProposalError) as e:
        proposer.restore_test(PRIV, None, "pg-1")
    assert str(e.value) == "Couldn't read orderable instance classes for pg-1 from AWS"
    assert "secret" not in str(e.value) and mock.bodies == []


def test_bodies_validate(aws, proposer, contract, store):
    _client, stub = aws
    stub.add_response("list_tags_for_resource", {"TagList": [{"Key": "env", "Value": "prod"}]},
                      {"ResourceName": f"{ARN}db:pg-1"})
    stub.add_response("describe_db_cluster_snapshots", {"DBClusterSnapshots": [
        {"DBClusterSnapshotIdentifier": "n", "SnapshotCreateTime": NOW, "Status": "available",
         "TagList": SCOPE_TAG}]},
        {"DBClusterIdentifier": "aur-1"})
    orderable(stub, "aurora-postgresql", ["db.t4g.medium"])
    describe_instance(stub, "aur-1-r", "db.r6g.large", "sun:03:00-sun:03:30")
    describe_cluster(stub, "aur-1", [("aur-1-w", True), ("aur-1-r", False)])
    made = [proposer.modify_tags(SAFE, "c1", "pg-1", {"team": "dba"}, []),
            proposer.create_snapshot(SAFE, None, "aur-1"),
            proposer.restore_test(PRIV, None, "aur-1"),
            proposer.modify_instance_class(PRIV, None, "aur-1-r", "db.r6g.xlarge")]
    doc = contract.docs["agent-api"]
    for cr in made:
        Draft202012Validator({"$ref": "#/components/schemas/ChangeRequest",
                              "components": doc["components"]}).validate(cr)
        assert cr["status"] == "pending" and cr["id"].startswith("CR-")


def describe_cluster(stub, cluster, members):
    stub.add_response("describe_db_clusters", {"DBClusters": [{"DBClusterIdentifier": cluster, "DBClusterMembers": [
        {"DBInstanceIdentifier": m, "IsClusterWriter": w} for m, w in members]}]}, {"DBClusterIdentifier": cluster})


# Option A: the writer is tagged but its cluster isn't, so changes are refused with the chat wording.
def test_member_only_tagged_writer_refused(aws, store, mock):
    scope = ScopeSet([sdb("aur-2-w", engine="aurora-postgresql", cls="db.r6g.large", cluster="aur-2")])
    resolver = type("R", (), {"current": lambda self: scope})()
    proposer = Proposer(resolver, lambda region: aws[0], store.engine, PRICES, clock=lambda: NOW)
    with pytest.raises(ProposalError) as e:
        proposer.modify_instance_class(PRIV, None, "aur-2-w", "db.r6g.xlarge")
    assert str(e.value) == ("aur-2-w and its cluster aur-2 must both be tagged dbops:managed=true before DB Ops "
                            "can change this instance. Add the tags in AWS, then ask again.")
    assert mock.bodies == []


def test_proposal_inserts_into_postgres_and_audits(proposer, store):
    cr = proposer.create_snapshot(SAFE, "conv-1", "pg-1")
    assert cr["id"] == "CR-0001" and cr["status"] == "pending" and cr["risk_tier"] == "LOW"
    assert cr["requested_via"] == "chat" and cr["conversation_id"] == "conv-1"
    assert [p["state"] for p in cr["progress"]] == ["pending", "pending"]
    with store.engine.connect() as conn:
        assert crs.get_cr(conn, "CR-0001")["summary"] == cr["summary"]
        rows = audit_repo.query_audit(conn)["items"]
    assert [(r["action"], r["user"], r["database"], r["change_request_id"]) for r in rows] == [
        ("change.proposed", "geeta", "pg-1", "CR-0001")]


def test_propose_tags_refuses_scope_tag(proposer, mock):
    with pytest.raises(ProposalError, match="DB Ops can't change the dbops:managed tag"):
        proposer.modify_tags(SAFE, None, "pg-1", {"dbops:managed": "false"}, [])
    with pytest.raises(ProposalError, match="DB Ops can't change the dbops:managed tag"):
        proposer.modify_tags(SAFE, None, "pg-1", {}, ["dbops:managed"])
    assert mock.bodies == []


def test_propose_untagged_member_of_tagged_cluster_refused(aws, store, mock):
    scope = ScopeSet([sdb("aur-4-w", engine="aurora-postgresql", cls="db.r6g.large", cluster="aur-4", tagged=False),
                      sdb("aur-4", "cluster", "aurora-postgresql", None, members=[("aur-4-w", True)])])
    resolver = type("R", (), {"current": lambda self: scope})()
    proposer = Proposer(resolver, lambda region: aws[0], store.engine, PRICES, clock=lambda: NOW)
    with pytest.raises(ProposalError) as e:
        proposer.create_snapshot(SAFE, None, "aur-4-w")
    assert str(e.value).startswith("aur-4-w and its cluster aur-4 must both be tagged dbops:managed=true")
    assert mock.bodies == []


def test_propose_resize_member_of_untagged_cluster_refused_with_message(aws, store, mock):
    scope = ScopeSet([sdb("aur-3-w", engine="aurora-postgresql", cls="db.r6g.large", cluster="aur-3")])
    resolver = type("R", (), {"current": lambda self: scope})()
    proposer = Proposer(resolver, lambda region: aws[0], store.engine, PRICES, clock=lambda: NOW)
    for call in (lambda: proposer.modify_instance_class(PRIV, None, "aur-3-w", "db.r6g.xlarge"),
                 lambda: proposer.create_snapshot(SAFE, None, "aur-3-w"),
                 lambda: proposer.modify_tags(SAFE, None, "aur-3-w", {"a": "b"}, []),
                 lambda: proposer.restore_test(PRIV, None, "aur-3-w")):
        with pytest.raises(ProposalError) as e:
            call()
        assert str(e.value).startswith("aur-3-w and its cluster aur-3 must both be tagged dbops:managed=true")
        assert str(e.value).endswith("Add the tags in AWS, then ask again.")
    assert mock.bodies == []


def test_restore_test_identifier_truncated(aws, store, mock):
    long_id = "a" * 20 + "-" + "b" * 40  # 61 chars
    scope = ScopeSet([sdb(long_id)])
    resolver = type("R", (), {"current": lambda self: scope})()
    proposer = Proposer(resolver, lambda region: aws[0], store.engine, PRICES, clock=lambda: NOW)
    snaps(aws[1], "describe_db_snapshots", "DBSnapshots",
          [{"DBSnapshotIdentifier": "s1", "SnapshotCreateTime": NOW, "Status": "available"}],
          {"DBInstanceIdentifier": long_id})
    orderable(aws[1], "postgres", ["db.t4g.micro"])
    proposer.restore_test(PRIV, None, long_id)
    temp = mock.bodies[0]["params"]["temporary_identifier"]
    assert temp == restore_identifier(long_id, "202611201005") and len(temp) <= 63
    assert temp.startswith("restoretest-") and temp.endswith("-202611201005")
    d = {x["field"]: x["after"] for x in mock.bodies[0]["diff"]}
    assert d["temporary_instance"] == temp


def _snap(ident, day, tags):
    return {"DBSnapshotIdentifier": ident, "SnapshotCreateTime": datetime(2026, 11, day, tzinfo=UTC),
            "Status": "available", "TagList": tags}


def test_restore_picks_latest_restorable_source(proposer, aws, mock):
    """Fix round 1: the executor's policy only restores from snapshots carrying the scope tag, or its own dbops-*
    snapshots, so an untagged newer automated snapshot is skipped."""
    rows = [_snap("dbops-pg-1-202611010000", 1, EXECUTOR_TAG), _snap("tagged", 5, SCOPE_TAG),
            _snap("rds:pg-1-2026-11-19-03-00", 19, []), _snap("not-ours", 18, EXECUTOR_TAG)]
    snaps(aws[1], "describe_db_snapshots", "DBSnapshots", rows, {"DBInstanceIdentifier": "pg-1"}, tag=False)
    orderable(aws[1], "postgres", ["db.t4g.micro"])
    proposer.restore_test(PRIV, None, "pg-1")
    assert mock.bodies[0]["params"]["source_snapshot"] == "tagged"


def test_restore_accepts_executor_snapshot(proposer, aws, mock):
    rows = [_snap("dbops-pg-1-202611010000", 1, EXECUTOR_TAG), _snap("rds:pg-1-2026-11-19-03-00", 19, [])]
    snaps(aws[1], "describe_db_snapshots", "DBSnapshots", rows, {"DBInstanceIdentifier": "pg-1"}, tag=False)
    orderable(aws[1], "postgres", ["db.t4g.micro"])
    proposer.restore_test(PRIV, None, "pg-1")
    assert mock.bodies[0]["params"]["source_snapshot"] == "dbops-pg-1-202611010000"


def test_restore_refuses_when_no_source_is_restorable(proposer, aws, mock):
    rows = [_snap("rds:pg-1-2026-11-19-03-00", 19, []), _snap("not-ours", 18, EXECUTOR_TAG)]
    snaps(aws[1], "describe_db_snapshots", "DBSnapshots", rows, {"DBInstanceIdentifier": "pg-1"}, tag=False)
    with pytest.raises(ProposalError) as e:
        proposer.restore_test(PRIV, None, "pg-1")
    msg = str(e.value)
    assert "pg-1 has no snapshot DB Ops can restore from" in msg
    assert "CopyTagsToSnapshot" in msg and "dbops:managed=true" in msg
    assert mock.bodies == []


def test_restore_refuses_named_untagged_snapshot(proposer, aws, mock):
    rows = [_snap("rds:pg-1-2026-11-19-03-00", 19, []), _snap("tagged", 5, SCOPE_TAG)]
    snaps(aws[1], "describe_db_snapshots", "DBSnapshots", rows, {"DBInstanceIdentifier": "pg-1"}, tag=False)
    with pytest.raises(ProposalError) as e:
        proposer.restore_test(PRIV, None, "pg-1", "rds:pg-1-2026-11-19-03-00")
    msg = str(e.value)
    assert msg.startswith("DB Ops can't restore from snapshot rds:pg-1-2026-11-19-03-00")
    assert "CopyTagsToSnapshot" in msg and "dbops:managed=true" in msg
    assert mock.bodies == []


def test_snapshot_of_aurora_member_refused_names_the_cluster(proposer, mock):
    """I-5: RDS can't snapshot an Aurora member instance; say to snapshot its cluster."""
    with pytest.raises(ProposalError) as e:
        proposer.create_snapshot(SAFE, None, "aur-1-w")
    assert str(e.value) == ("aur-1-w is an instance of Aurora cluster aur-1, and RDS can't snapshot a cluster "
                            "member; snapshot the cluster aur-1 instead")
    assert mock.bodies == []


def test_cluster_snapshot_name_truncated_to_63(aws, store, mock):
    """I-6: cluster snapshot identifiers are at most 63 characters."""
    long = "c" * 50 + "-" + "d" * 12
    scope = ScopeSet([sdb(long, "cluster", "aurora-postgresql", None)])
    resolver = type("R", (), {"current": lambda self: scope})()
    proposer = Proposer(resolver, lambda region: aws[0], store.engine, PRICES, clock=lambda: NOW)
    proposer.create_snapshot(SAFE, None, long)
    name = mock.bodies[0]["params"]["snapshot_identifier"]
    assert len(name) == 63 and name == "dbops-" + "c" * 44 + "-202611201005"
    assert mock.bodies[0]["diff"] == [{"field": "snapshot", "before": None, "after": name}]


@pytest.mark.parametrize("key", ["dbops:restore-test", "dbops:created-by", "dbops:cr"])
def test_propose_tags_refuses_reserved_keys(proposer, mock, key):
    """I-8: tags the executor sets on what it creates can't be changed by a CR."""
    for add, remove in (({key: "x"}, []), ({}, [key])):
        with pytest.raises(ProposalError, match=f"DB Ops can't change the {key} tag: it's reserved for DB Ops"):
            proposer.modify_tags(SAFE, None, "pg-1", add, remove)
    assert mock.bodies == []


# --------------------------------------------------------------------------- reboot_instance


def describe_for_reboot(stub, ident, *, status="available", multi_az=False, cluster=None, groups=(("pg-params", "in-sync"),)):
    inst = {"DBInstanceIdentifier": ident, "DBInstanceStatus": status, "MultiAZ": multi_az,
            "PreferredMaintenanceWindow": "sun:03:00-sun:03:30",
            "DBParameterGroups": [{"DBParameterGroupName": n, "ParameterApplyStatus": s} for n, s in groups]}
    if cluster:
        inst["DBClusterIdentifier"] = cluster
    stub.add_response("describe_db_instances", {"DBInstances": [inst]}, {"DBInstanceIdentifier": ident})


def test_reboot_plain_instance(proposer, aws, mock):
    describe_for_reboot(aws[1], "pg-1")
    proposer.reboot_instance(PRIV, "c1", "pg-1")
    b = mock.bodies[0]
    assert b["change_type"] == "reboot_instance" and b["risk_tier"] == "HIGH"
    assert b["params"] == {"force_failover": False}
    assert b["diff"] == [{"field": "reboot", "before": None, "after": "restart"}]
    assert b["impact"] == "~1–5 min downtime while it restarts"
    assert b["rollback_plan"] == ["None: a restart can't be undone"]
    assert b["maintenance_window"] == {"required": True, "window": "sun:03:00-sun:03:30",
                                       "inside_now": False, "next_start": "2026-11-22T03:00:00Z"}
    assert b["summary"] == "Restart pg-1"


def test_reboot_multi_az_with_and_without_failover(proposer, aws, mock):
    describe_for_reboot(aws[1], "pg-1", multi_az=True)
    describe_for_reboot(aws[1], "pg-1", multi_az=True)
    proposer.reboot_instance(PRIV, None, "pg-1", force_failover=True)
    proposer.reboot_instance(PRIV, None, "pg-1")
    with_failover, plain = mock.bodies
    assert with_failover["impact"] == "~1–2 min while it fails over to the standby"
    assert with_failover["diff"][0]["after"] == "restart with failover"
    assert with_failover["summary"] == "Restart pg-1 with failover to its standby"
    assert plain["impact"] == "~1–5 min downtime while it restarts (no failover)"


def test_reboot_aurora_writer_and_reader(proposer, aws, mock):
    describe_for_reboot(aws[1], "aur-1-w", cluster="aur-1")
    describe_cluster(aws[1], "aur-1", [("aur-1-w", True), ("aur-1-r", False)])
    describe_for_reboot(aws[1], "aur-1-r", cluster="aur-1")
    describe_cluster(aws[1], "aur-1", [("aur-1-w", True), ("aur-1-r", False)])
    proposer.reboot_instance(PRIV, None, "aur-1-w")
    proposer.reboot_instance(PRIV, None, "aur-1-r")
    assert mock.bodies[0]["impact"] == ("Writer instance: writes pause for about a minute while it restarts; "
                                        "its readers may restart too")
    assert mock.bodies[1]["impact"] == "Reader instance: reads on this instance pause while it restarts"


def test_reboot_mentions_pending_parameter_changes(proposer, aws, mock):
    describe_for_reboot(aws[1], "pg-1", groups=(("pg-params", "pending-reboot"),))
    proposer.reboot_instance(PRIV, None, "pg-1")
    assert mock.bodies[0]["impact"] == ("~1–5 min downtime while it restarts; also applies pending parameter "
                                        "changes in pg-params")


def test_reboot_cluster_lists_members(proposer, mock):
    with pytest.raises(ProposalError) as e:
        proposer.reboot_instance(PRIV, None, "aur-1")
    assert "aur-1 is an Aurora cluster; restart one instance:" in str(e.value)
    assert "aur-1-w (writer" in str(e.value) and "aur-1-r (reader" in str(e.value)
    assert mock.bodies == []


def test_reboot_refused_unless_available(proposer, aws, mock):
    describe_for_reboot(aws[1], "pg-1", status="modifying")
    with pytest.raises(ProposalError, match="pg-1 is modifying; it can be restarted once it's available"):
        proposer.reboot_instance(PRIV, None, "pg-1")
    assert mock.bodies == []


def test_reboot_failover_needs_non_aurora_multi_az(proposer, aws, mock):
    describe_for_reboot(aws[1], "pg-1", multi_az=False)
    with pytest.raises(ProposalError, match="pg-1 isn't Multi-AZ, so it has no standby to fail over to"):
        proposer.reboot_instance(PRIV, None, "pg-1", force_failover=True)
    describe_for_reboot(aws[1], "aur-1-r", cluster="aur-1")
    with pytest.raises(ProposalError, match="Aurora instances can't restart with failover"):
        proposer.reboot_instance(PRIV, None, "aur-1-r", force_failover=True)
    assert mock.bodies == []


@pytest.mark.parametrize("caller", [READ, SAFE])
def test_reboot_needs_privileged(proposer, mock, caller):
    with pytest.raises(ProposalError, match=f"Your role \\({caller.role.value}\\) can't propose reboot_instance"):
        proposer.reboot_instance(caller, None, "pg-1")
    assert mock.bodies == []

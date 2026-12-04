import pytest
from botocore.exceptions import ClientError
from dbops_core_testing.fakes_rds import FakeRds


def test_snapshot_lifecycle_and_calls():
    rds = FakeRds()
    rds.add_instance("pg-1", tags={"dbops:demo": "true"})
    rds.create_db_snapshot(DBInstanceIdentifier="pg-1", DBSnapshotIdentifier="s1")
    snap = rds.describe_db_snapshots(DBSnapshotIdentifier="s1")["DBSnapshots"][0]
    assert snap["Status"] == "creating"
    rds.advance()
    assert rds.describe_db_snapshots(DBSnapshotIdentifier="s1")["DBSnapshots"][0]["Status"] == "available"
    rds.delete_db_snapshot(DBSnapshotIdentifier="s1")
    rds.advance()
    assert rds.describe_db_snapshots()["DBSnapshots"] == []
    assert rds.calls[0] == ("create_db_snapshot", {"DBInstanceIdentifier": "pg-1", "DBSnapshotIdentifier": "s1"})


def test_fail_next_raises_once_with_code():
    rds = FakeRds()
    rds.fail_next("describe_db_instances", "Throttling")
    with pytest.raises(ClientError) as e:
        rds.describe_db_instances()
    assert e.value.response["Error"]["Code"] == "Throttling"
    assert rds.describe_db_instances() == {"DBInstances": []}
    assert [c[0] for c in rds.calls] == ["describe_db_instances"] * 2


def test_restore_instance_creating_then_available_and_paginator():
    rds = FakeRds()
    rds.add_instance("pg-1")
    rds.create_db_snapshot(DBInstanceIdentifier="pg-1", DBSnapshotIdentifier="s1")
    rds.advance()
    rds.restore_db_instance_from_db_snapshot(DBInstanceIdentifier="pg-r", DBSnapshotIdentifier="s1",
                                             Tags=[{"Key": "k", "Value": "v"}])
    pages = list(rds.get_paginator("describe_db_instances").paginate())
    by_id = {i["DBInstanceIdentifier"]: i for p in pages for i in p["DBInstances"]}
    assert by_id["pg-r"]["DBInstanceStatus"] == "creating"
    assert by_id["pg-r"]["TagList"] == [{"Key": "k", "Value": "v"}]
    rds.advance()
    assert rds.describe_db_instances(DBInstanceIdentifier="pg-r")["DBInstances"][0]["DBInstanceStatus"] == "available"


def test_tags_modify_and_cluster_members():
    rds = FakeRds()
    rds.add_cluster("c1", tags={"a": "1"})
    rds.create_db_instance(DBInstanceIdentifier="c1-a", DBInstanceClass="db.t4g.medium", Engine="aurora-postgresql",
                           DBClusterIdentifier="c1")
    assert rds.describe_db_clusters()["DBClusters"][0]["DBClusterMembers"] == [
        {"DBInstanceIdentifier": "c1-a", "IsClusterWriter": True}]
    arn = rds.describe_db_clusters()["DBClusters"][0]["DBClusterArn"]
    rds.add_tags_to_resource(ResourceName=arn, Tags=[{"Key": "b", "Value": "2"}])
    rds.remove_tags_from_resource(ResourceName=arn, TagKeys=["a"])
    assert rds.list_tags_for_resource(ResourceName=arn)["TagList"] == [{"Key": "b", "Value": "2"}]
    rds.advance()
    rds.modify_db_instance(DBInstanceIdentifier="c1-a", DBInstanceClass="db.r6g.large", ApplyImmediately=True)
    rds.advance()
    assert rds.describe_db_instances()["DBInstances"][0]["DBInstanceClass"] == "db.r6g.large"
    assert rds.describe_orderable_db_instance_options(Engine="postgres", DBInstanceClass="db.t3.micro")[
        "OrderableDBInstanceOptions"]


def _inst(rds, ident="pg-1"):
    return rds.describe_db_instances(DBInstanceIdentifier=ident)["DBInstances"][0]


def test_next_window_modify_stays_pending_across_advance():
    rds = FakeRds()
    rds.add_instance("pg-1", instance_class="db.t4g.micro")
    rds.modify_db_instance(DBInstanceIdentifier="pg-1", DBInstanceClass="db.t4g.small", ApplyImmediately=False)
    for _ in range(2):
        rds.advance()
        i = _inst(rds)
        assert i["DBInstanceStatus"] == "available"
        assert i["DBInstanceClass"] == "db.t4g.micro"
        assert i["PendingModifiedValues"] == {"DBInstanceClass": "db.t4g.small"}


def test_apply_pending_applies_it():
    rds = FakeRds()
    rds.add_instance("pg-1")
    rds.modify_db_instance(DBInstanceIdentifier="pg-1", DBInstanceClass="db.t4g.small", ApplyImmediately=False)
    rds.apply_pending("pg-1")
    i = _inst(rds)
    assert i["DBInstanceClass"] == "db.t4g.small"
    assert i["PendingModifiedValues"] == {}


def test_resubmitting_current_class_clears_pending():
    rds = FakeRds()
    rds.add_instance("pg-1", instance_class="db.t4g.micro")
    rds.modify_db_instance(DBInstanceIdentifier="pg-1", DBInstanceClass="db.t4g.small", ApplyImmediately=False)
    rds.modify_db_instance(DBInstanceIdentifier="pg-1", DBInstanceClass="db.t4g.micro", ApplyImmediately=False)
    assert _inst(rds)["PendingModifiedValues"] == {}
    assert _inst(rds)["DBInstanceStatus"] == "available"


def test_apply_immediately_also_applies_pending():
    rds = FakeRds()
    rds.add_instance("pg-1", instance_class="db.t4g.micro")
    rds.modify_db_instance(DBInstanceIdentifier="pg-1", DBInstanceClass="db.t4g.small", ApplyImmediately=False)
    rds.modify_db_instance(DBInstanceIdentifier="pg-1", PreferredMaintenanceWindow="mon:01:00-mon:01:30",
                           ApplyImmediately=True)
    assert _inst(rds)["DBInstanceStatus"] == "modifying"
    rds.advance()
    i = _inst(rds)
    assert (i["DBInstanceStatus"], i["DBInstanceClass"], i["PendingModifiedValues"]) == (
        "available", "db.t4g.small", {})

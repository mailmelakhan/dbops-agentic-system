import pytest
from botocore.exceptions import ClientError
from dbops_core_testing.fakes_rds import FakeRds


def test_snapshot_lifecycle_and_calls():
    rds = FakeRds()
    rds.add_instance("pg-1", tags={"dbops:managed": "true"})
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


def test_instances_and_clusters_carry_network_settings():
    rds = FakeRds()
    inst = rds.add_instance("pg-1", subnet_group="subnets-a", security_groups=["sg-1", "sg-2"])
    view = rds.describe_db_instances(DBInstanceIdentifier="pg-1")["DBInstances"][0]
    assert view["DBSubnetGroup"] == {"DBSubnetGroupName": "subnets-a"}
    assert [g["VpcSecurityGroupId"] for g in view["VpcSecurityGroups"]] == ["sg-1", "sg-2"]
    assert inst["PubliclyAccessible"] is False
    cl = rds.add_cluster("aurora-1", subnet_group="subnets-b", security_groups=["sg-3"])
    assert cl["DBSubnetGroup"] == "subnets-b"  # a plain name on clusters (spike 3)
    assert [g["VpcSecurityGroupId"] for g in cl["VpcSecurityGroups"]] == ["sg-3"]
    assert cl["EngineVersion"] == "16.4"


def test_add_snapshot_and_restore_records_request_settings():
    rds = FakeRds()
    rds.add_instance("pg-1")
    snap = rds.add_snapshot("s1", "pg-1")
    assert snap["Status"] == "available" and snap["Engine"] == "postgres"
    rds.restore_db_instance_from_db_snapshot(
        DBInstanceIdentifier="pg-r", DBSnapshotIdentifier="s1", DBInstanceClass="db.t4g.small",
        DBSubnetGroupName="subnets-a", VpcSecurityGroupIds=["sg-9"], PubliclyAccessible=False, MultiAZ=False,
        DeletionProtection=False)
    inst = rds.instances["pg-r"]
    assert inst["DBSubnetGroup"] == {"DBSubnetGroupName": "subnets-a"}
    assert [g["VpcSecurityGroupId"] for g in inst["VpcSecurityGroups"]] == ["sg-9"]
    assert (inst["PubliclyAccessible"], inst["MultiAZ"], inst["DeletionProtection"]) == (False, False, False)
    assert inst["DBInstanceClass"] == "db.t4g.small"


def test_cluster_restore_needs_engine_and_member_needs_cluster():
    from botocore.exceptions import ParamValidationError

    rds = FakeRds()
    rds.add_cluster("aurora-1")
    rds.add_snapshot("cs1", "aurora-1", kind="cluster")
    with pytest.raises(ParamValidationError):
        rds.restore_db_cluster_from_snapshot(DBClusterIdentifier="r1", SnapshotIdentifier="cs1")
    rds.restore_db_cluster_from_snapshot(DBClusterIdentifier="r1", SnapshotIdentifier="cs1",
                                         Engine="aurora-postgresql", DBSubnetGroupName="subnets-b",
                                         VpcSecurityGroupIds=["sg-3"])
    assert rds.clusters["r1"]["DBSubnetGroup"] == "subnets-b"
    with pytest.raises(ClientError) as e:
        rds.create_db_instance(DBInstanceIdentifier="m1", DBClusterIdentifier="nope", DBInstanceClass="db.t4g.medium",
                               Engine="aurora-postgresql")
    assert e.value.response["Error"]["Code"] == "DBClusterNotFoundFault"


def test_delete_cluster_refused_while_it_has_members():
    rds = FakeRds()
    rds.add_cluster("aurora-1")
    rds.add_instance("aurora-1-a", engine="aurora-postgresql", cluster="aurora-1")
    with pytest.raises(ClientError) as e:
        rds.delete_db_cluster(DBClusterIdentifier="aurora-1", SkipFinalSnapshot=True)
    assert e.value.response["Error"]["Code"] == "InvalidDBClusterStateFault"
    rds.delete_db_instance(DBInstanceIdentifier="aurora-1-a", SkipFinalSnapshot=True)
    rds.advance()
    rds.delete_db_cluster(DBClusterIdentifier="aurora-1", SkipFinalSnapshot=True)
    rds.advance()
    assert rds.clusters == {}


def test_describe_events_honours_start_time():
    from datetime import UTC, datetime

    rds = FakeRds()
    rds.add_event("pg-1", "db-instance", "old", ["failure"], date=datetime(2026, 1, 1, tzinfo=UTC))
    rds.add_event("pg-1", "db-instance", "new", ["availability"], date=datetime(2026, 2, 1, tzinfo=UTC))
    found = rds.describe_events(SourceType="db-instance", SourceIdentifier="pg-1",
                                StartTime=datetime(2026, 1, 15, tzinfo=UTC))["Events"]
    assert [e["Message"] for e in found] == ["new"]


def test_deleting_a_creating_resource_is_refused():
    rds = FakeRds()
    rds.add_instance("pg-1", status="creating")
    rds.add_cluster("c-1", status="creating")
    with pytest.raises(ClientError) as e:
        rds.delete_db_instance(DBInstanceIdentifier="pg-1", SkipFinalSnapshot=True)
    assert e.value.response["Error"]["Code"] == "InvalidDBInstanceState"
    with pytest.raises(ClientError) as e:
        rds.delete_db_cluster(DBClusterIdentifier="c-1", SkipFinalSnapshot=True)
    assert e.value.response["Error"]["Code"] == "InvalidDBClusterStateFault"
    rds.advance()
    rds.delete_db_instance(DBInstanceIdentifier="pg-1", SkipFinalSnapshot=True)
    rds.delete_db_cluster(DBClusterIdentifier="c-1", SkipFinalSnapshot=True)

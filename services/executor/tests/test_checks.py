from datetime import UTC, datetime

import pytest
from botocore.exceptions import NoCredentialsError
from dbops_core.errors import ApiProblem
from dbops_core.scope import ScopeResolver
from dbops_core_testing.fakes_rds import FakeRds
from executor.aws import RdsView
from executor.checks import check_drift, check_restore_source, check_scope, check_shape, live_window
from executor.settings import load_settings

KEY, VAL = "dbops:managed", "true"
REGION = "us-east-1"


@pytest.fixture
def fake():
    return FakeRds()


@pytest.fixture
def view(fake):
    return RdsView(lambda region: fake)


@pytest.fixture
def cfg():
    return load_settings({"DBOPS_AWS_REGIONS": "us-east-1"})  # the fakes' region, not the default


def cr_of(change_type, params, diff=(), identifier="db1", kind="instance"):
    tier = {"modify_tags": "LOW", "create_snapshot": "LOW", "delete_snapshot": "LOW",
            "restore_test": "MEDIUM", "modify_instance_class": "HIGH"}[change_type]
    return {"change_type": change_type, "risk_tier": tier, "params": params, "diff": list(diff),
            "database": {"identifier": identifier, "kind": kind, "engine": "postgres", "region": REGION}}


def drift_code(cr, view):
    with pytest.raises(ApiProblem) as exc:
        check_drift(cr, view)
    assert exc.value.status == 409 and exc.value.code == "drifted"
    return exc.value.message


def tags_cr(before_val="a"):
    return cr_of("modify_tags", {"before": {"owner": before_val}, "after": {"owner": "b"}},
                 [{"field": "tag:owner", "before": before_val, "after": "b"}])


def test_drift_tags_only_diff_keys_compared(fake, view):
    fake.add_instance("db1", tags={KEY: VAL, "owner": "a", "unrelated": "whatever"})
    check_drift(tags_cr("a"), view)
    fake.tags[fake.instances["db1"]["DBInstanceArn"]]["owner"] = "someone"
    assert "owner" in drift_code(tags_cr("a"), view)


def test_drift_snapshot_target_exists_drifted(fake, view):
    fake.add_instance("db1")
    cr = cr_of("create_snapshot", {"snapshot_identifier": "snap-1", "snapshot_kind": "instance"})
    check_drift(cr, view)
    fake.create_db_snapshot(DBInstanceIdentifier="db1", DBSnapshotIdentifier="snap-1")
    assert "snap-1" in drift_code(cr, view)


def test_drift_create_snapshot_source_not_available(fake, view):
    fake.add_instance("db1", status="modifying")
    cr = cr_of("create_snapshot", {"snapshot_identifier": "snap-1", "snapshot_kind": "instance"})
    assert "modifying" in drift_code(cr, view)


def test_drift_delete_snapshot_requires_executor_tag(fake, view):
    fake.add_instance("db1")
    fake.create_db_snapshot(DBInstanceIdentifier="db1", DBSnapshotIdentifier="mine",
                            Tags=[{"Key": "dbops:created-by", "Value": "executor"}])
    fake.create_db_snapshot(DBInstanceIdentifier="db1", DBSnapshotIdentifier="theirs")
    fake.advance()
    check_drift(cr_of("delete_snapshot", {"snapshot_identifier": "mine"}), view)
    assert "dbops:created-by" in drift_code(cr_of("delete_snapshot", {"snapshot_identifier": "theirs"}), view)
    assert "no longer exists" in drift_code(cr_of("delete_snapshot", {"snapshot_identifier": "gone"}), view)


def restore_cr():
    return cr_of("restore_test", {"source_snapshot": "snap-1", "temporary_identifier": "restoretest-db1-202612031000",
                                  "instance_class": "db.t4g.micro"})


def test_drift_restore_source_snapshot_missing(fake, view):
    fake.add_instance("db1")
    assert "snap-1" in drift_code(restore_cr(), view)
    fake.create_db_snapshot(DBInstanceIdentifier="db1", DBSnapshotIdentifier="snap-1")
    assert "available" in drift_code(restore_cr(), view)  # still creating
    fake.advance()
    check_drift(restore_cr(), view)
    fake.add_instance("restoretest-db1-202612031000")
    assert "already exists" in drift_code(restore_cr(), view)


def resize_cr(to_class="db.t4g.small"):
    return cr_of("modify_instance_class", {"from_class": "db.t4g.micro", "to_class": to_class},
                 [{"field": "instance_class", "before": "db.t4g.micro", "after": to_class}])


def test_drift_resize_ok_then_class_status_pending(fake, view):
    fake.add_instance("db1")
    check_drift(resize_cr(), view)
    fake.instances["db1"]["DBInstanceClass"] = "db.t4g.medium"
    assert "db.t4g.medium" in drift_code(resize_cr(), view)
    fake.instances["db1"]["DBInstanceClass"] = "db.t4g.micro"
    fake.instances["db1"]["DBInstanceStatus"] = "modifying"
    assert "modifying" in drift_code(resize_cr(), view)


def test_drift_resize_pending_modifications_drifted(fake, view):
    fake.add_instance("db1")
    fake.modify_db_instance(DBInstanceIdentifier="db1", DBInstanceClass="db.t3.micro")  # pending, not applied
    assert "pending" in drift_code(resize_cr(), view)


def test_drift_resize_class_not_orderable(fake, view):
    fake.add_instance("db1")
    assert "db.nope.huge" in drift_code(resize_cr("db.nope.huge"), view)


def test_scope_member_of_untagged_cluster_out_of_scope_message(fake, cfg):
    fake.add_cluster("prod-aurora")  # cluster not tagged
    fake.add_instance("member1", engine="aurora-postgresql", cluster="prod-aurora", tags={KEY: VAL})
    scope = ScopeResolver(lambda r: fake, [REGION], KEY, VAL).current()
    with pytest.raises(ApiProblem) as exc:
        check_scope(cr_of("modify_tags", {}, identifier="member1"), scope, cfg)
    assert exc.value.status == 409 and exc.value.code == "out_of_scope"
    assert exc.value.message == (
        "member1 and its cluster prod-aurora must both be tagged dbops:managed=true before DB Ops can change "
        "this instance. Add the tags in AWS, then approve again.")


def test_scope_untagged_member_of_tagged_cluster_out_of_scope_message(fake, cfg):
    fake.add_cluster("prod-aurora", tags={KEY: VAL})
    fake.add_instance("member1", engine="aurora-postgresql", cluster="prod-aurora")  # member not tagged
    scope = ScopeResolver(lambda r: fake, [REGION], KEY, VAL).current()
    with pytest.raises(ApiProblem) as exc:
        check_scope(cr_of("modify_tags", {}, identifier="member1"), scope, cfg)
    assert exc.value.status == 409 and exc.value.code == "out_of_scope"
    assert exc.value.message.startswith("member1 and its cluster prod-aurora must both be tagged")


def test_scope_ok_and_unknown(fake, cfg):
    fake.add_instance("db1", tags={KEY: VAL})
    scope = ScopeResolver(lambda r: fake, [REGION], KEY, VAL).current()
    check_scope(cr_of("modify_tags", {}), scope, cfg)
    with pytest.raises(ApiProblem) as exc:
        check_scope(cr_of("modify_tags", {}, identifier="other"), scope, cfg)
    assert exc.value.code == "out_of_scope"


@pytest.mark.parametrize("mutate", [
    lambda cr: cr["params"].update(before={"owner": "a" * 300}),
    lambda cr: cr["database"].update(identifier="x; drop"),
    lambda cr: cr["database"].update(region="eu-west-9"),
    lambda cr: cr.update(change_type=[]),
    lambda cr: cr.update(diff=[]),
])
def test_shape_hostile_params_invalid_request(fake, view, cfg, mutate):
    cr = tags_cr()
    mutate(cr)
    with pytest.raises(ApiProblem) as exc:
        check_shape(cr, cfg)
    assert exc.value.status == 409 and exc.value.code == "invalid_request"
    assert ": " in exc.value.message
    writes = [op for op, _ in fake.calls if not op.startswith(("describe_", "list_"))]
    assert writes == []


def test_shape_ok(cfg):
    check_shape(tags_cr(), cfg)


def test_aws_read_failure_502(fake, view):
    fake.add_instance("db1", tags={"owner": "a"})
    fake.fail_next("describe_db_instances", "ThrottlingException")
    with pytest.raises(ApiProblem) as exc:
        check_drift(tags_cr(), view)
    assert exc.value.status == 502 and exc.value.code == "aws_unavailable"
    assert exc.value.message.endswith("; nothing was changed")
    fake.fail_next("list_tags_for_resource", "AccessDenied")
    with pytest.raises(ApiProblem) as exc:
        check_drift(tags_cr(), view)
    assert exc.value.code == "aws_unavailable"


def test_live_window_uses_aws_value_not_cr_value(fake, view):
    fake.add_instance("db1", window="mon:10:00-mon:11:00")
    cr = cr_of("modify_instance_class", {"from_class": "db.t4g.micro", "to_class": "db.t4g.small"})
    cr["maintenance_window"] = "sun:03:00-sun:03:30"  # stale copy that must be ignored
    monday = datetime(2026, 12, 7, 10, 30, tzinfo=UTC)  # a Monday
    inside, nxt = live_window(cr, view, monday)
    assert inside is True
    inside, nxt = live_window(cr, view, datetime(2026, 12, 7, 12, 0, tzinfo=UTC))
    assert inside is False and nxt == "2026-12-14T10:00:00Z"


# --- fix round 1 -----------------------------------------------------------------------------------

def test_drift_reads_database_kind_namespace_not_params(fake, view):
    """An instance and a cluster sharing a name: the drift read follows database.kind."""
    fake.add_instance("db1", tags={KEY: VAL})
    cr = cr_of("create_snapshot", {"snapshot_identifier": "snap-1", "snapshot_kind": "cluster"}, kind="instance")
    check_drift(cr, view)  # no cluster db1 exists; the instance is what is read
    assert [op for op, _ in fake.calls if op == "describe_db_clusters"] == []


def test_drift_delete_snapshot_not_available(fake, view):
    fake.add_instance("db1")
    fake.create_db_snapshot(DBInstanceIdentifier="db1", DBSnapshotIdentifier="mine",
                            Tags=[{"Key": "dbops:created-by", "Value": "executor"}])  # still creating
    assert "creating" in drift_code(cr_of("delete_snapshot", {"snapshot_identifier": "mine"}), view)


def test_drift_tag_before_none_but_key_now_present(fake, view):
    fake.add_instance("db1", tags={"owner": "someone"})
    cr = cr_of("modify_tags", {"before": {}, "after": {"owner": "b"}},
               [{"field": "tag:owner", "before": None, "after": "b"}])
    assert "owner" in drift_code(cr, view)
    fake.tags[fake.instances["db1"]["DBInstanceArn"]].clear()
    check_drift(cr, view)


@pytest.mark.parametrize("window", [None, "garbage", ""])
def test_live_window_missing_or_unparseable_502(fake, view, window):
    fake.add_instance("db1")
    if window is None:
        del fake.instances["db1"]["PreferredMaintenanceWindow"]
    else:
        fake.instances["db1"]["PreferredMaintenanceWindow"] = window
    cr = cr_of("modify_instance_class", {"from_class": "db.t4g.micro", "to_class": "db.t4g.small"})
    with pytest.raises(ApiProblem) as exc:
        live_window(cr, view, datetime(2026, 12, 7, 10, 30, tzinfo=UTC))
    assert exc.value.status == 502 and exc.value.code == "aws_unavailable"


def test_live_window_database_gone_is_drifted(fake, view):
    cr = cr_of("modify_instance_class", {"from_class": "db.t4g.micro", "to_class": "db.t4g.small"})
    with pytest.raises(ApiProblem) as exc:
        live_window(cr, view, datetime(2026, 12, 7, 10, 30, tzinfo=UTC))
    assert exc.value.code == "drifted"


def test_drift_cluster_create_snapshot(fake, view):
    cr = cr_of("create_snapshot", {"snapshot_identifier": "csnap", "snapshot_kind": "cluster"},
               identifier="cl1", kind="cluster")
    assert "no longer exists" in drift_code(cr, view)
    fake.add_cluster("cl1", status="modifying")
    assert "modifying" in drift_code(cr, view)
    fake.clusters["cl1"]["Status"] = "available"
    check_drift(cr, view)
    fake.create_db_cluster_snapshot(DBClusterIdentifier="cl1", DBClusterSnapshotIdentifier="csnap")
    assert "csnap" in drift_code(cr, view)


def test_drift_tags_on_cluster(fake, view):
    fake.add_cluster("cl1", tags={KEY: VAL, "owner": "a"})
    cr = cr_of("modify_tags", {"before": {"owner": "a"}, "after": {"owner": "b"}},
               [{"field": "tag:owner", "before": "a", "after": "b"}], identifier="cl1", kind="cluster")
    check_drift(cr, view)
    fake.tags[fake.clusters["cl1"]["DBClusterArn"]]["owner"] = "x"
    assert "owner" in drift_code(cr, view)
    assert [op for op, _ in fake.calls if op == "describe_db_instances"] == []


def test_drift_cluster_restore_source_and_temp_id(fake, view):
    fake.add_cluster("cl1")
    cr = cr_of("restore_test", {"source_snapshot": "csnap", "temporary_identifier": "restoretest-cl1-202612031000",
                                "instance_class": "db.t4g.micro"}, identifier="cl1", kind="cluster")
    assert "csnap" in drift_code(cr, view)
    fake.create_db_cluster_snapshot(DBClusterIdentifier="cl1", DBClusterSnapshotIdentifier="csnap")
    assert "available" in drift_code(cr, view)
    fake.advance()
    check_drift(cr, view)
    fake.add_cluster("restoretest-cl1-202612031000")
    assert "already exists" in drift_code(cr, view)
    # an instance with that name must not count for a cluster restore
    fake.clusters.pop("restoretest-cl1-202612031000")
    fake.add_instance("restoretest-cl1-202612031000")
    check_drift(cr, view)


def test_drift_resize_pending_key_missing_fails_closed(fake):
    fake.add_instance("db1")
    real = RdsView(lambda region: fake)

    class NoPending(RdsView):
        def instance(self, region, identifier):
            inst = real.instance(region, identifier)
            inst.pop("PendingModifiedValues", None)
            return inst

    assert "pending" in drift_code(resize_cr(), NoPending(lambda region: fake))


@pytest.mark.parametrize("name,tags,ok", [
    ("snap-1", {KEY: VAL}, True),
    ("dbops-db1-202611201005", {"dbops:created-by": "executor"}, True),
    ("snap-1", {"dbops:created-by": "executor"}, False),  # not a dbops-* name: the policy can't restore it
    ("snap-1", {}, False),
    ("snap-1", {KEY: "false"}, False),
])
def test_restore_source_must_be_restorable_by_the_policy(fake, view, cfg, name, tags, ok):
    """Fix round 1: IAM only restores from snapshots carrying the scope tag or the executor's own dbops-* ones."""
    fake.add_instance("db1", tags={KEY: VAL})
    fake.add_snapshot(name, "db1", tags=tags)
    cr = restore_cr()
    cr["params"]["source_snapshot"] = name
    if ok:
        check_restore_source(cr, view, cfg)
        return
    with pytest.raises(ApiProblem) as exc:
        check_restore_source(cr, view, cfg)
    assert exc.value.status == 409 and exc.value.code == "out_of_scope"
    assert exc.value.message.startswith(f"DB Ops can't restore from snapshot {name}")
    assert "CopyTagsToSnapshot" in exc.value.message and f"{KEY}={VAL}" in exc.value.message


def test_restore_source_check_ignores_other_change_types(fake, view, cfg):
    check_restore_source(tags_cr(), view, cfg)  # no AWS read at all
    assert fake.calls == []


def invalid_code(cr, view):
    with pytest.raises(ApiProblem) as exc:
        check_drift(cr, view)
    assert exc.value.status == 409 and exc.value.code == "invalid_request"
    return exc.value.message


def test_drift_create_snapshot_of_aurora_member_refused(fake, view):
    """I-5: RDS refuses CreateDBSnapshot on an Aurora member; refuse before approval, naming the cluster."""
    fake.add_cluster("aur")
    fake.add_instance("aur-1", engine="aurora-postgresql", cluster="aur")
    cr = cr_of("create_snapshot", {"snapshot_identifier": "dbops-aur-1-202612031000", "snapshot_kind": "instance"},
               identifier="aur-1")
    assert invalid_code(cr, view) == ("aur-1 is an instance of Aurora cluster aur, and RDS can't snapshot a "
                                      "cluster member; snapshot the cluster aur instead")


def test_drift_restore_source_must_belong_to_the_database(fake, view):
    """I-7: the source snapshot is the CR database's own (the approver approves restoring *this* database)."""
    fake.add_instance("db1")
    fake.add_instance("other")
    fake.add_snapshot("snap-1", "other")
    assert invalid_code(restore_cr(), view) == "source snapshot snap-1 was taken from other, not db1"
    fake.snapshots.pop("snap-1")
    fake.add_snapshot("snap-1", "db1")
    check_drift(restore_cr(), view)


def test_drift_cluster_restore_source_must_belong_to_the_cluster(fake, view):
    fake.add_cluster("cl1")
    fake.add_cluster("cl2")
    fake.add_snapshot("csnap", "cl2", kind="cluster")
    cr = cr_of("restore_test", {"source_snapshot": "csnap", "temporary_identifier": "restoretest-cl1-202612031000",
                                "instance_class": "db.t4g.micro"}, identifier="cl1", kind="cluster")
    assert invalid_code(cr, view) == "source snapshot csnap was taken from cl2, not cl1"


def test_drift_credential_failure_502_aws_credentials(fake, view, monkeypatch):
    fake.add_instance("db1", tags={"owner": "a"})

    def broken(*a, **kw):
        raise NoCredentialsError()

    monkeypatch.setattr(fake, "list_tags_for_resource", broken)
    with pytest.raises(ApiProblem) as exc:
        check_drift(tags_cr(), view)
    assert exc.value.status == 502 and exc.value.code == "aws_credentials"
    assert exc.value.message.endswith("; nothing was changed")

from datetime import UTC, datetime

import pytest
from dbops_core.errors import ApiProblem
from dbops_core.scope import ScopeResolver
from dbops_core_testing.fakes_rds import FakeRds
from executor.aws import RdsView
from executor.checks import check_drift, check_scope, check_shape, live_window
from executor.settings import load_settings

KEY, VAL = "dbops:demo", "true"
REGION = "us-east-1"


@pytest.fixture
def fake():
    return FakeRds()


@pytest.fixture
def view(fake):
    return RdsView(lambda region: fake)


@pytest.fixture
def cfg():
    return load_settings({})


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
    assert exc.value.message.startswith("prod-aurora must be tagged dbops:demo=true")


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

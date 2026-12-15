"""The executor's IAM policy is the backstop behind its own checks (spec §11, §13 item 2).

Condition keys and resource types were checked against the Service Authorization Reference for Amazon RDS and
AWS KMS (README "Executor IAM policy"); SAR_KEYS is that confirmed list.
"""

import json
from pathlib import Path

import pytest

POLICY = Path(__file__).resolve().parents[1] / "iam-policy.json"
SCOPE_KEY, SCOPE_VALUE = "dbops:managed", "true"
SAR_KEYS = {
    "aws:ResourceTag/dbops:managed", "aws:ResourceTag/dbops:restore-test", "aws:ResourceTag/dbops:created-by",
    "aws:RequestTag/dbops:restore-test", "aws:RequestTag/dbops:created-by", "aws:TagKeys", "rds:TagsFromRequest",
    "kms:ViaService", "kms:GrantIsForAWSResource",
}
READS = {"rds:DescribeDBInstances", "rds:DescribeDBClusters", "rds:DescribeDBSnapshots",
         "rds:DescribeDBClusterSnapshots", "rds:DescribeOrderableDBInstanceOptions", "rds:DescribeEvents",
         "rds:ListTagsForResource"}
# every RDS write the executor's code calls (steps/*.py)
WRITES = {"rds:ModifyDBInstance", "rds:AddTagsToResource", "rds:RemoveTagsFromResource", "rds:CreateDBSnapshot",
          "rds:CreateDBClusterSnapshot", "rds:DeleteDBSnapshot", "rds:DeleteDBClusterSnapshot",
          "rds:RestoreDBInstanceFromDBSnapshot", "rds:RestoreDBClusterFromSnapshot", "rds:CreateDBInstance",
          "rds:DeleteDBInstance", "rds:DeleteDBCluster", "rds:RebootDBInstance"}


def _list(v):
    return v if isinstance(v, list) else [v]


def statements():
    doc = json.loads(POLICY.read_text())
    assert doc["Version"] == "2012-10-17"
    return doc["Statement"]


def granting(action):
    return [s for s in statements() if action in _list(s["Action"])]


def flat(cond: dict) -> dict:
    """{operator: {key: value}} -> {key: (operator, value)}. The `Null: aws:TagKeys` guard that accompanies a
    ForAllValues operator is checked separately."""
    return {k: (op, v) for op, kv in cond.items() for k, v in kv.items() if (op, k) != ("Null", "aws:TagKeys")}


def resources(stmt):
    return _list(stmt["Resource"])


def test_policy_is_allow_only_with_sids():
    for s in statements():
        assert s["Effect"] == "Allow" and s["Sid"]


def test_no_wildcard_actions():
    for s in statements():
        for a in _list(s["Action"]):
            assert "*" not in a, a


def test_actions_are_exactly_the_ones_the_executor_calls():
    actions = {a for s in statements() for a in _list(s["Action"])}
    assert actions == READS | WRITES | {"kms:CreateGrant", "kms:DescribeKey"}


def test_every_rds_write_has_a_condition():
    for s in statements():
        if any(a in WRITES for a in _list(s["Action"])):
            assert s.get("Condition"), s["Sid"]


def test_only_condition_keys_confirmed_in_the_sar():
    for s in statements():
        for key in flat(s.get("Condition", {})):
            assert key in SAR_KEYS, (s["Sid"], key)


def test_only_non_rds_actions_are_conditioned_kms():
    for s in statements():
        non_rds = [a for a in _list(s["Action"]) if not a.startswith("rds:")]
        if not non_rds:
            continue
        assert len(_list(s["Action"])) == 1 and non_rds[0] in ("kms:CreateGrant", "kms:DescribeKey"), s["Sid"]
        cond = flat(s["Condition"])
        # StringLike rds.*.amazonaws.com: follows DBOPS_AWS_REGIONS without editing the policy
        assert cond["kms:ViaService"] == ("StringLike", "rds.*.amazonaws.com")
        assert all(r.startswith("arn:aws:kms:") and ":key/" in r for r in resources(s))
        if non_rds[0] == "kms:CreateGrant":
            assert cond["kms:GrantIsForAWSResource"] == ("Bool", "true")


@pytest.mark.parametrize("action", ["rds:DeleteDBInstance", "rds:DeleteDBCluster"])
def test_db_and_cluster_deletes_need_restore_test_tag(action):
    stmts = granting(action)
    assert stmts
    for s in stmts:
        cond = flat(s["Condition"])
        assert cond["aws:ResourceTag/dbops:restore-test"] == ("StringEquals", "true")
        assert cond[f"aws:ResourceTag/{SCOPE_KEY}"] == ("Null", "true")  # never an in-scope database
        assert all(":restoretest-" in r for r in resources(s))


@pytest.mark.parametrize("action", ["rds:DeleteDBSnapshot", "rds:DeleteDBClusterSnapshot"])
def test_snapshot_deletes_need_created_by_executor(action):
    stmts = granting(action)
    assert stmts
    for s in stmts:
        assert flat(s["Condition"])["aws:ResourceTag/dbops:created-by"] == ("StringEquals", "executor")


def test_modify_instance_only_on_db_carrying_the_scope_tag_itself():
    """Option A: an Aurora member needs its own scope tag; IAM sees only the instance's own tags."""
    (s,) = granting("rds:ModifyDBInstance")
    assert resources(s) == ["arn:aws:rds:*:*:db:*"]
    assert flat(s["Condition"])[f"aws:ResourceTag/{SCOPE_KEY}"] == ("StringEquals", SCOPE_VALUE)


def test_reboot_only_on_db_carrying_the_scope_tag_itself():
    (s,) = granting("rds:RebootDBInstance")
    assert resources(s) == ["arn:aws:rds:*:*:db:*"]
    assert flat(s["Condition"]) == {f"aws:ResourceTag/{SCOPE_KEY}": ("StringEquals", SCOPE_VALUE)}


def test_remove_tags_only_in_scope_and_never_the_scope_key():
    for s in granting("rds:RemoveTagsFromResource"):
        cond = flat(s["Condition"])
        assert cond[f"aws:ResourceTag/{SCOPE_KEY}"] == ("StringEquals", SCOPE_VALUE)
        op, keys = cond["aws:TagKeys"]
        assert op == "ForAllValues:StringNotEquals" and SCOPE_KEY in keys
        assert s["Condition"]["Null"]["aws:TagKeys"] == "false"


def test_add_tags_is_in_scope_change_or_bounded_tag_on_create():
    """§13 item 2: a standalone AddTagsToResource may not mark an existing database deletable, nor set the scope
    tag. Each grant is either an in-scope tag change that can't touch the reserved keys, or tag-on-create bounded
    to the executor's own tag keys on resources that don't carry the scope tag."""
    stmts = granting("rds:AddTagsToResource")
    assert len(stmts) >= 2
    for s in stmts:
        assert s["Condition"]["Null"]["aws:TagKeys"] == "false", s["Sid"]
        cond = flat(s["Condition"])
        op, keys = cond["aws:TagKeys"]
        if op == "ForAllValues:StringNotEquals":
            assert cond[f"aws:ResourceTag/{SCOPE_KEY}"] == ("StringEquals", SCOPE_VALUE)
            assert {SCOPE_KEY, "dbops:restore-test", "dbops:created-by"} <= set(keys)
        else:
            assert op == "ForAllValues:StringEquals", s["Sid"]
            assert SCOPE_KEY not in keys and set(keys) <= {"dbops:cr", "dbops:created-by", "dbops:restore-test"}
            assert cond[f"aws:ResourceTag/{SCOPE_KEY}"] == ("Null", "true")
            assert cond["aws:RequestTag/dbops:created-by"] == ("StringEquals", "executor")
            assert cond["rds:TagsFromRequest"] == ("Bool", "true")
            for r in resources(s):
                if ":db:" in r or ":cluster:" in r:
                    assert ":restoretest-" in r, r
                    assert cond["aws:RequestTag/dbops:restore-test"] == ("StringEquals", "true")


@pytest.mark.parametrize("action", ["rds:RestoreDBInstanceFromDBSnapshot", "rds:RestoreDBClusterFromSnapshot"])
def test_restore_sources_are_in_scope_or_executor_snapshots(action):
    snap_stmts = [s for s in granting(action) if any(":snapshot:" in r or ":cluster-snapshot:" in r
                                                      for r in resources(s))]
    assert snap_stmts
    allowed = {f"aws:ResourceTag/{SCOPE_KEY}": SCOPE_VALUE, "aws:ResourceTag/dbops:created-by": "executor"}
    seen = set()
    for s in snap_stmts:
        cond = flat(s["Condition"])
        tagged = [k for k in allowed if cond.get(k) == ("StringEquals", allowed[k])]
        assert len(tagged) == 1, s["Sid"]
        seen |= set(tagged)
        assert cond["aws:RequestTag/dbops:restore-test"] == ("StringEquals", "true")
    assert seen == set(allowed)


@pytest.mark.parametrize("action", ["rds:RestoreDBInstanceFromDBSnapshot", "rds:RestoreDBClusterFromSnapshot",
                                    "rds:CreateDBInstance"])
def test_creates_need_restore_test_request_tag_and_restoretest_names(action):
    for s in granting(action):
        cond = flat(s["Condition"])
        assert cond["aws:RequestTag/dbops:restore-test"] == ("StringEquals", "true"), s["Sid"]
        for r in resources(s):
            if ":db:" in r or ":cluster:" in r:
                assert ":restoretest-" in r, r
                op, keys = cond["aws:TagKeys"]
                assert op == "ForAllValues:StringEquals" and SCOPE_KEY not in keys


@pytest.mark.parametrize("action", ["rds:CreateDBSnapshot", "rds:CreateDBClusterSnapshot"])
def test_snapshot_creates_need_scoped_source_and_executor_tag(action):
    stmts = granting(action)
    assert stmts
    sources = 0
    for s in stmts:
        cond = flat(s["Condition"])
        assert cond["aws:RequestTag/dbops:created-by"] == ("StringEquals", "executor"), s["Sid"]
        if any(":db:" in r or ":cluster:" in r for r in resources(s)):
            sources += 1
            assert cond[f"aws:ResourceTag/{SCOPE_KEY}"] == ("StringEquals", SCOPE_VALUE)
    assert sources == 1


SNAPSHOT_SIDS = {"SnapshotTargetsTaggedByExecutor", "TagOnCreateExecutorSnapshots", "DeleteExecutorSnapshots",
                 "RestoreFromExecutorSnapshots"}


def test_executor_snapshot_statements_only_reach_dbops_named_snapshots():
    """Fix round 1: a standalone AddTagsToResource could mark any manual snapshot created-by=executor and then
    delete or restore it. Every statement that creates, tags, deletes or restores-from an executor snapshot is
    limited to snapshots named dbops-* (dbops_core.validate requires the prefix)."""
    by_sid = {s["Sid"]: s for s in statements()}
    assert SNAPSHOT_SIDS <= set(by_sid)
    for sid in SNAPSHOT_SIDS:
        assert sorted(resources(by_sid[sid])) == ["arn:aws:rds:*:*:cluster-snapshot:dbops-*",
                                                  "arn:aws:rds:*:*:snapshot:dbops-*"], sid
    for s in statements():
        cond = flat(s.get("Condition", {}))
        if cond.get("aws:ResourceTag/dbops:created-by") or cond.get("aws:RequestTag/dbops:created-by"):
            for r in resources(s):
                if ":snapshot:" in r or ":cluster-snapshot:" in r:
                    assert r.endswith(":dbops-*"), (s["Sid"], r)

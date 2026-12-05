import pytest
from dbops_core.scope import OutOfScope, ScopedDb, ScopeSet, change_scope


def _inst(ident, cluster=None, tagged=True):
    return ScopedDb(region="us-east-1", identifier=ident, kind="instance", engine="postgres",
                    instance_class="db.t4g.micro", status="available", cluster=cluster, members=(),
                    arn=f"arn:aws:rds:us-east-1:1:db:{ident}", tagged=tagged)


def _cluster(ident, members=()):
    return ScopedDb(region="us-east-1", identifier=ident, kind="cluster", engine="aurora-postgresql",
                    instance_class=None, status="available", cluster=None, members=members,
                    arn=f"arn:aws:rds:us-east-1:1:cluster:{ident}", tagged=True)


def test_change_scope_returns_tagged_instance():
    db = _inst("pg-1")
    got = change_scope(ScopeSet([db]), "pg-1", "us-east-1", "instance", "dbops:managed", "true")
    assert got is db


MEMBER_MESSAGE = ("prod-aurora-1 and its cluster prod-aurora must both be tagged dbops:managed=true before DB Ops "
                  "can change this instance. Add the tags in AWS, then approve again.")


def test_change_scope_member_needs_own_tag():
    scope = ScopeSet([_inst("prod-aurora-1", cluster="prod-aurora", tagged=False),
                      _cluster("prod-aurora", (("prod-aurora-1", True),))])
    with pytest.raises(OutOfScope) as e:
        change_scope(scope, "prod-aurora-1", "us-east-1", "instance", "dbops:managed", "true")
    assert e.value.message == MEMBER_MESSAGE


def test_change_scope_member_needs_cluster_tag():
    scope = ScopeSet([_inst("prod-aurora-1", cluster="prod-aurora")])
    with pytest.raises(OutOfScope) as e:
        change_scope(scope, "prod-aurora-1", "us-east-1", "instance", "dbops:managed", "true")
    assert e.value.message == MEMBER_MESSAGE


def test_change_scope_member_with_both_tags_ok():
    member = _inst("prod-aurora-1", cluster="prod-aurora")
    scope = ScopeSet([member, _cluster("prod-aurora", (("prod-aurora-1", True),))])
    assert change_scope(scope, "prod-aurora-1", "us-east-1", "instance", "dbops:managed", "true") is member


def test_change_scope_refuses_unknown():
    with pytest.raises(OutOfScope) as e:
        change_scope(ScopeSet([]), "nope", "us-east-1", "instance", "dbops:managed", "true")
    assert e.value.message == "nope is not in scope"

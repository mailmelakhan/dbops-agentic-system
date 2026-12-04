import pytest
from dbops_core.scope import OutOfScope, ScopedDb, ScopeSet, change_scope


def _inst(ident, cluster=None):
    return ScopedDb(region="us-east-1", identifier=ident, kind="instance", engine="postgres",
                    instance_class="db.t4g.micro", status="available", cluster=cluster, members=(),
                    arn=f"arn:aws:rds:us-east-1:1:db:{ident}")


def _cluster(ident, members=()):
    return ScopedDb(region="us-east-1", identifier=ident, kind="cluster", engine="aurora-postgresql",
                    instance_class=None, status="available", cluster=None, members=members,
                    arn=f"arn:aws:rds:us-east-1:1:cluster:{ident}")


def test_change_scope_returns_tagged_instance():
    db = _inst("pg-1")
    got = change_scope(ScopeSet([db]), "pg-1", "us-east-1", "instance", "dbops:demo", "true")
    assert got is db


def test_change_scope_refuses_member_of_untagged_cluster():
    scope = ScopeSet([_inst("prod-aurora-1", cluster="prod-aurora")])
    with pytest.raises(OutOfScope) as e:
        change_scope(scope, "prod-aurora-1", "us-east-1", "instance", "dbops:demo", "true")
    assert e.value.message == ("prod-aurora must be tagged dbops:demo=true before DB Ops can change its "
                               "instances. Add the tag in AWS, then approve again.")


def test_change_scope_allows_member_of_tagged_cluster():
    member = _inst("prod-aurora-1", cluster="prod-aurora")
    scope = ScopeSet([member, _cluster("prod-aurora", (("prod-aurora-1", True),))])
    assert change_scope(scope, "prod-aurora-1", "us-east-1", "instance", "dbops:demo", "true") is member


def test_change_scope_refuses_unknown():
    with pytest.raises(OutOfScope) as e:
        change_scope(ScopeSet([]), "nope", "us-east-1", "instance", "dbops:demo", "true")
    assert e.value.message == "nope is not in scope"

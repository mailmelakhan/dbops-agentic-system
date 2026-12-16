"""DynamoDB tables in the scope: opt-in per resolver, isolated from RDS, matched case-sensitively."""

import pytest
from botocore.exceptions import ClientError
from dbops_core.scope import (
    TABLES_UNAVAILABLE,
    ScopedDb,
    ScopedTable,
    ScopeResolver,
    ScopeSet,
    ScopeUnavailable,
)
from dbops_core_testing.fakes_rds import FakeRds

KEY, VALUE = "dbops:managed", "true"
ACCOUNT = "123"


def _arn(name, region="us-east-1", account=ACCOUNT):
    return f"arn:aws:dynamodb:{region}:{account}:table/{name}"


def _error(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "Op")


class FakeTagging:
    def __init__(self, arns=(), error=None):
        self.arns, self.error, self.calls = list(arns), error, []

    def get_paginator(self, op):
        assert op == "get_resources"
        outer = self

        class _P:
            def paginate(self, **kw):
                outer.calls.append(kw)
                if outer.error:
                    raise _error(outer.error)
                # two pages, to prove pagination is followed
                half = len(outer.arns) // 2
                for chunk in (outer.arns[:half], outer.arns[half:]):
                    yield {"ResourceTagMappingList": [{"ResourceARN": a, "Tags": [{"Key": KEY, "Value": VALUE}]}
                                                      for a in chunk]}

        return _P()


class FakeDdb:
    def __init__(self, tables=None, missing=(), error=None):
        self.tables, self.missing, self.error, self.calls = dict(tables or {}), set(missing), error, []

    def describe_table(self, TableName):
        self.calls.append(TableName)
        if self.error:
            raise _error(self.error)
        if TableName in self.missing:
            raise _error("ResourceNotFoundException")
        return {"Table": self.tables[TableName]}


def table_desc(name, region="us-east-1", billing="PAY_PER_REQUEST", status="ACTIVE", size=1024, items=10):
    d = {"TableName": name, "TableArn": _arn(name, region), "TableStatus": status, "TableSizeBytes": size,
         "ItemCount": items}
    if billing is not None:
        d["BillingModeSummary"] = {"BillingMode": billing}
    return d


def rds_with(*instances, region="us-east-1"):
    rds = FakeRds(region)
    for ident in instances:
        rds.add_instance(ident, tags={KEY: VALUE})
    return rds


def resolver(rds_by_region, ddb_by_region=None, tagging_by_region=None, **kw):
    regions = tuple(rds_by_region)
    extra = {}
    if ddb_by_region is not None:
        extra = {"dynamodb_client_factory": lambda r: ddb_by_region[r],
                 "tagging_client_factory": lambda r: tagging_by_region[r]}
    return ScopeResolver(lambda r: rds_by_region[r], regions, KEY, VALUE, **extra, **kw)


def test_no_table_factories_means_no_tables():
    s = resolver({"us-east-1": rds_with("a")}).current()
    assert s.tables() == []
    assert s.tables_unavailable is False
    assert [d.identifier for d in s.all()] == ["a"]


def test_tagged_tables_found_and_described():
    tagging = FakeTagging([_arn("Sessions"), _arn("orders")])
    ddb = FakeDdb({"Sessions": table_desc("Sessions"),
                   "orders": table_desc("orders", billing=None, status="UPDATING", size=5, items=2)})
    s = resolver({"us-east-1": rds_with("a")}, {"us-east-1": ddb}, {"us-east-1": tagging}).current()
    assert tagging.calls == [{"ResourceTypeFilters": ["dynamodb:table"], "TagFilters": [{"Key": KEY, "Values": [VALUE]}]}]
    by_name = {t.identifier: t for t in s.tables()}
    assert by_name["Sessions"] == ScopedTable(region="us-east-1", identifier="Sessions", arn=_arn("Sessions"),
                                              status="ACTIVE", billing_mode="PAY_PER_REQUEST", size_bytes=1024,
                                              item_count=10)
    assert by_name["orders"].billing_mode == "PROVISIONED"
    assert by_name["orders"].status == "UPDATING"
    assert by_name["orders"].kind == "table"
    assert s.tables_unavailable is False


def test_deleted_table_skipped():
    tagging = FakeTagging([_arn("gone"), _arn("kept")])
    ddb = FakeDdb({"kept": table_desc("kept")}, missing={"gone"})
    s = resolver({"us-east-1": rds_with()}, {"us-east-1": ddb}, {"us-east-1": tagging}).current()
    assert [t.identifier for t in s.tables()] == ["kept"]
    assert s.tables_unavailable is False


@pytest.mark.parametrize("where", ["tagging", "describe"])
def test_table_failure_keeps_rds(where):
    ok_tagging = FakeTagging([_arn("t1")])
    ok_ddb = FakeDdb({"t1": table_desc("t1")})
    bad_tagging = FakeTagging([_arn("t2", "eu-west-1")], error="AccessDeniedException" if where == "tagging" else None)
    bad_ddb = FakeDdb({"t2": table_desc("t2", "eu-west-1")},
                      error="AccessDeniedException" if where == "describe" else None)
    s = resolver({"us-east-1": rds_with("a"), "eu-west-1": rds_with("b", region="eu-west-1")},
                 {"us-east-1": ok_ddb, "eu-west-1": bad_ddb},
                 {"us-east-1": ok_tagging, "eu-west-1": bad_tagging}).current()
    assert {d.identifier for d in s.all()} == {"a", "b"}
    assert s.tables() == []
    assert s.tables_unavailable is True


def test_rds_failure_still_raises():
    rds = rds_with("a")
    rds.fail_next("describe_db_instances", "Throttling")
    with pytest.raises(ScopeUnavailable):
        resolver({"us-east-1": rds}, {"us-east-1": FakeDdb()}, {"us-east-1": FakeTagging()}).current()


def _set(*tables, dbs=()):
    return ScopeSet(list(dbs), tables=[
        ScopedTable(region=r, identifier=n, arn=_arn(n, r), status="ACTIVE", billing_mode="PROVISIONED",
                    size_bytes=0, item_count=0) for n, r in tables])


def test_table_lookup_case_sensitive():
    s = _set(("Orders", "us-east-1"))
    assert s.table("Orders").identifier == "Orders"
    assert s.table("orders") is None
    assert s.contains_table("Orders", region="us-east-1")
    assert not s.contains_table("Orders", region="eu-west-1")


def test_table_lookup_by_arn_exact():
    s = _set(("Orders", "us-east-1"))
    assert s.table(_arn("Orders")).identifier == "Orders"
    assert s.contains_table(_arn("Orders"), region="us-east-1")
    assert not s.contains_table(_arn("Orders"), region="eu-west-1")
    assert s.table(_arn("Orders", account="999")) is None
    assert s.table(_arn("Orders", region="eu-west-1")) is None
    assert s.table(_arn("Orders") + "/index/gsi1") is None
    assert s.table(_arn("Orders") + "/stream/2026-01-01T00:00:00.000") is None
    assert s.table(_arn("Orders").upper()) is None


def test_tables_never_in_rds_lookups():
    db = ScopedDb(region="us-east-1", identifier="orders", kind="instance", engine="postgres",
                  instance_class="db.t3.micro", status="available", cluster=None, members=(),
                  arn="arn:aws:rds:us-east-1:123:db:orders", tagged=True)
    s = _set(("orders", "us-east-1"), ("only-table", "us-east-1"), dbs=[db])
    assert s.all() == [db]
    assert s.get("orders") is db
    assert not s.contains("only-table")
    assert s.get("only-table") is None


def test_failed_discovery_cached_for_ttl():
    now = [0.0]
    tagging = FakeTagging(error="AccessDeniedException")
    r = resolver({"us-east-1": rds_with("a")}, {"us-east-1": FakeDdb()}, {"us-east-1": tagging},
                 ttl_s=60, clock=lambda: now[0])
    assert r.current().tables_unavailable
    now[0] = 30
    r.current()
    assert len(tagging.calls) == 1
    now[0] = 61
    r.current()
    assert len(tagging.calls) == 2


def test_message_text():
    assert TABLES_UNAVAILABLE == "Couldn't read the DynamoDB table list from AWS"

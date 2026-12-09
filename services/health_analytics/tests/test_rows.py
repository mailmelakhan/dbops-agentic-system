from datetime import UTC, datetime

import pytest
from dbops_core.errors import ApiProblem
from health_analytics import rows
from health_analytics.rows import RowKey

T0 = datetime(2026, 12, 8, 12, tzinfo=UTC)


def _put(conn, region, kind, ident, *, parent=None, fleet=True, missing=None):
    rows.upsert_row(conn, RowKey(region, kind, ident), parent_cluster=parent, fleet_row=fleet,
                    payload={"identifier": ident, "kind": kind, "region": region}, checks=[], recommendations=[],
                    alarms=[], inputs={}, polled_at=T0, missing_since_poll=missing, updated_at=T0)


@pytest.fixture
def seeded(engine):
    with engine.begin() as conn:
        _put(conn, "us-east-1", "instance", "orders-db")
        _put(conn, "us-east-1", "cluster", "prod-orders")
        _put(conn, "us-east-1", "instance", "prod-orders-db-1", parent="prod-orders", fleet=False)
        _put(conn, "us-east-1", "instance", "billing")
        _put(conn, "us-west-2", "instance", "billing")
        _put(conn, "us-east-1", "instance", "gone-db", missing=3)
    return engine


def test_resolve_exact_and_case_insensitive(seeded):
    with seeded.connect() as conn:
        assert rows.resolve(conn, "orders-db") == RowKey("us-east-1", "instance", "orders-db")
        assert rows.resolve(conn, "ORDERS-DB") == RowKey("us-east-1", "instance", "orders-db")
        assert rows.resolve(conn, "prod-orders", kind="cluster") == RowKey("us-east-1", "cluster", "prod-orders")


def test_member_resolves_to_cluster(seeded):
    with seeded.connect() as conn:
        assert rows.resolve(conn, "Prod-Orders-DB-1") == RowKey("us-east-1", "cluster", "prod-orders")


def test_member_resolves_to_cluster_with_either_kind(seeded):
    cluster = RowKey("us-east-1", "cluster", "prod-orders")
    with seeded.connect() as conn:
        assert rows.resolve(conn, "prod-orders-db-1", kind="instance") == cluster
        assert rows.resolve(conn, "prod-orders-db-1", kind="cluster") == cluster
        assert rows.resolve(conn, "PROD-ORDERS-DB-1", kind="Cluster") == cluster
        assert rows.resolve(conn, "orders-db", kind="INSTANCE") == RowKey("us-east-1", "instance", "orders-db")


def test_ambiguous_across_regions(seeded):
    with seeded.connect() as conn:
        with pytest.raises(ApiProblem) as e:
            rows.resolve(conn, "billing")
        assert (e.value.status, e.value.code) == (409, "ambiguous")
        assert "us-east-1/instance/billing" in e.value.message and "us-west-2/instance/billing" in e.value.message
        assert "region" in e.value.message and "kind" in e.value.message
        assert rows.resolve(conn, "billing", region="US-WEST-2") == RowKey("us-west-2", "instance", "billing")


def test_missing_and_absent_are_404(seeded):
    with seeded.connect() as conn:
        for ident, kw in (("nope", {}), ("gone-db", {}), ("orders-db", {"kind": "cluster"}),
                          ("orders-db", {"region": "eu-west-1"})):
            with pytest.raises(ApiProblem) as e:
                rows.resolve(conn, ident, **kw)
            assert (e.value.status, e.value.code) == (404, "not_found")


def test_get_row_upsert_and_fleet_rows(seeded):
    key = RowKey("us-east-1", "instance", "orders-db")
    with seeded.begin() as conn:
        rows.upsert_row(conn, key, payload={"identifier": "orders-db", "health_score": 40})
    with seeded.connect() as conn:
        row = rows.get_row(conn, key)
        assert row["payload"] == {"identifier": "orders-db", "health_score": 40} and row["fleet_row"] is True
        listed = [(p["region"], p["identifier"]) for p in rows.fleet_rows(conn) if "region" in p]
        assert ("us-east-1", "prod-orders-db-1") not in listed and ("us-east-1", "gone-db") not in listed
        assert len(rows.fleet_rows(conn)) == 4
        with pytest.raises(ApiProblem):
            rows.get_row(conn, RowKey("us-east-1", "instance", "nope"))


def test_latest_ok_poll(engine):
    from dbops_core.schema import health_polls
    with engine.begin() as conn:
        assert rows.latest_ok_poll(conn) is None
        conn.execute(health_polls.insert().values(started_at=T0, ok=True, db_count=1))
        conn.execute(health_polls.insert().values(started_at=T0, ok=False, error="x"))
        assert rows.latest_ok_poll(conn).id == 1

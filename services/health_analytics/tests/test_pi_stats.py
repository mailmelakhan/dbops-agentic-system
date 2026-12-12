from datetime import UTC, datetime, timedelta

import pytest
from health_analytics.model import DbReading, SessionReading, StatementSample
from health_analytics.pi_stats import (
    COUNTERS,
    LOCK_WAIT_PREFIXES,
    STAT_METRICS,
    counter_queries,
    engine_family,
    parse_counters,
    parse_statements,
)

T0 = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
PG = "db.sql_tokenized.stats."
MY = "db.sql_tokenized.stats."


def _ts(n: int) -> list[datetime]:
    return [T0 + timedelta(minutes=i) for i in range(n)]


def _series(metric: str, values: list[float | None], dims: dict | None = None) -> dict:
    key = {"Metric": metric}
    if dims:
        key["Dimensions"] = dims
    points = [{"Timestamp": t} if v is None else {"Timestamp": t, "Value": v} for t, v in zip(_ts(len(values)), values)]
    return {"Key": key, "DataPoints": points}


# DescribeDimensionKeys, GroupBy db.sql_tokenized, PartitionBy db.user, AdditionalMetrics (PI API reference shape)
USERS_RESP_PG = {
    "AlignedStartTime": T0, "AlignedEndTime": T0 + timedelta(minutes=5),
    "PartitionKeys": [{"Dimensions": {"db.user.name": "reporting"}},
                      {"Dimensions": {"db.user.name": "orders_svc"}},
                      {"Dimensions": {"db.user.name": "idle_user"}}],
    "Keys": [
        {"Dimensions": {"db.sql_tokenized.id": "AKIDPG1", "db.sql_tokenized.statement":
                        "UPDATE orders SET status = ? WHERE id = ?"},
         "Total": 1.0, "Partitions": [0.2, 0.8, 0.0],
         "AdditionalMetrics": {PG + "calls_per_sec.avg": 2.0, PG + "avg_latency_per_call.avg": 150.0,
                               PG + "rows_per_call.avg": 1.0}},
        {"Dimensions": {"db.sql_tokenized.id": "AKIDPG2", "db.sql_tokenized.statement": "SELECT * FROM t WHERE a = ?"},
         "Total": 0.25, "Partitions": [0.25, 0.0, 0.0],
         "AdditionalMetrics": {PG + "calls_per_sec.avg": 10.0, PG + "avg_latency_per_call.avg": 5.0,
                               PG + "rows_per_call.avg": 3.0}},
    ],
}

# The same call with PartitionBy db.wait_event and no additional metrics
WAITS_RESP_PG = {
    "PartitionKeys": [{"Dimensions": {"db.wait_event.name": "CPU", "db.wait_event.type": "CPU"}},
                      {"Dimensions": {"db.wait_event.name": "Lock:transactionid", "db.wait_event.type": "Lock"}},
                      {"Dimensions": {"db.wait_event.name": "IO:DataFileRead", "db.wait_event.type": "IO"}}],
    "Keys": [
        {"Dimensions": {"db.sql_tokenized.id": "AKIDPG1", "db.sql_tokenized.statement":
                        "UPDATE orders SET status = ? WHERE id = ?"},
         "Total": 1.0, "Partitions": [0.3, 0.6, 0.1]},
        {"Dimensions": {"db.sql_tokenized.id": "AKIDPG2", "db.sql_tokenized.statement": "SELECT * FROM t WHERE a = ?"},
         "Total": 0.25, "Partitions": [0.2, 0.0, 0.05]},
    ],
}

USERS_RESP_NO_STATS = {
    "PartitionKeys": USERS_RESP_PG["PartitionKeys"],
    "Keys": [{k: v for k, v in key.items() if k != "AdditionalMetrics"} for key in USERS_RESP_PG["Keys"]],
}

LONG_TEXT = "SELECT " + ", ".join(f"col_{i}" for i in range(200))
USERS_RESP_SHORTENED = {
    "PartitionKeys": [{"Dimensions": {"db.user.name": "app"}}],
    "Keys": [
        {"Dimensions": {"db.sql_tokenized.id": "S1", "db.sql_tokenized.statement": "SELECT a, b, c FROM wide_t..."},
         "Total": 0.5, "Partitions": [0.5]},
        {"Dimensions": {"db.sql_tokenized.id": "S2", "db.sql_tokenized.statement": LONG_TEXT[:500]},
         "Total": 0.4, "Partitions": [0.4]},
        {"Dimensions": {"db.sql_tokenized.id": "S3", "db.sql_tokenized.statement": "SELECT 1"},
         "Total": 0.1, "Partitions": [0.1]},
    ],
}

USERS_RESP_MYSQL = {
    "PartitionKeys": [{"Dimensions": {"db.user.name": "shop"}}],
    "Keys": [
        {"Dimensions": {"db.sql_tokenized.id": "MY1", "db.sql_tokenized.statement": "SELECT * FROM carts WHERE u = ?"},
         "Total": 0.6, "Partitions": [0.6],
         "AdditionalMetrics": {MY + "count_star_per_sec.avg": 0.5, MY + "sum_timer_wait_per_call.avg": 2000.0,
                               MY + "sum_rows_examined_per_call.avg": 50000.0}},
    ],
}
WAITS_RESP_MYSQL = {
    "PartitionKeys": [{"Dimensions": {"db.wait_event.name": "io/table/sql/handler"}}],
    "Keys": [{"Dimensions": {"db.sql_tokenized.id": "MY1"}, "Total": 0.6, "Partitions": [0.6]}],
}

USERS_RESP_SEVEN = {
    "PartitionKeys": [{"Dimensions": {"db.user.name": f"u{i}"}} for i in range(7)],
    "Keys": [{"Dimensions": {"db.sql_tokenized.id": "X", "db.sql_tokenized.statement": "SELECT ?"},
              "Total": 2.8, "Partitions": [0.1, 0.7, 0.2, 0.6, 0.3, 0.5, 0.4]}],
}

# GetResourceMetrics responses (MetricList entries; one entry per dimension group when grouped)
METRICS_BLOCKED_TXN_ONLY = [
    _series("db.load.avg", [1.0, 1.5, 2.0, 2.5, 3.0]),
    _series("db.Transactions.blocked_transactions.avg", [3, 4, 5, 6, 7]),
]

AVAILABLE_PG = {f"{n}.avg" for n in ("db.Locks.num_blocked_sessions", "db.Transactions.blocked_transactions",
                                     "db.state.idle_in_transaction_max_time", "db.state.idle_in_transaction_count",
                                     "db.state.idle_count", "db.User.numbackends")} | {"db.Concurrency.deadlocks.sum"}
METRICS_PG_FULL = [
    _series("db.load.avg", [1.0, 1.0, 1.0]),
    _series("db.Locks.num_blocked_sessions.avg", [0, 2, 9]),
    _series("db.Transactions.blocked_transactions.avg", [1, 1, 1]),
    _series("db.state.idle_in_transaction_max_time.avg", [10, 400, 950]),
    _series("db.state.idle_in_transaction_count.avg", [1, 2, 3]),
    _series("db.state.idle_count.avg", [40, 41, None]),
    _series("db.User.numbackends.avg", [50, 50, 50]),
    _series("db.Concurrency.deadlocks.sum", [0, 1, 1]),
]

AVAILABLE_MYSQL = {"db.Users.Threads_connected.avg", "db.Users.Threads_running.avg",
                   "db.Locks.innodb_row_lock_waits.avg", "db.Locks.innodb_deadlocks.sum"}
METRICS_MYSQL_GROUPED = [
    _series("db.load.avg", [3.0, 4.0, 5.0]),
    _series("db.load.avg", [0.5, 1.0, 2.0], {"db.wait_event.name": "synch/cond/innodb/row_lock_wait",
                                             "db.wait_event.type": "Synch"}),
    _series("db.load.avg", [0.0, 0.25, 0.5], {"db.wait_event.name": "wait/lock/table/sql/handler",
                                              "db.wait_event.type": "Lock"}),
    _series("db.load.avg", [2.5, 2.75, 2.5], {"db.wait_event.name": "CPU", "db.wait_event.type": "CPU"}),
    _series("db.Users.Threads_connected.avg", [100, 110, 120]),
    _series("db.Users.Threads_running.avg", [10, 20, 30]),
    _series("db.Locks.innodb_row_lock_waits.avg", [1, 2, 3]),
    _series("db.Locks.innodb_deadlocks.sum", [0, 0, 1]),
]

METRICS_EMPTY: list[dict] = []


def test_engine_family():
    assert [engine_family(e) for e in ("postgres", "aurora-postgresql", "mysql", "mariadb", "aurora-mysql",
                                       "sqlserver-se")] == ["postgres", "postgres", "mysql", "mysql", "mysql", None]


def test_vocabulary_shape():
    assert set(STAT_METRICS["postgres"]) == {"calls_per_sec", "ms_per_call", "rows_per_call"}
    assert set(STAT_METRICS["mysql"]) == {"calls_per_sec", "ms_per_call", "rows_per_call"}
    assert all(n.startswith("db.sql_tokenized.stats.") and n.endswith(".avg")
               for fam in STAT_METRICS.values() for n in fam.values())
    assert COUNTERS["postgres"]["blocked"] == ["db.Locks.num_blocked_sessions", "db.Transactions.blocked_transactions"]
    assert LOCK_WAIT_PREFIXES == ("synch/cond/innodb/row_lock_wait", "wait/lock/")
    every_name = [n for fam in COUNTERS.values() for names in fam.values() for n in names]
    every_name += [n for fam in STAT_METRICS.values() for n in fam.values()]
    assert not [n for n in every_name if n.startswith("db.sql.") or n == "db.sql"]


def test_parse_postgres_statement_with_stats_users_and_waits():
    samples, stats = parse_statements(USERS_RESP_PG, WAITS_RESP_PG, "postgres", 300)
    s = samples[0]
    assert stats is True
    assert isinstance(s, StatementSample)
    assert s.statement_id == "AKIDPG1" and s.text == "UPDATE orders SET status = ? WHERE id = ?"
    assert s.shortened is False
    assert s.calls == pytest.approx(2.0 * 300)            # calls_per_sec 2.0 over 300 s
    assert s.total_ms == pytest.approx(600 * 150.0)       # ms_per_call 150
    assert s.rows == pytest.approx(600 * 1.0)
    assert s.load_aas == pytest.approx(1.0)
    assert s.users[0] == {"user": "orders_svc", "aas": pytest.approx(0.8)}
    assert [u["user"] for u in s.users] == ["orders_svc", "reporting"]   # zero-load users dropped
    assert s.waits[0]["wait_event"] == "Lock:transactionid"
    assert [w["wait_event"] for w in s.waits] == ["Lock:transactionid", "CPU", "IO:DataFileRead"]
    assert s.no_index_used is None                       # Postgres has no such stat
    assert samples[1].statement_id == "AKIDPG2" and samples[1].calls == pytest.approx(3000)


def test_parse_without_stats_keeps_load_users_waits():
    samples, stats = parse_statements(USERS_RESP_NO_STATS, WAITS_RESP_PG, "postgres", 300)
    assert stats is False and samples[0].calls is None and samples[0].load_aas > 0
    assert samples[0].total_ms is None and samples[0].rows is None
    assert samples[0].users and samples[0].waits


def test_shortened_detected():
    samples, _ = parse_statements(USERS_RESP_SHORTENED, {"PartitionKeys": [], "Keys": []}, "postgres", 300)
    by_id = {s.statement_id: s for s in samples}
    assert by_id["S1"].shortened is True     # ends in "..."
    assert by_id["S2"].shortened is True     # at the 500-byte response cap
    assert by_id["S3"].shortened is False
    assert by_id["S1"].waits == []


def test_mysql_no_index_used_not_requested():
    assert not [n for n in STAT_METRICS["mysql"].values() if "no_index" in n]   # undocumented: never requested
    samples, _ = parse_statements(USERS_RESP_MYSQL, WAITS_RESP_MYSQL, "mysql", 300)
    assert samples[0].no_index_used is None


def test_mysql_stats():
    samples, stats = parse_statements(USERS_RESP_MYSQL, WAITS_RESP_MYSQL, "mysql", 300)
    s = samples[0]
    assert stats is True
    assert s.calls == pytest.approx(150)
    assert s.total_ms == pytest.approx(150 * 2000.0)
    assert s.rows == pytest.approx(150 * 50000.0)
    assert s.waits == [{"wait_event": "io/table/sql/handler", "aas": pytest.approx(0.6)}]
    assert s.text == "SELECT * FROM carts WHERE u = ?"


def test_unknown_family_gives_no_stats():
    samples, stats = parse_statements(USERS_RESP_PG, WAITS_RESP_PG, None, 300)
    assert stats is False
    assert all(s.calls is None and s.total_ms is None and s.rows is None for s in samples)
    assert samples[0].users[0]["user"] == "orders_svc"


def test_users_and_waits_top_five_by_aas():
    samples, _ = parse_statements(USERS_RESP_SEVEN, {"PartitionKeys": [], "Keys": []}, "postgres", 300)
    assert [u["user"] for u in samples[0].users] == ["u1", "u3", "u5", "u6", "u4"]


def test_parse_counters_postgres_fallback_to_blocked_transactions():
    r = parse_counters(METRICS_BLOCKED_TXN_ONLY, "postgres", {"db.Transactions.blocked_transactions.avg"})
    assert isinstance(r, SessionReading)
    assert r.blocked_source == "counter" and r.blocked == [3, 4, 5, 6, 7]


def test_parse_counters_postgres_full():
    r = parse_counters(METRICS_PG_FULL, "postgres", AVAILABLE_PG)
    assert r.blocked == [0, 2, 9]                         # num_blocked_sessions preferred
    assert r.idle_in_txn_max == [10, 400, 950]
    assert r.idle_in_txn_count == [1, 2, 3]
    assert r.idle == [40, 41]                             # a point without Value is skipped, never zero
    assert r.total == [50, 50, 50]
    assert r.deadlocks == pytest.approx(2)
    assert r.row_lock_waits is None and "row_lock_waits" in r.unavailable
    assert "blocked" not in r.unavailable and "idle" not in r.unavailable


def test_parse_counters_mysql_lock_wait_load():
    r = parse_counters(METRICS_MYSQL_GROUPED, "mysql", AVAILABLE_MYSQL)
    assert r.blocked_source == "lock_wait_load" and r.blocked[-1] == pytest.approx(2.5)  # row_lock_wait + wait/lock
    assert r.blocked == [pytest.approx(0.5), pytest.approx(1.25), pytest.approx(2.5)]
    assert "idle_in_txn_max" in r.unavailable
    assert r.total == [100, 110, 120]
    assert r.idle == [90, 90, 90]                         # connected minus running
    assert r.row_lock_waits == pytest.approx(6)
    assert r.deadlocks == pytest.approx(1)


def test_mysql_lock_wait_load_is_zero_when_load_has_no_lock_waits():
    metrics = [_series("db.load.avg", [1.0, 2.0]),
               _series("db.load.avg", [1.0, 2.0], {"db.wait_event.name": "CPU"})]
    r = parse_counters(metrics, "mysql", set())
    assert r.blocked_source == "lock_wait_load" and r.blocked == [0.0, 0.0]
    assert r.idle is None and "idle" in r.unavailable
    assert "db.Users.Threads_connected" in r.unavailable["idle"]
    assert "idle_in_txn_max" in r.unavailable and "mysql" in r.unavailable["idle_in_txn_max"]


def test_mysql_idle_subtracts_only_aligned_minutes():
    metrics = [_series("db.Users.Threads_connected.avg", [100, 110, 120]),
               _series("db.Users.Threads_running.avg", [10, None, 30])]       # gap at minute 1 in one series only
    r = parse_counters(metrics, "mysql", AVAILABLE_MYSQL)
    assert r.idle == [90, 90]                                                   # minutes 0 and 2, not 110-30
    assert r.total == [100, 110, 120]


def test_mysql_blocked_unavailable_without_grouped_wait_data():
    metrics = [_series("db.load.avg", [1.0, 2.0, 3.0]), _series("db.Users.Threads_connected.avg", [5, 5, 5])]
    r = parse_counters(metrics, "mysql", AVAILABLE_MYSQL)
    assert r.blocked is None and r.blocked_source is None
    assert "wait event" in r.unavailable["blocked"]


def test_mysql_lock_wait_zero_only_where_grouped_data_exists():
    metrics = [_series("db.load.avg", [1.0, 2.0, 3.0]),
               _series("db.load.avg", [1.0, None, 3.0], {"db.wait_event.name": "CPU"}),
               _series("db.load.avg", [None, None, 0.5], {"db.wait_event.name": "wait/lock/table/sql/handler"})]
    r = parse_counters(metrics, "mysql", set())
    assert r.blocked == [0.0, pytest.approx(0.5)]                               # minute 1 has no grouped data


def test_missing_counter_is_unavailable_not_zero():
    r = parse_counters(METRICS_EMPTY, "postgres", set())
    assert r.blocked is None and r.idle is None and "blocked" in r.unavailable
    assert r.blocked_source is None
    assert "db.Locks.num_blocked_sessions" in r.unavailable["blocked"]


def test_available_counter_with_no_data_is_unavailable():
    r = parse_counters([_series("db.load.avg", [1.0])], "postgres", AVAILABLE_PG)
    assert r.blocked is None and r.deadlocks is None and "deadlocks" in r.unavailable


def test_mysql_without_load_has_no_blocked():
    r = parse_counters(METRICS_EMPTY, "mysql", AVAILABLE_MYSQL)
    assert r.blocked is None and r.blocked_source is None and "blocked" in r.unavailable


def test_unknown_family_counters_all_unavailable():
    r = parse_counters(METRICS_PG_FULL, None, AVAILABLE_PG)
    assert r.blocked is None and r.total is None and set(r.unavailable) >= {"blocked", "idle", "total"}


def test_counter_queries_postgres():
    q = counter_queries("postgres", AVAILABLE_PG)
    assert q[0] == {"Metric": "db.load.avg"}
    metrics = [m["Metric"] for m in q[1:]]
    assert "db.Locks.num_blocked_sessions.avg" in metrics
    assert "db.Transactions.blocked_transactions.avg" not in metrics   # only the first available fallback
    assert "db.Concurrency.deadlocks.sum" in metrics
    assert "db.state.idle_count.avg" in metrics and "db.User.numbackends.avg" in metrics
    assert len(q) <= 15


def test_counter_queries_postgres_fallback_and_unavailable_skipped():
    q = counter_queries("postgres", {"db.Transactions.blocked_transactions"})   # names without statistic accepted
    assert q == [{"Metric": "db.load.avg"}, {"Metric": "db.Transactions.blocked_transactions.avg"}]


def test_counter_queries_mysql_adds_grouped_load():
    q = counter_queries("mysql", AVAILABLE_MYSQL)
    assert q[:2] == [{"Metric": "db.load.avg"},
                     {"Metric": "db.load.avg", "GroupBy": {"Group": "db.wait_event", "Limit": 10}}]
    assert {"Metric": "db.Locks.innodb_deadlocks.sum"} in q
    assert {"Metric": "db.Users.Threads_connected.avg"} in q


def test_counter_queries_unknown_family():
    assert counter_queries(None, AVAILABLE_PG) == [{"Metric": "db.load.avg"}]


def test_db_reading_new_fields_default():
    from dbops_core.scope import ScopedDb
    db = ScopedDb(region="us-east-1", identifier="a", kind="instance", engine="postgres", instance_class="db.t3",
                  status="available", cluster=None, members=(), arn="arn", tagged=True)
    r = DbReading(db=db, status="available", instance_class="db.t3", engine="postgres", env="prod")
    assert r.resource_id is None and r.pi_window is None and r.pi_samples == [] and r.pi_total_load is None
    assert r.stats_available is False and r.sessions is None and r.slow_hour == []

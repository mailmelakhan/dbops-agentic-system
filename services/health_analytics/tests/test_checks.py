from datetime import UTC, datetime, timedelta

import pytest
from dbops_core.scope import ScopedDb
from health_analytics.baseline import BaselineResult
from health_analytics.checks import (
    CHECK_ORDER,
    alarm_level,
    blocked_sessions_check,
    cluster_checks,
    level_for,
    open_transactions_check,
    p95,
    run_checks,
    sessions_entry,
    slow_queries_check,
)
from health_analytics.config import Threshold
from health_analytics.forecast import ForecastResult
from health_analytics.model import DbReading, PiReading, SessionReading, SlowStat

GIB = 1024**3
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
NO_BASE = {k: BaselineResult("building", 5) for k in ("cpu", "connections", "latency", "memory")}
NO_FC = ForecastResult()


def _db(identifier="prod-orders-db-1", engine="postgres", kind="instance"):
    return ScopedDb("us-east-1", identifier, kind, engine, "db.r6g.large", "available", None, (), "arn", True)


def _r(identifier="prod-orders-db-1", engine="postgres", **kw):
    base = {"db": _db(identifier, engine), "status": "available", "instance_class": "db.r6g.large",
            "engine": engine, "env": "prod", "backup_retention": 7, "class_memory_bytes": 16 * GIB,
            "max_connections": 100}
    base.update(kw)
    return DbReading(**base)


def _by(checks):
    return {c.name: c for c in checks}


def _run(r, cfg, base=NO_BASE, fc=NO_FC):
    return _by(run_checks(r, base, fc, cfg, NOW))


def test_level_for_and_p95():
    t = Threshold(20, 10, "below")
    assert [level_for(v, t) for v in (None, 20.1, 20, 10)] == ["unknown", "ok", "warning", "critical"]
    assert p95([]) is None and p95([4.0]) == 4.0
    assert p95([float(i) for i in range(1, 22)]) == 20.0


@pytest.mark.parametrize("v,level", [(69.9, "ok"), (70, "warning"), (85, "critical")])
def test_cpu_boundaries(cfg, v, level):
    assert _run(_r(minute={"cpu": [v] * 60}), cfg)["cpu"].level == level


def test_cpu_evidence(cfg):
    assert _run(_r(minute={"cpu": [91.0] * 60}), cfg)["cpu"].evidence == "CPU p95 91% (critical ≥ 85%)"


@pytest.mark.parametrize("pct,level", [(20.1, "ok"), (20, "warning"), (10, "critical")])
def test_memory_boundaries(cfg, pct, level):
    r = _r(minute={"memory_bytes": [16 * GIB * pct / 100]})
    assert _run(r, cfg)["memory"].level == level


def test_memory_evidence_and_unknown_class(cfg):
    c = _run(_r(minute={"memory_bytes": [16 * GIB * 0.08]}), cfg)["memory"]
    assert c.evidence == "Freeable memory 8% of 16 GiB (critical ≤ 10%)"
    assert _run(_r(minute={"memory_bytes": [1.0]}, class_memory_bytes=None), cfg)["memory"].level == "unknown"
    assert _run(_r(minute={"memory_bytes": [1.0]}, class_memory_bytes=0), cfg)["memory"].level == "unknown"


@pytest.mark.parametrize("n,level", [(74, "ok"), (75, "warning"), (90, "critical")])
def test_connections_boundaries(cfg, n, level):
    assert _run(_r(minute={"connections": [1.0, float(n)]}), cfg)["connections"].level == level


def test_connections_evidence_and_bad_denominator(cfg):
    r = _r(minute={"connections": [104.0]}, max_connections=112)
    assert _run(r, cfg)["connections"].evidence == "Connections 93% of 112 (critical ≥ 90%)"
    for bad in (0, -1, None):
        assert _run(_r(minute={"connections": [5.0]}, max_connections=bad), cfg)["connections"].level == "unknown"


def test_latency_worst_and_commit(cfg):
    r = _r(minute={"read_latency_ms": [5.0] * 10, "write_latency_ms": [62.0] * 10})
    c = _run(r, cfg)["latency"]
    assert (c.level, c.evidence) == ("critical", "Latency p95 62 ms (critical ≥ 50 ms)")
    r = _r(engine="aurora-postgresql", minute={"read_latency_ms": [1.0], "commit_latency_ms": [25.0]})
    assert _run(r, cfg)["latency"].level == "warning"


def test_empty_series_gives_unknown(cfg):
    from health_analytics.scoring import score
    checks = run_checks(_r(), NO_BASE, NO_FC, cfg, NOW)
    by = _by(checks)
    assert [by[n].level for n in ("cpu", "memory", "connections", "latency")] == ["unknown"] * 4
    assert score(checks) == 100


@pytest.mark.parametrize("status,level", [("storage-full", "critical"), ("incompatible-parameters", "critical"),
                                          ("modifying", "warning"), ("available", "ok")])
def test_status(cfg, status, level):
    assert _run(_r(status=status), cfg)["status"].level == level


def test_status_evidence(cfg):
    assert _run(_r(status="storage-full"), cfg)["status"].evidence == "Status storage-full"


def test_backups(cfg):
    assert _run(_r(backup_retention=0), cfg)["backups"].evidence == "Backup retention 0 days"
    assert _run(_r(backup_retention=0), cfg)["backups"].level == "critical"
    c = _run(_r(latest_restorable=NOW - timedelta(hours=30)), cfg)["backups"]
    assert (c.level, c.evidence) == ("warning", "Latest restorable time 30 h ago")
    assert _run(_r(latest_restorable=NOW - timedelta(hours=23)), cfg)["backups"].level == "ok"
    assert _run(_r(latest_restorable=None), cfg)["backups"].level == "ok"


def test_maintenance(cfg):
    c = _run(_r(forced_maintenance_due=NOW + timedelta(days=6)), cfg)["maintenance"]
    assert c.level == "warning" and c.evidence == "Forced maintenance due 2026-12-14"
    assert _run(_r(forced_maintenance_due=NOW + timedelta(days=8)), cfg)["maintenance"].level == "ok"


def test_alarms(cfg):
    crit = {"name": "dbops-prod-orders-db-1-cpu-critical", "state": "ALARM"}
    user = {"name": "my-alarm", "state": "ALARM"}
    assert alarm_level(crit) == "critical" and alarm_level(user) == "warning"
    c = _run(_r(alarms=[user, crit]), cfg)["alarms"]
    assert (c.level, c.evidence) == ("critical", "Alarm dbops-prod-orders-db-1-cpu-critical in ALARM")
    assert _run(_r(alarms=[user]), cfg)["alarms"].level == "warning"
    assert _run(_r(alarms=[{**crit, "state": "OK"}]), cfg)["alarms"].level == "ok"


def test_storage(cfg):
    fc = ForecastResult(days_to_full=9, used_pct=70.0)
    c = _run(_r(), cfg, fc=fc)["storage"]
    assert (c.level, c.evidence) == ("critical", "Storage full in 9 days")
    assert _run(_r(), cfg, fc=ForecastResult(used_pct=85.0))["storage"].level == "warning"
    assert _run(_r(), cfg, fc=ForecastResult(used_pct=50.0))["storage"].level == "ok"
    assert _run(_r(engine="aurora-postgresql"), cfg, fc=ForecastResult(used_pct=99.0))["storage"].level == "unknown"


def test_anomaly(cfg):
    assert _run(_r(), cfg)["anomaly"].level == "unknown"
    base = {**NO_BASE, "cpu": BaselineResult("anomaly", 100, 50.0, 5.0, 67.0)}
    c = _run(_r(), cfg, base=base)["anomaly"]
    assert (c.level, c.evidence) == ("warning", "CPU 3.4σ above its 7-day baseline")
    base = {**NO_BASE, "cpu": BaselineResult("normal", 100, 50.0, 5.0, 51.0)}
    assert _run(_r(), cfg, base=base)["anomaly"].level == "ok"


def test_check_order(cfg):
    from health_analytics.checks import CHECK_ORDER
    assert tuple(c.name for c in run_checks(_r(), NO_BASE, NO_FC, cfg, NOW)) == CHECK_ORDER


def test_cluster_takes_worst_member(cfg):
    m1 = run_checks(_r("prod-orders-db-1", minute={"cpu": [10.0] * 10}), NO_BASE, NO_FC, cfg, NOW)
    m2 = run_checks(_r("prod-orders-db-2", minute={"cpu": [95.0] * 10}), NO_BASE, NO_FC, cfg, NOW)
    cl = _r("prod-orders", engine="aurora-postgresql", status="modifying")
    out = _by(cluster_checks(cl, {"prod-orders-db-1": m1, "prod-orders-db-2": m2}, cfg, NOW))
    assert out["cpu"].evidence.startswith("prod-orders-db-2: ")
    assert out["storage"].level == "unknown"
    assert (out["status"].level, out["status"].evidence) == ("warning", "Status modifying")


# --- evidence never shows a value across the threshold of a level it didn't reach ----------------------------------


def test_cpu_evidence_below_critical_is_not_rounded_up(cfg):
    c = _run(_r(minute={"cpu": [84.6] * 60}), cfg)["cpu"]
    assert (c.level, c.evidence) == ("warning", "CPU p95 84% (warning ≥ 70%)")


def test_memory_evidence_above_critical_is_not_rounded_down(cfg):
    c = _run(_r(minute={"memory_bytes": [16 * GIB * 0.104]}), cfg)["memory"]
    assert (c.level, c.evidence) == ("warning", "Freeable memory 11% of 16 GiB (warning ≤ 20%)")


def test_connections_latency_storage_boundaries_not_crossed(cfg):
    r = _r(minute={"connections": [89.6]}, max_connections=100)
    assert _run(r, cfg)["connections"].evidence == "Connections 89% of 100 (warning ≥ 75%)"
    r = _r(minute={"read_latency_ms": [49.7] * 10})
    assert _run(r, cfg)["latency"].evidence == "Latency p95 49 ms (warning ≥ 20 ms)"
    c = _run(_r(), cfg, fc=ForecastResult(used_pct=89.5))["storage"]
    assert c.evidence == "Storage 89% used (warning ≥ 80%)"


def test_evidence_uses_a_decimal_when_a_threshold_is_fractional(cfg):
    from dataclasses import replace
    cfg = replace(cfg, thresholds={**cfg.thresholds, "cpu_pct": Threshold(70, 85.3, "above")})
    c = _run(_r(minute={"cpu": [85.4] * 60}), cfg)["cpu"]
    assert (c.level, c.evidence) == ("critical", "CPU p95 85.4% (critical ≥ 85.3%)")


def test_evidence_rounding_unchanged_away_from_thresholds(cfg):
    assert _run(_r(minute={"cpu": [91.6] * 60}), cfg)["cpu"].evidence == "CPU p95 92% (critical ≥ 85%)"
    assert _run(_r(minute={"cpu": [70.4] * 60}), cfg)["cpu"].evidence == "CPU p95 70% (warning ≥ 70%)"


# --- part 5: slow_queries, blocked_sessions, open_transactions ----------------------------------------------------

PI_ON = PiReading(enabled=True)


def stat(avg=100.0, calls=40.0, users=(), text="SELECT 1", sid="s1"):
    return SlowStat(statement_id=sid, text=text, shortened=False, avg_ms_per_call=avg, calls=calls,
                    calls_per_sec=None if calls is None else calls / 3600, rows_per_call=1.0, load_share=0.1, users=list(users))


def reading(engine="postgres", pi=PI_ON, stats_available=True, **kw):
    return _r(engine=engine, pi=pi, stats_available=stats_available, **kw)


def sess(**kw):
    return SessionReading(**kw)


def test_slow_check_levels(cfg):
    r = reading(slow_hour=[stat(avg=6200, calls=40, users=[{"user": "orders_svc", "share": 1.0}],
                                text="SELECT * FROM orders WHERE id = ?")])
    c = slow_queries_check(r, cfg)
    assert c.level == "critical" and c.value == 6200
    assert c.evidence.startswith("Slow statement: 6.2 s per call, 40 calls in the last hour, user orders_svc: SELECT")
    assert c.evidence == ("Slow statement: 6.2 s per call, 40 calls in the last hour, user orders_svc: "
                          "SELECT * FROM orders WHERE id = ? (critical ≥ 5000 ms)")
    w = slow_queries_check(reading(slow_hour=[stat(avg=1850, calls=12), stat(avg=850, calls=90, sid="s2")]), cfg)
    assert (w.level, w.value, w.threshold) == ("warning", 1850, 1000)
    assert w.evidence.startswith("Slow statement: 1.9 s per call, 12 calls in the last hour: SELECT 1")
    assert slow_queries_check(reading(slow_hour=[stat(avg=850)]), cfg).level == "ok"


def test_slow_check_ms_and_never_crosses_threshold(cfg):
    from dataclasses import replace
    hi = replace(cfg, thresholds={**cfg.thresholds, "slow_query_ms": Threshold(500, 5000, "above")})
    c = slow_queries_check(reading(slow_hour=[stat(avg=850)]), hi)
    assert c.evidence.startswith("Slow statement: 850 ms per call")
    c = slow_queries_check(reading(slow_hour=[stat(avg=4999)]), cfg)
    assert c.level == "warning" and c.evidence.startswith("Slow statement: 4.999 s per call")


def test_slow_check_ignores_rare_statements(cfg):
    c = slow_queries_check(reading(slow_hour=[stat(avg=9000, calls=4), stat(avg=200, calls=50, sid="s2")]), cfg)
    assert (c.level, c.value) == ("ok", 200)
    assert slow_queries_check(reading(slow_hour=[stat(avg=9000, calls=4)]), cfg).level == "ok"


def test_slow_check_unknown_when_stats_unavailable(cfg):
    c = slow_queries_check(reading(engine="aurora-mysql", stats_available=False,
                                   slow_hour=[stat(avg=None, calls=None)]), cfg)
    assert (c.level, c.evidence) == ("unknown",
                                     "Performance Insights reports no statement statistics for aurora-mysql")
    c = slow_queries_check(reading(engine="sqlserver-ee", stats_available=False), cfg)
    assert (c.level, c.evidence) == ("unknown",
                                     "Performance Insights reports no statement statistics for sqlserver-ee")


def test_slow_check_unknown_when_pi_off(cfg):
    for pi, why in ((None, "Performance Insights is off"), (PiReading(enabled=False), "Performance Insights is off"),
                    (PiReading(enabled=True, unavailable=True), "Performance Insights unavailable (read failed)")):
        r = reading(pi=pi, slow_hour=[stat(avg=9000)])
        for check in (slow_queries_check, blocked_sessions_check, open_transactions_check):
            c = check(r, cfg)
            assert (c.level, c.evidence) == ("unknown", why)


def test_slow_evidence_text_cut_to_120(cfg):
    text = "SELECT " + ", ".join(f"col_{i}" for i in range(60)) + "\n  FROM orders"
    c = slow_queries_check(reading(slow_hour=[stat(avg=1200, text=text)]), cfg)
    shown = c.evidence.split(" in the last hour: ", 1)[1].removesuffix(" (warning ≥ 1000 ms)")
    assert len(shown) == 120 and shown.endswith("…") and shown.startswith("SELECT col_0, col_1")
    short = slow_queries_check(reading(slow_hour=[stat(avg=1200, text="SELECT\n  1")]), cfg)
    assert short.evidence.endswith(": SELECT 1 (warning ≥ 1000 ms)")


def test_blocked_median_ignores_single_spike(cfg):
    c = blocked_sessions_check(reading(sessions=sess(blocked=[0, 0, 30, 0, 0], blocked_source="counter")), cfg)
    assert (c.level, c.value) == ("ok", 0)


def test_blocked_uses_last_five_minutes(cfg):
    r = reading(sessions=sess(blocked=[50, 50, 50, 0, 0, 0, 0, 0], blocked_source="counter"))
    assert blocked_sessions_check(r, cfg).level == "ok"


def test_blocked_three_of_five_warns(cfg):
    c = blocked_sessions_check(reading(sessions=sess(blocked=[6, 7, 0, 8, 0], blocked_source="counter")), cfg)
    assert (c.level, c.value, c.threshold) == ("warning", 6, 5)
    assert c.evidence == "Blocked sessions: 6 (median, last 5 min; warning ≥ 5)"
    c = blocked_sessions_check(reading(sessions=sess(blocked=[25, 30, 22, 0, 21], blocked_source="counter")), cfg)
    assert (c.level, c.evidence) == ("critical", "Blocked sessions: 22 (median, last 5 min; critical ≥ 20)")


def test_blocked_mysql_wording(cfg):
    r = reading(engine="aurora-mysql", sessions=sess(blocked=[12.2, 11.8, 12.0, 12.4, 0.5],
                                                     blocked_source="lock_wait_load"))
    c = blocked_sessions_check(r, cfg)
    assert c.level == "warning"
    assert c.evidence == "Sessions waiting on locks: 12 (average active sessions, median, last 5 min; warning ≥ 5)"


def test_open_txn_max_over_5_min(cfg):
    r = reading(sessions=sess(idle_in_txn_max=[10, 950, 20, 30, 40], idle_in_txn_count=[1, 3, 2, 1, 1]))
    c = open_transactions_check(r, cfg)
    assert (c.level, c.value, c.threshold) == ("critical", 950, 900)
    assert c.evidence == "Transaction idle and open for 950 s (3 sessions idle in transaction; critical ≥ 900 s)"
    r = reading(sessions=sess(idle_in_txn_max=[1240, 0, 0, 0, 0], idle_in_txn_count=[1, 0, 0, 0, 0]))
    assert open_transactions_check(r, cfg).evidence == (
        "Transaction idle and open for 1,240 s (1 session idle in transaction; critical ≥ 900 s)")
    r = reading(sessions=sess(idle_in_txn_max=[400], unavailable={"idle_in_txn_count": "x"}))
    assert open_transactions_check(r, cfg).evidence == "Transaction idle and open for 400 s (warning ≥ 300 s)"
    r = reading(sessions=sess(idle_in_txn_max=[2000, 10, 10, 10, 10, 10]))
    assert open_transactions_check(r, cfg).level == "ok"


def test_open_txn_unknown_on_mysql(cfg):
    for engine in ("mysql", "aurora-mysql", "mariadb"):
        c = open_transactions_check(reading(engine=engine, sessions=sess(blocked=[0.0])), cfg)
        assert (c.level, c.evidence) == ("unknown", "Performance Insights has no transaction-age counter for MySQL")


def test_missing_counter_unknown_never_ok(cfg):
    why = "Performance Insights doesn't report db.Locks.num_blocked_sessions or db.Transactions.blocked_transactions"
    r = reading(sessions=sess(unavailable={"blocked": why,
                                           "idle_in_txn_max": "Performance Insights doesn't report x"}))
    assert (blocked_sessions_check(r, cfg).level, blocked_sessions_check(r, cfg).evidence) == ("unknown", why)
    c = open_transactions_check(r, cfg)
    assert (c.level, c.evidence) == ("unknown", "Performance Insights doesn't report x")
    empty = reading(sessions=sess(blocked=[], idle_in_txn_max=[]))
    assert blocked_sessions_check(empty, cfg).level == "unknown"
    assert open_transactions_check(empty, cfg).level == "unknown"
    none = reading(sessions=None)
    assert blocked_sessions_check(none, cfg).level == "unknown" and blocked_sessions_check(none, cfg).evidence


def test_new_checks_unknown_without_pi_in_run_checks(cfg):
    out = _run(_r(), cfg)
    assert [out[n].level for n in ("slow_queries", "blocked_sessions", "open_transactions")] == ["unknown"] * 3


def test_check_order_matches_spec(cfg):
    assert CHECK_ORDER == ("cpu", "memory", "connections", "latency", "slow_queries", "blocked_sessions",
                           "open_transactions", "storage", "status", "backups", "maintenance", "alarms", "anomaly")
    assert tuple(c.name for c in run_checks(reading(), NO_BASE, NO_FC, cfg, NOW)) == CHECK_ORDER


def test_cluster_takes_worst_member_for_new_checks(cfg):
    m1 = run_checks(reading(identifier="prod-orders-db-1", sessions=sess(blocked=[0] * 5, blocked_source="counter")),
                    NO_BASE, NO_FC, cfg, NOW)
    m2 = run_checks(reading(identifier="prod-orders-db-2", sessions=sess(blocked=[9] * 5, blocked_source="counter"),
                            slow_hour=[stat(avg=1500)]), NO_BASE, NO_FC, cfg, NOW)
    cl = _r("prod-orders", engine="aurora-postgresql")
    out = _by(cluster_checks(cl, {"prod-orders-db-1": m1, "prod-orders-db-2": m2}, cfg, NOW))
    assert out["blocked_sessions"].evidence == "prod-orders-db-2: Blocked sessions: 9 (median, last 5 min; warning ≥ 5)"
    assert out["slow_queries"].evidence.startswith("prod-orders-db-2: Slow statement: 1.5 s per call")
    assert out["open_transactions"].level == "unknown"


def test_sessions_entry(cfg):
    start, end = NOW - timedelta(minutes=5), NOW - timedelta(seconds=30)
    r = reading(pi_window=(start, end), sessions=sess(
        blocked=[0, 1, 2, 3, 4, 5], blocked_source="counter", idle_in_txn_max=[900, 10, 700, 10, 10, 10],
        idle_in_txn_count=[90, 20, 20, 20, 20, 20], idle=[290] * 6, total=[500] * 6,
        unavailable={"deadlocks": "Performance Insights doesn't report db.Concurrency.deadlocks"}))
    e = sessions_entry(r, NOW)
    assert e == {"instance": "prod-orders-db-1", "blocked": 3, "blocked_source": "counter",
                 "idle_in_txn_max_seconds": 700, "idle_in_txn_count": 20, "idle_share": 0.62,
                 "as_of": "2026-12-08T11:59:30.000Z",
                 "unavailable_reasons": {"deadlocks": "Performance Insights doesn't report db.Concurrency.deadlocks"}}


def test_sessions_entry_idle_share_uses_each_series_own_last_five(cfg):
    # MySQL: idle has only the minutes where both counters existed, so it is shorter than total
    r = reading(engine="aurora-mysql", sessions=sess(idle=[100, 100, 100], total=[1000, 1000, 200, 200, 200, 200, 200]))
    e = sessions_entry(r, NOW)
    assert e["idle_share"] == 0.5 and e["as_of"] == "2026-12-08T12:00:00.000Z"
    assert e["idle_in_txn_max_seconds"] is None and e["blocked"] is None


def test_sessions_entry_none_without_sessions(cfg):
    assert sessions_entry(_r(), NOW) is None
    assert sessions_entry(reading(sessions=None), NOW) is None
    assert sessions_entry(reading(pi=PiReading(enabled=True, unavailable=True)), NOW) is None


def test_slow_check_ok_when_instance_ran_no_statements(cfg):
    for engine in ("postgres", "aurora-mysql"):
        c = slow_queries_check(reading(engine=engine, stats_available=False, slow_hour=[]), cfg)
        assert (c.level, c.value, c.evidence) == ("ok", None, None)


# --- the recent window: minute-based checks judge only the last `recent_minutes` minutes ---------------------

_BAD_THEN_GOOD = {  # an hour of minutes, oldest first: bad 40-20 minutes ago, fine for the last 10
    "cpu": ("cpu", 95.0, 10.0),
    "memory": ("memory_bytes", 0.05 * 16 * GIB, 0.5 * 16 * GIB),
    "connections": ("connections", 95.0, 10.0),
    "latency": ("read_latency_ms", 80.0, 2.0),
}


def _hour(bad, good, bad_minutes):
    """60 one-minute points: `good`, except `bad` for `bad_minutes` (a set of minutes-ago, 1 = the latest)."""
    return [bad if 60 - i in bad_minutes else good for i in range(60)]


@pytest.mark.parametrize("check", list(_BAD_THEN_GOOD))
def test_a_problem_older_than_the_recent_window_no_longer_counts(cfg, check):
    assert cfg.recent_minutes == 10
    key, bad, good = _BAD_THEN_GOOD[check]
    r = _r(minute={key: _hour(bad, good, set(range(20, 41)))})
    assert _run(r, cfg)[check].level == "ok"


@pytest.mark.parametrize("check", list(_BAD_THEN_GOOD))
def test_a_problem_inside_the_recent_window_still_counts(cfg, check):
    key, bad, good = _BAD_THEN_GOOD[check]
    r = _r(minute={key: _hour(bad, good, set(range(1, 11)))})
    assert _run(r, cfg)[check].level == "critical"


def test_one_bad_minute_at_the_edge_of_the_window_counts_for_memory(cfg):
    key, bad, good = _BAD_THEN_GOOD["memory"]
    assert _run(_r(minute={key: _hour(bad, good, {10})}), cfg)["memory"].level == "critical"
    assert _run(_r(minute={key: _hour(bad, good, {11})}), cfg)["memory"].level == "ok"

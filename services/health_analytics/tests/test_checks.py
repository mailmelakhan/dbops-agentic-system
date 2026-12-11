from datetime import UTC, datetime, timedelta

import pytest
from dbops_core.scope import ScopedDb
from health_analytics.baseline import BaselineResult
from health_analytics.checks import alarm_level, cluster_checks, level_for, p95, run_checks
from health_analytics.config import Threshold
from health_analytics.forecast import ForecastResult
from health_analytics.model import DbReading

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

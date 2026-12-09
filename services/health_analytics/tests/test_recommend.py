from datetime import UTC, datetime

from dbops_core.scope import ScopedDb
from health_analytics.baseline import BaselineResult
from health_analytics.checks import run_checks
from health_analytics.forecast import ForecastResult
from health_analytics.model import DbReading, PiReading
from health_analytics.recommend import merge_cluster, recommendations

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
NO_BASE = {k: BaselineResult("building", 5) for k in ("cpu", "connections", "latency", "memory")}
T_STORAGE = "Increase storage or enable storage autoscaling"
T_UPGRADE = "Upgrade instance size"
T_CPU = "Investigate high CPU"
T_POOL = "Add a connection pooler (RDS Proxy or PgBouncer)"
T_BACKUP = "Enable automated backups"
STMTS = [(f"SELECT {i}", 0.1) for i in range(7)]


def _r(**kw):
    db = ScopedDb("us-east-1", "prod-db", "instance", "postgres", "db.r6g.large", "available", None, (), "arn", True)
    base = {"db": db, "status": "available", "instance_class": "db.r6g.large", "engine": "postgres", "env": "prod",
            "backup_retention": 7, "max_connections": 100}
    base.update(kw)
    return DbReading(**base)


def _recs(r, cfg, base=NO_BASE, fc=None):
    fc = fc or ForecastResult()
    return recommendations(r, run_checks(r, base, fc, cfg, NOW), base, fc, cfg)


def _by(recs):
    return {x["title"]: x for x in recs}


def test_no_rule_fires_on_missing_data(cfg):
    assert _recs(_r(backup_retention=None), cfg) == []


def test_storage_fires_warning_and_critical(cfg):
    w = _by(_recs(_r(), cfg, fc=ForecastResult(used_pct=82.0, free_gb=10.0)))[T_STORAGE]
    assert w["severity"] == "warning" and "82" in w["evidence"][0]
    c = _by(_recs(_r(), cfg, fc=ForecastResult(used_pct=91.0)))[T_STORAGE]
    assert c["severity"] == "critical"
    d = _by(_recs(_r(), cfg, fc=ForecastResult(used_pct=50.0, days_to_full=cfg.alert_days_to_full)))[T_STORAGE]
    assert d["severity"] == "critical" and any("day" in e for e in d["evidence"])


def test_storage_not_fired(cfg):
    assert T_STORAGE not in _by(_recs(_r(), cfg, fc=ForecastResult(used_pct=50.0, days_to_full=400)))


def test_upgrade_fires_without_pi(cfg):
    r = _r(hourly={"cpu": [90.0] * 24})
    u = _by(_recs(r, cfg))[T_UPGRADE]
    assert u["severity"] == "warning"
    assert "Performance Insights is off; top statements unavailable" in u["evidence"]


def test_upgrade_suppressed_by_dominant_statement(cfg):
    r = _r(hourly={"cpu": [90.0] * 24}, pi=PiReading(True, [("SELECT big", 0.6)]))
    assert T_UPGRADE not in _by(_recs(r, cfg))


def test_upgrade_fires_with_spread_pi(cfg):
    r = _r(hourly={"cpu": [90.0] * 24}, pi=PiReading(True, [("SELECT a", 0.5)]))
    assert T_UPGRADE in _by(_recs(r, cfg))


def test_upgrade_not_fired_when_one_hour_low_or_short(cfg):
    assert T_UPGRADE not in _by(_recs(_r(hourly={"cpu": [90.0] * 23 + [10.0]}), cfg))
    assert T_UPGRADE not in _by(_recs(_r(hourly={"cpu": [90.0] * 5}), cfg))


def test_high_cpu_with_pi_carries_five_statements(cfg):
    r = _r(minute={"cpu": [88.0] * 60}, pi=PiReading(True, STMTS))
    c = _by(_recs(r, cfg))[T_CPU]
    assert c["severity"] == "critical"
    assert c["evidence"][0] == "CPU p95 over 1 h: 88% (CloudWatch)"
    stmts = [e for e in c["evidence"] if e.startswith("Top statement")]
    assert len(stmts) == 5 and "(Performance Insights): SELECT 0" in stmts[0] and "10%" in stmts[0]


def test_high_cpu_pi_off_and_warning(cfg):
    r = _r(minute={"cpu": [75.0] * 60}, pi=PiReading(False))
    c = _by(_recs(r, cfg))[T_CPU]
    assert c["severity"] == "warning"
    assert c["evidence"][-1] == "Performance Insights is off; top statements unavailable"


def test_pi_unavailable_is_not_reported_as_off(cfg):
    """R23: a PI read that failed says so; it never claims PI is off."""
    unavailable = PiReading(True, unavailable=True)
    c = _by(_recs(_r(minute={"cpu": [75.0] * 60}, pi=unavailable), cfg))[T_CPU]
    assert c["evidence"][-1] == "Performance Insights unavailable (read failed)"
    u = _by(_recs(_r(hourly={"cpu": [90.0] * 24}, pi=unavailable), cfg))[T_UPGRADE]
    assert "Performance Insights unavailable (read failed)" in u["evidence"]
    assert not any("is off" in e for e in c["evidence"] + u["evidence"])


def test_high_cpu_by_anomaly(cfg):
    base = {**NO_BASE, "cpu": BaselineResult("anomaly", 200, 20.0, 2.0, 40.0)}
    c = _by(_recs(_r(minute={"cpu": [40.0] * 60}), cfg, base))[T_CPU]
    assert c["severity"] == "warning" and any("baseline" in e for e in c["evidence"])


def test_high_cpu_not_fired(cfg):
    assert T_CPU not in _by(_recs(_r(minute={"cpu": [30.0] * 60}), cfg))


def test_pooler(cfg):
    p = _by(_recs(_r(minute={"connections": [80.0] * 10}), cfg))[T_POOL]
    assert p["severity"] == "warning"
    assert "Idle-session count not checked until part 5" in p["evidence"]
    assert any("80%" in e and "CloudWatch" in e for e in p["evidence"])
    assert T_POOL not in _by(_recs(_r(minute={"connections": [10.0] * 10}), cfg))


def test_backups(cfg):
    b = _by(_recs(_r(backup_retention=0), cfg))[T_BACKUP]
    assert b["severity"] == "critical" and b["evidence"]
    assert T_BACKUP not in _by(_recs(_r(backup_retention=7), cfg))


def _all_firing(cfg):
    r = _r(backup_retention=0, minute={"cpu": [90.0] * 60, "connections": [90.0] * 5}, hourly={"cpu": [90.0] * 24})
    return _recs(r, cfg, fc=ForecastResult(used_pct=95.0, days_to_full=3))


def test_every_recommendation_has_evidence(cfg):
    recs = _all_firing(cfg)
    assert {x["title"] for x in recs} == {T_STORAGE, T_UPGRADE, T_CPU, T_POOL, T_BACKUP}
    assert all(x["evidence"] and x["suggested_action"] for x in recs)


def test_ordering(cfg):
    recs = _all_firing(cfg)
    keys = [({"critical": 0, "warning": 1, "info": 2}[x["severity"]], x["title"]) for x in recs]
    assert keys == sorted(keys) and recs[0]["severity"] == "critical" and recs[-1]["severity"] == "warning"


def test_merge_cluster_keeps_worst_per_title():
    def rec(sev, ev):
        return {"title": T_CPU, "severity": sev, "evidence": [ev], "suggested_action": "x"}
    other = {"title": T_BACKUP, "severity": "critical", "evidence": ["e"], "suggested_action": "y"}
    out = merge_cluster({"a": [rec("warning", "w")], "b": [rec("critical", "c"), other]})
    assert [x["title"] for x in out] == [T_BACKUP, T_CPU]
    cpu = out[1]
    assert cpu["severity"] == "critical" and cpu["evidence"] == ["b: c"]

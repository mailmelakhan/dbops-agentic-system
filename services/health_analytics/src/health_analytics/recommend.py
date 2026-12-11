"""Recommendation rules (spec 8.2). Every recommendation carries the evidence that triggered it."""

from __future__ import annotations

from health_analytics.baseline import BaselineResult
from health_analytics.config import HealthConfig
from health_analytics.forecast import ForecastResult
from health_analytics.model import CheckResult, DbReading

STORAGE = "Increase storage or enable storage autoscaling"
UPGRADE = "Upgrade instance size"
HIGH_CPU = "Investigate high CPU"
POOLER = "Add a connection pooler (RDS Proxy or PgBouncer)"
BACKUPS = "Enable automated backups"
PI_OFF = "Performance Insights is off; top statements unavailable"
PI_UNAVAILABLE = "Performance Insights unavailable (read failed)"
_SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}
_MAX_SHARE = 0.5
_TOP_STATEMENTS = 5
_SUGGESTED = {
    STORAGE: "Raise the allocated storage or enable storage autoscaling before the volume fills.",
    UPGRADE: "Move to a larger instance class, since CPU is saturated and no single statement explains it.",
    HIGH_CPU: "Review the heaviest statements and recent changes driving CPU.",
    POOLER: "Put RDS Proxy or PgBouncer in front of the database to cap and reuse connections.",
    BACKUPS: "Set a backup retention period of at least 1 day so the database can be restored.",
}


def _rec(title: str, severity: str, evidence: list[str]) -> dict:
    return {"title": title, "severity": severity, "evidence": evidence, "suggested_action": _SUGGESTED[title]}


def _check(checks: list[CheckResult], name: str) -> CheckResult | None:
    return next((c for c in checks if c.name == name), None)


def _pi_enabled(r: DbReading) -> bool:
    """PI is on and was read (R23: an unavailable read is neither "on" nor "off")."""
    return r.pi is not None and r.pi.enabled and not r.pi.unavailable


def _no_pi_line(r: DbReading) -> str:
    return PI_UNAVAILABLE if r.pi is not None and r.pi.unavailable else PI_OFF


def _statement_lines(r: DbReading) -> list[str]:
    if not _pi_enabled(r):
        return [_no_pi_line(r)]
    assert r.pi is not None
    return [f"Top statement: {share * 100:.0f}% of DB load (Performance Insights): {text}"
            for text, share in r.pi.statements[:_TOP_STATEMENTS]]


def _storage(fc: ForecastResult, cfg: HealthConfig) -> dict | None:
    t = cfg.thresholds["storage_used_pct"]
    used, days = fc.used_pct, fc.days_to_full
    soon = days is not None and days <= cfg.alert_days_to_full
    if not (used is not None and used >= t.warning) and not soon:
        return None
    critical = soon or (used is not None and used >= t.critical)
    evidence = []
    if used is not None:
        evidence.append(f"Storage {used:.0f}% used (CloudWatch)")
    if days is not None and soon:
        evidence.append("Storage full" if days <= 0 else
                        f"Storage projected full in {days} day{'' if days == 1 else 's'} (CloudWatch trend)")
    return _rec(STORAGE, "critical" if critical else "warning", evidence)


def _upgrade(r: DbReading, cfg: HealthConfig) -> dict | None:
    crit = cfg.thresholds["cpu_pct"].critical
    last = r.hourly.get("cpu", [])[-24:]
    if len(last) < 24 or min(last) < crit:
        return None
    if _pi_enabled(r):
        assert r.pi is not None
        if r.pi.max_share > _MAX_SHARE:
            return None
        pi_line = f"Largest single statement: {r.pi.max_share * 100:.0f}% of DB load (Performance Insights)"
    else:
        pi_line = _no_pi_line(r)
    cpu_line = f"CPU hourly mean ≥ {crit:g}% for the last 24 h, lowest {min(last):.0f}% (CloudWatch)"
    return _rec(UPGRADE, "warning", [cpu_line, pi_line])


def _high_cpu(r: DbReading, checks: list[CheckResult], baselines: dict[str, BaselineResult],
              cfg: HealthConfig) -> dict | None:
    t = cfg.thresholds["cpu_pct"]
    c = _check(checks, "cpu")
    p = c.value if c else None
    b = baselines.get("cpu")
    anomaly = b is not None and b.state == "anomaly"
    high = p is not None and p >= t.warning
    if not high and not anomaly:
        return None
    evidence = []
    if p is not None:
        evidence.append(f"CPU p95 over 1 h: {p:.0f}% (CloudWatch)")
    if anomaly and b is not None and b.std and b.mean is not None and b.latest is not None:
        z = abs(b.latest - b.mean) / b.std
        evidence.append(f"CPU {z:.1f}σ from its {cfg.window_days}-day baseline: {b.latest:.0f}% vs mean "
                        f"{b.mean:.0f}% (CloudWatch)")
    elif anomaly:
        evidence.append(f"CPU deviates from its {cfg.window_days}-day baseline (CloudWatch)")
    evidence += _statement_lines(r)
    return _rec(HIGH_CPU, "critical" if p is not None and p >= t.critical else "warning", evidence)


def _pooler(checks: list[CheckResult], cfg: HealthConfig) -> dict | None:
    c = _check(checks, "connections")
    if c is None or c.value is None or c.value < cfg.thresholds["connections_pct"].warning:
        return None
    return _rec(POOLER, "warning", [f"Connections peaked at {c.value:.0f}% of max_connections over 1 h (CloudWatch)",
                                    "Idle-session count not checked until part 5"])


def _backups(r: DbReading) -> dict | None:
    if r.backup_retention != 0:
        return None
    return _rec(BACKUPS, "critical", ["Backup retention is 0 days (RDS configuration)"])


def _sort(recs: list[dict]) -> list[dict]:
    return sorted(recs, key=lambda x: (_SEVERITY_ORDER[x["severity"]], x["title"]))


def recommendations(reading: DbReading, checks: list[CheckResult], baselines: dict[str, BaselineResult],
                    fc: ForecastResult, cfg: HealthConfig) -> list[dict]:
    found = [_storage(fc, cfg), _upgrade(reading, cfg), _high_cpu(reading, checks, baselines, cfg),
             _pooler(checks, cfg), _backups(reading)]
    return _sort([x for x in found if x])


def merge_cluster(member_recs: dict[str, list[dict]]) -> list[dict]:
    best: dict[str, tuple[str, dict]] = {}
    for member in sorted(member_recs):
        for rec in member_recs[member]:
            cur = best.get(rec["title"])
            if cur is None or _SEVERITY_ORDER[rec["severity"]] < _SEVERITY_ORDER[cur[1]["severity"]]:
                best[rec["title"]] = (member, rec)
    return _sort([{**rec, "evidence": [f"{member}: {e}" for e in rec["evidence"]]} for member, rec in best.values()])

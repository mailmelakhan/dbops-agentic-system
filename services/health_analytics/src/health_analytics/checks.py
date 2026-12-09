"""Per-check results for one reading (spec 7.3)."""

from __future__ import annotations

import math
import re
import statistics
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Literal

from health_analytics.baseline import BaselineResult
from health_analytics.config import HealthConfig, Threshold
from health_analytics.denominators import GIB
from health_analytics.forecast import ForecastResult
from health_analytics.model import CheckResult, DbReading, Level

CHECK_ORDER = ("cpu", "memory", "connections", "latency", "storage", "status", "backups", "maintenance",
               "alarms", "anomaly")
_RANK: dict[str, int] = {"unknown": 0, "ok": 1, "warning": 2, "critical": 3}
_CRITICAL_STATUS = re.compile(r"^(storage-full|failed|incompatible-.*|inaccessible-encryption-credentials)$")
_WARNING_STATUS = {"maintenance", "modifying", "rebooting", "backing-up", "upgrading"}
_ANOMALY_LABELS = (("cpu", "CPU"), ("connections", "Connections"), ("latency", "Latency"),
                   ("memory", "Freeable memory"))


def level_for(value: float | None, t: Threshold) -> Level:
    if value is None:
        return "unknown"
    if t.direction == "below":
        return "critical" if value <= t.critical else "warning" if value <= t.warning else "ok"
    return "critical" if value >= t.critical else "warning" if value >= t.warning else "ok"


def p95(values: list[float]) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=20, method="inclusive")[18]


def alarm_level(alarm: dict) -> Literal["warning", "critical"]:
    name = str(alarm.get("name") or alarm.get("AlarmName") or "")
    return "critical" if name.startswith("dbops-") and name.endswith("-critical") else "warning"


def _g(x: float) -> str:
    return f"{x:g}"


def _shown(v: float, t: Threshold, level: Level) -> str:
    """`v` as evidence text, never across the threshold of a level it didn't reach (or short of one it did): whole
    numbers as before unless rounding would cross a threshold, then floored ("above") / ceiled ("below"), then one
    or two decimals for a fractional threshold."""
    whole = math.floor(v) if t.direction == "above" else math.ceil(v)
    for text, shown in ((f"{v:.0f}", round(v)), (f"{whole}", whole), (f"{v:.1f}", round(v, 1)),
                        (f"{v:.2f}", round(v, 2))):
        if level_for(shown, t) == level:
            return text
    return f"{v:g}"


def _bound(level: Level, t: Threshold, unit: str) -> str:
    limit = t.critical if level == "critical" else t.warning
    return f"({level} {'≤' if t.direction == 'below' else '≥'} {_g(limit)}{unit})"


def _result(name: str, level: Level, text: str, value: float | None, t: Threshold) -> CheckResult:
    if level == "ok":
        return CheckResult(name, level, None, value)
    limit = t.critical if level == "critical" else t.warning
    return CheckResult(name, level, text, value, limit)


def _cpu(r: DbReading, cfg: HealthConfig) -> CheckResult:
    t = cfg.thresholds["cpu_pct"]
    v = p95(r.minute.get("cpu", []))
    lvl = level_for(v, t)
    if v is None:
        return CheckResult("cpu", "unknown")
    return _result("cpu", lvl, f"CPU p95 {_shown(v, t, lvl)}% {_bound(lvl, t, '%')}", v, t)


def _memory(r: DbReading, cfg: HealthConfig) -> CheckResult:
    t = cfg.thresholds["freeable_mem_pct"]
    series = r.minute.get("memory_bytes", [])
    if not series or not r.class_memory_bytes or r.class_memory_bytes <= 0:
        return CheckResult("memory", "unknown")
    v = min(series) / r.class_memory_bytes * 100
    lvl = level_for(v, t)
    size = f"{r.class_memory_bytes / GIB:g} GiB"
    return _result("memory", lvl, f"Freeable memory {_shown(v, t, lvl)}% of {size} {_bound(lvl, t, '%')}", v, t)


def _connections(r: DbReading, cfg: HealthConfig) -> CheckResult:
    t = cfg.thresholds["connections_pct"]
    series = r.minute.get("connections", [])
    if not series or not r.max_connections or r.max_connections <= 0:
        return CheckResult("connections", "unknown")
    v = max(series) / r.max_connections * 100
    lvl = level_for(v, t)
    text = f"Connections {_shown(v, t, lvl)}% of {r.max_connections} {_bound(lvl, t, '%')}"
    return _result("connections", lvl, text, v, t)


def _latency(r: DbReading, cfg: HealthConfig) -> CheckResult:
    t = cfg.thresholds["latency_ms"]
    vals = [p for k in ("read_latency_ms", "write_latency_ms", "commit_latency_ms")
            if (p := p95(r.minute.get(k, []))) is not None]
    if not vals:
        return CheckResult("latency", "unknown")
    v = max(vals)
    lvl = level_for(v, t)
    return _result("latency", lvl, f"Latency p95 {_shown(v, t, lvl)} ms {_bound(lvl, t, ' ms')}", v, t)


def _storage(r: DbReading, fc: ForecastResult, cfg: HealthConfig) -> CheckResult:
    if r.engine.startswith("aurora") or r.db.kind == "cluster" or fc.used_pct is None:
        return CheckResult("storage", "unknown")
    t = cfg.thresholds["storage_used_pct"]
    lvl = level_for(fc.used_pct, t)
    text = f"Storage {_shown(fc.used_pct, t, lvl)}% used {_bound(lvl, t, '%')}"
    out = _result("storage", lvl, text, fc.used_pct, t)
    days = fc.days_to_full
    if days is not None and days <= cfg.alert_days_to_full:
        text = "Storage full" if days <= 0 else f"Storage full in {days} day{'' if days == 1 else 's'}"
        return CheckResult("storage", "critical", text, float(days), float(cfg.alert_days_to_full))
    return out


def status_check(r: DbReading) -> CheckResult:
    s = (r.status or "").lower()
    if _CRITICAL_STATUS.match(s):
        return CheckResult("status", "critical", f"Status {s}")
    if s in _WARNING_STATUS:
        return CheckResult("status", "warning", f"Status {s}")
    return CheckResult("status", "ok")


def backups_check(r: DbReading, now: datetime) -> CheckResult:
    if r.backup_retention is None:
        return CheckResult("backups", "unknown")
    if r.backup_retention == 0:
        return CheckResult("backups", "critical", "Backup retention 0 days", 0.0)
    if r.latest_restorable is not None:
        hours = (now - r.latest_restorable) / timedelta(hours=1)
        if hours > 24:
            return CheckResult("backups", "warning", f"Latest restorable time {hours:.0f} h ago", hours, 24.0)
    return CheckResult("backups", "ok")


def maintenance_check(r: DbReading, now: datetime) -> CheckResult:
    due = r.forced_maintenance_due
    if due is not None and due - now <= timedelta(days=7):
        return CheckResult("maintenance", "warning", f"Forced maintenance due {due.date().isoformat()}")
    return CheckResult("maintenance", "ok")


def alarms_check(r: DbReading) -> CheckResult:
    worst: CheckResult | None = None
    for a in r.alarms:
        if (a.get("state") or a.get("StateValue")) != "ALARM":
            continue
        lvl = alarm_level(a)
        if worst is None or _RANK[lvl] > _RANK[worst.level]:
            name = a.get("name") or a.get("AlarmName")
            worst = CheckResult("alarms", lvl, f"Alarm {name} in ALARM")
    return worst or CheckResult("alarms", "ok")


def _anomaly(baselines: dict[str, BaselineResult], cfg: HealthConfig) -> CheckResult:
    known = [b for b in baselines.values() if b.state != "building"]
    if not known:
        return CheckResult("anomaly", "unknown")
    for key, label in _ANOMALY_LABELS:
        b = baselines.get(key)
        if b and b.state == "anomaly" and b.std and b.mean is not None and b.latest is not None:
            z = (b.latest - b.mean) / b.std
            way = "above" if z > 0 else "below"
            return CheckResult("anomaly", "warning",
                               f"{label} {abs(z):.1f}σ {way} its {cfg.window_days}-day baseline", abs(z), cfg.sigma)
    return CheckResult("anomaly", "ok")


def run_checks(reading: DbReading, baselines: dict[str, BaselineResult], fc: ForecastResult, cfg: HealthConfig,
               now: datetime) -> list[CheckResult]:
    return [_cpu(reading, cfg), _memory(reading, cfg), _connections(reading, cfg), _latency(reading, cfg),
            _storage(reading, fc, cfg), status_check(reading), backups_check(reading, now),
            maintenance_check(reading, now), alarms_check(reading), _anomaly(baselines, cfg)]


def _worst(results: list[tuple[str | None, CheckResult]], name: str) -> CheckResult:
    best_prefix, best = None, None
    for prefix, c in results:
        if best is None or _RANK[c.level] > _RANK[best.level]:
            best_prefix, best = prefix, c
    if best is None:
        return CheckResult(name, "unknown")
    if best_prefix and best.evidence:
        return CheckResult(best.name, best.level, f"{best_prefix}: {best.evidence}", best.value, best.threshold)
    return best


def cluster_alarms_check(alarms: list[dict], members: dict[str, tuple[list[dict], list[CheckResult]]]) -> CheckResult:
    """A cluster's alarms check from its combined alarm list and its members' (alarms, checks), as `evaluate_cluster`
    builds it: the worst member alarms check (prefixed with the member), or the cluster's own alarms' if worse."""
    member_names = {a.get("name") for alarms_, _ in members.values() for a in alarms_}
    best = _worst([(m, c) for m, (_, checks) in members.items() for c in checks if c.name == "alarms"], "alarms")
    own = alarms_check(SimpleNamespace(alarms=[a for a in alarms if a.get("name") not in member_names]))
    return own if _RANK[own.level] > _RANK[best.level] else best


def cluster_checks(cluster: DbReading, members: dict[str, list[CheckResult]], cfg: HealthConfig,
                   now: datetime) -> list[CheckResult]:
    own = {"status": status_check(cluster), "backups": backups_check(cluster, now),
           "maintenance": maintenance_check(cluster, now)}
    out = []
    for name in CHECK_ORDER:
        if name == "storage":
            out.append(CheckResult("storage", "unknown"))
            continue
        cands: list[tuple[str | None, CheckResult]] = [(None, own[name])] if name in own else []
        for member, checks in members.items():
            cands.extend((member, c) for c in checks if c.name == name)
        out.append(_worst(cands, name))
    return out

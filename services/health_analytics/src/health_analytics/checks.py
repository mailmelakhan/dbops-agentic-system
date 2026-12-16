"""Per-check results for one reading (spec 7.3)."""

from __future__ import annotations

import math
import re
import statistics
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Literal

from dbops_core.db import iso

from health_analytics.baseline import BaselineResult
from health_analytics.config import HealthConfig, Threshold
from health_analytics.denominators import GIB
from health_analytics.forecast import ForecastResult
from health_analytics.model import CheckResult, DbReading, Level, SessionReading
from health_analytics.pi_stats import engine_family

CHECK_ORDER = ("cpu", "memory", "connections", "latency", "slow_queries", "blocked_sessions", "open_transactions",
               "storage", "status", "backups", "maintenance", "alarms", "anomaly")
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


def _limit(level: Level, t: Threshold, unit: str) -> str:
    limit = t.critical if level == "critical" else t.warning
    return f"{level} {'≤' if t.direction == 'below' else '≥'} {_g(limit)}{unit}"


def _bound(level: Level, t: Threshold, unit: str) -> str:
    return f"({_limit(level, t, unit)})"


def _result(name: str, level: Level, text: str, value: float | None, t: Threshold) -> CheckResult:
    if level == "ok":
        return CheckResult(name, level, None, value)
    limit = t.critical if level == "critical" else t.warning
    return CheckResult(name, level, text, value, limit)


def _recent(r: DbReading, key: str, cfg: HealthConfig) -> list[float]:
    """The latest `recent_minutes` 1-minute points of `key` (oldest first): what the minute-based checks judge."""
    series = r.minute.get(key) or []
    return list(series[-cfg.recent_minutes:])


def _cpu(r: DbReading, cfg: HealthConfig) -> CheckResult:
    t = cfg.thresholds["cpu_pct"]
    v = p95(_recent(r, "cpu", cfg))
    lvl = level_for(v, t)
    if v is None:
        return CheckResult("cpu", "unknown")
    return _result("cpu", lvl, f"CPU p95 {_shown(v, t, lvl)}% {_bound(lvl, t, '%')}", v, t)


def _memory(r: DbReading, cfg: HealthConfig) -> CheckResult:
    t = cfg.thresholds["freeable_mem_pct"]
    series = _recent(r, "memory_bytes", cfg)
    if not series or not r.class_memory_bytes or r.class_memory_bytes <= 0:
        return CheckResult("memory", "unknown")
    v = min(series) / r.class_memory_bytes * 100
    lvl = level_for(v, t)
    size = f"{r.class_memory_bytes / GIB:g} GiB"
    return _result("memory", lvl, f"Freeable memory {_shown(v, t, lvl)}% of {size} {_bound(lvl, t, '%')}", v, t)


def _connections(r: DbReading, cfg: HealthConfig) -> CheckResult:
    t = cfg.thresholds["connections_pct"]
    series = _recent(r, "connections", cfg)
    if not series or not r.max_connections or r.max_connections <= 0:
        return CheckResult("connections", "unknown")
    v = max(series) / r.max_connections * 100
    lvl = level_for(v, t)
    text = f"Connections {_shown(v, t, lvl)}% of {r.max_connections} {_bound(lvl, t, '%')}"
    return _result("connections", lvl, text, v, t)


def _latency(r: DbReading, cfg: HealthConfig) -> CheckResult:
    t = cfg.thresholds["latency_ms"]
    vals = [p for k in ("read_latency_ms", "write_latency_ms", "commit_latency_ms")
            if (p := p95(_recent(r, k, cfg))) is not None]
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


# --- Performance Insights checks (part 5 spec 8.2, 8.4, 8.5) ------------------------------------------------------

LAST_MINUTES = 5
_TEXT_MAX = 120
_PI_OFF = "Performance Insights is off"
_PI_FAILED = "Performance Insights unavailable (read failed)"
_NO_SESSIONS = "Performance Insights reported no session counters for this poll"
_NO_TXN_AGE_MYSQL = "Performance Insights has no transaction-age counter for MySQL"


def _last(series: list[float] | None) -> list[float]:
    return list(series[-LAST_MINUTES:]) if series else []


def _pi_reason(r: DbReading) -> str | None:
    """Why PI gives nothing for this reading at all, or None when PI was read."""
    if r.pi is None or not r.pi.enabled:
        return _PI_OFF
    if r.pi.unavailable:
        return _PI_FAILED
    return None


def _unknown(name: str, why: str) -> CheckResult:
    return CheckResult(name, "unknown", why)


def _series(r: DbReading, field: str) -> tuple[list[float], str | None]:
    """The last 5 minutes of a session series, or ([], the reason it's missing). A missing counter is never zero."""
    s = r.sessions
    if s is None:
        return [], _NO_SESSIONS
    pts = _last(getattr(s, field))
    if not pts:
        return [], s.unavailable.get(field) or f"Performance Insights reported no {field} values for the last 5 min"
    return pts, None


def _commas(text: str) -> str:
    return f"{int(text):,}" if text.lstrip("-").isdigit() else text


def _duration(ms: float, t: Threshold, level: Level) -> str:
    """`6.2 s` at or above 1000 ms, else `850 ms`; never shown across a threshold the value didn't reach."""
    if ms < 1000:
        return f"{_shown(ms, t, level)} ms"
    for places in (1, 2, 3):
        if level_for(round(ms / 1000, places) * 1000, t) == level:
            return f"{ms / 1000:.{places}f} s"
    return f"{ms / 1000:g} s"


def _statement_text(text: str) -> str:
    """Whitespace collapsed to one line and cut to 120 characters (ending in an ellipsis when cut)."""
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= _TEXT_MAX else one_line[:_TEXT_MAX - 1] + "…"


def slow_queries_check(r: DbReading, cfg: HealthConfig) -> CheckResult:
    """The highest average time per call among the last hour's statements with at least `min_calls_per_hour` calls
    per hour (calls_per_sec x 3600, spec 8.2). Unknown, with the reason as evidence, when PI is off or failed, the engine has no per-statement stats,
    or the hour has statements but none carries stats (and this poll's window had none). An instance of a known
    engine family that ran no statements in the hour is ok with no value."""
    if (why := _pi_reason(r)) is not None:
        return _unknown("slow_queries", why)
    no_stats = _unknown("slow_queries", f"Performance Insights reports no statement statistics for {r.engine}")
    if engine_family(r.engine) is None:
        return no_stats
    if not r.slow_hour:  # the instance ran no statements in the last hour: nothing is slow
        return CheckResult("slow_queries", "ok")
    if not r.stats_available and all(s.avg_ms_per_call is None for s in r.slow_hour):
        return no_stats
    t = cfg.thresholds["slow_query_ms"]
    frequent = [s for s in r.slow_hour if s.avg_ms_per_call is not None and s.calls_per_hour is not None
                and s.calls_per_hour >= cfg.min_calls_per_hour]
    if not frequent:
        return CheckResult("slow_queries", "ok")
    worst = max(frequent, key=lambda s: s.avg_ms_per_call or 0.0)
    v = float(worst.avg_ms_per_call or 0.0)
    lvl = level_for(v, t)
    user = f", user {worst.users[0]['user']}" if worst.users and worst.users[0].get("user") else ""
    text = (f"Slow statement: {_duration(v, t, lvl)} per call, {worst.calls_per_hour or 0.0:.0f} calls in the last hour{user}: "
            f"{_statement_text(worst.text)} {_bound(lvl, t, ' ms')}")
    return _result("slow_queries", lvl, text, v, t)


def blocked_sessions_check(r: DbReading, cfg: HealthConfig) -> CheckResult:
    """The median of the per-minute blocked values over the last 5 minutes (spec 8.4): at least 3 of the 5 minutes
    must be elevated. On MySQL the value is the average active sessions on lock waits."""
    if (why := _pi_reason(r)) is not None:
        return _unknown("blocked_sessions", why)
    pts, why = _series(r, "blocked")
    if why is not None:
        return _unknown("blocked_sessions", why)
    t = cfg.thresholds["blocked_sessions"]
    v = float(statistics.median(pts))
    lvl = level_for(v, t)
    shown = _shown(v, t, lvl)
    if r.sessions is not None and r.sessions.blocked_source == "lock_wait_load":
        text = (f"Sessions waiting on locks: {shown} (average active sessions, median, last 5 min; "
                f"{_limit(lvl, t, '')})")
    else:
        text = f"Blocked sessions: {shown} (median, last 5 min; {_limit(lvl, t, '')})"
    return _result("blocked_sessions", lvl, text, v, t)


def open_transactions_check(r: DbReading, cfg: HealthConfig) -> CheckResult:
    """The highest idle-in-transaction time over the last 5 minutes (spec 8.5). Postgres only: PI has no
    transaction-age counter for MySQL."""
    if (why := _pi_reason(r)) is not None:
        return _unknown("open_transactions", why)
    if engine_family(r.engine) == "mysql":
        return _unknown("open_transactions", _NO_TXN_AGE_MYSQL)
    pts, why = _series(r, "idle_in_txn_max")
    if why is not None:
        return _unknown("open_transactions", why)
    t = cfg.thresholds["longest_txn_seconds"]
    v = float(max(pts))
    lvl = level_for(v, t)
    counts = _last(r.sessions.idle_in_txn_count if r.sessions else None)
    detail = _limit(lvl, t, " s")
    if counts:
        n = round(max(counts))
        detail = f"{n} session{'' if n == 1 else 's'} idle in transaction; {detail}"
    text = f"Transaction idle and open for {_commas(_shown(v, t, lvl))} s ({detail})"
    return _result("open_transactions", lvl, text, v, t)


def _mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def idle_sessions(s: SessionReading, engine: str) -> tuple[float | None, float | None]:
    """(mean idle sessions, mean total sessions) over the last 5 minutes, or None where a counter is missing.

    Each mean is taken over its own series' last 5 points: on MySQL `idle` holds only the minutes where both
    Threads_connected and Threads_running had a point, so it can be shorter than `total` and the two series are
    never zipped. On Postgres, sessions idle in transaction count as idle (spec 8.6)."""
    idle, total = _mean(_last(s.idle)), _mean(_last(s.total))
    if idle is not None and engine_family(engine) == "postgres":
        idle += _mean(_last(s.idle_in_txn_count)) or 0.0
    return idle, total


def idle_share(s: SessionReading, engine: str) -> float | None:
    """mean(last 5 idle) / mean(last 5 total), capped at 1; None when either is missing or total is 0."""
    idle, total = idle_sessions(s, engine)
    if idle is None or not total:
        return None
    return min(idle / total, 1.0)


def _rounded(x: float | None, places: int = 2) -> float | None:
    return None if x is None else round(x, places)


def sessions_entry(r: DbReading, now: datetime) -> dict | None:
    """The fleet payload's per-instance `sessions` entry, or None when PI gave no session counters (PI off, read
    failed, or no window this poll). blocked = median, idle_in_txn_max_seconds and idle_in_txn_count = max,
    idle_share = mean idle / mean total, all over the last 5 minutes. `as_of` is the end of the PI window read."""
    s = r.sessions
    if s is None or _pi_reason(r) is not None:
        return None
    blocked, txn_max, txn_count = _last(s.blocked), _last(s.idle_in_txn_max), _last(s.idle_in_txn_count)
    return {"instance": r.db.identifier,
            "blocked": _rounded(statistics.median(blocked)) if blocked else None,
            "blocked_source": s.blocked_source,
            "idle_in_txn_max_seconds": _rounded(max(txn_max)) if txn_max else None,
            "idle_in_txn_count": _rounded(max(txn_count)) if txn_count else None,
            "idle_share": _rounded(idle_share(s, r.engine)),
            "as_of": iso(r.pi_window[1] if r.pi_window else now),
            "unavailable_reasons": dict(s.unavailable)}


def run_checks(reading: DbReading, baselines: dict[str, BaselineResult], fc: ForecastResult, cfg: HealthConfig,
               now: datetime) -> list[CheckResult]:
    return [_cpu(reading, cfg), _memory(reading, cfg), _connections(reading, cfg), _latency(reading, cfg),
            slow_queries_check(reading, cfg), blocked_sessions_check(reading, cfg),
            open_transactions_check(reading, cfg), _storage(reading, fc, cfg), status_check(reading),
            backups_check(reading, now), maintenance_check(reading, now), alarms_check(reading),
            _anomaly(baselines, cfg)]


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

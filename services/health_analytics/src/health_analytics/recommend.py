"""Recommendation rules (spec 8.2). Every recommendation carries the evidence that triggered it."""

from __future__ import annotations

from health_analytics.baseline import BaselineResult
from health_analytics.checks import _NO_SESSIONS, LAST_MINUTES, _pi_reason, idle_sessions, idle_share
from health_analytics.config import HealthConfig
from health_analytics.forecast import ForecastResult
from health_analytics.model import CheckResult, DbReading, SlowStat
from health_analytics.pi_stats import LOCK_WAIT_PREFIXES

STORAGE = "Increase storage or enable storage autoscaling"
UPGRADE = "Upgrade instance size"
HIGH_CPU = "Investigate high CPU"
POOLER = "Add a connection pooler (RDS Proxy or PgBouncer)"
BACKUPS = "Enable automated backups"
SLOW = "Review slow statement with the owning team"
BLOCKING = "Find the blocking session"
OPEN_TXN = "Review transactions left open"
PI_OFF = "Performance Insights is off; top statements unavailable"
PI_UNAVAILABLE = "Performance Insights unavailable (read failed)"
_SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}
_MAX_SHARE = 0.5
_TOP_STATEMENTS = 5
_SLOW_STATEMENTS = 3
_LOCK_STATEMENTS = 3
_LOCK_EVENTS = 3
_SUGGESTED = {
    STORAGE: "Raise the allocated storage or enable storage autoscaling before the volume fills.",
    UPGRADE: "Move to a larger instance class, since CPU is saturated and no single statement explains it.",
    HIGH_CPU: "Review the heaviest statements and recent changes driving CPU.",
    POOLER: "Put RDS Proxy or PgBouncer in front of the database to cap and reuse connections.",
    SLOW: "Share the slow-query report with the team that owns user <user>.",
    BLOCKING: ("DB Ops can't see which session holds the lock. On the database, run `pg_blocking_pids()` / "
               "`pg_locks` (Postgres) or `sys.innodb_lock_waits` (MySQL), then contact the team that owns the "
               "blocking user."),
    OPEN_TXN: ("An application opened a transaction and stopped without committing. It holds locks and stops "
               "cleanup of old rows. Find it in `pg_stat_activity` (state `idle in transaction`) and tell the "
               "owning team. Setting `idle_in_transaction_session_timeout` limits the damage; that's a parameter "
               "change, not a DB Ops change type today."),
    BACKUPS: "Set a backup retention period of at least 1 day so the database can be restored.",
}


def _rec(title: str, severity: str, evidence: list[str], action: str | None = None) -> dict:
    return {"title": title, "severity": severity, "evidence": evidence,
            "suggested_action": action or _SUGGESTED[title]}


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


def _idle_line(r: DbReading) -> tuple[str, float | None]:
    """The idle-sessions evidence line and the idle share (None when unknown)."""
    s = r.sessions
    share = idle_share(s, r.engine) if s is not None else None
    if s is not None and share is not None:
        idle, total = idle_sessions(s, r.engine)
        assert idle is not None and total is not None
        return (f"Idle sessions: {idle:.0f} of {total:.0f} ({share * 100:.0f}%, last 5 min, Performance Insights)",
                share)
    why = _pi_reason(r)
    if why is None:
        why = _NO_SESSIONS if s is None else (s.unavailable.get("idle") or s.unavailable.get("total")
                                              or "Performance Insights reported no idle or total session counts")
    return f"Idle sessions: unknown ({why})", None


def _pooler(r: DbReading, checks: list[CheckResult], cfg: HealthConfig) -> dict | None:
    c = _check(checks, "connections")
    if c is None or c.value is None or c.value < cfg.thresholds["connections_pct"].warning:
        return None
    line, share = _idle_line(r)
    if share is not None and share < cfg.idle_share_min:
        return None
    return _rec(POOLER, "warning", [f"Connections peaked at {c.value:.0f}% of max_connections over 1 h (CloudWatch)",
                                    line])


def _fmt_ms(ms: float) -> str:
    return f"{ms / 1000:.1f} s" if ms >= 1000 else f"{ms:.0f} ms"


def _top(items: list[dict]) -> dict | None:
    return max(items, key=lambda x: x.get("share") or 0.0) if items else None


def _slow_lines(s: SlowStat) -> str:
    parts = []
    if s.avg_ms_per_call is not None:
        parts.append(f"{_fmt_ms(s.avg_ms_per_call)} per call")
    if s.calls_per_hour is not None:
        parts.append(f"{s.calls_per_hour:.0f} calls in the last hour")
    if s.rows_per_call is not None:
        parts.append(f"{s.rows_per_call:.0f} rows per call")
    users = [f"{u['user']} {u['share'] * 100:.0f}%" for u in s.users[:3] if u.get("user")]
    if users:
        parts.append("users " + ", ".join(users))
    w = _top(s.waits)
    if w is not None and w.get("wait_event"):
        parts.append(f"top wait {w['wait_event']} {(w.get('share') or 0) * 100:.0f}%")
    if s.no_index_used:
        parts.append("ran without an index")
    text = " ".join(s.text.split())
    text = text if len(text) <= 120 else text[:119] + "…"
    return f"{', '.join(parts)}: {text}"


def _slow(r: DbReading, checks: list[CheckResult], cfg: HealthConfig) -> dict | None:
    c = _check(checks, "slow_queries")
    if c is None or c.level not in ("warning", "critical"):
        return None
    t = cfg.thresholds["slow_query_ms"].warning
    slow = sorted((s for s in r.slow_hour if s.avg_ms_per_call is not None and s.avg_ms_per_call >= t
                   and s.calls_per_hour is not None and s.calls_per_hour >= cfg.min_calls_per_hour),
                  key=lambda s: s.avg_ms_per_call or 0.0, reverse=True)[:_SLOW_STATEMENTS]
    if not slow:
        return None
    user = next((u["user"] for u in slow[0].users if u.get("user")), None)
    action = _SUGGESTED[SLOW].replace("user <user>", f"user {user}") if user else \
        "Share the slow-query report with the team that owns this database."
    return _rec(SLOW, c.level, [_slow_lines(s) for s in slow], action)


def _is_lock(wait: str) -> bool:
    return wait.startswith(("Lock:", *LOCK_WAIT_PREFIXES))


def _blocking(r: DbReading, checks: list[CheckResult]) -> dict | None:
    c = _check(checks, "blocked_sessions")
    if c is None or c.level not in ("warning", "critical"):
        return None
    evidence = [c.evidence] if c.evidence else []
    ranked = []
    events: dict[str, float] = {}
    for s in r.slow_hour:
        lock = [w for w in s.waits if w.get("wait_event") and _is_lock(str(w["wait_event"]))]
        aas = sum((w.get("share") or 0.0) for w in lock) * (s.load_share or 0.0)
        for w in lock:
            events[w["wait_event"]] = events.get(w["wait_event"], 0.0) + (w.get("share") or 0.0) * (s.load_share or 0.0)
        if lock and aas > 0:
            ranked.append((aas, s))
    for _, s in sorted(ranked, key=lambda x: -x[0])[:_LOCK_STATEMENTS]:
        user = next((u["user"] for u in s.users if u.get("user")), None)
        who = f" (user {user})" if user else ""
        text = " ".join(s.text.split())
        evidence.append(f"Waiting on locks{who}: {text if len(text) <= 120 else text[:119] + '…'}")
    top = sorted(events, key=lambda e: -events[e])[:_LOCK_EVENTS]
    if top:
        evidence.append("Top lock waits: " + ", ".join(top))
    if r.sessions is not None and r.sessions.deadlocks:
        # the reader cuts the session counters to the last LAST_MINUTES minutes: label the sum with that span
        evidence.append(f"Deadlocks in the last {LAST_MINUTES} min: {r.sessions.deadlocks:.0f}")
    return _rec(BLOCKING, c.level, evidence)


def _open_txn(checks: list[CheckResult]) -> dict | None:
    c = _check(checks, "open_transactions")
    if c is None or c.level not in ("warning", "critical"):
        return None
    return _rec(OPEN_TXN, c.level, [c.evidence] if c.evidence else [])


def _backups(r: DbReading) -> dict | None:
    if r.backup_retention != 0:
        return None
    return _rec(BACKUPS, "critical", ["Backup retention is 0 days (RDS configuration)"])


def _sort(recs: list[dict]) -> list[dict]:
    return sorted(recs, key=lambda x: (_SEVERITY_ORDER[x["severity"]], x["title"]))


def recommendations(reading: DbReading, checks: list[CheckResult], baselines: dict[str, BaselineResult],
                    fc: ForecastResult, cfg: HealthConfig) -> list[dict]:
    found = [_storage(fc, cfg), _upgrade(reading, cfg), _high_cpu(reading, checks, baselines, cfg),
             _slow(reading, checks, cfg), _blocking(reading, checks), _open_txn(checks),
             _pooler(reading, checks, cfg), _backups(reading)]
    return _sort([x for x in found if x])


def merge_cluster(member_recs: dict[str, list[dict]]) -> list[dict]:
    best: dict[str, tuple[str, dict]] = {}
    for member in sorted(member_recs):
        for rec in member_recs[member]:
            cur = best.get(rec["title"])
            if cur is None or _SEVERITY_ORDER[rec["severity"]] < _SEVERITY_ORDER[cur[1]["severity"]]:
                best[rec["title"]] = (member, rec)
    return _sort([{**rec, "evidence": [f"{member}: {e}" for e in rec["evidence"]]} for member, rec in best.values()])

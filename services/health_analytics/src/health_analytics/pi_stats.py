"""Performance Insights vocabulary and pure parsers for per-statement stats and session counters (spec §6.3-§6.6).

No AWS here: the reader makes the calls and hands the raw responses to these functions. Only `db.sql_tokenized.*`
is ever named; the untokenized `db.sql` dimension group is never requested or read.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Literal

from health_analytics.model import SessionReading, StatementSample

Family = Literal["postgres", "mysql"]

_FAMILIES: dict[str, Family] = {
    "postgres": "postgres", "aurora-postgresql": "postgres",
    "mysql": "mysql", "mariadb": "mysql", "aurora-mysql": "mysql",
}

# DescribeDimensionKeys returns at most 500 bytes per response element; longer statements are cut.
# https://docs.aws.amazon.com/performance-insights/latest/APIReference/API_DescribeDimensionKeys.html
PI_TEXT_MAX_BYTES = 500
TOP_N = 5

# AdditionalMetrics names (".avg" is the only statistic DescribeDimensionKeys supports for them).
# Postgres family, same names on RDS and Aurora:
#   https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.UsingDashboard.AnalyzeDBLoad.AdditionalMetrics.PostgreSQL.html
#   https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_PerfInsights.UsingDashboard.AnalyzeDBLoad.AdditionalMetrics.PostgreSQL.html
#   (the per-call latency stat is avg_latency_per_call, in ms; spec §6.4's total_time_per_call is not a PI name)
# MySQL family (RDS for MySQL and MariaDB, Aurora MySQL), same names on both:
#   https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.UsingDashboard.AnalyzeDBLoad.AdditionalMetrics.MySQL.html
#   https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_PerfInsights.UsingDashboard.AnalyzeDBLoad.AdditionalMetrics.MySQL.html
#   (sum_timer_wait_per_call is "average latency per call (in ms)". sum_no_index_used_per_call is omitted: undocumented.)
STAT_METRICS: dict[Family, dict[str, str]] = {
    "postgres": {
        "calls_per_sec": "db.sql_tokenized.stats.calls_per_sec.avg",
        "ms_per_call": "db.sql_tokenized.stats.avg_latency_per_call.avg",
        "rows_per_call": "db.sql_tokenized.stats.rows_per_call.avg",
    },
    "mysql": {
        "calls_per_sec": "db.sql_tokenized.stats.count_star_per_sec.avg",
        "ms_per_call": "db.sql_tokenized.stats.sum_timer_wait_per_call.avg",
        "rows_per_call": "db.sql_tokenized.stats.sum_rows_examined_per_call.avg",
    },
}

# Session counters (spec §6.6), each signal an ordered fallback list; the first one PI reports is used.
# Aurora: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_PerfInsights_Counters.html
# RDS:    https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights_Counters.html
# Postgres: db.Locks.num_blocked_sessions and db.state.idle_count are on the Aurora page only; RDS for PostgreSQL
#   lists db.Transactions.blocked_transactions, db.state.idle_in_transaction_{count,max_time} (seconds),
#   db.User.numbackends and db.Concurrency.deadlocks.
# MySQL: db.Users.Threads_connected is on the Aurora page only; RDS lists db.Users.Threads_running,
#   db.Locks.innodb_row_lock_waits and db.Locks.innodb_deadlocks. ListAvailableResourceMetrics decides at runtime.
# Signals: blocked, idle_in_txn_max, idle_in_txn_count, idle, total, deadlocks, row_lock_waits; MySQL's "running"
# is only used to derive idle = connected - running.
COUNTERS: dict[Family, dict[str, list[str]]] = {
    "postgres": {
        "blocked": ["db.Locks.num_blocked_sessions", "db.Transactions.blocked_transactions"],
        "idle_in_txn_max": ["db.state.idle_in_transaction_max_time"],
        "idle_in_txn_count": ["db.state.idle_in_transaction_count"],
        "idle": ["db.state.idle_count"],
        "total": ["db.User.numbackends"],
        "deadlocks": ["db.Concurrency.deadlocks"],
    },
    "mysql": {
        "total": ["db.Users.Threads_connected"],
        "running": ["db.Users.Threads_running"],
        "row_lock_waits": ["db.Locks.innodb_row_lock_waits"],
        "deadlocks": ["db.Locks.innodb_deadlocks"],
    },
}

# Counters read as a per-minute sum rather than an average.
_SUM_COUNTERS = frozenset({"db.Concurrency.deadlocks", "db.Locks.innodb_deadlocks"})

# MySQL has no blocked-session counter: blocked = db.load.avg on these wait events (row lock and table lock).
LOCK_WAIT_PREFIXES = ("synch/cond/innodb/row_lock_wait", "wait/lock/")
_WAIT_GROUP_QUERY = {"Metric": "db.load.avg", "GroupBy": {"Group": "db.wait_event", "Limit": 10}}

_SERIES_FIELDS = ("blocked", "idle_in_txn_max", "idle_in_txn_count", "idle", "total")
_TOTAL_FIELDS = ("deadlocks", "row_lock_waits")


def engine_family(engine: str) -> Family | None:
    return _FAMILIES.get(engine)


def _metric(name: str) -> str:
    return f"{name}.sum" if name in _SUM_COUNTERS else f"{name}.avg"


def _is_available(name: str, available: set[str]) -> bool:
    # ListAvailableResourceMetrics names carry no statistic; accept either spelling
    return name in available or _metric(name) in available


def _chosen(family: Family, available: set[str]) -> dict[str, list[str]]:
    """Per signal, the fallback names PI reports for this instance, in order."""
    return {sig: [n for n in names if _is_available(n, available)] for sig, names in COUNTERS[family].items()}


def counter_queries(family: str | None, available: set[str]) -> list[dict]:
    """GetResourceMetrics MetricQueries: total load first, then the first available counter for each signal."""
    queries: list[dict] = [{"Metric": "db.load.avg"}]
    fam = engine_family(family) if family else None
    if fam is None:
        return queries
    if fam == "mysql":
        queries.append(dict(_WAIT_GROUP_QUERY, GroupBy=dict(_WAIT_GROUP_QUERY["GroupBy"])))
    for names in _chosen(fam, available).values():
        if names:
            queries.append({"Metric": _metric(names[0])})
    return queries


# --- statements ---------------------------------------------------------------------------------------------------

def _partitions(resp: dict, dim: str, label: str) -> dict[str, list[dict]]:
    """Statement id -> [{label: name, "aas": v}], top 5 by aas, zero-load entries dropped. Each key's Partitions
    list lines up with the response's PartitionKeys."""
    names = [str(pk.get("Dimensions", {}).get(dim, "")) for pk in resp.get("PartitionKeys") or []]
    out: dict[str, list[dict]] = {}
    for key in resp.get("Keys") or []:
        sid = key.get("Dimensions", {}).get("db.sql_tokenized.id")
        if sid is None:
            continue
        rows = [{label: n, "aas": float(v)} for n, v in zip(names, key.get("Partitions") or [])
                if v is not None and v > 0 and n]
        rows.sort(key=lambda r: r["aas"], reverse=True)
        out[str(sid)] = rows[:TOP_N]
    return out


def _shortened(text: str) -> bool:
    return text.endswith("...") or len(text.encode("utf-8")) >= PI_TEXT_MAX_BYTES


def _times(calls: float | None, per_call: float | None) -> float | None:
    return None if calls is None or per_call is None else calls * float(per_call)


def parse_statements(users_resp: dict, waits_resp: dict, family: str | None,
                     window_seconds: float) -> tuple[list[StatementSample], bool]:
    """Turn the two DescribeDimensionKeys responses (PartitionBy db.user with AdditionalMetrics, and PartitionBy
    db.wait_event) into samples, most loaded first. The bool is True when any statement carried stats."""
    fam = engine_family(family) if family else None
    names = STAT_METRICS.get(fam, {}) if fam else {}
    users = _partitions(users_resp, "db.user.name", "user")
    waits = _partitions(waits_resp, "db.wait_event.name", "wait_event")

    keys: dict[str, dict] = {}
    for resp in (users_resp, waits_resp):  # the users response is primary; the waits response fills gaps
        for key in resp.get("Keys") or []:
            sid = key.get("Dimensions", {}).get("db.sql_tokenized.id")
            if sid is not None:
                keys.setdefault(str(sid), key)

    samples: list[StatementSample] = []
    any_stats = False
    for sid, key in keys.items():
        text = str(key.get("Dimensions", {}).get("db.sql_tokenized.statement", ""))
        extra = key.get("AdditionalMetrics") or {}
        cps = extra.get(names["calls_per_sec"]) if names else None
        calls = float(cps) * window_seconds if cps is not None else None
        any_stats = any_stats or calls is not None
        samples.append(StatementSample(
            statement_id=sid, text=text, shortened=_shortened(text), calls=calls,
            total_ms=_times(calls, extra.get(names["ms_per_call"])) if names else None,
            rows=_times(calls, extra.get(names["rows_per_call"])) if names else None,
            load_aas=float(key.get("Total") or 0.0), users=users.get(sid, []), waits=waits.get(sid, []),
            no_index_used=None,
        ))
    samples.sort(key=lambda s: s.load_aas, reverse=True)
    return samples, any_stats


# --- session counters ---------------------------------------------------------------------------------------------

def _points(entry: dict) -> list[tuple[datetime, float]]:
    """(timestamp, value) oldest first; points without a Value (no data that minute) are skipped, never zero."""
    pts = [(p["Timestamp"], float(p["Value"])) for p in entry.get("DataPoints") or [] if p.get("Value") is not None]
    return sorted(pts, key=lambda p: p[0])


def _ungrouped(metric_list: list[dict]) -> dict[str, list[tuple[datetime, float]]]:
    out: dict[str, list[tuple[datetime, float]]] = {}
    for entry in metric_list:
        key = entry.get("Key") or {}
        if not key.get("Dimensions"):
            out[key.get("Metric", "")] = _points(entry)
    return out


def _lock_wait_load(metric_list: list[dict]) -> list[float] | None:
    """Per minute, the db.load.avg on row-lock and table-lock wait events, over the minutes where the grouped
    (by db.wait_event) load has data. A minute with grouped data but no lock-wait group counts as 0; with no grouped
    data at all the result is None, never zeros."""
    minutes: set[datetime] = set()
    per_minute: dict[datetime, float] = defaultdict(float)
    for entry in metric_list:
        key = entry.get("Key") or {}
        dims = key.get("Dimensions") or {}
        if key.get("Metric") != "db.load.avg" or "db.wait_event.name" not in dims:
            continue
        lock = str(dims["db.wait_event.name"]).startswith(LOCK_WAIT_PREFIXES)
        for ts, v in _points(entry):
            minutes.add(ts)
            if lock:
                per_minute[ts] += v
    return [per_minute.get(ts, 0.0) for ts in sorted(minutes)] if minutes else None


def parse_counters(metric_list: list[dict], family: str | None, available: set[str]) -> SessionReading:
    """GetResourceMetrics MetricList -> SessionReading. A signal is read from the first fallback counter that is
    available and has data; otherwise its field is None with the reason in `unavailable`."""
    fam = engine_family(family) if family else None
    if fam is None:
        reason = "Performance Insights has no session counters for this engine"
        return SessionReading(unavailable={f: reason for f in _SERIES_FIELDS + _TOTAL_FIELDS})

    series = _ungrouped(metric_list)
    points: dict[str, list[tuple[datetime, float]] | None] = {}
    for signal, names in COUNTERS[fam].items():
        points[signal] = None
        for name in names:
            pts = series.get(_metric(name))
            if _is_available(name, available) and pts:
                points[signal] = pts
                break
    values = {sig: [v for _, v in pts] if pts else None for sig, pts in points.items()}

    def missing(signal: str) -> str:
        return "Performance Insights doesn't report " + " or ".join(COUNTERS[fam].get(signal, [signal]))

    blocked, blocked_source = values.get("blocked"), None
    if fam == "postgres":
        idle = values.get("idle")
        if blocked is not None:
            blocked_source = "counter"
    else:
        idle = None
        if points.get("total") and points.get("running"):
            running = dict(points["running"])  # subtract only where both counters have a point for that minute
            idle = [max(c - running[ts], 0.0) for ts, c in points["total"] if ts in running] or None
        blocked = _lock_wait_load(metric_list)
        blocked_source = "lock_wait_load" if blocked is not None else None

    def total_of(signal: str) -> float | None:
        v = values.get(signal)
        return sum(v) if v else None

    reading = {
        "blocked": blocked, "idle_in_txn_max": values.get("idle_in_txn_max"),
        "idle_in_txn_count": values.get("idle_in_txn_count"), "idle": idle, "total": values.get("total"),
        "deadlocks": total_of("deadlocks"), "row_lock_waits": total_of("row_lock_waits"),
    }
    unavailable: dict[str, str] = {}
    for f, v in reading.items():
        if v is not None:
            continue
        if f not in COUNTERS[fam] and not (fam == "mysql" and f in ("blocked", "idle")):
            unavailable[f] = f"Performance Insights has no {f} counter for {fam}"
        elif fam == "mysql" and f == "blocked":
            unavailable[f] = "Performance Insights reported no db.load.avg by wait event for this window"
        elif fam == "mysql" and f == "idle":
            absent = [COUNTERS[fam][s][0] for s in ("total", "running") if not values.get(s)]
            unavailable[f] = "Performance Insights doesn't report " + " or ".join(absent)
        else:
            unavailable[f] = missing(f)
    return SessionReading(blocked_source=blocked_source, unavailable=unavailable, **reading)

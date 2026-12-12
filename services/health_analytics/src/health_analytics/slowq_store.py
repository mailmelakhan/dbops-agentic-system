"""Slow-query sample store: write PI windows, aggregate them over a period (spec §7.2), merge across cluster members
and prune (§7.3). Sums run in Python over the selected rows; the volume per instance is small."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from dbops_core.schema import slow_query_samples, slow_query_statements, slow_query_windows
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .model import DbReading, SlowStat

RETENTION = timedelta(days=7)
TOP = 5
NO_SAMPLES = "no samples in window"
NO_STATS = "statement statistics unavailable"


def _utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts  # sqlite drops the zone


def _secs(start: datetime, end: datetime) -> float:
    return (_utc(end) - _utc(start)).total_seconds()


def last_window_ends(conn: sa.Connection) -> dict[str, datetime]:
    rows = conn.execute(sa.select(slow_query_windows.c.resource_id, sa.func.max(slow_query_windows.c.window_end))
                        .group_by(slow_query_windows.c.resource_id)).all()
    return {rid: _utc(end) for rid, end in rows}


def write_window(conn: sa.Connection, reading: DbReading, poll_id: int) -> None:
    if reading.pi_window is None or reading.resource_id is None:
        return
    start, end = reading.pi_window
    rid, db = reading.resource_id, reading.db
    conn.execute(slow_query_windows.insert().values(
        resource_id=rid, window_end=end, region=db.region, identifier=db.identifier, cluster=db.cluster,
        engine=reading.engine, window_start=start, total_load_aas=reading.pi_total_load,
        stats_available=reading.stats_available, poll_id=poll_id))
    insert = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
    for s in reading.pi_samples:
        stmt = insert(slow_query_statements).values(
            region=db.region, resource_id=rid, statement_id=s.statement_id, text=s.text, shortened=s.shortened,
            engine=reading.engine, first_seen=end, last_seen=end)
        # text/shortened are kept from the first sighting
        conn.execute(stmt.on_conflict_do_update(index_elements=["region", "resource_id", "statement_id"],
                                                set_={"last_seen": end}))
    if reading.pi_samples:
        conn.execute(slow_query_samples.insert(), [
            {"resource_id": rid, "window_end": end, "statement_id": s.statement_id, "calls": s.calls,
             "total_ms": s.total_ms, "rows": s.rows, "load_aas": s.load_aas, "users": s.users, "waits": s.waits,
             "no_index_used": s.no_index_used} for s in reading.pi_samples])


def _windows(conn: sa.Connection, start: datetime, end: datetime, resource_ids: list[str] | None) -> list:
    w = slow_query_windows
    q = sa.select(w).where(w.c.window_end > start, w.c.window_start < end)  # overlapping, not just touching
    if resource_ids is not None:
        q = q.where(w.c.resource_id.in_(resource_ids))
    return conn.execute(q).all()


def _top(sums: dict[str, float], denom: float, key: str) -> list[dict]:
    if denom <= 0:
        return []
    ranked = sorted(sums.items(), key=lambda kv: -kv[1])[:TOP]
    return [{key: k, "share": v / denom} for k, v in ranked]


def aggregate(conn: sa.Connection, *, start: datetime, end: datetime,
              resource_ids: list[str] | None = None) -> dict[str, list[SlowStat]]:
    """Per resource_id, statements over every window overlapping (start, end), counted in full (a window that only
    touches a boundary is left out). calls_per_sec divides by the seconds of those windows, so a short history is not
    diluted by the requested span; use `SlowStat.calls_per_hour`, not the summed `calls`, for counts per period."""
    windows = _windows(conn, start, end, resource_ids)
    secs = {(w.resource_id, w.window_end): _secs(w.window_start, w.window_end) for w in windows}
    total_secs: dict[str, float] = defaultdict(float)
    denom: dict[str, float] = defaultdict(float)
    loaded: set[tuple[str, datetime]] = set()  # windows with a total load: the only ones in load_share/users/waits
    for w in windows:
        s = secs[(w.resource_id, w.window_end)]
        total_secs[w.resource_id] += s
        if w.total_load_aas:
            denom[w.resource_id] += w.total_load_aas * s
            loaded.add((w.resource_id, w.window_end))
    if not windows:
        return {}
    sm = slow_query_samples
    keys = {(w.resource_id, w.window_end) for w in windows}
    rids = sorted({w.resource_id for w in windows})
    ends = [w.window_end for w in windows]
    samples = conn.execute(sa.select(sm).where(sm.c.resource_id.in_(rids), sm.c.window_end >= min(ends),
                                               sm.c.window_end <= max(ends))).all()
    by_stmt: dict[tuple[str, str], list] = defaultdict(list)
    for r in samples:
        if (r.resource_id, r.window_end) in keys:
            by_stmt[(r.resource_id, r.statement_id)].append(r)
    st = slow_query_statements
    texts = {(t.resource_id, t.statement_id): t for t in conn.execute(
        sa.select(st).where(st.c.resource_id.in_(rids))).all()}

    def total(rows: list, col: str) -> float | None:
        vals = [getattr(r, col) for r in rows if getattr(r, col) is not None]
        return sum(vals) if vals else None

    out: dict[str, list[SlowStat]] = defaultdict(list)
    for (rid, sid), rows in by_stmt.items():
        meta = texts.get((rid, sid))
        if meta is None:
            continue
        calls, total_ms, nrows = total(rows, "calls"), total(rows, "total_ms"), total(rows, "rows")
        # a window without a total load is left out of the numerators as it is of the denominator
        shared = [r for r in rows if (rid, r.window_end) in loaded]
        load = sum(r.load_aas * secs[(rid, r.window_end)] for r in shared)
        users: dict[str, float] = defaultdict(float)
        waits: dict[str, float] = defaultdict(float)
        for r in shared:
            s = secs[(rid, r.window_end)]
            for u in r.users or []:
                users[u["user"]] += u["aas"] * s
            for wv in r.waits or []:
                waits[wv["wait_event"]] += wv["aas"] * s
        has_calls = bool(calls)
        out[rid].append(SlowStat(
            statement_id=sid, text=meta.text, shortened=meta.shortened,
            avg_ms_per_call=total_ms / calls if has_calls and total_ms is not None else None,
            calls=calls,
            calls_per_sec=calls / total_secs[rid] if calls is not None and total_secs[rid] > 0 else None,
            rows_per_call=nrows / calls if has_calls and nrows is not None else None,
            load_share=load / denom[rid] if denom[rid] > 0 else None,
            users=_top(users, load, "user"), waits=_top(waits, load, "wait_event"),
            no_index_used=total(rows, "no_index_used"),
            load_num=load, load_den=denom[rid] if denom[rid] > 0 else None,
            user_num=dict(users), wait_num=dict(waits)))
    return dict(out)


def _summed(vals: list[float | None]) -> float | None:
    present = [v for v in vals if v is not None]
    return sum(present) if present else None


def _sumdicts(ds: list[dict[str, float]]) -> dict[str, float]:
    acc: dict[str, float] = defaultdict(float)
    for d in ds:
        for k, v in d.items():
            acc[k] += v
    return dict(acc)


def _combine(nums: list[dict[str, float]], load: float, key: str) -> list[dict]:
    return _top(_sumdicts(nums), load, key)


def merge_by_text(stats: dict[str, list[SlowStat]], names: dict[str, str]) -> list[tuple[SlowStat, list[str]]]:
    """Merge statements across members by tokenized text. Sums calls, total time, rows and call rate, recomputes the
    averages, and recomputes load_share as sum(numerators) / sum(denominators), and users/waits from the summed aas x seconds."""
    groups: dict[str, list[tuple[str, SlowStat]]] = {}
    for rid in sorted(stats):
        for s in stats[rid]:
            groups.setdefault(s.text, []).append((rid, s))
    merged = []
    for text, members in groups.items():
        ss = [s for _, s in members]

        calls = _summed([s.calls for s in ss])
        total_ms = _summed([s.avg_ms_per_call * s.calls for s in ss
                           if s.avg_ms_per_call is not None and s.calls is not None])
        nrows = _summed([s.rows_per_call * s.calls for s in ss
                        if s.rows_per_call is not None and s.calls is not None])
        load_num = sum(s.load_num or 0.0 for s in ss)
        load_den = sum(s.load_den or 0.0 for s in ss)

        first = ss[0]
        merged.append((SlowStat(
            statement_id=first.statement_id, text=text, shortened=any(s.shortened for s in ss),
            avg_ms_per_call=total_ms / calls if calls and total_ms is not None else None, calls=calls,
            calls_per_sec=_summed([s.calls_per_sec for s in ss]),
            rows_per_call=nrows / calls if calls and nrows is not None else None,
            load_share=load_num / load_den if load_den > 0 else None,
            users=_combine([s.user_num for s in ss], load_num, "user"),
            waits=_combine([s.wait_num for s in ss], load_num, "wait_event"),
            load_num=load_num, load_den=load_den or None,
            user_num=_sumdicts([s.user_num for s in ss]), wait_num=_sumdicts([s.wait_num for s in ss]),
            no_index_used=_summed([s.no_index_used for s in ss])),
            sorted({names.get(rid, rid) for rid, _ in members})))
    return merged


def instances_without_data(conn: sa.Connection, *, start: datetime, end: datetime,
                           resource_ids: list[str]) -> dict[str, str]:
    """The instances with nothing to show and why: no window in the period (NO_SAMPLES), or windows holding
    statements but never any statistics (NO_STATS). An instance whose windows hold no statements at all (PI on, the
    instance ran nothing) is idle, not unavailable, and is left out."""
    windows = _windows(conn, start, end, resource_ids)
    stats: dict[str, bool] = {}
    for w in windows:
        stats[w.resource_id] = stats.get(w.resource_id, False) or bool(w.stats_available)
    sm = slow_query_samples
    keys = {(w.resource_id, _utc(w.window_end)) for w in windows}
    ran: set[str] = set()
    if windows:
        ends = [w.window_end for w in windows]
        for rid, wend in conn.execute(
                sa.select(sm.c.resource_id, sm.c.window_end).distinct().where(
                    sm.c.resource_id.in_(sorted(stats)), sm.c.window_end >= min(ends), sm.c.window_end <= max(ends))):
            if (rid, _utc(wend)) in keys:
                ran.add(rid)
    out = {}
    for rid in resource_ids:
        if rid not in stats:
            out[rid] = NO_SAMPLES
        elif not stats[rid] and rid in ran:
            out[rid] = NO_STATS
    return out


def prune(conn: sa.Connection, now: datetime) -> int:
    """Delete windows and their samples, and statements not seen, older than 7 days. Explicit, not via the FK
    cascade (sqlite doesn't enforce it here). Returns the number of rows deleted."""
    cutoff = _utc(now) - RETENTION
    w, sm, st = slow_query_windows, slow_query_samples, slow_query_statements
    old = conn.execute(sa.select(w.c.resource_id, w.c.window_end).where(w.c.window_end < cutoff)).all()
    n = 0
    for rid, wend in old:
        n += conn.execute(sm.delete().where(sm.c.resource_id == rid, sm.c.window_end == wend)).rowcount
        n += conn.execute(w.delete().where(w.c.resource_id == rid, w.c.window_end == wend)).rowcount
    n += conn.execute(st.delete().where(st.c.last_seen < cutoff)).rowcount
    return n

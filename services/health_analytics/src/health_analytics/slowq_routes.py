"""GET /slow-queries and GET /fleet/{identifier}/slow-queries (spec 9.1, 9.2): stored PI statement statistics over a
window, joined to the present `health_current` rows so only managed instances show (an instance that left the managed
set keeps its samples until they are pruned, but never appears)."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

import sqlalchemy as sa
from dbops_core import reports as core_reports
from dbops_core.db import iso
from dbops_core.errors import ApiProblem
from dbops_core.identity import CallerDep
from dbops_core.schema import health_current, slow_query_statements, slow_query_windows
from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from health_analytics import rows, slowq_store
from health_analytics.config import HealthConfig
from health_analytics.model import SlowStat
from health_analytics.routes import _engine, _fresh_as_of, _now

router = APIRouter()
log = logging.getLogger(__name__)

WINDOW_HOURS = {"1h": 1, "24h": 24, "7d": 168}
SORTS = ("avg_ms_per_call", "load_share", "calls_per_sec")
DEFAULT_WINDOW = "24h"
DEFAULT_SORT = "avg_ms_per_call"
NO_SAMPLES = slowq_store.NO_SAMPLES


@dataclass(frozen=True)
class Instance:
    """A present instance: standalone, or a member of a present cluster. `slow_check` is the stored slow_queries
    check, whose evidence names why PI gives nothing (off, read failed, no statement statistics)."""

    region: str
    identifier: str
    cluster: str | None
    engine: str
    env: str
    slow_check: dict | None


def _utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts  # sqlite drops the zone


def window_hours(window: str) -> int:
    if window not in WINDOW_HOURS:
        raise ApiProblem(400, "bad_request", f"window must be one of {', '.join(WINDOW_HOURS)}, not {window!r}")
    return WINDOW_HOURS[window]


def check_sort(sort: str) -> str:
    if sort not in SORTS:
        raise ApiProblem(400, "bad_request", f"sort must be one of {', '.join(SORTS)}, not {sort!r}")
    return sort


def default_min_calls(cfg: HealthConfig, window: str) -> int:
    return cfg.min_calls_per_hour * window_hours(window)


def meets_min_calls(s: SlowStat, min_calls: float, hours: float) -> bool:
    """True when the statement's calls over a window of `hours` (calls_per_sec x the window's seconds) reach
    `min_calls`; a statement without a call rate never does. 0 keeps every statement. The summed `calls` is not used:
    windows overlapping the period count in full, so it overstates the period's calls."""
    if min_calls <= 0:
        return True
    rate = s.calls_per_hour
    return rate is not None and rate * hours >= min_calls


def _instances(conn: sa.Connection) -> list[Instance]:
    """Present standalone instances and the present members of present clusters. A member's env is its cluster's."""
    t = health_current
    present = conn.execute(sa.select(t.c.region, t.c.kind, t.c.identifier, t.c.parent_cluster, t.c.fleet_row,
                                     t.c.payload, t.c.checks).where(t.c.missing_since_poll.is_(None))).all()
    clusters = {(r.region, r.identifier): r.payload or {} for r in present if r.kind == "cluster"}
    out = []
    for r in present:
        if r.kind != "instance":
            continue
        own = r.payload or {}
        if r.parent_cluster:
            parent = clusters.get((r.region, r.parent_cluster))
            if parent is None:
                continue
            env = parent.get("env") or own.get("env")
            engine = own.get("engine") or parent.get("engine")
        elif r.fleet_row:
            env, engine = own.get("env"), own.get("engine")
        else:
            continue
        check = next((c for c in r.checks or [] if c.get("name") == "slow_queries"), None)
        out.append(Instance(r.region, r.identifier, r.parent_cluster, engine or "", env or "", check))
    return out


def _wanted(i: Instance, filters: dict) -> bool:
    """filters: env, engine (exact, as /fleet), region, identifier (case-insensitive; identifier names the instance
    or its cluster), and row: a RowKey from rows.resolve (a cluster row selects its members)."""
    def same(a: str | None, b: str) -> bool:
        return a is not None and a.lower() == b.strip().lower()

    if filters.get("env") is not None and i.env != filters["env"]:
        return False
    if filters.get("engine") is not None and i.engine != filters["engine"]:
        return False
    if filters.get("region") is not None and not same(i.region, filters["region"]):
        return False
    if (ident := filters.get("identifier")) is not None and not (same(i.identifier, ident) or same(i.cluster, ident)):
        return False
    key: rows.RowKey | None = filters.get("row")
    if key is not None:
        if i.region != key.region:
            return False
        if key.kind == "cluster":
            return i.cluster == key.identifier
        return i.cluster is None and i.identifier == key.identifier
    return True


def select_stats(conn: sa.Connection, *, start: datetime, end: datetime,
                 filters: dict) -> tuple[list[tuple[Instance, str, SlowStat]], list[dict]]:
    """Every (instance, resource_id, statement) over [start, end] for the managed instances the filters select, and
    the selected instances that contributed no statement data with the reason. No min_calls, sort or limit."""
    instances = {(i.region, i.identifier): i for i in _instances(conn) if _wanted(i, filters)}
    w = slow_query_windows
    rid_rows = conn.execute(sa.select(w.c.resource_id, w.c.region, w.c.identifier).distinct()
                            .where(w.c.window_end > start, w.c.window_start < end)).all()
    owner = {r.resource_id: instances[(r.region, r.identifier)] for r in rid_rows
             if (r.region, r.identifier) in instances}
    rids = sorted(owner)
    stats = slowq_store.aggregate(conn, start=start, end=end, resource_ids=rids) if rids else {}
    without = slowq_store.instances_without_data(conn, start=start, end=end, resource_ids=rids) if rids else {}

    found = [(owner[rid], rid, s) for rid in rids for s in stats.get(rid, [])]
    unavailable = []
    for key, inst in sorted(instances.items()):
        mine = [rid for rid in rids if owner[rid] is inst]
        if any(rid not in without for rid in mine):
            continue
        check = inst.slow_check or {}
        if check.get("level") == "unknown" and check.get("evidence"):
            reason = check["evidence"]
        else:
            reason = next((without[rid] for rid in mine), NO_SAMPLES)
        unavailable.append({"identifier": inst.identifier, "region": inst.region, "reason": reason})
    return found, unavailable


def _seen(conn: sa.Connection, rids: list[str]) -> dict[tuple[str, str], tuple[datetime, datetime]]:
    st = slow_query_statements
    q = sa.select(st.c.resource_id, st.c.statement_id, st.c.first_seen, st.c.last_seen).where(
        st.c.resource_id.in_(rids))
    return {(r.resource_id, r.statement_id): (_utc(r.first_seen), _utc(r.last_seen)) for r in conn.execute(q)}


def _row(inst: Instance, s: SlowStat, seen: tuple[datetime, datetime]) -> dict:
    return {"identifier": inst.identifier, "cluster": inst.cluster, "region": inst.region, "engine": inst.engine,
            "env": inst.env, "statement_id": s.statement_id, "text": s.text, "shortened": s.shortened,
            "avg_ms_per_call": s.avg_ms_per_call, "calls_per_sec": s.calls_per_sec, "rows_per_call": s.rows_per_call,
            "load_share": s.load_share,
            "users": list(s.users), "waits": list(s.waits), "no_index_used": s.no_index_used,
            "first_seen": iso(seen[0]), "last_seen": iso(seen[1])}


def list_rows(conn: sa.Connection, *, window: str, sort: str, filters: dict, limit: int, now: datetime) -> dict:
    """The `SlowQueries` body without `as_of`. filters: as `_wanted`, plus min_calls (statements with fewer calls in
    the window by `meets_min_calls`, or with no call rate, are left out; 0 keeps them all). Rows are sorted by `sort`, largest first,
    nulls last, and cut to `limit`. 400 bad_request for an unknown window or sort."""
    end = _utc(now)
    start = end - timedelta(hours=window_hours(window))
    check_sort(sort)
    min_calls = filters.get("min_calls") or 0
    found, unavailable = select_stats(conn, start=start, end=end, filters=filters)
    hours = window_hours(window)
    kept = [(i, rid, s) for i, rid, s in found if meets_min_calls(s, min_calls, hours)]
    seen = _seen(conn, sorted({rid for _, rid, _ in kept})) if kept else {}

    def order(item: tuple[Instance, str, SlowStat]):
        inst, _, s = item
        v = getattr(s, sort)
        return (v is None, -(v or 0.0), inst.region, inst.identifier, s.statement_id)

    out = [_row(i, s, seen.get((rid, s.statement_id), (end, end))) for i, rid, s in sorted(kept, key=order)[:limit]]
    return {"window_start": iso(start), "window_end": iso(end), "rows": out, "unavailable": unavailable}


MinCalls = Annotated[int | None, Query(ge=0)]


def _respond(request: Request, conn: sa.Connection, window: str, sort: str, filters: dict,
             min_calls: int | None) -> dict:
    cfg: HealthConfig = request.app.state.cfg
    window_hours(window)
    check_sort(sort)
    as_of = _fresh_as_of(conn, request)
    filters = {**filters, "min_calls": default_min_calls(cfg, window) if min_calls is None else min_calls}
    body = list_rows(conn, window=window, sort=sort, filters=filters, limit=cfg.list_limit, now=_now(request))
    return {"as_of": as_of, **body}


@router.get("/slow-queries")
def slow_queries(request: Request, _: CallerDep, window: str = DEFAULT_WINDOW, sort: str = DEFAULT_SORT,
                 env: str | None = None, engine: str | None = None, region: str | None = None,
                 identifier: str | None = None, min_calls: MinCalls = None):
    filters = {"env": env, "engine": engine, "region": region, "identifier": identifier}
    with _engine(request).connect() as conn:
        return _respond(request, conn, window, sort, filters, min_calls)


@router.get("/fleet/{identifier}/slow-queries")
def fleet_slow_queries(identifier: str, request: Request, _: CallerDep, region: str | None = None,
                       kind: str | None = None, window: str = DEFAULT_WINDOW, sort: str = DEFAULT_SORT,
                       min_calls: MinCalls = None):
    with _engine(request).connect() as conn:
        key = rows.resolve(conn, identifier, region=region, kind=kind)
        return _respond(request, conn, window, sort, {"row": key}, min_calls)


class SlowReportBody(BaseModel):
    identifier: str | None = None
    region: str | None = None
    kind: str | None = None
    env: str | None = None
    window: str = DEFAULT_WINDOW


@router.post("/reports/slow-queries", status_code=202)
def start_slow_report(request: Request, caller: CallerDep, body: SlowReportBody):
    from health_analytics import slowq_report  # slowq_report imports this module

    slowq_report.check_window(body.window)
    if not body.identifier and not body.env:
        raise ApiProblem(400, "bad_request", "Give an identifier or an env")
    engine = _engine(request)
    cfg: HealthConfig = request.app.state.cfg
    now = _now(request)
    with engine.connect() as conn:  # 404 / 409 before a report row exists
        name = rows.resolve(conn, body.identifier, region=body.region, kind=body.kind).identifier \
            if body.identifier else None
    with engine.begin() as conn:
        report_id = core_reports.create_report(conn, kind="slow_queries",
                                               title=slowq_report.title(name or None, body.env, body.window),
                                               created_by=caller.username, now=now)
    params = {"identifier": body.identifier, "region": body.region, "kind": body.kind, "env": body.env,
              "window": body.window, "now": now, "min_calls": default_min_calls(cfg, body.window)}
    thread = threading.Thread(target=_build_slow_report, args=(engine, report_id, params),
                              name=f"report-{report_id}", daemon=True)
    request.app.state.report_threads = [t for t in request.app.state.report_threads if t.is_alive()] + [thread]
    thread.start()
    return {"report_id": report_id}


def _build_slow_report(engine: sa.Engine, report_id: str, params: dict) -> None:
    from health_analytics import slowq_report

    try:
        with engine.connect() as conn:
            files = slowq_report.build_slow_report(conn, **params)
        with engine.begin() as conn:
            core_reports.finish_report(conn, report_id, files)
    except Exception as exc:
        log.exception("slow-query report %s failed", report_id)
        try:
            with engine.begin() as conn:
                core_reports.fail_report(conn, report_id, f"internal error: {type(exc).__name__}")
        except Exception:
            log.exception("could not mark slow-query report %s failed", report_id)

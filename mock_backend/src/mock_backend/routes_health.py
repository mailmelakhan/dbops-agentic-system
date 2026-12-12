from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from mock_backend import reports
from mock_backend.clock import iso
from mock_backend.errors import ApiProblem
from mock_backend.identity import CallerDep
from mock_backend.state import StateDep, now_of

router = APIRouter()

SLOW_WINDOWS = {"1h": 1, "24h": 24, "7d": 168}
SLOW_SORTS = ("avg_ms_per_call", "load_share", "calls_per_sec")
REPORT_WINDOWS = ("24h", "7d")
MIN_CALLS_PER_HOUR = 5  # config/health.yaml's health.slow_queries.min_calls_per_hour
LIST_LIMIT = 100
MinCalls = Annotated[int | None, Query(ge=0)]


@router.get("/fleet")
def fleet(_: CallerDep, state: StateDep, env: str | None = None, engine: str | None = None):
    with state.lock:
        dbs = [d for d in state.fleet
               if (env is None or d["env"] == env) and (engine is None or d["engine"] == engine)]
        return {"as_of": iso(state.as_of), "databases": dbs}


@router.get("/fleet/summary")
def summary(_: CallerDep, state: StateDep):
    with state.lock:
        days = [d["storage"]["days_to_full"] for d in state.fleet]
        return {
            "as_of": iso(state.as_of),
            "total": len(state.fleet),
            "unhealthy": sum(d["health_score"] < 50 for d in state.fleet),
            "under_30_days_to_full": sum(x is not None and x < 30 for x in days),
            "open_alarms": sum(d["open_alarms"] for d in state.fleet),
        }


@router.get("/fleet/{identifier}/alarms")
def alarms(identifier: str, _: CallerDep, state: StateDep):
    with state.lock:
        if not any(d["identifier"] == identifier for d in state.fleet):
            raise ApiProblem(404, "not_found", f"No database {identifier!r}")
        return state.alarms.get(identifier, [])


@router.post("/refresh", status_code=202)
def refresh(request: Request, _: CallerDep, state: StateDep):
    now = now_of(request)
    with state.lock:
        if state.last_refresh is not None and now - state.last_refresh < timedelta(seconds=60):
            raise ApiProblem(429, "rate_limited", "A refresh was already requested in the last minute")
        state.last_refresh = now
        state.as_of = now
        return {}


class FleetReportBody(BaseModel):
    env: str | None = None


@router.post("/reports/fleet-health", status_code=202)
def start_fleet_report(request: Request, caller: CallerDep, state: StateDep, body: FleetReportBody | None = None):
    env = body.env if body else None
    title = f"Fleet health ({env})" if env else "Fleet health (all envs)"
    with state.lock:
        report_id = reports.start_report(state, kind="fleet_health", title=title, created_by=caller.username,
                                         now=now_of(request), build=reports.fleet_health_builder(state, env))
    return {"report_id": report_id}


@router.get("/fleet/{identifier}/recommendations")
def recommendations(identifier: str, _: CallerDep, state: StateDep):
    with state.lock:
        if not any(d["identifier"] == identifier for d in state.fleet):
            raise ApiProblem(404, "not_found", f"No database {identifier!r}")
        return state.recommendations.get(identifier, [])


def _fleet_row(state, identifier: str) -> dict:
    """The fleet row an identifier names; a member instance's identifier resolves to its cluster."""
    ident = identifier.strip().lower()
    for d in state.fleet:
        if d["identifier"].lower() == ident:
            return d
    for s in state.slow_queries:
        if s["identifier"].lower() == ident and s["cluster"]:
            return next(d for d in state.fleet if d["identifier"] == s["cluster"])
    for d in state.fleet:
        if any(e["instance"].lower() == ident for e in d.get("sessions") or []):
            return d
    raise ApiProblem(404, "not_found", f"{identifier} is not a managed database")


def _slow_body(state, now, window: str, sort: str, min_calls: int | None, keep) -> dict:
    if window not in SLOW_WINDOWS:
        raise ApiProblem(400, "bad_request", f"window must be one of {', '.join(SLOW_WINDOWS)}, not {window!r}")
    if sort not in SLOW_SORTS:
        raise ApiProblem(400, "bad_request", f"sort must be one of {', '.join(SLOW_SORTS)}, not {sort!r}")
    hours = SLOW_WINDOWS[window]
    floor = MIN_CALLS_PER_HOUR * hours if min_calls is None else min_calls
    rows = [s for s in state.slow_queries if s["_hours_ago"] <= hours and keep(s)
            and (s["calls_per_sec"] or 0) * 3600 * hours >= floor]
    rows.sort(key=lambda s: (s[sort] is None, -(s[sort] or 0.0)))
    fleet = {d["identifier"]: d for d in state.fleet}  # the seeded unavailable instances are standalone fleet rows
    unavailable = [u for u in state.slow_unavailable if keep({**fleet[u["identifier"]], "cluster": None})]
    return {"as_of": iso(state.as_of), "window_start": iso(now - timedelta(hours=hours)), "window_end": iso(now),
            "rows": [{k: v for k, v in s.items() if not k.startswith("_")} for s in rows[:LIST_LIMIT]],
            "unavailable": unavailable}


@router.get("/slow-queries")
def slow_queries(request: Request, _: CallerDep, state: StateDep, window: str = "24h", sort: str = "avg_ms_per_call",
                 env: str | None = None, engine: str | None = None, region: str | None = None,
                 identifier: str | None = None, min_calls: MinCalls = None):
    def keep(s: dict) -> bool:
        ident = identifier.strip().lower() if identifier else None
        return ((env is None or s["env"] == env) and (engine is None or s["engine"] == engine)
                and (region is None or s["region"].lower() == region.strip().lower())
                and (ident is None or ident in (s["identifier"].lower(), (s["cluster"] or "").lower())))

    with state.lock:
        return _slow_body(state, now_of(request), window, sort, min_calls, keep)


@router.get("/fleet/{identifier}/slow-queries")
def fleet_slow_queries(identifier: str, request: Request, _: CallerDep, state: StateDep, region: str | None = None,
                       kind: str | None = None, window: str = "24h", sort: str = "avg_ms_per_call",
                       min_calls: MinCalls = None):
    with state.lock:
        row = _fleet_row(state, identifier)
        name = row["identifier"]
        return _slow_body(state, now_of(request), window, sort, min_calls,
                          lambda s: s["cluster"] == name or (s["cluster"] is None and s["identifier"] == name))


class SlowReportBody(BaseModel):
    identifier: str | None = None
    region: str | None = None
    kind: str | None = None
    env: str | None = None
    window: str = "24h"


@router.post("/reports/slow-queries", status_code=202)
def start_slow_report(request: Request, caller: CallerDep, state: StateDep, body: SlowReportBody):
    if body.window not in REPORT_WINDOWS:
        raise ApiProblem(400, "bad_request", f"window must be one of {', '.join(REPORT_WINDOWS)}")
    if not body.identifier and not body.env:
        raise ApiProblem(400, "bad_request", "Give an identifier or an env")
    with state.lock:
        name = _fleet_row(state, body.identifier)["identifier"] if body.identifier else None
        title = f"Slow queries: {name} ({body.window})" if name else f"Slow queries: env {body.env} ({body.window})"
        report_id = reports.start_report(state, kind="slow_queries", title=title, created_by=caller.username,
                                         now=now_of(request),
                                         build=reports.slow_queries_builder(state, name, body.env, title))
    return {"report_id": report_id}

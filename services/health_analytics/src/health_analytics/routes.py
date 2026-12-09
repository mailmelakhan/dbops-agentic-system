"""The health-analytics API (contracts/health-analytics.yaml 0.2.0), all reads from Postgres `health_current`."""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from dbops_core import reports as core_reports
from dbops_core.db import iso
from dbops_core.errors import ApiProblem
from dbops_core.identity import CallerDep
from dbops_core.schema import refresh_requests
from fastapi import APIRouter, Request
from pydantic import BaseModel
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from health_analytics import reports, rows

log = logging.getLogger(__name__)
router = APIRouter()

REFRESH_INTERVAL = timedelta(seconds=60)
STALE_INTERVALS = 3
ALARM_FIELDS = ("name", "metric", "state", "since", "threshold", "description")
REPORT_KIND = "fleet_health"


def _utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts  # sqlite drops the zone


def _now(request: Request) -> datetime:
    return request.app.state.clock()


def _engine(request: Request) -> sa.Engine:
    return request.app.state.engine


def _fresh_as_of(conn: sa.Connection, request: Request) -> str:
    """The latest ok poll's end, or 503 stale when there is none or it is older than three poll intervals; the
    stale message carries the newest poll's error when that poll failed (e.g. an AWS credential failure)."""
    poll = rows.latest_ok_poll(conn)
    if poll is None:
        raise ApiProblem(503, "stale", "no successful poll yet" + _failure(conn))
    ended = _utc(poll.ended_at or poll.started_at)
    limit = STALE_INTERVALS * request.app.state.settings.poll_seconds
    if _now(request) - ended > timedelta(seconds=limit):
        raise ApiProblem(503, "stale", f"Health data is older than {limit / 60:g} minutes (as of {iso(ended)})"
                                       + _failure(conn))
    return iso(ended)


def _failure(conn: sa.Connection) -> str:
    error = rows.latest_failure(conn)
    return f" (last poll failed: {error})" if error else ""


@router.get("/fleet")
def fleet(request: Request, _: CallerDep, env: str | None = None, engine: str | None = None):
    with _engine(request).connect() as conn:
        as_of = _fresh_as_of(conn, request)
        dbs = [d for d in rows.fleet_rows(conn)
               if (env is None or d.get("env") == env) and (engine is None or d.get("engine") == engine)]
    return {"as_of": as_of, "databases": dbs}


@router.get("/fleet/summary")
def summary(request: Request, _: CallerDep):
    with _engine(request).connect() as conn:
        as_of = _fresh_as_of(conn, request)
        dbs = rows.fleet_rows(conn)
    days = [(d.get("storage") or {}).get("days_to_full") for d in dbs]
    return {
        "as_of": as_of,
        "total": len(dbs),
        "unhealthy": sum(d["health_score"] < 50 for d in dbs),
        "under_30_days_to_full": sum(x is not None and x < 30 for x in days),
        "open_alarms": sum(d["open_alarms"] for d in dbs),
    }


def _row(request: Request, identifier: str, region: str | None, kind: str | None) -> dict:
    """The managed row an identifier names (members resolve to their cluster). Never a placeholder row: `resolve`
    only sees present rows."""
    with _engine(request).connect() as conn:
        return rows.get_row(conn, rows.resolve(conn, identifier, region=region, kind=kind))


@router.get("/fleet/{identifier}/alarms")
def alarms(identifier: str, request: Request, _: CallerDep, region: str | None = None, kind: str | None = None):
    row = _row(request, identifier, region, kind)
    return [{k: a.get(k) for k in ALARM_FIELDS} for a in row["alarms"] or []]


@router.get("/fleet/{identifier}/recommendations")
def recommendations(identifier: str, request: Request, _: CallerDep, region: str | None = None,
                    kind: str | None = None):
    row = _row(request, identifier, region, kind)
    return reports.sort_recommendations(list(row["recommendations"] or []))


@router.post("/refresh", status_code=202)
def refresh(request: Request, _: CallerDep):
    """Wake the poller, at most once a minute across replicas: the limit is a row lock on refresh_requests id 1."""
    engine = _engine(request)
    now = _now(request)
    with engine.begin() as conn:
        insert = pg_insert if engine.dialect.name == "postgresql" else sqlite_insert
        created = conn.execute(insert(refresh_requests).values(id=1, last_at=now).on_conflict_do_nothing()
                               .returning(refresh_requests.c.id)).first()
        if created is None:
            last = conn.execute(sa.select(refresh_requests.c.last_at).where(refresh_requests.c.id == 1)
                                .with_for_update()).scalar_one()
            if now - _utc(last) < REFRESH_INTERVAL:
                raise ApiProblem(429, "rate_limited", "A refresh was already requested in the last minute")
            conn.execute(sa.update(refresh_requests).where(refresh_requests.c.id == 1).values(last_at=now))
    request.app.state.poll_wake.set()
    return {}


class FleetReportBody(BaseModel):
    env: str | None = None


@router.post("/reports/fleet-health", status_code=202)
def start_fleet_report(request: Request, caller: CallerDep, body: FleetReportBody | None = None):
    env = body.env if body else None
    engine = _engine(request)
    with engine.begin() as conn:
        report_id = core_reports.create_report(conn, kind=REPORT_KIND, title=reports.title(env),
                                               created_by=caller.username, now=_now(request))
    thread = threading.Thread(target=build_report, args=(engine, report_id, env), name=f"report-{report_id}",
                              daemon=True)
    request.app.state.report_threads = [t for t in request.app.state.report_threads if t.is_alive()] + [thread]
    thread.start()
    return {"report_id": report_id}


def build_report(engine: sa.Engine, report_id: str, env: str | None) -> None:
    try:
        with engine.connect() as conn:
            files = reports.build_fleet_report(conn, env)
        with engine.begin() as conn:
            core_reports.finish_report(conn, report_id, files)
    except Exception as exc:
        log.exception("fleet report %s failed", report_id)
        try:
            with engine.begin() as conn:
                core_reports.fail_report(conn, report_id, f"internal error: {type(exc).__name__}")
        except Exception:
            log.exception("could not mark fleet report %s failed", report_id)

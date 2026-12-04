"""Change requests, audit and change-history reports, served from Postgres (executor design §9)."""

from dbops_core import audit, crs
from dbops_core.db import now
from dbops_core.errors import ApiProblem
from dbops_core.identity import CallerDep
from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_api import history_reports
from agent_api.rollback import propose_rollback

router = APIRouter()


class AuditFilters(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    user: str | None = None
    tool: str | None = None
    database: str | None = None
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None


@router.get("/change-requests")
def list_change_requests(request: Request, _: CallerDep, status: str | None = None, database: str | None = None):
    wanted = {s.strip() for s in status.split(",") if s.strip()} if status else None
    with request.app.state.store.engine.connect() as conn:
        rows = crs.list_crs(conn, database=database)
    return [r for r in rows if wanted is None or r["status"] in wanted]


@router.get("/change-requests/{id}")
def get_change_request(id: str, request: Request, _: CallerDep):
    with request.app.state.store.engine.connect() as conn:
        cr = crs.get_cr(conn, id)
    if cr is None:
        raise ApiProblem(404, "not_found", f"No change request {id}")
    return crs.public_cr(cr)


@router.post("/change-requests/{id}/rollback", status_code=201)
def rollback(id: str, request: Request, caller: CallerDep):
    state = request.app.state
    with state.store.engine.connect() as conn:
        try:
            cr = propose_rollback(conn, id, caller, rds_client_factory=state.rds_client_factory, now=now(),
                                  regions=state.settings.aws_regions, scope_tag_key=state.settings.scope_tag_key)
        except ApiProblem as exc:
            if exc.status == 403:
                conn.commit()  # keep the change.rollback_denied audit row
            else:
                conn.rollback()
            raise
        conn.commit()
    return {"change_request_id": cr["id"]}


@router.get("/audit")
def list_audit(request: Request, _: CallerDep, user: str | None = None, tool: str | None = None,
               database: str | None = None, to: str | None = None, limit: int = Query(50, ge=1, le=200),
               cursor: str | None = None):
    with request.app.state.store.engine.connect() as conn:
        return audit.query_audit(conn, user=user, tool=tool, database=database,
                                 from_=request.query_params.get("from"), to=to, limit=limit, cursor=cursor)


@router.get("/audit/facets")
def audit_facets(request: Request, _: CallerDep):
    with request.app.state.store.engine.connect() as conn:
        return audit.audit_facets(conn)


@router.post("/reports/change-history", status_code=202)
def start_change_history(body: AuditFilters, request: Request, caller: CallerDep):
    filters = {"user": body.user, "tool": body.tool, "database": body.database, "from": body.from_, "to": body.to}
    return {"report_id": history_reports.start_change_history(request.app.state.store.engine, filters,
                                                              caller.username)}

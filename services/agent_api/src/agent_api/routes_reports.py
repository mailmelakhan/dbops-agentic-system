"""Reports, from Postgres (fleet_health reports are ordinary rows, written by health-analytics) (§9)."""

from dbops_core import reports
from dbops_core.errors import ApiProblem
from dbops_core.identity import CallerDep
from fastapi import APIRouter, Request, Response

router = APIRouter()
_MEDIA = {"csv": "text/csv", "md": "text/markdown"}


@router.get("/reports")
def list_reports(request: Request, _: CallerDep):
    with request.app.state.store.engine.connect() as conn:
        items = reports.list_reports(conn)
    return sorted(items, key=lambda x: (x["created_at"], x["id"]), reverse=True)


@router.get("/reports/{id}")
def get_report(id: str, request: Request, _: CallerDep):
    with request.app.state.store.engine.connect() as conn:
        found = reports.get_report(conn, id)
    if found is None:
        raise ApiProblem(404, "not_found", "No such report")
    return found


@router.get("/reports/{id}/download")
def download(id: str, format: str, request: Request, _: CallerDep):
    with request.app.state.store.engine.connect() as conn:
        if reports.get_report(conn, id) is None:
            raise ApiProblem(404, "not_found", "No such report")
        body = reports.report_file(conn, id, format)
    return Response(body, media_type=_MEDIA.get(format, "text/plain"),
                    headers={"Content-Disposition": f'attachment; filename="{id}.{format}"'})

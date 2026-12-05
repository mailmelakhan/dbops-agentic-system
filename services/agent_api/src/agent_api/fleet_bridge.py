"""Reports from Postgres, plus the mock's fleet-health reports until part 4 moves health-analytics (§9).

Temporary: removed in part 4, when health-analytics writes its reports to Postgres.
"""

import logging

import httpx
from dbops_core import reports
from dbops_core.errors import ApiProblem
from dbops_core.identity import CallerDep
from fastapi import APIRouter, Request, Response

log = logging.getLogger(__name__)
_FORWARD_HEADERS = ("X-DBOps-Service-Token", "X-DBOps-User")
_RETURN_HEADERS = ("Content-Type", "Content-Disposition")
_MEDIA = {"csv": "text/csv", "md": "text/markdown"}


def router(mock_base_url: str, transport: httpx.BaseTransport | None = None) -> APIRouter:
    http = httpx.Client(base_url=mock_base_url, transport=transport, timeout=10.0)
    r = APIRouter()

    def ask_mock(request: Request, path: str, params: dict | None = None) -> httpx.Response:
        headers = {h: request.headers[h] for h in _FORWARD_HEADERS if h in request.headers}
        return http.get(path, params=params, headers=headers)

    def fall_through(request: Request, params: dict | None = None) -> Response:
        try:
            up = ask_mock(request, request.url.path, params)
        except httpx.HTTPError as exc:
            raise ApiProblem(502, "upstream_unavailable", "mock-backend unreachable") from exc
        out = {h: up.headers[h] for h in _RETURN_HEADERS if h in up.headers}
        return Response(content=up.content, status_code=up.status_code, headers=out)

    @r.get("/reports")
    def list_reports(request: Request, _: CallerDep):
        with request.app.state.store.engine.connect() as conn:
            items = reports.list_reports(conn)
        try:
            up = ask_mock(request, "/reports")
            if up.status_code == 200:
                items += [x for x in up.json() if x.get("kind") == "fleet_health"]
            else:
                log.warning("mock-backend returned %s for the fleet-report list", up.status_code)
        except (httpx.HTTPError, ValueError):
            log.warning("mock-backend unreachable: fleet-health reports left out of the list", exc_info=True)
        return sorted(items, key=lambda x: (x["created_at"], x["id"]), reverse=True)

    @r.get("/reports/{id}")
    def get_report(id: str, request: Request, _: CallerDep):
        with request.app.state.store.engine.connect() as conn:
            found = reports.get_report(conn, id)
        return found if found is not None else fall_through(request)

    @r.get("/reports/{id}/download")
    def download(id: str, format: str, request: Request, _: CallerDep):
        with request.app.state.store.engine.connect() as conn:
            known = reports.get_report(conn, id) is not None
            if not known:
                return fall_through(request, {"format": format})
            body = reports.report_file(conn, id, format)
        return Response(body, media_type=_MEDIA.get(format, "text/plain"),
                        headers={"Content-Disposition": f'attachment; filename="{id}.{format}"'})

    return r

from collections.abc import Callable

import sqlalchemy as sa
from dbops_core.crs import StaleCR
from dbops_core.db import now
from dbops_core.errors import ApiProblem
from dbops_core.identity import CallerDep
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from executor import decisions

router = APIRouter()


class ReasonBody(BaseModel):
    reason: str = Field(min_length=1)


class ApproveBody(BaseModel):
    mode: str
    override_reason: str | None = None


def _decide(request: Request, fn: Callable[[sa.Connection], str]) -> dict:
    with request.app.state.engine.connect() as conn:
        try:
            status = fn(conn)
        except StaleCR as exc:
            conn.rollback()
            raise ApiProblem(409, "invalid_state", "The change request changed concurrently; retry") from exc
        except BaseException:
            conn.rollback()  # denials were already committed on their own connection
            raise
        conn.commit()
    return {"status": status}


def _not_implemented() -> ApiProblem:
    return ApiProblem(501, "not_implemented", "Not implemented yet")


@router.post("/change-requests/{id}/reject")
def reject(id: str, body: ReasonBody, request: Request, caller: CallerDep):
    return _decide(request, lambda conn: decisions.reject(conn, id, caller, body.reason, now()))


@router.post("/change-requests/{id}/withdraw")
def withdraw(id: str, request: Request, caller: CallerDep):
    return _decide(request, lambda conn: decisions.withdraw(conn, id, caller, now()))


@router.post("/change-requests/{id}/approve", status_code=202)
def approve(id: str, body: ApproveBody, caller: CallerDep):
    raise _not_implemented()


@router.post("/change-requests/{id}/cancel", status_code=202)
def cancel(id: str, body: ReasonBody, caller: CallerDep):
    raise _not_implemented()


@router.post("/change-requests/{id}/retry-cleanup", status_code=202)
def retry_cleanup(id: str, caller: CallerDep):
    raise _not_implemented()

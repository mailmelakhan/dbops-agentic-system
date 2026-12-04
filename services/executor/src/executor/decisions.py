"""Reject and withdraw. Rules, check order and audit actions mirror mock_backend/changes.py.

Each function runs inside the caller's transaction (the route commits). Denials are audited in a separate,
committed transaction so the row survives the error response.
"""

from datetime import datetime

import sqlalchemy as sa
from dbops_core import crs
from dbops_core.audit import write_audit
from dbops_core.db import iso
from dbops_core.errors import ApiProblem
from dbops_core.identity import Caller


def get_locked(conn: sa.Connection, cr_id: str) -> dict:
    cr = crs.get_cr(conn, cr_id, for_update=True)
    if cr is None:
        raise ApiProblem(404, "not_found", f"No change request {cr_id}")
    return cr


def require_status(cr: dict, *statuses: str) -> None:
    if cr["status"] not in statuses:
        raise ApiProblem(409, "invalid_state", f"{cr['id']} is {cr['status']}, expected {' or '.join(statuses)}")


def deny(conn: sa.Connection, cr: dict, caller: Caller, now: datetime, action: str, code: str, message: str):
    with conn.engine.begin() as audit_conn:
        write_audit(audit_conn, ts=now, user=caller.username, action=action, result="denied",
                    database=cr["database"]["identifier"], change_request_id=cr["id"], detail=message)
    raise ApiProblem(403, code, message)


def check_decider(conn: sa.Connection, cr: dict, caller: Caller, now: datetime, action: str) -> None:
    if caller.username == cr["requested_by"]:
        deny(conn, cr, caller, now, action, "self_approval", "You can't approve or reject your own request")
    needed = crs.required_role(cr["risk_tier"])
    if caller.role.rank < needed.rank:
        deny(conn, cr, caller, now, action, "forbidden_role",
             f"Role {caller.role} can't decide {cr['risk_tier']} changes (needs {needed})")


def approval(caller: Caller, now: datetime, decision: str, mode: str | None = None,
             override_reason: str | None = None, reason: str | None = None) -> dict:
    return {"decision": decision, "decided_by": caller.username, "decided_at": iso(now), "mode": mode,
            "override_reason": override_reason, "reason": reason}


def reject(conn: sa.Connection, cr_id: str, caller: Caller, reason: str, now: datetime) -> str:
    cr = get_locked(conn, cr_id)
    require_status(cr, "pending")
    check_decider(conn, cr, caller, now, "change.reject_denied")
    crs.update_cr(conn, cr_id, {"status": "rejected", "status_reason": reason,
                                "approval": approval(caller, now, "rejected", reason=reason)},
                  expect_version=cr["version"])
    write_audit(conn, ts=now, user=caller.username, action="change.rejected", database=cr["database"]["identifier"],
                change_request_id=cr_id, detail=reason)
    return "rejected"


def withdraw(conn: sa.Connection, cr_id: str, caller: Caller, now: datetime) -> str:
    cr = get_locked(conn, cr_id)
    if caller.username != cr["requested_by"]:
        deny(conn, cr, caller, now, "change.withdraw_denied", "not_requester",
             "Only the requester can withdraw this request")
    require_status(cr, "pending")
    crs.update_cr(conn, cr_id, {"status": "withdrawn"}, expect_version=cr["version"])
    write_audit(conn, ts=now, user=caller.username, action="change.withdrawn",
                database=cr["database"]["identifier"], change_request_id=cr_id)
    return "withdrawn"

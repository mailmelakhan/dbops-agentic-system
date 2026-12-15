"""Approve, reject, withdraw and retry cleanup. Rules, check order and audit actions mirror mock_backend/changes.py.

Each function runs inside the caller's transaction (the route commits). Denials are audited in a separate,
committed transaction so the row survives the error response.
"""

from datetime import datetime, timedelta

import sqlalchemy as sa
from dbops_core import crs
from dbops_core.audit import utc, write_audit
from dbops_core.db import iso
from dbops_core.errors import ApiProblem
from dbops_core.identity import Caller, Role
from dbops_core.schema import jobs as jobs_t
from dbops_core.scope import ScopeUnavailable

from executor import jobs, locks
from executor.aws import RdsView
from executor.checks import aws_problem, check_drift, check_restore_source, check_scope, check_shape, live_window
from executor.settings import ExecutorSettings
from executor.steps import resize


def get_locked(conn: sa.Connection, cr_id: str) -> dict:
    cr = crs.get_cr(conn, cr_id, for_update=True)
    if cr is None:
        raise ApiProblem(404, "not_found", f"No change request {cr_id}")
    return cr


def require_status(cr: dict, *statuses: str) -> None:
    if cr["status"] not in statuses:
        raise ApiProblem(409, "invalid_state", f"{cr['id']} is {cr['status']}, expected {' or '.join(statuses)}")


def audit_apart(conn: sa.Connection, cr: dict, caller: Caller, now: datetime, action: str, result: str,
                detail: str) -> None:
    """Audit on a separate, committed connection, so the row survives the caller's rollback."""
    with conn.engine.begin() as audit_conn:
        write_audit(audit_conn, ts=now, user=caller.username, action=action, result=result,
                    database=cr["database"]["identifier"], change_request_id=cr["id"], detail=detail)


def deny(conn: sa.Connection, cr: dict, caller: Caller, now: datetime, action: str, code: str, message: str):
    audit_apart(conn, cr, caller, now, action, "denied", message)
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


class LockTaken(Exception):
    """The lock_key unique index refused the approval. The transaction is unusable (Postgres); the caller rolls
    back and turns this into database_busy with busy_problem()."""

    def __init__(self, key: str, database: str):
        super().__init__(key)
        self.key = key
        self.database = database


def _busy(database: str, other: str | None) -> ApiProblem:
    return ApiProblem(409, "database_busy",
                      f"{database} already has a change in progress ({other or 'another change request'})")


def busy_problem(engine: sa.Engine, exc: LockTaken) -> ApiProblem:
    with engine.connect() as conn:  # fresh connection: the failed transaction has been rolled back
        return _busy(exc.database, locks.holder(conn, exc.key))


def _progress(steps: list[str], now: datetime) -> list[dict]:
    progress = [{"step": s, "state": "pending", "at": None} for s in steps]
    progress[0].update(state="active", at=iso(now))
    return progress


def approve(conn: sa.Connection, cr_id: str, caller: Caller, mode: str, override_reason: str | None, *,
            view: RdsView, scope, settings: ExecutorSettings, now: datetime) -> str:
    """Spec 7.3, steps 3-11. `scope` has .current() -> ScopeSet. Nothing is written unless every check passes."""
    cr = get_locked(conn, cr_id)
    require_status(cr, "pending")
    check_decider(conn, cr, caller, now, "change.approve_denied")
    try:
        check_shape(cr, settings)  # before anything indexes cr["database"]
    except ApiProblem as exc:
        audit_apart(conn, cr, caller, now, "change.approve_invalid", "error", exc.message)
        raise
    if cr["change_type"] == "reboot_instance" and mode == "next_window":
        raise ApiProblem(422, "reboot_now_only",
                         "A restart can't be scheduled for the maintenance window; approve it to run now")
    try:
        scope_set = scope.current()
    except ScopeUnavailable as exc:
        raise aws_problem(exc, "Couldn't read the database list from AWS; nothing was changed") from exc
    scoped = check_scope(cr, scope_set, settings)

    high = cr["risk_tier"] == "HIGH"
    effective = mode if high else "now"
    reason = (override_reason or "").strip() or None
    override = reason if high and effective == "now" else None
    if high and effective == "now":
        inside, _ = live_window(cr, view, now)
        if not inside and reason is None:
            raise ApiProblem(422, "window_override_reason_required",
                             "Applying now outside the maintenance window needs a written override reason")
    check_drift(cr, view)
    check_restore_source(cr, view, settings)

    database = cr["database"]["identifier"]
    key = locks.lock_key_for(cr, effective, scoped.cluster)
    if key is not None:
        base = locks.base_key(cr, scoped.cluster)
        locks.serialize_approvals(conn, base)
        if cr["change_type"] == "modify_instance_class":
            other = locks.resize_blocker(conn, base)
            if other is not None:
                raise _busy(database, other)

    status = "scheduled" if effective == "next_window" else "executing"
    steps = crs.NEXT_WINDOW_STEPS if effective == "next_window" else crs.STEPS[cr["change_type"]]
    try:
        crs.update_cr(conn, cr_id, {"status": status, "lock_key": key, "progress": _progress(steps, now),
                                    "approval": approval(caller, now, "approved", mode=effective,
                                                         override_reason=override)},
                      expect_version=cr["version"])
    except sa.exc.IntegrityError as exc:
        raise LockTaken(key, database) from exc
    write_audit(conn, ts=now, user=caller.username, action="change.approved", database=database,
                change_request_id=cr_id, detail=f"mode={effective}" + (f"; override: {override}" if override else ""))
    jobs.enqueue(conn, cr_id, "execute", now=now)
    return status


def retry_cleanup(conn: sa.Connection, cr_id: str, caller: Caller, now: datetime) -> str:
    """Spec 7.4: PRIVILEGED only, from failed_cleanup_pending. A cleanup_retry job re-runs only `cleaned_up`; the
    status stays failed_cleanup_pending until it ends (then the stored test outcome, or stuck again)."""
    cr = get_locked(conn, cr_id)
    if caller.role is not Role.PRIVILEGED:
        deny(conn, cr, caller, now, "change.retry_denied", "forbidden_role", "Only PRIVILEGED users can retry cleanup")
    require_status(cr, "failed_cleanup_pending")
    running = conn.execute(sa.select(jobs_t.c.id).where(jobs_t.c.cr_id == cr_id, jobs_t.c.status == "active")
                           .limit(1)).scalar()
    if running is not None:
        raise ApiProblem(409, "invalid_state", f"A cleanup retry is already running for {cr_id}")
    progress = [dict(p) for p in cr["progress"] or []]
    for p in progress:
        if p.get("step") == "cleaned_up":
            p.update(state="active", at=iso(now))
    crs.update_cr(conn, cr_id, {"progress": progress}, expect_version=cr["version"])
    write_audit(conn, ts=now, user=caller.username, action="change.cleanup_retry",
                database=cr["database"]["identifier"], change_request_id=cr_id)
    jobs.enqueue(conn, cr_id, "cleanup_retry", now=now)
    return "failed_cleanup_pending"


def _modify_begun(step_state: dict | None) -> bool:
    """Whether the resize job may have called ModifyDBInstance: its modify step has begun (begun is committed
    before the call, so this errs towards "submitted")."""
    states = (step_state or {}).get("states") or []
    modify = states[1] if len(states) > 1 else {}
    return bool(modify.get("begun") or modify.get("modify_submitted"))


def cancel(conn: sa.Connection, cr_id: str, caller: Caller, reason: str, *, now: datetime) -> str:
    """Spec 7.4: PRIVILEGED only, from scheduled. The resize job (execute or watch_scheduled) is stopped here, in
    the transaction holding the CR row: its lease is revoked, so a tick in flight can neither call ModifyDBInstance
    (the begun commit is fenced) nor end the CR. Before the modify began the CR is cancelled at once, without any
    AWS write; after it, a cancel job clears the pending class and ends the CR."""
    cr = get_locked(conn, cr_id)
    if caller.role is not Role.PRIVILEGED:
        deny(conn, cr, caller, now, "change.cancel_denied", "forbidden_role",
             "Only PRIVILEGED users can cancel a scheduled change")
    require_status(cr, "scheduled")
    # locks the job rows: waits for a worker's in-flight begun commit, then reads what it committed
    rows = [dict(r._mapping) for r in conn.execute(
        sa.select(jobs_t).where(jobs_t.c.cr_id == cr_id).order_by(jobs_t.c.id).with_for_update())]
    active = [r for r in rows if r["status"] == "active"]
    if any(r["kind"] == "cancel" for r in active):
        raise ApiProblem(409, "invalid_state", f"A cancel is already running for {cr_id}")
    resize_jobs = [r for r in rows if r["kind"] in ("execute", "watch_scheduled")]
    main = resize_jobs[-1] if resize_jobs else None
    submitted = _modify_begun(main["step_state"]) if main else True  # unknown: assume it was
    step_states = ((main or {}).get("step_state") or {}).get("states") or []
    modify = step_states[1] if len(step_states) > 1 else {}
    cancel_state = {"by": caller.username, "reason": reason}
    if main is not None and modify.get("begun") and not modify.get("modify_submitted"):
        # a tick may still be calling ModifyDBInstance: the cancel job won't trust a clean read before its lease
        # (which this cancel revokes, but can't interrupt) is over
        until = max(utc(main["lease_until"]) if main["lease_until"] else utc(now), utc(now))
        cancel_state["settle_until"] = iso(until + timedelta(seconds=resize.SETTLE_MARGIN_S))
    database = cr["database"]["identifier"]
    write_audit(conn, ts=now, user=caller.username, action="change.cancel_requested", database=database,
                change_request_id=cr_id, detail=reason)
    for row in active:
        conn.execute(sa.update(jobs_t).where(jobs_t.c.id == row["id"]).values(
            status="failed", lease_owner=None, lease_until=None, updated_at=now))
    if not submitted:
        why = f"Cancelled by {caller.username}: {reason}"
        snap = step_states[0] if step_states else {}
        if snap.get("begun"):
            name = snap.get("snapshot_identifier") or resize.snapshot_name(cr_id, snap["started_at"])
            kept = "was kept" if snap.get("called") else "may have been kept"  # begun: the create may not have landed
            why += f". The pre-change snapshot {name} {kept}"
        crs.update_cr(conn, cr_id, {"status": "cancelled", "lock_key": None, "status_reason": why,
                                    "progress": resize.end_progress("cancelled", cr["progress"], now)},
                      expect_version=cr["version"])
        write_audit(conn, ts=now, user=caller.username, action="change.cancelled", database=database,
                    change_request_id=cr_id, detail=f"{reason}; nothing was submitted to AWS")
        return "cancelled"
    jobs.enqueue(conn, cr_id, "cancel", now=now, step_state={"states": [cancel_state]})
    return "scheduled"

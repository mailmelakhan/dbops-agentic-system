"""modify_instance_class (spec 7.4): resize now or in the next maintenance window, the watcher, and cancel.

- now: pre_snapshot -> modifying (window re-checked unless approved with an override) -> available.
- next_window: pre_snapshot -> scheduled (ApplyImmediately=False; the job then becomes the watch_scheduled
  watcher, polling every 5 minutes with no timeout) -> applied.
- cancel (a separate job, enqueued by decisions.cancel once the change was submitted): resubmit the current class
  with ApplyImmediately=False, which clears the pending class (confirmed on real AWS, spike section 13).
"""

from datetime import datetime, timedelta

from botocore.exceptions import ClientError
from dbops_core.db import iso
from dbops_core.errors import ApiProblem
from dbops_core.validate import SNAPSHOT_PREFIX

from executor.aws import CALL_BOUND_S, classify, readable
from executor.checks import live_window
from executor.engine import Done, Failed, StepContext, StepPlan, Wait, transient_reason
from executor.steps.registry import register
from executor.steps.snapshot import take_snapshot, wait_snapshot
from executor.steps.tags import request_id

NOW_POLL_S = 60
WATCH_POLL_S = 300
CANCEL_POLL_S = 30
CANCEL_ATTEMPTS = 4  # the first submit and three resubmits (a late modify racing the cancel)
MODIFY_STEP = 1  # index of the step that calls ModifyDBInstance (modifying / scheduled)
BAD_STATUS = ("failed", "incompatible", "inaccessible", "storage-full")

WINDOW_CLOSED = "the maintenance window closed while the pre-change snapshot ran; nothing was modified"
TIMEOUT = "AWS may still be applying this change; check the console"
REMOVED = "the pending change was removed outside DB Ops"
APPLIED_FIRST = "applied before the cancel took effect"
STILL_NOW = "The class change was submitted to AWS and may still be applying; check the console"
STILL_WINDOW = ("The class change was submitted to AWS and may still apply in the maintenance window; "
                "check the console")
# How long past a fenced resize job's lease_until a cancel distrusts "nothing pending". The lease is renewed right
# before ModifyDBInstance (ctx.keep_lease), so a modify in flight started at most at lease_until - LEASE_S and
# ends by start + CALL_BOUND_S (aws.py: attempts x (connect + read) + capped backoff = 160 s). The margin alone
# covers the whole bound without counting on the lease length, plus 60 s for the adaptive rate limiter's sleeps and
# clock skew between replicas.
SETTLE_MARGIN_S = CALL_BOUND_S + 60
NO_TAIL = frozenset({"removed_outside", "timeout", "window_closed", "drifted_pending", "replaced_outside",
                     "changed_outside"})
CANCEL_UNFINISHED = ("The cancel didn't finish; the class change may still apply in the maintenance window; "
                     "check the console")


def snapshot_name(cr_id: str, started_at: str) -> str:
    """`dbops-pre-<cr_id lower>-<yyyymmddhhmm>`, stamped from pre_snapshot's committed start. The dbops- prefix
    is what the IAM policy allows the executor to create and tag (spec 11)."""
    return f"{SNAPSHOT_PREFIX}pre-{cr_id.lower()}-{datetime.fromisoformat(started_at).strftime('%Y%m%d%H%M')}"


def _ident(cr: dict) -> str:
    return cr["database"]["identifier"]


def _classes(cr: dict) -> tuple[str, str]:
    return cr["params"]["from_class"], cr["params"]["to_class"]


def _read(ctx: StepContext) -> dict:
    inst = ctx.view.instance(ctx.cr["database"]["region"], _ident(ctx.cr))
    if inst is None:
        raise ApiProblem(409, "not_found", f"{_ident(ctx.cr)} no longer exists")
    return inst


def _pending_class(inst: dict) -> str | None:
    return (inst.get("PendingModifiedValues") or {}).get("DBInstanceClass")


def _status(inst: dict) -> str:
    return inst.get("DBInstanceStatus") or ""


def _submitted(inst: dict, to_class: str) -> bool:
    """The class change is already in AWS (a re-run of begin after a crash): don't submit it twice."""
    return inst.get("DBInstanceClass") == to_class or _pending_class(inst) == to_class


def _modify(ctx: StepContext, instance_class: str, apply_now: bool) -> None:
    ident = _ident(ctx.cr)
    resp = ctx.rds.modify_db_instance(DBInstanceIdentifier=ident, DBInstanceClass=instance_class,
                                      ApplyImmediately=apply_now)
    ctx.audit_write("ModifyDBInstance", ident, request_id(resp))


def _submit(ctx: StepContext, apply_now: bool) -> Failed | None:
    inst = _read(ctx)
    if _submitted(inst, _classes(ctx.cr)[1]):
        ctx.state.update(adopted=True, modify_submitted=True)
        return None
    # re-checked here: the pre-write drift check ran before the snapshot, which can take hours, and
    # ApplyImmediately=True would apply anything queued meanwhile along with the class change
    if inst.get("PendingModifiedValues") != {}:  # fail closed when the key is missing
        return Failed(f"{_ident(ctx.cr)} has pending modifications that ApplyImmediately would also apply; "
                      "nothing was modified", "drifted_pending")
    ctx.keep_lease()  # a cancel may have revoked the lease during the reads above: then no call
    _modify(ctx, _classes(ctx.cr)[1], apply_now)
    ctx.state["modify_submitted"] = True
    return None


# --- steps ---------------------------------------------------------------------------------------------------


class PreSnapshot:
    """`dbops-pre-<cr_id lower>-<yyyymmddhhmm>` (see snapshot_name); a cluster snapshot of the live cluster for
    an Aurora member."""
    name = "pre_snapshot"
    writes = True

    def begin(self, ctx: StepContext):
        ident = _ident(ctx.cr)
        live = _read(ctx).get("DBClusterIdentifier")
        claimed = ctx.cr["params"].get("cluster_identifier")
        if claimed and (live or "").lower() != claimed.lower():
            return Failed(f"{ident} belongs to {live or 'no cluster'} in AWS, not {claimed}; nothing was changed",
                          "drifted")
        kind, source = ("cluster", live) if live else ("instance", ident)
        # the stamp comes from this step's start, committed before begin(): a re-run uses the same name
        name = snapshot_name(ctx.cr["id"], ctx.state["started_at"])
        ctx.state.update(snapshot_kind=kind, snapshot_identifier=name)
        return take_snapshot(ctx, kind, source, name)

    def poll(self, ctx: StepContext):
        return wait_snapshot(ctx, ctx.state["snapshot_kind"], ctx.state["snapshot_identifier"])


class ModifyNow:
    name = "modifying"
    writes = True

    def begin(self, ctx: StepContext):
        if _submitted(_read(ctx), _classes(ctx.cr)[1]):
            ctx.state.update(adopted=True, modify_submitted=True)
            return None
        if (ctx.cr.get("approval") or {}).get("override_reason") is None:
            inside, _ = live_window(ctx.cr, ctx.view, ctx.now)
            if not inside:
                return Failed(WINDOW_CLOSED, "window_closed")
        return _submit(ctx, apply_now=True)

    def poll(self, ctx: StepContext):
        return Done()


class AwaitModified:
    name = "available"
    writes = False

    def begin(self, ctx: StepContext):
        return None

    def poll(self, ctx: StepContext):
        inst = _read(ctx)
        ident, to_class = _ident(ctx.cr), _classes(ctx.cr)[1]
        status = _status(inst)
        if status == "available" and inst.get("DBInstanceClass") == to_class and not _pending_class(inst):
            return Done({"message": f"{ident} is now {to_class}"})
        if status.startswith(BAD_STATUS):
            return Failed(f"{ident} is {status}; check the console", "modify_failed")
        started = ctx.state.get("started_at")
        if started and ctx.now - datetime.fromisoformat(started) >= timedelta(hours=ctx.settings.modify_timeout_h):
            return Failed(TIMEOUT, "timeout")
        return Wait(NOW_POLL_S)


class Scheduled:
    """Submit for the next window, then watch (as the watch_scheduled job) until AWS applies it."""
    name = "scheduled"
    writes = True

    def begin(self, ctx: StepContext):
        return _submit(ctx, apply_now=False)

    def poll(self, ctx: StepContext):
        try:
            inst = _read(ctx)
        except Exception as exc:
            if transient_reason(exc) is not None:  # no timeout, so no cap on AWS hiccups either
                return Wait(WATCH_POLL_S)
            raise
        if _status(inst) != "available":  # mid-window the pending value can go before the class changes
            return Wait(WATCH_POLL_S)
        from_class, to_class = _classes(ctx.cr)
        current, pending = inst.get("DBInstanceClass"), _pending_class(inst)
        if pending is None:
            if current == to_class:
                return Done({"message": f"{_ident(ctx.cr)} is now {to_class}, applied in the maintenance window"})
            if current == from_class:
                return Failed(REMOVED, "removed_outside")
            return Failed(f"{_ident(ctx.cr)} is now {current}; the class was changed outside DB Ops",
                          "changed_outside")
        if pending != to_class:
            return Failed(f"the pending change was replaced outside DB Ops (now {pending})", "replaced_outside")
        return Wait(WATCH_POLL_S)


class Applied:
    name = "applied"
    writes = False

    def begin(self, ctx: StepContext):
        return None

    def poll(self, ctx: StepContext):
        return Done(ctx.states[MODIFY_STEP].get("result") if len(ctx.states) > MODIFY_STEP else None)


class CancelPending:
    """The cancel job's one step. Its write (resubmitting the current class with ApplyImmediately=False) is
    idempotent, so it lives in poll: a modify that lands after it (a tick fenced mid-call) is cleared again."""
    name = "scheduled"
    writes = False  # no pre-write check: the cancel must run whatever drifted

    def begin(self, ctx: StepContext):
        return None

    def poll(self, ctx: StepContext):
        inst = _read(ctx)
        if _status(inst) != "available":
            return Wait(CANCEL_POLL_S)
        ident = _ident(ctx.cr)
        from_class, to_class = _classes(ctx.cr)
        current, pending = inst.get("DBInstanceClass"), _pending_class(inst)
        if pending is None and current == to_class:
            ctx.state["outcome"] = "applied"
            return Done()
        if pending not in (None, to_class):
            return Failed(f"the pending change was replaced outside DB Ops (now {pending})", "replaced_outside")
        if current != from_class:
            return Failed(f"{ident} is now {current}; the class was changed outside DB Ops. {CANCEL_UNFINISHED}",
                          "drifted")
        if pending is None:
            settle = ctx.state.get("settle_until")
            if settle and ctx.now < datetime.fromisoformat(settle):
                # a fenced tick may still be calling ModifyDBInstance: a clean read proves nothing yet
                return Wait(max(1.0, min(CANCEL_POLL_S, (datetime.fromisoformat(settle) - ctx.now).total_seconds())))
            ctx.state["outcome"] = "cancelled"
            return Done()
        attempts = ctx.state.get("attempts", 0)
        if attempts >= CANCEL_ATTEMPTS:
            return Failed(f"AWS still shows {pending} pending after {attempts} cancel attempts. {CANCEL_UNFINISHED}",
                          "cancel_failed")
        ctx.state["attempts"] = attempts + 1
        try:
            _modify(ctx, current, apply_now=False)
        except ClientError as exc:
            if classify(exc) == "transient":
                raise
            return Failed(f"{readable(exc)} {CANCEL_UNFINISHED}", "aws_error")
        return Wait(CANCEL_POLL_S)


# --- plans ---------------------------------------------------------------------------------------------------


def finish(conn, cr: dict, states: list[dict]) -> tuple:
    message = (states[-1].get("result") or {}).get("message") or f"{_ident(cr)} is now {_classes(cr)[1]}"
    return "succeeded", {"outcome": "succeeded", "message": message, "report_id": None,
                         "pre_snapshot": states[0].get("snapshot_identifier")}


def cancel_finish(conn, cr: dict, states: list[dict]) -> tuple:
    state = states[0]
    if state.get("outcome") == "applied":
        to_class = _classes(cr)[1]
        return ("succeeded", {"outcome": "succeeded", "report_id": None,
                              "message": f"{_ident(cr)} is now {to_class}; AWS {APPLIED_FIRST}"}, APPLIED_FIRST)
    return "cancelled", None, f"Cancelled by {state.get('by')}: {state.get('reason')}"


def _modify_state(states: list[dict]) -> dict:
    return states[MODIFY_STEP] if len(states) > MODIFY_STEP else {}


def reword(cr: dict, states: list[dict], index: int, failed: Failed) -> str:
    """Once the class change may have been submitted (its step began: a timed-out attempt may have reached AWS),
    every failure says it may still apply (ruling 3). Changes made outside DB Ops keep their own message."""
    modify = _modify_state(states)
    if failed.code in NO_TAIL or not (modify.get("begun") or modify.get("modify_submitted")):
        return failed.reason
    tail = STILL_WINDOW if (cr.get("approval") or {}).get("mode") == "next_window" else STILL_NOW
    return failed.reason if failed.reason.endswith(tail) else f"{failed.reason.rstrip('.')}. {tail}"


def cancel_reword(states: list[dict], index: int, failed: Failed) -> str:
    if failed.code in NO_TAIL or CANCEL_UNFINISHED in failed.reason:
        return failed.reason
    return f"{failed.reason.rstrip('.')}. {CANCEL_UNFINISHED}"


def end_progress(status: str, progress: list[dict], now: datetime) -> list[dict]:
    """No step stays active or pending on a terminal CR: all done once applied, the rest failed otherwise."""
    at = iso(now)
    out = [dict(p) for p in progress or []]
    for p in out:
        if status == "succeeded" and p.get("state") != "done":
            p.update(state="done", at=at)
        elif p.get("state") in ("active", "pending"):
            p.update(state="failed", at=at)
    return out


def on_abort(job_kind: str, states: list[dict], cr: dict, reason: str) -> tuple[str, dict, str] | None:
    """Once ModifyDBInstance may have been called, a CR ending outside a step's outcome says so."""
    if job_kind == "cancel":
        tail = CANCEL_UNFINISHED
    else:
        modify = states[MODIFY_STEP] if len(states) > MODIFY_STEP else {}
        if not (modify.get("begun") or modify.get("modify_submitted")):
            return None
        tail = STILL_WINDOW if (cr.get("approval") or {}).get("mode") == "next_window" else STILL_NOW
    message = f"{reason.rstrip('.')}. {tail}"
    return "failed", {"outcome": "failed", "message": message, "report_id": None}, message


def _plan(cr: dict) -> StepPlan:
    if (cr.get("approval") or {}).get("mode") == "next_window":
        steps = [PreSnapshot(), Scheduled(), Applied()]
    else:
        steps = [PreSnapshot(), ModifyNow(), AwaitModified()]
    return StepPlan(steps=steps, finish=finish, on_abort=on_abort, handoff={"scheduled": "watch_scheduled"},
                    reword=lambda states, index, failed: reword(cr, states, index, failed),
                    end_progress=lambda status, progress, now: end_progress(status, progress, now))


def _cancel_plan(cr: dict) -> StepPlan:
    return StepPlan(steps=[CancelPending()], finish=cancel_finish, on_abort=on_abort, reword=cancel_reword,
                    end_progress=lambda status, progress, now: end_progress(status, progress, now))


register("modify_instance_class", "execute", _plan)
register("modify_instance_class", "watch_scheduled", _plan)
register("modify_instance_class", "cancel", _cancel_plan)

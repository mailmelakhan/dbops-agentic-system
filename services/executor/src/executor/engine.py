"""The step runner (spec 7.1, 7.2, 7.3 and 7.7).

A job runs its plan's steps in order, one tick at a time. A tick either begins the current step (its one AWS write)
or polls it, then commits the outcome. Every job write is fenced by the lease owner (jobs.save/release refuse a
worker whose lease another worker has taken), and a CR's status, lock and audit row change in one transaction.

Job `step_state` layout: {"states": [per-step dict, ...], "prechecked": bool, "failure": {step, reason, code}}.
A per-step dict holds `begun` (committed before begin() runs), `called` (begin() returned), `started_at`,
`transient` (AWS failures in a row), `result` and `done_at`, plus whatever the step itself records.
"""

import copy
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

import sqlalchemy as sa
from dbops_core import crs
from dbops_core.audit import write_audit
from dbops_core.db import iso
from dbops_core.db import now as db_now
from dbops_core.errors import ApiProblem
from dbops_core.schema import change_requests as cr_t
from dbops_core.schema import jobs as jobs_t
from dbops_core.scope import ScopeResolver, ScopeUnavailable

from executor import jobs
from executor.aws import AwsError, RdsView, classify, is_credential_error, readable
from executor.checks import check_drift, check_restore_source, check_scope, check_shape
from executor.settings import ExecutorSettings
from executor.steps.registry import NoPlan, plan_for

log = logging.getLogger(__name__)

USER = "executor"
LEASE_S = 120.0
IDLE_S = 2.0
TRANSIENT_LIMIT = 8
TICK_ERROR_LIMIT = 5  # ticks in a row that raised outside a step's begin/poll; then the CR fails
TICK_ERROR_RETRY_S = 60
BACKOFF_FIRST_S, BACKOFF_CAP_S = 15, 600
RUNNABLE = frozenset({"executing", "scheduled", "failed_cleanup_pending"})
_END_AUDIT = {"succeeded": "change.executed", "failed_cleanup_pending": "change.cleanup_failed",
              "cancelled": "change.cancelled"}  # anything else: change.failed


# --- outcomes, steps and plans -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Done:
    result: dict | None = None


@dataclass(frozen=True)
class Wait:
    seconds: float


@dataclass(frozen=True)
class Failed:
    reason: str
    code: str = "failed"


Outcome = Done | Wait | Failed


@dataclass
class StepContext:
    cr: dict
    state: dict  # this step's slice of the job's step_state; mutate it to persist
    view: RdsView
    settings: ExecutorSettings
    now: datetime
    factory: Callable[[str], Any] = field(repr=False)
    engine: sa.Engine = field(repr=False)
    _rds: Any = field(default=None, repr=False)
    states: list[dict] = field(default_factory=list, repr=False)  # every step's state, read-only by convention
    _renew: Callable[[], bool] | None = field(default=None, repr=False)

    def keep_lease(self) -> None:
        """Renew the job's lease from the current time, right before an AWS write that must not land after a
        cancel revoked it. Raises (ending the tick without the write) when the lease is gone."""
        if self._renew is not None and not self._renew():
            raise _LeaseLost(self.cr["id"])

    @property
    def rds(self) -> Any:
        """An RDS client for the CR's region."""
        if self._rds is None:
            self._rds = self.factory(self.cr["database"]["region"])
        return self._rds

    def audit_write(self, op: str, resource: str, request_id: str) -> None:
        """One `aws.write` row per AWS write call, committed at once so it survives whatever happens next."""
        with self.engine.begin() as conn:
            write_audit(conn, ts=self.now, user=USER, action="aws.write", tool=op,
                        database=(self.cr.get("database") or {}).get("identifier"), change_request_id=self.cr["id"],
                        detail=f"{resource}; request_id={request_id}")


class Step(Protocol):
    name: str  # the CR progress step it drives
    writes: bool  # begin() makes an AWS write

    def begin(self, ctx: StepContext) -> Failed | None:
        """The step's one AWS write, idempotent: look for the resource by its predictable identifier first; adopt
        it when tagged dbops:cr=<this CR>, return Failed(..., "name_collision") when it exists untagged."""

    def poll(self, ctx: StepContext) -> Outcome:
        """Read AWS and decide. Never sleeps."""


def _no_recovery(ctxs: list[StepContext], failed_index: int, reason: str) -> int | None:
    return None


def default_finish(conn: sa.Connection, cr: dict, states: list[dict]) -> tuple[str, dict]:
    merged: dict = {}
    for state in states:
        merged.update(state.get("result") or {})
    return "succeeded", {"outcome": "succeeded", "message": merged.get("message", "The change was applied"),
                         "report_id": merged.get("report_id")}


@dataclass
class StepPlan:
    steps: list[Step]
    # (contexts of every step, index of the failed step, reason) -> index of a step to jump to (cleanup), or None to
    # end the CR as failed.
    on_failed: Callable[[list[StepContext], int, str], int | None] = _no_recovery
    # Called when the last step is done: (status, result) or (status, result, status_reason). Without a reason, a
    # non-succeeded status takes the reason of the failure that led to the cleanup path, if any.
    finish: Callable[[sa.Connection, dict, list[dict]], tuple] = default_finish
    # final status -> (audit action, audit result), overriding the default end audit row (e.g. cleanup retries)
    end_audit: Callable[[str], tuple[str, str]] | None = None
    # When the CR must end outside a step's outcome (a pre-write refusal, repeated tick errors):
    # (job kind, step states, cr, reason) -> (status, result fields merged into the CR's result, status_reason), or
    # None to end it as failed. Lets a type keep a CR with possibly live resources out of plain `failed`.
    on_abort: Callable[[str, list[dict], dict, str], tuple[str, dict, str] | None] | None = None
    # step name -> the job kind the job takes once that step's begin() has returned (a next-window resize's job
    # becomes the watch_scheduled watcher once the change is submitted)
    handoff: dict[str, str] = field(default_factory=dict)
    # (step states, failed step index, Failed) -> the reason the CR ends with: lets a type add what may still be
    # live in AWS (a submitted class change) to every step failure, including AWS errors the engine turned into one
    reword: Callable[[list[dict], int, Failed], str] | None = None
    # (final status, progress, now) -> progress, so a type can leave no step active or pending on a terminal CR
    end_progress: Callable[[str, list[dict], datetime], list[dict]] | None = None


# --- the tick ------------------------------------------------------------------------------------------------


class _LeaseLost(Exception):
    """Another worker holds the job now; this tick stops without writing."""


class LockLost(BaseException):
    """This executor no longer holds the singleton lock (spec 5.2): the tick stops at once, writing nothing further.
    A BaseException so that no step's or check's `except Exception` turns it into a failure; the job's lease then
    expires and the next lock holder resumes from what was committed."""


class _FencedClient:
    """An AWS client whose every call first checks that this executor still holds the singleton lock."""

    def __init__(self, client: Any, fence: Callable[[], bool]):
        self._client, self._fence = client, fence

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._client, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            if not self._fence():
                raise LockLost(f"executor lock lost before {name}")
            return attr(*args, **kwargs)

        return call


def _precheck(cr: dict, view: RdsView, factory: Callable[[str], Any], settings: ExecutorSettings) -> None:
    """Spec 7.3, before the first write: shape (first, the others index cr["database"]), live scope, drift."""
    check_shape(cr, settings)
    scope = ScopeResolver(factory, settings.aws_regions, settings.scope_tag_key, settings.scope_tag_value, ttl_s=0)
    check_scope(cr, scope.current(), settings)
    check_drift(cr, view)
    check_restore_source(cr, view, settings)


def _transient(exc: BaseException) -> str | None:
    """The readable reason when `exc` is worth retrying, else None."""
    if is_credential_error(exc):  # the executor's profile is broken; retrying won't fix it
        return None
    if isinstance(exc, ScopeUnavailable):
        return str(exc)
    if isinstance(exc, ApiProblem) and exc.status == 502:
        return exc.message
    if isinstance(exc, AwsError) and classify(exc) == "transient":
        return readable(exc)
    return None


def transient_reason(exc: BaseException) -> str | None:
    """Public form of the engine's transient classification (AWS throttling/5xx/timeouts, scope reads, 502s)."""
    return _transient(exc)


def _backoff(state: dict, reason: str) -> Wait | Failed:
    n = state["transient"] = state.get("transient", 0) + 1
    if n >= TRANSIENT_LIMIT:
        return Failed(f"{reason} (gave up after {n} attempts in a row)", "aws_transient")
    return Wait(min(BACKOFF_FIRST_S * 2 ** (n - 1), BACKOFF_CAP_S))


def _from_exception(exc: Exception, step: Step, state: dict) -> Wait | Failed:
    reason = _transient(exc)
    if reason is not None:
        return _backoff(state, reason)
    if isinstance(exc, AwsError):
        return Failed(readable(exc), "aws_error")
    if isinstance(exc, ApiProblem):
        return Failed(exc.message, exc.code)
    log.exception("step %s raised", step.name)
    return Failed(f"DB Ops hit an internal error in step {step.name}; see the executor log", "internal_error")


def _mark(progress: list[dict], name: str, state: str, now: datetime) -> list[dict]:
    out = [dict(p) for p in progress or []]
    for p in out:
        if p.get("step") == name:
            p.update(state=state, at=iso(now))
    return out


def _end(conn: sa.Connection, cr: dict, status: str, result: dict, reason: str | None, progress: list[dict],
         now: datetime, end_audit: Callable[[str], tuple[str, str]] | None = None) -> None:
    """The CR's final status, result and reason, its lock cleared and its audit row: one transaction (the caller's)."""
    crs.update_cr(conn, cr["id"], {"status": status, "result": result, "status_reason": reason, "lock_key": None,
                                   "progress": progress}, expect_version=cr["version"])
    if end_audit is not None:
        action, outcome = end_audit(status)
    else:
        action = _END_AUDIT.get(status, "change.failed")
        outcome = "ok" if status in ("succeeded", "cancelled") else "error"
    write_audit(conn, ts=now, user=USER, action=action, result=outcome, database=_db_name(cr),
                change_request_id=cr["id"], detail=reason or result.get("message", ""))


def _db_name(cr: dict) -> str | None:
    return (cr.get("database") or {}).get("identifier")


def _internal(cr_id: str) -> str:
    return f"DB Ops hit an internal error running {cr_id}; see the executor log"


def _failed_result(reason: str) -> dict:
    return {"outcome": "failed", "message": reason, "report_id": None}


def _commit(engine: sa.Engine, job: dict, owner: str, jstate: dict, *, step: int | None = None,
            next_run_at: datetime | None = None, status: str | None = None, kind: str | None = None,
            change: Callable[[sa.Connection, dict], None] | None = None) -> None:
    """Save the job, apply `change` to the CR, release the lease: one transaction, refused once the lease is lost."""
    with engine.begin() as conn:
        cr = crs.get_cr(conn, job["cr_id"], for_update=True) if change is not None else None
        if not jobs.save(conn, job["id"], owner=owner, step=step, step_state=jstate, next_run_at=next_run_at,
                         status=status, kind=kind):
            raise _LeaseLost(job["id"])
        if change is not None:
            if cr is None or cr["status"] not in RUNNABLE:  # cancelled (or gone) while the tick ran
                log.warning("job %s: %s is %s; closing the job", job["id"], job["cr_id"], cr and cr["status"])
                jobs.save(conn, job["id"], owner=owner, status="failed")
            else:
                change(conn, cr)
        jobs.release(conn, job["id"], owner=owner)


def _abort(plan: "StepPlan | None", job: dict, jstate: dict, cr: dict, reason: str) -> tuple | None:
    if plan is None or plan.on_abort is None:
        return None
    try:
        return plan.on_abort(job["kind"], jstate.get("states") or [], cr, reason)
    except Exception:  # fall back to failed
        log.exception("job %s: on_abort raised", job["id"])
        return None


def _fail_now(engine: sa.Engine, job: dict, owner: str, jstate: dict, reason: str, step_name: str | None,
              now: datetime, plan: "StepPlan | None" = None) -> None:
    """End the CR outside a step's outcome (no plan, a pre-write check refused, repeated tick errors): failed,
    unless the plan's on_abort chooses another status. The named step, or else whichever progress step is active,
    is marked failed with its change.step row."""
    def change(conn, cr):
        progress = cr["progress"] or []
        names = [step_name] if step_name else [p["step"] for p in progress if p.get("state") == "active"]
        for name in names:
            progress = _mark(progress, name, "failed", now)
            write_audit(conn, ts=now, user=USER, action="change.step", result="error", change_request_id=cr["id"],
                        database=_db_name(cr), detail=f"{name}: {reason}")
        aborted = _abort(plan, job, jstate, cr, reason)
        if aborted is None:
            _end(conn, cr, "failed", _failed_result(reason), reason, progress, now)
            return
        status, merge, why = aborted
        if status == "failed_cleanup_pending" and plan.steps:
            progress = _mark(progress, plan.steps[-1].name, "failed", now)
        _end(conn, cr, status, {**(cr.get("result") or {}), **merge}, why, progress, now, plan.end_audit)

    _commit(engine, job, owner, jstate, status="done", change=change)


def _apply(engine: sa.Engine, job: dict, owner: str, now: datetime, jstate: dict, plan: StepPlan,
           ctxs: list[StepContext], index: int, outcome: Outcome | None) -> None:
    steps = plan.steps
    name = steps[index].name if index < len(steps) else None
    state = ctxs[index].state if index < len(steps) else {}

    if outcome is None:  # begin() returned: poll right away
        _commit(engine, job, owner, jstate, next_run_at=now, kind=plan.handoff.get(name))
    elif isinstance(outcome, Wait):
        _commit(engine, job, owner, jstate, next_run_at=now + timedelta(seconds=outcome.seconds))
    elif isinstance(outcome, Done):
        if name is not None:
            state.update(result=outcome.result or {}, done_at=iso(now))
        nxt = index + 1
        final = nxt >= len(steps)

        def change(conn, cr):
            progress = cr["progress"]
            ended = plan.finish(conn, cr, [c.state for c in ctxs]) if final else None
            stuck = ended is not None and ended[0] == "failed_cleanup_pending"  # the cleanup (last) step is stuck
            if name is not None:
                progress = _mark(progress, name, "failed" if stuck else "done", now)
                write_audit(conn, ts=now, user=USER, action="change.step", result="error" if stuck else "ok",
                            change_request_id=cr["id"], database=_db_name(cr),
                            detail=f"{name}: cleanup is stuck" if stuck else name)
            if not final:
                crs.update_cr(conn, cr["id"], {"progress": _mark(progress, steps[nxt].name, "active", now)},
                              expect_version=cr["version"])
                return
            status, result, *rest = ended
            failure = jstate.get("failure")
            reason = rest[0] if rest else (failure["reason"] if failure and status != "succeeded" else None)
            if stuck and steps:
                progress = _mark(progress, steps[-1].name, "failed", now)
            if plan.end_progress is not None:
                try:
                    progress = plan.end_progress(status, progress, now)
                except Exception:  # keep the progress as it is; the CR still ends
                    log.exception("job %s: end_progress raised", job["id"])
            _end(conn, cr, status, result, reason, progress, now, plan.end_audit)

        _commit(engine, job, owner, jstate, step=nxt, next_run_at=now, status="done" if final else None,
                change=change)
    else:  # Failed
        if plan.reword is not None:
            try:
                outcome = Failed(plan.reword([c.state for c in ctxs], index, outcome), outcome.code)
            except Exception:  # keep the original reason
                log.exception("job %s: reword raised", job["id"])
        state["failed"] = {"reason": outcome.reason, "code": outcome.code, "at": iso(now)}
        jstate.setdefault("failure", {"step": name, "reason": outcome.reason, "code": outcome.code})
        try:
            target = plan.on_failed(ctxs, index, outcome.reason)
        except Exception:  # a broken failure path ends the CR as failed
            log.exception("job %s: on_failed raised; ending %s as failed", job["id"], job["cr_id"])
            target = None

        def change(conn, cr):
            progress = _mark(cr["progress"], name, "failed", now)
            write_audit(conn, ts=now, user=USER, action="change.step", result="error", change_request_id=cr["id"],
                        database=_db_name(cr), detail=f"{name}: {outcome.reason}")
            if target is None:
                _end(conn, cr, "failed", _failed_result(outcome.reason), outcome.reason, progress, now)
            else:
                crs.update_cr(conn, cr["id"], {"progress": _mark(progress, steps[target].name, "active", now)},
                              expect_version=cr["version"])

        _commit(engine, job, owner, jstate, step=index if target is None else target, next_run_at=now,
                status="done" if target is None else None, change=change)


def tick(engine: sa.Engine, job: dict, *, view: RdsView, factory: Callable[[str], Any], settings: ExecutorSettings,
         now: datetime, lease_s: float = LEASE_S, clock: Callable[[], datetime] | None = None,
         fence: Callable[[], bool] | None = None) -> None:
    """Run one tick of a claimed job (spec 7.2). `job` is the row jobs.claim returned; its lease_owner fences
    every write. Exceptions other than AWS/check errors raised by a step become Failed; BaseExceptions propagate
    (the lease then expires and the next tick resumes from what was committed). `clock` gives the current time
    for renewing the lease right before begin() (default: `now`). `fence` (the worker's singleton-lock check) is
    checked before every AWS call through `factory`, before the write that marks a step begun, and on every lease
    renewal (ctx.keep_lease); when it fails, the tick stops (LockLost) without writing anything further."""
    if fence is not None:
        factory = _fenced_factory(factory, fence)
    try:
        _tick(engine, job, view=view, factory=factory, settings=settings, now=now, lease_s=lease_s, clock=clock,
              fence=fence)
    except LockLost as exc:
        log.warning("job %s: %s; this tick wrote nothing further (the lease will expire)", job["id"], exc)


def _fenced_factory(factory: Callable[[str], Any], fence: Callable[[], bool]) -> Callable[[str], Any]:
    return lambda region: _FencedClient(factory(region), fence)


def _check_fence(fence: Callable[[], bool] | None, what: str) -> None:
    if fence is not None and not fence():
        raise LockLost(f"executor lock lost before {what}")


def _tick(engine: sa.Engine, job: dict, *, view: RdsView, factory: Callable[[str], Any], settings: ExecutorSettings,
          now: datetime, lease_s: float, clock: Callable[[], datetime] | None,
          fence: Callable[[], bool] | None) -> None:
    owner = job["lease_owner"]
    jstate = copy.deepcopy(job.get("step_state") or {})
    jstate.pop("tick_errors", None)  # this tick's first commit resets the count of failed ticks
    with engine.connect() as conn:
        cr = crs.get_cr(conn, job["cr_id"])
    try:
        if cr is None or cr["status"] not in RUNNABLE:
            log.warning("job %s: %s is %s; closing the job without touching AWS", job["id"], job["cr_id"],
                        cr and cr["status"])
            _commit(engine, job, owner, jstate, status="failed")
            return
        try:
            plan = plan_for(cr, job["kind"])
        except NoPlan as exc:
            _fail_now(engine, job, owner, jstate, str(exc), None, now)
            return
        except Exception:  # a broken plan builder fails the CR before any write
            log.exception("job %s: building the plan for %s failed", job["id"], job["cr_id"])
            _fail_now(engine, job, owner, jstate, _internal(job["cr_id"]), None, now)
            return

        states = jstate.setdefault("states", [])
        states.extend({} for _ in range(len(plan.steps) - len(states)))
        def renew() -> bool:
            _check_fence(fence, "renewing the lease")
            with engine.begin() as conn:
                return jobs.renew(conn, job["id"], owner, (clock or (lambda: now))(), lease_s)

        ctxs = [StepContext(cr=cr, state=states[n], view=view, settings=settings, now=now, factory=factory,
                            engine=engine, states=states, _renew=renew) for n in range(len(plan.steps))]
        index = job["step"]
        if index >= len(plan.steps):  # every step done, the finish didn't commit
            _apply(engine, job, owner, now, jstate, plan, ctxs, index, Done())
            return
        step, ctx = plan.steps[index], ctxs[index]
        state = ctx.state
        outcome: Outcome | None = None
        check_first = (step.writes and not state.get("begun") and job["kind"] == "execute"
                       and not jstate.get("prechecked"))
        if check_first:
            try:
                _precheck(cr, view, factory, settings)
                jstate["prechecked"] = True
            except Exception as exc:  # anything unexpected refuses the write
                if not isinstance(exc, (ApiProblem, ScopeUnavailable, *AwsError)):
                    log.exception("job %s: the pre-write check raised", job["id"])
                    _fail_now(engine, job, owner, jstate, _internal(job["cr_id"]), step.name, now, plan)
                    return
                reason = _transient(exc)
                if reason is None:
                    if is_credential_error(exc):
                        log.warning("job %s: the executor couldn't load its AWS credentials", job["id"], exc_info=exc)
                    _fail_now(engine, job, owner, jstate, getattr(exc, "message", None) or readable(exc),
                              step.name, now, plan)
                    return
                outcome = _backoff(state, reason)

        if outcome is None:
            try:
                if not state.get("begun"):
                    _check_fence(fence, "beginning the step")
                    state.update(begun=True, started_at=iso(now))
                    with engine.begin() as conn:  # committed on its own, before the AWS call
                        # renew from the current time: the pre-write check may have taken a while
                        if not (jobs.save(conn, job["id"], owner=owner, step_state=jstate)
                                and jobs.renew(conn, job["id"], owner, (clock or (lambda: now))(), lease_s)):
                            raise _LeaseLost(job["id"])
                if not state.get("called"):
                    outcome = step.begin(ctx)
                    if outcome is None:
                        state["called"] = True
                else:
                    outcome = step.poll(ctx)
                if state.get("transient"):
                    state["transient"] = 0
            except _LeaseLost:
                raise
            except Exception as exc:  # noqa: BLE001 - a step's error fails the step (logged in _from_exception)
                outcome = _from_exception(exc, step, state)
        _apply(engine, job, owner, now, jstate, plan, ctxs, index, outcome)
    except _LeaseLost:
        log.warning("job %s: lease lost to another worker; this tick wrote nothing further", job["id"])


# --- workers -------------------------------------------------------------------------------------------------


class Worker:
    """One worker thread's loop: claim a due job, tick it, repeat; sleep about 2 s when idle (spec 7.1)."""

    def __init__(self, engine: sa.Engine, *, view: RdsView, factory: Callable[[str], Any],
                 settings: ExecutorSettings, owner: str, clock: Callable[[], datetime] = db_now,
                 sleep: Callable[[float], Any] | None = None, lease_s: float = LEASE_S, idle_s: float = IDLE_S,
                 held: threading.Event | None = None):
        """`held`: set while this executor holds the singleton lock (spec 5.2). Without it the worker claims
        nothing, makes no AWS call and leaves its loop; None (tests) means always held."""
        self.engine, self.view, self.factory, self.settings = engine, view, factory, settings
        self.held = held
        self.owner, self.clock, self.sleep = owner, clock, sleep
        self.lease_s, self.idle_s = lease_s, idle_s

    def _holds_lock(self) -> bool:
        return self.held is None or self.held.is_set()

    def run_once(self) -> bool:
        if not self._holds_lock():
            return False
        now = self.clock()
        job = jobs.claim(self.engine, self.owner, now, self.lease_s)
        if job is None:
            return False
        try:
            tick(self.engine, job, view=self.view, factory=self.factory, settings=self.settings, now=now,
                 lease_s=self.lease_s, clock=self.clock, fence=None if self.held is None else self.held.is_set)
        except Exception:
            log.exception("job %s: tick failed", job["id"])
            try:
                self._tick_failed(job, now)
            except Exception:
                log.exception("job %s: couldn't record the failed tick; the lease will expire", job["id"])
        return True

    def _tick_failed(self, job: dict, now: datetime) -> None:
        """Count ticks that raised in a row (in step_state, re-read: the tick may have committed part of its work).
        Retry in a minute; the TICK_ERROR_LIMIT-th ends the CR as failed, clearing its lock."""
        with self.engine.begin() as conn:
            stored = conn.execute(sa.select(jobs_t.c.step_state).where(jobs_t.c.id == job["id"])).scalar()
            jstate = dict(stored or {})
            n = jstate["tick_errors"] = jstate.get("tick_errors", 0) + 1
            if n < TICK_ERROR_LIMIT:
                if jobs.save(conn, job["id"], owner=self.owner, step_state=jstate,
                             next_run_at=now + timedelta(seconds=TICK_ERROR_RETRY_S)):
                    jobs.release(conn, job["id"], owner=self.owner)
                return
        log.error("job %s: %d failed ticks in a row; ending %s", job["id"], n, job["cr_id"])
        try:
            with self.engine.connect() as conn:
                cr = crs.get_cr(conn, job["cr_id"])
            plan = plan_for(cr, job["kind"]) if cr is not None else None
        except Exception:  # no plan: plain failed
            log.exception("job %s: couldn't build the plan for the abort", job["id"])
            plan = None
        _fail_now(self.engine, job, self.owner, jstate, _internal(job["cr_id"]), None, now, plan)

    def run_forever(self, stop: threading.Event) -> None:
        sleep = self.sleep or stop.wait
        while not stop.is_set() and self._holds_lock():
            try:
                found = self.run_once()
            except Exception:
                log.exception("worker %s: claim failed", self.owner)
                found = False
            if not found:
                sleep(self.idle_s)


# --- startup -------------------------------------------------------------------------------------------------


def startup_consistency_check(engine: sa.Engine, now: datetime | None = None) -> list[str]:
    """CRs executing or scheduled with no active job (spec 7.7): logged and audited, never changed."""
    active = sa.select(jobs_t.c.id).where(jobs_t.c.cr_id == cr_t.c.id, jobs_t.c.status == "active").exists()
    q = (sa.select(cr_t.c.id, cr_t.c.status, cr_t.c.database)
         .where(cr_t.c.status.in_(("executing", "scheduled")), ~active).order_by(cr_t.c.id))
    at = now or db_now()
    with engine.begin() as conn:
        rows = conn.execute(q).all()
        for row in rows:
            detail = f"{row.id} is {row.status} but has no active job"
            log.warning("inconsistent: %s", detail)
            write_audit(conn, ts=at, user=USER, action="executor.inconsistent", result="error",
                        database=(row.database or {}).get("identifier"), change_request_id=row.id, detail=detail)
    return [row.id for row in rows]

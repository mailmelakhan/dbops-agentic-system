"""reboot_instance (reboot-instance design): rebooting -> available. Runs at approval only (decisions refuses
next_window). Never reboots twice: a re-run of begin after a crash adopts a restart already under way (status
`rebooting`) or already over (RDS's restart/failover event since the step started)."""

from datetime import datetime, timedelta

from dbops_core.db import iso

from executor.engine import Done, Failed, StepContext, StepPlan, Wait
from executor.steps.registry import register
from executor.steps.tags import request_id

POLL_S = 60
TIMEOUT = timedelta(minutes=60)
BAD_STATUS = ("failed", "incompatible", "inaccessible", "storage-full")
# RDS event messages (lowercased, trailing period dropped) that show a restart happened. DescribeEvents carries no
# event IDs, so the wording is matched exactly: a loose match would take "...not attempting a requested failover..."
# or "an error has occurred while restarting..." as proof.
RESTART_MESSAGES = frozenset({"db instance restarted", "multi-az instance failover started",
                              "multi-az instance failover completed", "a multi-az failover has completed"})


def _ident(cr: dict) -> str:
    return cr["database"]["identifier"]


def _read(ctx: StepContext) -> dict | None:
    return ctx.view.instance(ctx.cr["database"]["region"], _ident(ctx.cr))


def _status(inst: dict) -> str:
    return inst.get("DBInstanceStatus") or ""


def _restarted(ctx: StepContext, inst: dict, started_at: str) -> bool:
    """AWS shows the restart: the instance is rebooting, or RDS logged a restart or failover after the step began."""
    if _status(inst) == "rebooting":
        return True
    since = datetime.fromisoformat(started_at)
    events = ctx.view.events(ctx.cr["database"]["region"], "db-instance", _ident(ctx.cr), since)
    return any((e.get("Message") or "").strip().rstrip(".").lower() in RESTART_MESSAGES and _after(e, since)
               for e in events)


def _after(event: dict, since: datetime) -> bool:
    """Strictly after the step began: a restart that finished as the CR was approved isn't this one."""
    date = event.get("Date")
    if isinstance(date, str):
        date = datetime.fromisoformat(date)
    return date is not None and date > since


def _timed_out(ctx: StepContext) -> Failed | None:
    started = ctx.states[0].get("started_at")
    if started and ctx.now - datetime.fromisoformat(started) >= TIMEOUT:
        return Failed(f"AWS may still be restarting {_ident(ctx.cr)}; check the console", "timeout")
    return None


def _gone(ctx: StepContext) -> Failed:
    return Failed(f"{_ident(ctx.cr)} no longer exists", "not_found")


class Reboot:
    name = "rebooting"
    writes = True

    def begin(self, ctx: StepContext):
        inst = _read(ctx)
        if inst is None:
            return _gone(ctx)
        started_at = ctx.state["started_at"]
        # a first run (the step started this tick) can't have restarted anything yet; only `rebooting` would show an
        # earlier attempt, and the events are left alone so a restart just before approval can't stand in for this one
        rerun = started_at != iso(ctx.now)
        if _status(inst) == "rebooting" or (rerun and _restarted(ctx, inst, started_at)):
            ctx.state["adopted"] = True
            return None
        if _status(inst) != "available":
            return Failed(f"{_ident(ctx.cr)} is {_status(inst)}, not available; nothing was restarted", "drifted")
        kw = {"DBInstanceIdentifier": _ident(ctx.cr)}
        if ctx.cr["params"]["force_failover"]:
            kw["ForceFailover"] = True
        ctx.keep_lease()
        resp = ctx.rds.reboot_db_instance(**kw)
        ctx.audit_write("RebootDBInstance", _ident(ctx.cr), request_id(resp))
        return None

    def poll(self, ctx: StepContext):
        inst = _read(ctx)
        if inst is None:
            return _gone(ctx)
        # an early poll can still see `available` before AWS starts the restart: wait for evidence, never assume
        if _restarted(ctx, inst, ctx.state["started_at"]):
            return Done()
        return _timed_out(ctx) or Wait(POLL_S)


class AwaitAvailable:
    name = "available"
    writes = False

    def begin(self, ctx: StepContext):
        return None

    def poll(self, ctx: StepContext):
        inst = _read(ctx)
        if inst is None:
            return _gone(ctx)
        ident, status = _ident(ctx.cr), _status(inst)
        if status == "available":
            return Done({"message": f"{ident} restarted and is available"})
        if status.startswith(BAD_STATUS):
            return Failed(f"{ident} is {status}; check the console", "reboot_failed")
        return _timed_out(ctx) or Wait(POLL_S)


register("reboot_instance", "execute", lambda cr: StepPlan(steps=[Reboot(), AwaitAvailable()]))

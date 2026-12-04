"""create_snapshot and delete_snapshot (spec 7.4)."""

from datetime import datetime, timedelta

from botocore.exceptions import ClientError

from executor.aws import _code
from executor.checks import _arn
from executor.engine import Done, Failed, StepContext, StepPlan, Wait
from executor.steps.registry import register
from executor.steps.tags import request_id

POLL_S = 30
ALREADY_EXISTS = ("DBSnapshotAlreadyExists", "DBClusterSnapshotAlreadyExistsFault")
CONSOLE_MESSAGE = "AWS is still creating the snapshot; check the console"


def _kind(ctx: StepContext) -> str:
    return ctx.cr["params"].get("snapshot_kind") or ctx.cr["database"]["kind"]


def wait_snapshot(ctx: StepContext, kind: str, identifier: str) -> Done | Wait | Failed:
    """Poll a snapshot until it is available; failed status or the timeout give Failed."""
    snap = ctx.view.snapshot(ctx.cr["database"]["region"], kind, identifier)
    if snap is None:
        return Failed(f"Snapshot {identifier} disappeared while it was being created", "not_found")
    status = snap.get("Status") or ""
    if status == "available":
        return Done({"message": f"Snapshot {identifier} is available ({_arn(snap)})", "snapshot_arn": _arn(snap)})
    if status.startswith(("failed", "incompatible")):
        return Failed(f"Snapshot {identifier} ended up {status}", "snapshot_failed")
    started = ctx.state.get("started_at")
    if started and ctx.now - datetime.fromisoformat(started) >= _timeout(ctx):
        return Failed(CONSOLE_MESSAGE, "timeout")
    return Wait(POLL_S)


def _timeout(ctx: StepContext):
    return timedelta(hours=ctx.settings.snapshot_timeout_h)


def _adopt_or_collide(ctx: StepContext, kind: str, identifier: str) -> Failed | None:
    region = ctx.cr["database"]["region"]
    snap = ctx.view.snapshot(region, kind, identifier)
    if snap is None:
        return Failed(f"{identifier} could not be found after AWS said it exists", "name_collision")
    if ctx.view.tags(region, _arn(snap)).get("dbops:cr") != ctx.cr["id"]:
        return Failed(f"{identifier} already exists and wasn't created by this change", "name_collision")
    ctx.state["adopted"] = True
    return None


def take_snapshot(ctx: StepContext, kind: str, source: str, ident: str) -> Failed | None:
    """Create snapshot `ident` of `source` (an instance, or a cluster for kind="cluster"), idempotently: adopt one
    already tagged dbops:cr=<this CR>, name_collision for anything else."""
    if ctx.view.snapshot(ctx.cr["database"]["region"], kind, ident) is not None:
        return _adopt_or_collide(ctx, kind, ident)
    tags = [{"Key": "dbops:cr", "Value": ctx.cr["id"]}, {"Key": "dbops:created-by", "Value": "executor"}]
    try:
        if kind == "cluster":
            op, resp = "CreateDBClusterSnapshot", ctx.rds.create_db_cluster_snapshot(
                DBClusterIdentifier=source, DBClusterSnapshotIdentifier=ident, Tags=tags)
        else:
            op, resp = "CreateDBSnapshot", ctx.rds.create_db_snapshot(
                DBInstanceIdentifier=source, DBSnapshotIdentifier=ident, Tags=tags)
    except ClientError as exc:
        if _code(exc) in ALREADY_EXISTS:
            return _adopt_or_collide(ctx, kind, ident)
        raise
    ctx.audit_write(op, ident, request_id(resp))
    return None


class CreateSnapshot:
    name = "creating"
    writes = True

    def begin(self, ctx: StepContext):
        return take_snapshot(ctx, _kind(ctx), ctx.cr["database"]["identifier"], ctx.cr["params"]["snapshot_identifier"])

    def poll(self, ctx: StepContext):
        return Done()


class AwaitSnapshot:
    name = "available"
    writes = False

    def begin(self, ctx: StepContext):
        return None

    def poll(self, ctx: StepContext):
        return wait_snapshot(ctx, _kind(ctx), ctx.cr["params"]["snapshot_identifier"])


class DeleteSnapshot:
    name = "deleting"
    writes = True

    def begin(self, ctx: StepContext):
        kind, ident = _kind(ctx), ctx.cr["params"]["snapshot_identifier"]
        region = ctx.cr["database"]["region"]
        snap = ctx.view.snapshot(region, kind, ident)
        if snap is None:
            ctx.state["already_gone"] = True
            return
        if ctx.view.tags(region, _arn(snap)).get("dbops:created-by") != "executor":
            return Failed(f"{ident} wasn't created by DB Ops; not deleting it", "not_allowed")
        try:
            if kind == "cluster":
                op, resp = "DeleteDBClusterSnapshot", ctx.rds.delete_db_cluster_snapshot(
                    DBClusterSnapshotIdentifier=ident)
            else:
                op, resp = "DeleteDBSnapshot", ctx.rds.delete_db_snapshot(DBSnapshotIdentifier=ident)
        except ClientError as exc:
            if _code(exc) in ("DBSnapshotNotFound", "DBClusterSnapshotNotFoundFault"):
                ctx.state["already_gone"] = True
                return
            raise
        ctx.audit_write(op, ident, request_id(resp))
        return

    def poll(self, ctx: StepContext):
        return Done()


class AwaitDeleted:
    name = "deleted"
    writes = False

    def begin(self, ctx: StepContext):
        return None

    def poll(self, ctx: StepContext):
        ident = ctx.cr["params"]["snapshot_identifier"]
        if ctx.view.snapshot(ctx.cr["database"]["region"], _kind(ctx), ident) is None:
            return Done({"message": f"Snapshot {ident} was deleted"})
        started = ctx.state.get("started_at")
        if started and ctx.now - datetime.fromisoformat(started) >= _timeout(ctx):
            return Failed("AWS is still deleting the snapshot; check the console", "timeout")
        return Wait(POLL_S)


register("create_snapshot", "execute", lambda cr: StepPlan(steps=[CreateSnapshot(), AwaitSnapshot()]))
register("delete_snapshot", "execute", lambda cr: StepPlan(steps=[DeleteSnapshot(), AwaitDeleted()]))

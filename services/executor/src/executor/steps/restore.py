"""restore_test (spec 7.4, spike results in spec 13): restoring -> available -> verified -> cleaned_up.

Every failure before `cleaned_up` jumps to it, so the temporary resources are always deleted. Cleanup handles its
own AWS errors: it retries after 60 s, 300 s and 900 s, and after that it records `cleanup = "stuck"` and ends
(Done), so `finish` can choose `failed_cleanup_pending`. A cleanup_retry job runs `cleaned_up` alone.
"""

import logging
from datetime import datetime, timedelta

import sqlalchemy as sa
from botocore.exceptions import ClientError
from dbops_core.db import iso
from dbops_core.db import now as db_now
from dbops_core.reports import create_report, finish_report
from dbops_core.schema import report_files

from executor import restore_report
from executor.aws import AwsError, _code, readable
from executor.checks import _arn
from executor.engine import Done, Failed, StepContext, StepPlan, Wait
from executor.steps.registry import register
from executor.steps.tags import request_id

log = logging.getLogger(__name__)

POLL_S = 30
CLEANUP_RETRIES_S = (60, 300, 900)
CLEANUP = 3  # index of cleaned_up in the plan
BAD_STATUSES = {"failed", "storage-full", "restore-error"}
INSTANCE_EXISTS = ("DBInstanceAlreadyExists",)
CLUSTER_EXISTS = ("DBClusterAlreadyExistsFault",)
INVALID_STATE = ("InvalidDBInstanceState", "InvalidDBInstanceStateFault", "InvalidDBClusterStateFault")
DELETABLE = {"available", "failed", "stopped", "storage-full", "restore-error"}
NOT_FOUND = ("DBInstanceNotFound", "DBInstanceNotFoundFault", "DBClusterNotFoundFault", "DBClusterNotFound")


def _region(ctx: StepContext) -> str:
    return ctx.cr["database"]["region"]


def _temp(ctx: StepContext) -> str:
    return ctx.cr["params"]["temporary_identifier"]


def _is_cluster(ctx: StepContext) -> bool:
    return ctx.cr["database"]["kind"] == "cluster"


def _tags(ctx: StepContext) -> list[dict]:
    """Restored resources carry only the tags in the request (spike 3), so all three are passed explicitly."""
    return [{"Key": "dbops:cr", "Value": ctx.cr["id"]}, {"Key": "dbops:created-by", "Value": "executor"},
            {"Key": "dbops:restore-test", "Value": "true"}]


def _ours(ctx: StepContext, tags: dict[str, str]) -> bool:
    return tags.get("dbops:restore-test") == "true" and tags.get("dbops:cr") == ctx.cr["id"]


def _read(ctx: StepContext, kind: str, identifier: str) -> dict | None:
    read = ctx.view.cluster if kind == "cluster" else ctx.view.instance
    return read(_region(ctx), identifier)


def _status(item: dict) -> str:
    return item.get("DBInstanceStatus") or item.get("Status") or ""


def _bad(status: str) -> bool:
    return status in BAD_STATUSES or status.startswith(("incompatible", "inaccessible"))


def _deletable(status: str) -> bool:
    """A status AWS accepts a delete in; anything else (creating, modifying, backing-up, ...) is waited out."""
    return status in DELETABLE or status.startswith(("incompatible", "inaccessible"))


def _restore_started(ctx: StepContext) -> datetime:
    started = (ctx.states[0] if ctx.states else ctx.state).get("started_at")
    return datetime.fromisoformat(started) if started else ctx.now


def _timed_out(ctx: StepContext) -> Failed | None:
    if ctx.now - _restore_started(ctx) >= timedelta(minutes=ctx.settings.restore_timeout_min):
        return Failed(f"The restore didn't finish within {ctx.settings.restore_timeout_min} minutes", "timeout")
    return None


def _adopt_or_collide(ctx: StepContext, kind: str, identifier: str) -> Failed | None:
    item = _read(ctx, kind, identifier)
    if item is None:
        return Failed(f"{identifier} could not be found after AWS said it exists", "name_collision")
    if not _ours(ctx, ctx.view.tags(_region(ctx), _arn(item))):
        return Failed(f"{identifier} already exists and wasn't created by this change", "name_collision")
    ctx.state.setdefault("adopted", []).append(kind)
    return None


def _network(item: dict, *, cluster: bool) -> tuple[str | None, list[str]]:
    """The source's subnet group name and security group ids, as AWS reports them (spike 3: a cluster's
    DBSubnetGroup is a plain name, an instance's a dict)."""
    subnet = item.get("DBSubnetGroup")
    name = subnet if cluster else (subnet or {}).get("DBSubnetGroupName")
    groups = [g["VpcSecurityGroupId"] for g in item.get("VpcSecurityGroups") or [] if g.get("VpcSecurityGroupId")]
    return name, groups


# --- restoring -----------------------------------------------------------------------------------------------


class Restoring:
    name = "restoring"
    writes = True

    def begin(self, ctx: StepContext):
        kind, temp = ("cluster" if _is_cluster(ctx) else "instance"), _temp(ctx)
        if _read(ctx, kind, temp) is not None:
            return _adopt_or_collide(ctx, kind, temp)
        source = _read(ctx, kind, ctx.cr["database"]["identifier"])
        if source is None:
            return Failed(f"{ctx.cr['database']['identifier']} no longer exists; can't copy its network settings",
                          "not_found")
        subnet, groups = _network(source, cluster=kind == "cluster")
        if not subnet or not groups:
            return Failed(f"Couldn't read the subnet group and security groups of {ctx.cr['database']['identifier']}"
                          " from AWS", "aws_error")
        params = ctx.cr["params"]
        try:
            if kind == "cluster":
                snap = ctx.view.snapshot(_region(ctx), "cluster", params["source_snapshot"])
                if snap is None:
                    return Failed(f"Source snapshot {params['source_snapshot']} no longer exists", "not_found")
                kw = {"DBClusterIdentifier": temp, "SnapshotIdentifier": params["source_snapshot"],
                      "Engine": snap.get("Engine") or source.get("Engine"), "DBSubnetGroupName": subnet,
                      "VpcSecurityGroupIds": groups, "DeletionProtection": False, "Tags": _tags(ctx)}
                if snap.get("EngineVersion"):
                    kw["EngineVersion"] = snap["EngineVersion"]
                op, resp = "RestoreDBClusterFromSnapshot", ctx.rds.restore_db_cluster_from_snapshot(**kw)
            else:
                op, resp = "RestoreDBInstanceFromDBSnapshot", ctx.rds.restore_db_instance_from_db_snapshot(
                    DBInstanceIdentifier=temp, DBSnapshotIdentifier=params["source_snapshot"],
                    DBInstanceClass=params["instance_class"], DBSubnetGroupName=subnet, VpcSecurityGroupIds=groups,
                    PubliclyAccessible=False, MultiAZ=False, DeletionProtection=False, Tags=_tags(ctx))
        except ClientError as exc:
            if _code(exc) in INSTANCE_EXISTS + CLUSTER_EXISTS:
                return _adopt_or_collide(ctx, kind, temp)
            raise
        ctx.audit_write(op, temp, request_id(resp))
        return None

    def poll(self, ctx: StepContext):
        temp = _temp(ctx)
        if not _is_cluster(ctx):
            return Done({"message": f"Restore of {temp} started"})
        cluster = ctx.view.cluster(_region(ctx), temp)
        if cluster is None:
            return Failed(f"Cluster {temp} disappeared while it was being restored", "not_found")
        status = _status(cluster)
        if _bad(status):
            return Failed(f"Cluster {temp} ended up {status}", "restore_failed")
        if status != "available":
            return _timed_out(ctx) or Wait(POLL_S)
        # the cluster restore doesn't restore a member (spike 3): create it, same identifier, the CR's class
        if ctx.view.instance(_region(ctx), temp) is not None:
            return _adopt_or_collide(ctx, "instance", temp) or Done({"message": f"Cluster {temp} restored"})
        try:
            resp = ctx.rds.create_db_instance(
                DBInstanceIdentifier=temp, DBClusterIdentifier=temp, Engine=cluster.get("Engine"),
                DBInstanceClass=ctx.cr["params"]["instance_class"], PubliclyAccessible=False, Tags=_tags(ctx))
        except ClientError as exc:
            if _code(exc) in INSTANCE_EXISTS:
                return _adopt_or_collide(ctx, "instance", temp) or Done({"message": f"Cluster {temp} restored"})
            raise
        ctx.audit_write("CreateDBInstance", temp, request_id(resp))
        return Done({"message": f"Cluster {temp} restored; creating its instance"})


# --- available and verified ----------------------------------------------------------------------------------


class Available:
    name = "available"
    writes = False

    def begin(self, ctx: StepContext):
        return None

    def poll(self, ctx: StepContext):
        temp = _temp(ctx)
        inst = ctx.view.instance(_region(ctx), temp)
        if inst is None:
            return Failed(f"{temp} disappeared while it was being restored", "not_found")
        status = _status(inst)
        if status == "available":
            return Done({"message": f"{temp} is available"})
        if _bad(status):
            return Failed(f"{temp} ended up {status}", "restore_failed")
        return _timed_out(ctx) or Wait(POLL_S)


def _event(e: dict, source_type: str) -> dict:
    date = e.get("Date")
    return {"source": e.get("SourceIdentifier") or "", "type": e.get("SourceType") or source_type,
            "date": iso(date) if isinstance(date, datetime) else str(date or ""),
            "categories": list(e.get("EventCategories") or []), "message": e.get("Message") or ""}


class Verified:
    name = "verified"
    writes = False

    def begin(self, ctx: StepContext):
        return None

    def poll(self, ctx: StepContext):
        """Spec 13 (spike 4): only `failure`-category events mean the restore failed (`recovery` is not one);
        a status other than available also fails it. No particular success event is required."""
        region, temp, since = _region(ctx), _temp(ctx), _restore_started(ctx)
        sources = [("db-instance", temp)] + ([("db-cluster", temp)] if _is_cluster(ctx) else [])
        events = [_event(e, kind) for kind, ident in sources for e in ctx.view.events(region, kind, ident, since)]
        reasons = [f"AWS reported a failure event: {e['message']}" for e in events if "failure" in e["categories"]]
        reads = [("instance", ctx.view.instance(region, temp))]
        if _is_cluster(ctx):
            reads.append(("cluster", ctx.view.cluster(region, temp)))
        for kind, item in reads:
            status = _status(item) if item is not None else "missing"
            if status != "available":
                reasons.append(f"{kind} {temp} is {status}, not available")
        test = "failed" if reasons else "passed"
        ctx.state.update(events=events, test_outcome=test, test_reason="; ".join(reasons) or None)
        return Done({"message": f"Restore test {test}"})


# --- cleaned_up ----------------------------------------------------------------------------------------------


class _NotYet(Exception):
    """The resource is in a state that can't be deleted yet (creating, modifying, backing-up, ...)."""


class CleanedUp:
    """Always runs. Deletes only what carries dbops:restore-test=true and dbops:cr=<this CR>, re-reading the tags
    right before each delete. The deletes happen in poll, so `writes` is False: no pre-write check (the drift
    check would refuse, because the temporary resources exist by now).

    A resource in a transitional state (or a delete refused with InvalidDB*State) is waited out without counting,
    until `restore_timeout_min` after cleanup started; after that it counts as a failure. Failures in a row retry
    after 60, 300 and 900 s; the next one records `cleanup = "stuck"`."""

    name = "cleaned_up"
    writes = False

    def begin(self, ctx: StepContext):
        return None

    def poll(self, ctx: StepContext):
        try:
            outcome = self._step(ctx)
        except Exception as exc:  # every failure counts against the retry budget
            if isinstance(exc, _NotYet):
                reason = str(exc)
            elif isinstance(exc, AwsError):
                reason = readable(exc)
                if _code(exc) in INVALID_STATE:
                    exc = _NotYet(reason)
            else:
                log.exception("restore cleanup for %s raised", ctx.cr["id"])
                reason = "DB Ops hit an internal error during cleanup; see the executor log"
            if isinstance(exc, _NotYet) and not self._past_deadline(ctx):
                return Wait(POLL_S)
            n = ctx.state["failures"] = ctx.state.get("failures", 0) + 1
            ctx.state["last_error"] = reason
            if n <= len(CLEANUP_RETRIES_S):
                return Wait(CLEANUP_RETRIES_S[n - 1])
            return self._stuck(ctx, f"cleanup failed {n} times in a row, last: {reason}")
        ctx.state["failures"] = 0  # progress: the count is of failures in a row
        return outcome

    def _past_deadline(self, ctx: StepContext) -> bool:
        started = ctx.state.get("started_at")
        return bool(started) and ctx.now - datetime.fromisoformat(started) >= timedelta(
            minutes=ctx.settings.restore_timeout_min)

    def _stuck(self, ctx: StepContext, why: str) -> Done:
        left = [f"{kind} {_temp(ctx)}" for kind in self._kinds(ctx)]
        ctx.state.update(cleanup="stuck", cleanup_detail=f"{' and '.join(left)} may still exist: {why}")
        return Done({"message": "Cleanup is stuck"})

    @staticmethod
    def _kinds(ctx: StepContext) -> list[str]:
        return ["instance", "cluster"] if _is_cluster(ctx) else ["instance"]

    def _step(self, ctx: StepContext):
        region, temp = _region(ctx), _temp(ctx)
        skipped = []
        for kind in self._kinds(ctx):  # the instance first: a cluster with members can't be deleted
            item = _read(ctx, kind, temp)
            if item is None:
                continue
            if not _ours(ctx, ctx.view.tags(region, _arn(item))):
                skipped.append(f"left {kind} {temp} alone: it wasn't created by this change")
                continue
            status = _status(item)
            if status == "deleting":
                return self._waiting(ctx)
            if not _deletable(status):
                raise _NotYet(f"{kind} {temp} is {status}; waiting before deleting it")
            try:
                if kind == "instance":
                    op, resp = "DeleteDBInstance", ctx.rds.delete_db_instance(
                        DBInstanceIdentifier=temp, SkipFinalSnapshot=True, DeleteAutomatedBackups=True)
                else:
                    op, resp = "DeleteDBCluster", ctx.rds.delete_db_cluster(
                        DBClusterIdentifier=temp, SkipFinalSnapshot=True)
            except ClientError as exc:
                if _code(exc) in NOT_FOUND:
                    continue
                raise
            ctx.audit_write(op, temp, request_id(resp))
            ctx.state.setdefault("deleted", []).append(f"{kind} {temp}")
            return Wait(POLL_S)
        deleted = ctx.state.get("deleted") or []
        detail = "; ".join(([f"deleted {', '.join(deleted)}"] if deleted else ["nothing to delete"]) + skipped)
        ctx.state.update(cleanup="cleaned", cleanup_detail=detail)
        return Done({"message": f"Cleanup finished: {detail}"})

    def _waiting(self, ctx: StepContext):
        if self._past_deadline(ctx):
            return self._stuck(ctx, f"AWS was still deleting after {ctx.settings.restore_timeout_min} minutes")
        return Wait(POLL_S)


# --- the plans -----------------------------------------------------------------------------------------------


def _on_failed(ctxs: list[StepContext], index: int, reason: str) -> int | None:
    return CLEANUP if index < CLEANUP else None


def _when(states: list[dict]):
    done_at = states[-1].get("done_at") if states else None
    return datetime.fromisoformat(done_at) if done_at else db_now()


STATUS = {"passed": "succeeded", "failed": "failed"}


def _finish(conn: sa.Connection, cr: dict, states: list[dict]) -> tuple:
    test, test_reason = restore_report.outcome(states)
    cleanup = states[CLEANUP]
    stuck = cleanup.get("cleanup") != "cleaned"
    report_id = create_report(conn, kind="restore_test", title=f"Restore test {cr['id']} ({cr['database']['identifier']})",
                              created_by="executor", now=_when(states))
    finish_report(conn, report_id, restore_report.build(cr, states))
    result = {"report_id": report_id, "test_outcome": test, "test_reason": test_reason,
              "cleanup": "stuck" if stuck else "cleaned", "cleanup_detail": cleanup.get("cleanup_detail")}
    return _status_and_result(cr, result, stuck, test, test_reason)


def _status_and_result(cr: dict, result: dict, stuck: bool, test: str, test_reason: str | None) -> tuple:
    temp = cr["params"]["temporary_identifier"]
    if stuck:
        reason = (f"Cleanup couldn't finish: {result['cleanup_detail']}. A PRIVILEGED user can retry cleanup."
                  + (f" The restore test failed: {test_reason}" if test == "failed" and test_reason else ""))
        return "failed_cleanup_pending", {**result, "outcome": "failed", "message": reason}, reason
    if test == "passed":
        return "succeeded", {**result, "outcome": "succeeded",
                             "message": f"Restore test passed: {temp} became available and was deleted"}, None
    reason = f"The restore test failed: {test_reason}"
    return "failed", {**result, "outcome": "failed", "message": f"{reason}; the temporary resources were deleted"}, \
        reason


def _finish_retry(conn: sa.Connection, cr: dict, states: list[dict]) -> tuple:
    """A cleanup retry ends in the stored test outcome (spec 7.4: never `succeeded` for a failed test)."""
    previous = dict(cr.get("result") or {})
    cleanup = states[-1]
    stuck = cleanup.get("cleanup") != "cleaned"
    test = previous.get("test_outcome") or "failed"
    test_reason = previous.get("test_reason")
    report_id = previous.get("report_id")
    if report_id:
        rows = conn.execute(sa.select(report_files.c.format, report_files.c.content)
                            .where(report_files.c.report_id == report_id)).all()
        if rows:
            files = restore_report.add_retry({r.format: r.content for r in rows}, iso(_when(states)),
                                             "stuck" if stuck else "cleaned", cleanup.get("cleanup_detail"))
            finish_report(conn, report_id, files)
    result = {**previous, "cleanup": "stuck" if stuck else "cleaned", "cleanup_detail": cleanup.get("cleanup_detail")}
    return _status_and_result(cr, result, stuck, test, test_reason)


def _on_abort(job_kind: str, states: list[dict], cr: dict, reason: str) -> tuple | None:
    """Repeated internal errors: once restoring has begun (or during a cleanup retry), temporary resources may
    exist, so the CR goes red (failed_cleanup_pending) rather than failed. A refusal before any write stays failed."""
    if job_kind == "execute" and not (states and states[0].get("begun")):
        return None
    temp = cr["params"]["temporary_identifier"]
    kinds = ["cluster", "instance"] if cr["database"]["kind"] == "cluster" else ["instance"]
    detail = f"{' and '.join(f'{k} {temp}' for k in kinds)} may still exist"
    why = (f"{reason}. The temporary resources ({detail}) may still exist and need cleanup; a PRIVILEGED user can "
           "retry cleanup.")
    merge = {"outcome": "failed", "message": why, "cleanup": "stuck", "cleanup_detail": detail}
    if job_kind == "execute":
        test, test_reason = restore_report.outcome(states)
        merge.update(test_outcome=test, test_reason=test_reason, report_id=None)
    return "failed_cleanup_pending", merge, why


def _retry_audit(status: str) -> tuple[str, str]:
    if status == "failed_cleanup_pending":
        return "change.cleanup_failed", "error"
    return "change.cleanup_retried", "ok"


register("restore_test", "execute", lambda cr: StepPlan(
    steps=[Restoring(), Available(), Verified(), CleanedUp()], on_failed=_on_failed, finish=_finish,
    on_abort=_on_abort))
register("restore_test", "cleanup_retry", lambda cr: StepPlan(
    steps=[CleanedUp()], finish=_finish_retry, end_audit=_retry_audit, on_abort=_on_abort))

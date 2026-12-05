"""Rollback CRs: reverse a succeeded change as a new pending CR (frontend design §6, executor design §9)."""

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from botocore.exceptions import BotoCoreError, ClientError
from dbops_core import crs
from dbops_core.audit import write_audit
from dbops_core.errors import ApiProblem
from dbops_core.identity import Caller
from dbops_core.validate import InvalidRequest, validate_cr
from dbops_core.window import window_state

log = logging.getLogger(__name__)
ROLLBACK_TYPE = {"modify_tags": "modify_tags", "create_snapshot": "delete_snapshot",
                 "modify_instance_class": "modify_instance_class"}
EXECUTOR_TAG = ("dbops:created-by", "executor")


def _invalid_state(message: str) -> ApiProblem:
    return ApiProblem(409, "invalid_state", message)


def _aws(what: str, fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except (ClientError, BotoCoreError):
        log.warning("AWS read failed: %s", what, exc_info=True)
        raise ApiProblem(502, "upstream_unavailable", f"Couldn't read {what} from AWS") from None


def _details(cr: dict) -> dict:
    db = cr["database"]["identifier"]
    swapped = [{"field": d["field"], "before": d.get("after"), "after": d.get("before")} for d in cr["diff"]]
    params = cr["params"]
    match cr["change_type"]:
        case "modify_tags":
            return {"params": {"before": params.get("after", {}), "after": params.get("before", {})},
                    "diff": swapped, "summary": f"Roll back {cr['id']}: re-apply the previous tags on {db}",
                    "impact": "No downtime; tags only", "rollback_plan": ["Re-apply the previous tag set"]}
        case "create_snapshot":
            snap = params["snapshot_identifier"]
            return {"params": {"snapshot_identifier": snap, "snapshot_kind": params["snapshot_kind"]},
                    "diff": swapped, "summary": f"Roll back {cr['id']}: delete snapshot {snap}",
                    "impact": "No downtime; the snapshot is deleted permanently",
                    "rollback_plan": ["None: a deleted snapshot can't be restored"]}
        case "modify_instance_class":
            new_params = {"from_class": params["to_class"], "to_class": params["from_class"]}
            if "cluster_identifier" in params:
                new_params["cluster_identifier"] = params["cluster_identifier"]
            return {"params": new_params, "diff": swapped,
                    "summary": f"Roll back {cr['id']}: resize {db} back to {params['from_class']}",
                    "impact": cr["impact"],
                    "rollback_plan": ["Snapshot taken automatically before the change",
                                      f"Modify back to {params['to_class']}"]}
    raise ValueError(cr["change_type"])


def _check_snapshot_is_ours(cr: dict, rds: Any) -> None:
    snap = cr["params"]["snapshot_identifier"]
    if cr["params"].get("snapshot_kind") == "cluster":
        op, key, id_key = rds.describe_db_cluster_snapshots, "DBClusterSnapshots", "DBClusterSnapshotIdentifier"
    else:
        op, key, id_key = rds.describe_db_snapshots, "DBSnapshots", "DBSnapshotIdentifier"
    try:
        rows = op(**{id_key: snap})[key]
    except ClientError as exc:
        if "NotFound" in exc.response.get("Error", {}).get("Code", ""):
            rows = []
        else:
            log.warning("AWS read failed: snapshot %s", snap, exc_info=True)
            raise ApiProblem(502, "upstream_unavailable", f"Couldn't read snapshot {snap} from AWS") from None
    except BotoCoreError:
        log.warning("AWS read failed: snapshot %s", snap, exc_info=True)
        raise ApiProblem(502, "upstream_unavailable", f"Couldn't read snapshot {snap} from AWS") from None
    if not rows:
        raise _invalid_state(f"Snapshot {snap} no longer exists, so there is nothing to roll back")
    tags = {t["Key"]: t["Value"] for t in rows[0].get("TagList", [])}
    if tags.get(EXECUTOR_TAG[0]) != EXECUTOR_TAG[1]:
        raise _invalid_state(f"Snapshot {snap} wasn't created by DB Ops, so DB Ops won't delete it")


def propose_rollback(conn: sa.Connection, cr_id: str, caller: Caller, *,
                     rds_client_factory: Callable[[str], Any], now: datetime,
                     regions: tuple[str, ...] = ("us-east-1",), scope_tag_key: str = "dbops:managed") -> dict:
    cr = crs.get_cr(conn, cr_id, for_update=True)  # serialises concurrent rollbacks of one CR (Postgres)
    if cr is None:
        raise ApiProblem(404, "not_found", f"No change request {cr_id}")
    if cr["status"] != "succeeded":
        raise _invalid_state(f"{cr_id} is {cr['status']}, expected succeeded")
    rollback_type = ROLLBACK_TYPE.get(cr["change_type"])
    if rollback_type is None:
        raise _invalid_state(f"{cr['change_type']} changes have no rollback")
    if any(c["rollback_of"] == cr_id for c in crs.list_crs(conn, status="pending")):
        raise _invalid_state(f"A rollback of {cr_id} is already pending")
    tier = crs.RISK_TIER[rollback_type]
    needed = crs.required_role(tier)
    if caller.role.rank < needed.rank:
        message = f"Role {caller.role} can't propose a {tier} rollback (needs {needed})"
        write_audit(conn, ts=now, user=caller.username, action="change.rollback_denied", result="denied",
                    database=cr["database"]["identifier"], change_request_id=cr_id, detail=message)
        raise ApiProblem(403, "forbidden_role", message)
    db = cr["database"]
    rds = rds_client_factory(db["region"])
    window = {"required": False, "window": None, "inside_now": None, "next_start": None}
    if cr["change_type"] == "create_snapshot":
        _check_snapshot_is_ours(cr, rds)
    elif cr["change_type"] == "modify_instance_class":
        inst = _aws(f"instance {db['identifier']}", lambda: rds.describe_db_instances(
            DBInstanceIdentifier=db["identifier"]))["DBInstances"][0]
        pmw = inst["PreferredMaintenanceWindow"]
        try:
            inside, next_start = window_state(pmw, now)
        except ValueError as exc:
            raise ApiProblem(502, "upstream_unavailable", str(exc)) from exc
        window = {"required": True, "window": pmw, "inside_now": inside, "next_start": next_start}
    fields = {"change_type": rollback_type, "database": db, "requested_by": caller.username,
              "conversation_id": None, "maintenance_window": window, **_details(cr)}
    try:
        validate_cr({**fields, "risk_tier": tier}, regions=regions, scope_tag_key=scope_tag_key)
    except InvalidRequest as exc:
        raise ApiProblem(422, "validation_error", f"Can't build a rollback of {cr_id}: {exc}") from exc
    return crs.insert_pending(conn, fields, now=now, requested_via="approvals", rollback_of=cr_id)

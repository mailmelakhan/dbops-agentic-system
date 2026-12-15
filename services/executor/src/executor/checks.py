"""Checks before acting (spec 7.3): shape, scope, drift and the live maintenance window."""

import logging
from contextlib import contextmanager
from datetime import datetime

from dbops_core.errors import ApiProblem
from dbops_core.scope import OutOfScope, ScopedDb, ScopeSet, change_scope
from dbops_core.validate import InvalidRequest, restorable_source, unrestorable_source_message, validate_cr
from dbops_core.window import window_state

from executor.aws import CREDENTIAL_ERRORS, AwsError, RdsView, is_credential_error
from executor.settings import ExecutorSettings

log = logging.getLogger(__name__)
CREATED_BY = ("dbops:created-by", "executor")


@contextmanager
def _reading(what: str):
    try:
        yield
    except AwsError as exc:
        raise aws_problem(exc, f"Couldn't read {what} from AWS; nothing was changed") from exc


def aws_problem(exc: BaseException, unavailable_message: str) -> ApiProblem:
    """The 502 for a failed AWS read, logged with its cause. Credential-loading failures get their own code and
    message: they are a configuration problem of the executor's profile, not AWS being unreachable."""
    log.warning("AWS read failed: %s", unavailable_message, exc_info=exc)
    if is_credential_error(exc):
        return ApiProblem(502, "aws_credentials", "The executor couldn't load its AWS credentials "
                          f"({type(_credential_cause(exc)).__name__}); nothing was changed")
    return ApiProblem(502, "aws_unavailable", unavailable_message)


def _credential_cause(exc: BaseException) -> BaseException:
    while exc is not None and not isinstance(exc, CREDENTIAL_ERRORS):
        exc = exc.__cause__ or exc.__context__
    return exc


def _drifted(message: str) -> ApiProblem:
    return ApiProblem(409, "drifted", message)


def _invalid(message: str) -> ApiProblem:
    """The CR can't work against the live database as written (not drift: approving again won't help)."""
    return ApiProblem(409, "invalid_request", message)


def check_shape(cr: dict, settings: ExecutorSettings) -> None:
    try:
        validate_cr(cr, regions=settings.aws_regions, scope_tag_key=settings.scope_tag_key)
    except InvalidRequest as exc:
        raise ApiProblem(409, "invalid_request", f"{exc.field}: {exc.message}") from exc


def check_scope(cr: dict, scope: ScopeSet, settings: ExecutorSettings) -> ScopedDb:
    """The live in-scope database the CR targets (for an instance, its `cluster` comes from AWS)."""
    db = cr["database"]
    try:
        return change_scope(scope, db["identifier"], db["region"], db["kind"],
                            settings.scope_tag_key, settings.scope_tag_value)
    except OutOfScope as exc:
        raise ApiProblem(409, "out_of_scope", exc.message) from exc


def _status(item: dict) -> str:
    return item.get("DBInstanceStatus") or item.get("Status") or ""


def _arn(item: dict) -> str:
    return next((item[k] for k in ("DBInstanceArn", "DBClusterArn", "DBSnapshotArn", "DBClusterSnapshotArn")
                 if k in item), "")


def _source(cr: dict, view: RdsView, kind: str) -> dict:
    db = cr["database"]
    with _reading(f"{db['identifier']}"):
        read = view.cluster if kind == "cluster" else view.instance
        item = read(db["region"], db["identifier"])
    if item is None:
        raise _drifted(f"{db['identifier']} no longer exists")
    return item


def _exists(view: RdsView, region: str, kind: str, identifier: str) -> bool:
    read = view.cluster if kind == "cluster" else view.instance
    return read(region, identifier) is not None


def _drift_tags(cr: dict, view: RdsView) -> None:
    db = cr["database"]
    item = _source(cr, view, db["kind"])
    with _reading(f"the tags of {db['identifier']}"):
        current = view.tags(db["region"], _arn(item))
    for entry in cr["diff"]:
        key = entry["field"].removeprefix("tag:")
        if current.get(key) != entry.get("before"):
            raise _drifted(f"tag {key} is now {current.get(key)!r}, not {entry.get('before')!r}")


def _drift_create_snapshot(cr: dict, view: RdsView) -> None:
    db, params = cr["database"], cr["params"]
    kind = db["kind"]
    item = _source(cr, view, kind)
    cluster = item.get("DBClusterIdentifier") if kind == "instance" else None
    if cluster:
        raise _invalid(f"{db['identifier']} is an instance of Aurora cluster {cluster}, and RDS can't snapshot a "
                       f"cluster member; snapshot the cluster {cluster} instead")
    if _status(item) != "available":
        raise _drifted(f"{db['identifier']} status is {_status(item)!r}, not 'available'")
    with _reading(f"snapshot {params['snapshot_identifier']}"):
        taken = view.snapshot(db["region"], kind, params["snapshot_identifier"])
    if taken is not None:
        raise _drifted(f"snapshot {params['snapshot_identifier']} already exists")


def _drift_delete_snapshot(cr: dict, view: RdsView) -> None:
    db, params = cr["database"], cr["params"]
    kind = db["kind"]
    name = params["snapshot_identifier"]
    with _reading(f"snapshot {name}"):
        snap = view.snapshot(db["region"], kind, name)
    if snap is None:
        raise _drifted(f"snapshot {name} no longer exists")
    if _status(snap) != "available":
        raise _drifted(f"snapshot {name} status is {_status(snap)!r}, not 'available'")
    with _reading(f"the tags of snapshot {name}"):
        tags = view.tags(db["region"], _arn(snap))
    if tags.get(CREATED_BY[0]) != CREATED_BY[1]:
        raise _drifted(f"snapshot {name} doesn't carry {CREATED_BY[0]}={CREATED_BY[1]}")


def _drift_restore_test(cr: dict, view: RdsView) -> None:
    db, params = cr["database"], cr["params"]
    kind = db["kind"]
    name = params["source_snapshot"]
    with _reading(f"snapshot {name}"):
        snap = view.snapshot(db["region"], kind, name)
    if snap is None:
        raise _drifted(f"source snapshot {name} doesn't exist")
    taken_from = snap.get("DBClusterIdentifier" if kind == "cluster" else "DBInstanceIdentifier")
    if taken_from != db["identifier"]:
        raise _invalid(f"source snapshot {name} was taken from {taken_from}, not {db['identifier']}")
    if _status(snap) != "available":
        raise _drifted(f"source snapshot {name} status is {_status(snap)!r}, not 'available'")
    temp = params["temporary_identifier"]
    with _reading(f"{temp}"):
        taken = _exists(view, db["region"], kind, temp)
    if taken:
        raise _drifted(f"{temp} already exists")


def _drift_resize(cr: dict, view: RdsView) -> None:
    db, params = cr["database"], cr["params"]
    inst = _source(cr, view, "instance")
    if inst.get("DBInstanceClass") != params["from_class"]:
        raise _drifted(f"instance class is now {inst.get('DBInstanceClass')!r}, not {params['from_class']!r}")
    if _status(inst) != "available":
        raise _drifted(f"status is {_status(inst)!r}, not 'available'")
    if inst.get("PendingModifiedValues") != {}:  # fail closed when the key is missing
        raise _drifted(f"there are pending modifications: {inst.get('PendingModifiedValues', 'unknown')}")
    with _reading(f"the orderable classes for {db['identifier']}"):
        ok = view.orderable(db["region"], inst.get("Engine", ""), inst.get("EngineVersion"), params["to_class"])
    if not ok:
        raise _drifted(f"{params['to_class']} isn't available for this engine and version in {db['region']}")


def _drift_reboot(cr: dict, view: RdsView) -> None:
    inst = _source(cr, view, "instance")
    if _status(inst) != "available":
        raise _drifted(f"status is {_status(inst)!r}, not 'available'")
    if cr["params"]["force_failover"]:
        if inst.get("DBClusterIdentifier"):
            raise _invalid("Aurora instances can't restart with failover; restart without it")
        if not inst.get("MultiAZ"):
            raise _drifted(f"{cr['database']['identifier']} isn't Multi-AZ, so it has no standby to fail over to")


_DRIFT = {
    "modify_tags": _drift_tags,
    "create_snapshot": _drift_create_snapshot,
    "delete_snapshot": _drift_delete_snapshot,
    "restore_test": _drift_restore_test,
    "modify_instance_class": _drift_resize,
    "reboot_instance": _drift_reboot,
}


def check_drift(cr: dict, view: RdsView) -> None:
    _DRIFT[cr["change_type"]](cr, view)


def check_restore_source(cr: dict, view: RdsView, settings: ExecutorSettings) -> None:
    """409 out_of_scope when IAM wouldn't let the executor restore from the CR's source snapshot (spec 11): it must
    carry the scope tag, or be one of the executor's own dbops-* snapshots. Refused here rather than failing
    AccessDenied after approval. Other change types: nothing to check."""
    if cr["change_type"] != "restore_test":
        return
    db, name = cr["database"], cr["params"]["source_snapshot"]
    with _reading(f"snapshot {name}"):
        snap = view.snapshot(db["region"], db["kind"], name)
    if snap is None:
        raise _drifted(f"source snapshot {name} doesn't exist")
    with _reading(f"the tags of snapshot {name}"):
        tags = view.tags(db["region"], _arn(snap))
    if not restorable_source(name, tags, settings.scope_tag_key, settings.scope_tag_value):
        raise ApiProblem(409, "out_of_scope",
                         unrestorable_source_message(name, settings.scope_tag_key, settings.scope_tag_value))


def live_window(cr: dict, view: RdsView, now: datetime) -> tuple[bool, str]:
    """(inside, next_start) from the database's current PreferredMaintenanceWindow, not the CR's stored copy."""
    item = _source(cr, view, cr["database"]["kind"])
    window = item.get("PreferredMaintenanceWindow")
    try:
        return window_state(window or "", now)
    except ValueError as exc:
        raise ApiProblem(502, "aws_unavailable",
                         "Couldn't read the maintenance window from AWS; nothing was changed") from exc

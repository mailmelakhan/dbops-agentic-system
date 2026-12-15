"""Shape validation of CR contents (spec 7.6): the executor does not trust what agent-api wrote.

Every malformed shape raises InvalidRequest naming the offending field; params keys are whitelisted per type.
"""

import json
import re

from dbops_core.crs import RISK_TIER

RDS_ID = re.compile(r"[a-zA-Z][a-zA-Z0-9-]*")
INSTANCE_CLASS = re.compile(r"db\.[a-z0-9]+\.[a-z0-9]+")
RESTORE_PREFIX = "restoretest-"
# Snapshots the executor creates, tags and deletes are named dbops-*: its IAM policy reaches no others (spec 11).
SNAPSHOT_PREFIX = "dbops-"
MAX_ID = 63
MAX_SNAPSHOT_ID = 255
MAX_CLUSTER_SNAPSHOT_ID = 63
AUTOMATED_PREFIX = "rds:"
KINDS = ("instance", "cluster")
# type -> (required keys, optional keys)
PARAMS = {
    "modify_tags": ({"before", "after"}, set()),
    "create_snapshot": ({"snapshot_identifier", "snapshot_kind"}, set()),
    "delete_snapshot": ({"snapshot_identifier"}, {"snapshot_kind"}),
    "restore_test": ({"source_snapshot", "temporary_identifier", "instance_class"}, set()),
    "modify_instance_class": ({"from_class", "to_class"}, {"cluster_identifier"}),
    "reboot_instance": ({"force_failover"}, set()),
}
INSTANCE_ONLY = {"modify_instance_class": "a resize targets an instance", "reboot_instance": "a restart targets an instance"}


class InvalidRequest(Exception):
    def __init__(self, field: str, message: str):
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


def _identifier(value, field: str, max_len: int = MAX_ID) -> None:
    if (not isinstance(value, str) or len(value) > max_len or not RDS_ID.fullmatch(value) or "--" in value
            or value.endswith("-")):
        raise InvalidRequest(field, f"not a valid RDS identifier (letters, digits, single hyphens; starts with a "
                                    f"letter; at most {max_len} characters)")


def _class(value, field: str) -> None:
    if not isinstance(value, str) or not INSTANCE_CLASS.fullmatch(value):
        raise InvalidRequest(field, "not a valid instance class (db.<family>.<size>)")


def reboot_label(force_failover: bool) -> str:
    """The reboot diff's after value: what the approver approves (spec: reboot-instance design)."""
    return "restart with failover" if force_failover else "restart"


def restore_identifier(source: str, stamp: str) -> str:
    suffix = f"-{stamp}"
    room = MAX_ID - len(RESTORE_PREFIX) - len(suffix)
    return f"{RESTORE_PREFIX}{source[:room].rstrip('-')}{suffix}"


def snapshot_name(source: str, stamp: str, kind: str) -> str:
    """`dbops-<source>-<stamp>`, the source truncated so a cluster snapshot fits AWS's 63 characters."""
    suffix = f"-{stamp}"
    limit = MAX_CLUSTER_SNAPSHOT_ID if kind == "cluster" else MAX_SNAPSHOT_ID
    room = limit - len(SNAPSHOT_PREFIX) - len(suffix)
    return f"{SNAPSHOT_PREFIX}{source[:room].rstrip('-')}{suffix}"


CREATED_BY = ("dbops:created-by", "executor")
# Tags the executor puts on what it creates: a tag change may carry them unchanged but never set or remove them.
RESERVED_TAG_KEYS = ("dbops:cr", CREATED_BY[0], "dbops:restore-test")


def reserved_tag_message(key: str) -> str:
    return f"the tag {key} is reserved for DB Ops and can't be changed"


def restorable_source(name: str, tags: dict[str, str], scope_tag_key: str, scope_tag_value: str) -> bool:
    """Whether the executor's IAM policy lets it restore from snapshot `name` (spec 11): the snapshot itself carries
    the scope tag, or it is one of the executor's own (dbops-* and dbops:created-by=executor). IAM sees only the
    snapshot's tags, never its source database's."""
    if tags.get(scope_tag_key) == scope_tag_value:
        return True
    return name.startswith(SNAPSHOT_PREFIX) and tags.get(CREATED_BY[0]) == CREATED_BY[1]


def restore_source_guidance(scope_tag_key: str, scope_tag_value: str) -> str:
    return (f"Turn on CopyTagsToSnapshot on the database so its snapshots carry {scope_tag_key}={scope_tag_value}, "
            f"or tag the snapshot {scope_tag_key}={scope_tag_value} in AWS.")


def unrestorable_source_message(name: str, scope_tag_key: str, scope_tag_value: str) -> str:
    return (f"DB Ops can't restore from snapshot {name}: it doesn't carry {scope_tag_key}={scope_tag_value} and "
            f"wasn't taken by DB Ops. {restore_source_guidance(scope_tag_key, scope_tag_value)}")


def _source_snapshot(value, field: str) -> None:
    name = value[len(AUTOMATED_PREFIX):] if isinstance(value, str) and value.startswith(AUTOMATED_PREFIX) else value
    _identifier(name, field, MAX_SNAPSHOT_ID)


def _tag_map(value, field: str, scope_tag_key: str) -> dict:
    if not isinstance(value, dict):
        raise InvalidRequest(field, "must be an object of tag keys to values")
    for k, v in value.items():
        where = f"{field}.{k}"
        if not isinstance(k, str) or not 1 <= len(k) <= 128:
            raise InvalidRequest(where, "tag key must be 1-128 characters")
        if not isinstance(v, str) or len(v) > 256:
            raise InvalidRequest(where, "tag value must be a string of at most 256 characters")
    return value


def _walk_scope(value, path: str, scope_tag_key: str) -> None:
    """Defence in depth: no key or string anywhere in params may name the scope tag."""
    names = (scope_tag_key, f"tag:{scope_tag_key}")
    if isinstance(value, dict):
        for k, v in value.items():
            if k in names:
                raise InvalidRequest(f"{path}.{k}", f"the scope tag {scope_tag_key} can't be changed")
            _walk_scope(v, f"{path}.{k}", scope_tag_key)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _walk_scope(v, f"{path}[{i}]", scope_tag_key)
    elif isinstance(value, str) and value in names:
        raise InvalidRequest(path, f"the scope tag {scope_tag_key} can't be changed")


def _params(cr: dict, scope_tag_key: str) -> None:
    params = cr.get("params")
    if not isinstance(params, dict):
        raise InvalidRequest("params", "must be an object")
    change_type = cr["change_type"]
    required, optional = PARAMS[change_type]
    for key in sorted(required):
        if key not in params:
            raise InvalidRequest(f"params.{key}", "missing")
    for key in params:
        if key not in required | optional:
            raise InvalidRequest(f"params.{key}", "unknown parameter")
    if change_type == "modify_tags":
        before = _tag_map(params["before"], "params.before", scope_tag_key)
        after = _tag_map(params["after"], "params.after", scope_tag_key)
        # the scope tag may be present, but never changed
        if before.get(scope_tag_key) != after.get(scope_tag_key):
            raise InvalidRequest(f"params.after.{scope_tag_key}",
                                 f"the scope tag {scope_tag_key} can't be changed")
        for key in RESERVED_TAG_KEYS:
            if before.get(key) != after.get(key):
                raise InvalidRequest(f"params.after.{key}", reserved_tag_message(key))
        return
    if change_type in INSTANCE_ONLY and cr["database"]["kind"] != "instance":
        raise InvalidRequest("database.kind", INSTANCE_ONLY[change_type])
    if change_type == "reboot_instance":
        if not isinstance(params["force_failover"], bool):
            raise InvalidRequest("params.force_failover", "must be true or false")
        return
    _walk_scope(params, "params", scope_tag_key)
    if "snapshot_identifier" in params:
        _identifier(params["snapshot_identifier"], "params.snapshot_identifier", MAX_SNAPSHOT_ID)
        if not params["snapshot_identifier"].startswith(SNAPSHOT_PREFIX):
            raise InvalidRequest("params.snapshot_identifier", f"must start with {SNAPSHOT_PREFIX}")
    if "snapshot_kind" in params and params["snapshot_kind"] not in KINDS:
        raise InvalidRequest("params.snapshot_kind", "must be instance or cluster")
    if "snapshot_kind" in params and params["snapshot_kind"] != cr["database"]["kind"]:
        raise InvalidRequest("params.snapshot_kind", "must match database.kind")
    if "snapshot_identifier" in params and cr["database"]["kind"] == "cluster":
        _identifier(params["snapshot_identifier"], "params.snapshot_identifier", MAX_CLUSTER_SNAPSHOT_ID)
    if "cluster_identifier" in params:
        _identifier(params["cluster_identifier"], "params.cluster_identifier")
    if change_type == "restore_test":
        _source_snapshot(params["source_snapshot"], "params.source_snapshot")
        temp = params["temporary_identifier"]
        _identifier(temp, "params.temporary_identifier")
        if not temp.startswith(RESTORE_PREFIX):
            raise InvalidRequest("params.temporary_identifier", f"must start with {RESTORE_PREFIX}")
        _class(params["instance_class"], "params.instance_class")
    if change_type == "modify_instance_class":
        _class(params["from_class"], "params.from_class")
        _class(params["to_class"], "params.to_class")


def _diff(cr: dict, scope_tag_key: str) -> None:
    diff = cr.get("diff")
    if not isinstance(diff, list):
        raise InvalidRequest("diff", "must be a list")
    if cr["change_type"] == "modify_tags" and not diff:
        raise InvalidRequest("diff", "a tag change needs at least one entry")
    scope_field = f"tag:{scope_tag_key}"
    for i, entry in enumerate(diff):
        if not isinstance(entry, dict):
            raise InvalidRequest(f"diff[{i}]", "must be an object")
        field = entry.get("field")
        where = f"diff[{i}].field"
        if not isinstance(field, str) or not field:
            raise InvalidRequest(where, "missing")
        if field == scope_field:
            raise InvalidRequest(where, f"the scope tag {scope_tag_key} can't be changed")
        if field.removeprefix("tag:") in RESERVED_TAG_KEYS and field.startswith("tag:"):
            raise InvalidRequest(where, reserved_tag_message(field.removeprefix("tag:")))
        if cr["change_type"] == "modify_tags" and not field.startswith("tag:"):
            raise InvalidRequest(where, "tag changes may only touch tag:<key> fields")
        if field.startswith("tag:"):
            if not 1 <= len(field) - 4 <= 128:
                raise InvalidRequest(where, "tag key must be 1-128 characters")
            for side in ("before", "after"):
                value = entry.get(side)
                if value is not None and (not isinstance(value, str) or len(value) > 256):
                    raise InvalidRequest(f"diff[{i}].{side}", "tag value must be at most 256 characters")


def _order(entries: list) -> list:
    return sorted(entries, key=lambda e: json.dumps(e, sort_keys=True, default=str))


COST_FIELD = "estimated_cost_per_hour"


def _expected_diff(cr: dict) -> list[dict]:
    """The diff agent-api builds from params (proposals.py, rollback.py); the cost estimate is checked apart."""
    params = cr["params"]
    match cr["change_type"]:
        case "modify_tags":
            before, after = params["before"], params["after"]
            return [{"field": f"tag:{k}", "before": before.get(k), "after": after.get(k)}
                    for k in set(before) | set(after) if before.get(k) != after.get(k)]
        case "modify_instance_class":
            return [{"field": "instance_class", "before": params["from_class"], "after": params["to_class"]}]
        case "reboot_instance":
            return [{"field": "reboot", "before": None, "after": reboot_label(params["force_failover"])}]
        case "create_snapshot":
            return [{"field": "snapshot", "before": None, "after": params["snapshot_identifier"]}]
        case "delete_snapshot":
            return [{"field": "snapshot", "before": params["snapshot_identifier"], "after": None}]
        case "restore_test":
            temp = params["temporary_identifier"]
            entries = [{"field": "temporary_cluster", "before": None, "after": temp}] \
                if cr["database"]["kind"] == "cluster" else []
            return entries + [{"field": "temporary_instance", "before": None, "after": temp},
                              {"field": "instance_class", "before": None, "after": params["instance_class"]},
                              {"field": "source_snapshot", "before": None, "after": params["source_snapshot"]}]
    raise ValueError(cr["change_type"])


def _diff_matches_params(cr: dict) -> None:
    """The approver approves the diff but the executor applies params, so they must say the same thing."""
    diff = list(cr["diff"])
    if cr["change_type"] == "restore_test":  # the cost estimate is informational: any value, but exactly one
        costs = [e for e in diff if e["field"] == COST_FIELD]
        if len(costs) != 1 or set(costs[0]) - {"field", "before", "after"} or costs[0].get("before") is not None:
            raise InvalidRequest("diff", f"a restore test needs one {COST_FIELD} entry (before null)")
        diff = [e for e in diff if e["field"] != COST_FIELD]
    if _order(diff) != _order(_expected_diff(cr)):
        what = "the tag change in params (before/after)" if cr["change_type"] == "modify_tags" else "params"
        raise InvalidRequest("diff", f"doesn't match {what}")


def validate_cr(cr: dict, *, regions: tuple[str, ...], scope_tag_key: str) -> None:
    if not isinstance(cr, dict):
        raise InvalidRequest("change_request", "must be an object")
    change_type = cr.get("change_type")
    if not isinstance(change_type, str) or change_type not in RISK_TIER:
        raise InvalidRequest("change_type", f"unknown change type {change_type!r}")
    if cr.get("risk_tier") != RISK_TIER[change_type]:
        raise InvalidRequest("risk_tier", f"{change_type} is {RISK_TIER[change_type]}, not {cr.get('risk_tier')!r}")
    database = cr.get("database")
    if not isinstance(database, dict):
        raise InvalidRequest("database", "must be an object")
    _identifier(database.get("identifier"), "database.identifier")
    if not isinstance(database.get("kind"), str) or database["kind"] not in KINDS:
        raise InvalidRequest("database.kind", "must be instance or cluster")
    if database.get("region") not in regions:
        raise InvalidRequest("database.region", f"region {database.get('region')!r} is not allowed")
    _params(cr, scope_tag_key)
    _diff(cr, scope_tag_key)
    _diff_matches_params(cr)

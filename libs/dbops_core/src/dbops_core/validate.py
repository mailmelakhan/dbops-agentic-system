"""Shape validation of CR contents (spec 7.6): the executor does not trust what agent-api wrote."""

import re

from dbops_core.crs import RISK_TIER

RDS_ID = re.compile(r"^[a-zA-Z][a-zA-Z0-9-]{0,62}$")
INSTANCE_CLASS = re.compile(r"^db\.[a-z0-9]+\.[a-z0-9]+$")
RESTORE_PREFIX = "restoretest-"
MAX_ID = 63


class InvalidRequest(Exception):
    def __init__(self, field: str, message: str):
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


def _identifier(value, field: str) -> None:
    if (not isinstance(value, str) or not RDS_ID.match(value) or "--" in value or value.endswith("-")):
        raise InvalidRequest(field, "not a valid RDS identifier (letters, digits, single hyphens; "
                                    "starts with a letter; at most 63 characters)")


def _class(value, field: str) -> None:
    if not isinstance(value, str) or not INSTANCE_CLASS.match(value):
        raise InvalidRequest(field, "not a valid instance class (db.<family>.<size>)")


def restore_identifier(source: str, stamp: str) -> str:
    suffix = f"-{stamp}"
    room = MAX_ID - len(RESTORE_PREFIX) - len(suffix)
    return f"{RESTORE_PREFIX}{source[:room].rstrip('-')}{suffix}"


def _params(cr: dict) -> None:
    params = cr["params"]
    match cr["change_type"]:
        case "create_snapshot" | "delete_snapshot":
            _identifier(params.get("snapshot_identifier"), "params.snapshot_identifier")
        case "restore_test":
            source = params.get("source_snapshot")
            if not isinstance(source, str) or not source or len(source) > 255:
                raise InvalidRequest("params.source_snapshot", "missing or too long")
            temp = params.get("temporary_identifier")
            _identifier(temp, "params.temporary_identifier")
            if not temp.startswith(RESTORE_PREFIX):
                raise InvalidRequest("params.temporary_identifier", f"must start with {RESTORE_PREFIX}")
            _class(params.get("instance_class"), "params.instance_class")
        case "modify_instance_class":
            _class(params.get("from_class"), "params.from_class")
            _class(params.get("to_class"), "params.to_class")


def _diff(cr: dict, scope_tag_key: str) -> None:
    scope_field = f"tag:{scope_tag_key}"
    for i, entry in enumerate(cr["diff"]):
        field = entry.get("field")
        where = f"diff[{i}].field"
        if not isinstance(field, str) or not field:
            raise InvalidRequest(where, "missing")
        if field == scope_field:
            raise InvalidRequest(where, f"the scope tag {scope_tag_key} can't be changed")
        if field.startswith("tag:"):
            key = field[4:]
            if not 1 <= len(key) <= 128:
                raise InvalidRequest(where, "tag key must be 1-128 characters")
            for side in ("before", "after"):
                value = entry.get(side)
                if value is not None and (not isinstance(value, str) or len(value) > 256):
                    raise InvalidRequest(f"diff[{i}].{side}", "tag value must be at most 256 characters")


def _touches_scope_tag(params: dict, scope_tag_key: str) -> str | None:
    for key, value in params.items():
        if key in (scope_tag_key, f"tag:{scope_tag_key}") or value in (scope_tag_key, f"tag:{scope_tag_key}"):
            return f"params.{key}"
        if isinstance(value, dict) and scope_tag_key in value:
            return f"params.{key}.{scope_tag_key}"
    return None


def validate_cr(cr: dict, *, regions: tuple[str, ...], scope_tag_key: str) -> None:
    change_type = cr.get("change_type")
    if change_type not in RISK_TIER:
        raise InvalidRequest("change_type", f"unknown change type {change_type!r}")
    if cr.get("risk_tier") != RISK_TIER[change_type]:
        raise InvalidRequest("risk_tier", f"{change_type} is {RISK_TIER[change_type]}, not {cr.get('risk_tier')!r}")
    database = cr.get("database") or {}
    _identifier(database.get("identifier"), "database.identifier")
    if database.get("region") not in regions:
        raise InvalidRequest("database.region", f"region {database.get('region')!r} is not allowed")
    _params(cr)
    _diff(cr, scope_tag_key)
    hit = _touches_scope_tag(cr["params"], scope_tag_key)
    if hit:
        raise InvalidRequest(hit, f"the scope tag {scope_tag_key} can't be changed")

"""Change-request repository. Callers own the transaction; internal keys are lock_key, version, updated_at."""

from datetime import datetime

import sqlalchemy as sa

from dbops_core.audit import utc, write_audit
from dbops_core.db import iso
from dbops_core.db import now as db_now
from dbops_core.identity import Role
from dbops_core.schema import change_requests as t
from dbops_core.schema import cr_number_seq

RISK_TIER = {
    "modify_tags": "LOW",
    "create_snapshot": "LOW",
    "delete_snapshot": "LOW",
    "restore_test": "MEDIUM",
    "modify_instance_class": "HIGH",
    "reboot_instance": "HIGH",
}
STEPS = {
    "modify_tags": ["applying", "done"],
    "create_snapshot": ["creating", "available"],
    "delete_snapshot": ["deleting", "deleted"],
    "restore_test": ["restoring", "available", "verified", "cleaned_up"],
    "modify_instance_class": ["pre_snapshot", "modifying", "available"],
    "reboot_instance": ["rebooting", "available"],
}
NEXT_WINDOW_STEPS = ["pre_snapshot", "scheduled", "applied"]
TERMINAL = {"succeeded", "failed", "rejected", "withdrawn", "cancelled"}
INTERNAL_KEYS = ("lock_key", "version", "updated_at")


class StaleCR(Exception):
    """The CR changed since it was read (optimistic version check failed)."""


def required_role(tier: str) -> Role:
    return Role.SAFE_WRITE if tier == "LOW" else Role.PRIVILEGED


def _next_number(conn: sa.Connection) -> int:
    if conn.dialect.name == "postgresql":
        return conn.execute(sa.select(cr_number_seq.next_value())).scalar_one()
    cur = conn.execute(sa.select(sa.func.max(sa.cast(sa.func.substr(t.c.id, 4), sa.Integer)))).scalar()
    return (cur or 0) + 1


def _to_dict(row) -> dict:
    cr = dict(row._mapping)
    cr["created_at"] = iso(cr["created_at"])
    cr["updated_at"] = iso(cr["updated_at"])
    return cr


def insert_pending(conn: sa.Connection, fields: dict, *, now: datetime, requested_via: str = "chat",
                   rollback_of: str | None = None) -> dict:
    cr_id = f"CR-{_next_number(conn):04d}"
    change_type = fields["change_type"]
    values = {
        "id": cr_id, "change_type": change_type, "risk_tier": RISK_TIER[change_type],
        "database": fields["database"], "requested_by": fields["requested_by"], "requested_via": requested_via,
        "conversation_id": fields.get("conversation_id"), "created_at": utc(now), "summary": fields["summary"],
        "params": fields["params"], "diff": fields["diff"], "impact": fields["impact"],
        "rollback_plan": fields["rollback_plan"], "maintenance_window": fields["maintenance_window"],
        "status": "pending", "approval": None,
        "progress": [{"step": s, "state": "pending", "at": None} for s in STEPS[change_type]],
        "result": None, "rollback_of": rollback_of, "status_reason": None, "lock_key": None,
        "updated_at": utc(now), "version": 1,
    }
    conn.execute(sa.insert(t).values(**values))
    write_audit(conn, ts=now, user=fields["requested_by"], action="change.proposed",
                database=fields["database"]["identifier"], change_request_id=cr_id, detail=fields["summary"])
    return public_cr(get_cr(conn, cr_id))


def get_cr(conn: sa.Connection, cr_id: str, *, for_update: bool = False) -> dict | None:
    q = sa.select(t).where(t.c.id == cr_id)
    if for_update:
        q = q.with_for_update()
    row = conn.execute(q).first()
    return _to_dict(row) if row else None


def public_cr(cr: dict) -> dict:
    return {k: v for k, v in cr.items() if k not in INTERNAL_KEYS}


def list_crs(conn: sa.Connection, *, status: str | None = None, database: str | None = None) -> list[dict]:
    q = sa.select(t)
    if status is not None:
        q = q.where(t.c.status == status)
    if database is not None:
        q = q.where(t.c.database["identifier"].as_string() == database)
    rows = conn.execute(q.order_by(t.c.created_at.desc(), t.c.id.desc()))
    return [public_cr(_to_dict(r)) for r in rows]


def update_cr(conn: sa.Connection, cr_id: str, values: dict, *, expect_version: int) -> dict:
    res = conn.execute(sa.update(t).where(t.c.id == cr_id, t.c.version == expect_version).values(
        **values, version=expect_version + 1, updated_at=db_now()))
    if res.rowcount != 1:
        raise StaleCR(f"{cr_id} is no longer at version {expect_version}")
    return get_cr(conn, cr_id)

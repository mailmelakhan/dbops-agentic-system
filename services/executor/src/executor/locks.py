"""One change at a time per database (spec 7.5).

A CR's lock_key is `region/kind/identifier` of its database; an Aurora member instance uses its cluster's key.
Scheduled resizes hold `sched/<key>` instead, so tag changes and snapshots may still run meanwhile. The unique
index on change_requests.lock_key enforces one holder per key; a resize also checks both keys, under an advisory
lock on the base key, because the two keys don't collide in the index.
"""

import sqlalchemy as sa
from dbops_core.crs import TERMINAL
from dbops_core.schema import change_requests as t

SCHED = "sched/"
_FROM_PARAMS = object()


def base_key(cr: dict, cluster=_FROM_PARAMS) -> str:
    """`region/kind/identifier`, lower-cased (RDS identifiers are case-insensitive).

    `cluster` is the live cluster of an instance (None when standalone); it overrides
    `params.cluster_identifier`, which comes from the CR and is not trusted at approve."""
    db = cr["database"]
    region = db["region"].lower()
    if cluster is _FROM_PARAMS:
        cluster = (cr.get("params") or {}).get("cluster_identifier")
    if db["kind"] == "instance" and cluster:
        return f"{region}/cluster/{cluster.lower()}"
    return f"{region}/{db['kind']}/{db['identifier'].lower()}"


def lock_key_for(cr: dict, mode: str, cluster=_FROM_PARAMS) -> str | None:
    if cr["change_type"] == "restore_test":
        return None  # reads a snapshot and creates separate resources
    base = base_key(cr, cluster)
    if cr["change_type"] == "modify_instance_class" and mode == "next_window":
        return SCHED + base
    return base


def serialize_approvals(conn: sa.Connection, base: str) -> None:
    """Serialise lock decisions for one database until the transaction ends (sqlite's write lock already does)."""
    if conn.dialect.name == "postgresql":
        conn.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext(:base))"), {"base": base})


def holder(conn: sa.Connection, *keys: str) -> str | None:
    """The id of a CR holding any of `keys`, whatever its status (the unique index ignores status)."""
    return conn.execute(sa.select(t.c.id).where(t.c.lock_key.in_(keys)).order_by(t.c.id).limit(1)).scalar()


def resize_blocker(conn: sa.Connection, base: str) -> str | None:
    """The non-terminal CR holding `base` or `sched/base`, if any."""
    return conn.execute(sa.select(t.c.id).where(t.c.lock_key.in_([base, SCHED + base]),
                                                t.c.status.not_in(sorted(TERMINAL)))
                        .order_by(t.c.id).limit(1)).scalar()


def resize_blocked(conn: sa.Connection, base: str) -> bool:
    return resize_blocker(conn, base) is not None

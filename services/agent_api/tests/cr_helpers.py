"""Shared builders for the CR tests."""

from datetime import UTC, datetime

import httpx
from dbops_core import crs

TOKEN = "test-token"
NOW = datetime(2026, 11, 20, 10, 5, 30, tzinfo=UTC)  # a Friday
NO_WINDOW = {"required": False, "window": None, "inside_now": None, "next_start": None}


def db(identifier="pg-1", kind="instance", engine="postgres"):
    return {"identifier": identifier, "kind": kind, "engine": engine, "region": "us-east-1"}


def tags_fields(**over):
    fields = {
        "change_type": "modify_tags", "database": db(), "requested_by": "geeta", "summary": "Change tags on pg-1",
        "params": {"before": {"env": "dev"}, "after": {"env": "prod"}},
        "diff": [{"field": "tag:env", "before": "dev", "after": "prod"}], "impact": "No downtime; tags only",
        "rollback_plan": ["Re-apply the previous tag set"], "maintenance_window": dict(NO_WINDOW),
    }
    return {**fields, **over}


def snapshot_fields(kind="instance", ident="pg-1", **over):
    name = f"dbops-{ident}-202611201005"
    fields = tags_fields(change_type="create_snapshot", database=db(ident, kind), summary=f"Snapshot {ident}",
                         params={"snapshot_identifier": name, "snapshot_kind": kind},
                         diff=[{"field": "snapshot", "before": None, "after": name}],
                         rollback_plan=[f"Delete snapshot {name}"])
    return {**fields, **over}


def reboot_fields(force_failover=False, **over):
    fields = tags_fields(
        change_type="reboot_instance", summary="Restart pg-1", params={"force_failover": force_failover},
        diff=[{"field": "reboot", "before": None,
               "after": "restart with failover" if force_failover else "restart"}],
        impact="~1–5 min downtime while it restarts", rollback_plan=["None: a restart can't be undone"],
        maintenance_window={"required": True, "window": "mon:01:00-mon:01:30", "inside_now": False,
                            "next_start": "2026-11-23T01:00:00Z"})
    return {**fields, **over}


def resize_fields(**over):
    fields = tags_fields(
        change_type="modify_instance_class", summary="Resize pg-1 from db.t3.micro to db.t3.small",
        params={"from_class": "db.t3.micro", "to_class": "db.t3.small"},
        diff=[{"field": "instance_class", "before": "db.t3.micro", "after": "db.t3.small"}],
        impact="~5–10 min downtime (Multi-AZ failover)",
        maintenance_window={"required": True, "window": "mon:01:00-mon:01:30", "inside_now": False,
                            "next_start": "2026-11-23T01:00:00Z"})
    return {**fields, **over}


def restore_diff(params: dict, kind: str = "instance", cost: str = "cost estimate unavailable") -> list[dict]:
    """The diff agent-api's proposer builds for a restore test (validate_cr checks it against params)."""
    temp = params["temporary_identifier"]
    diff = [{"field": "temporary_cluster", "before": None, "after": temp}] if kind == "cluster" else []
    return diff + [{"field": "temporary_instance", "before": None, "after": temp},
                   {"field": "instance_class", "before": None, "after": params["instance_class"]},
                   {"field": "source_snapshot", "before": None, "after": params["source_snapshot"]},
                   {"field": "estimated_cost_per_hour", "before": None, "after": cost}]


def restore_fields(**over):
    fields = tags_fields(change_type="restore_test", summary="Restore-test pg-1",
                         params={"source_snapshot": "s1", "temporary_identifier": "restoretest-pg-1-202611201005",
                                 "instance_class": "db.t4g.micro"},
                         rollback_plan=["Delete the temporary instance"])
    fields = {**fields, **over}
    if "diff" not in over:
        fields["diff"] = restore_diff(fields["params"], fields["database"]["kind"])
    return fields


def add_cr(engine, fields, *, status="pending", **kwargs) -> dict:
    """Insert a CR (and optionally force its status, as the executor would)."""
    with engine.begin() as conn:
        cr = crs.insert_pending(conn, fields, now=NOW, **kwargs)
        if status != "pending":
            crs.update_cr(conn, cr["id"], {"status": status}, expect_version=1)
            cr = crs.public_cr(crs.get_cr(conn, cr["id"]))
    return cr


class Unreachable(httpx.BaseTransport):
    """health-analytics is down."""

    def handle_request(self, request):
        raise httpx.ConnectError("refused", request=request)

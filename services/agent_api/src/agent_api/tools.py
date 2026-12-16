"""Our own Strands tools: list_managed_databases, get_database_health, get_time_range and the role-gated propose
tools (design §7.2)."""

import json
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from dbops_core.errors import ApiProblem
from dbops_core.identity import Caller, Role
from dbops_core.scope import TABLES_UNAVAILABLE, ScopeResolver, ScopeUnavailable
from strands import tool

from agent_api.clock import time_range, utc_now
from agent_api.health_client import HealthClient, HealthUnavailable
from agent_api.proposals import ProposalError, Proposer

log = logging.getLogger(__name__)
PENDING_NOTE = "Needs approval on the Approvals page"
TABLE_HEALTH_NOT_YET = ("Health scores for DynamoDB tables aren't available yet. Use describe-table and "
                        "AWS/DynamoDB CloudWatch metrics instead.")
TABLE_CHANGES_NOT_YET = "Changes to DynamoDB tables aren't supported yet."


def _error(message: str) -> dict:
    return {"status": "error", "content": [{"text": json.dumps({"error": message})}]}


def build_tools(caller: Caller, conversation_id: str, scope: ScopeResolver, proposer: Proposer,
                emit: Callable[[dict], None], health: HealthClient,
                clock: Callable[[], datetime] = utc_now) -> list:
    def propose(identifier: str, change: Callable[[], dict]) -> dict:
        try:
            managed = scope.current()
            if managed.get(identifier) is None and managed.table(identifier) is not None:
                return _error(TABLE_CHANGES_NOT_YET)  # an RDS database of the same name wins
            cr = change()
        except (ProposalError, ScopeUnavailable) as exc:
            return _error(str(exc))
        except ApiProblem as exc:
            return _error(exc.message)
        emit({"type": "change_proposed", "change_request_id": cr["id"], "change_type": cr["change_type"],
              "risk_tier": cr["risk_tier"]})
        return {"change_request_id": cr["id"], "status": "pending", "note": PENDING_NOTE}

    @tool
    def list_managed_databases() -> Any:
        """List the managed databases (the only ones you can see): RDS instances and clusters with kind, engine,
        class, region, status, the Aurora cluster an instance belongs to and a cluster's member instances; and
        DynamoDB tables (kind "table") with region, status, billing mode, approximate size and item count."""
        try:
            managed = scope.current()
        except ScopeUnavailable as exc:
            return _error(str(exc))
        rows: list[dict] = [
            {"identifier": db.identifier, "kind": db.kind, "engine": db.engine,
             "instance_class": db.instance_class, "region": db.region, "status": db.status,
             "cluster": db.cluster,
             "members": [{"identifier": m, "role": "writer" if w else "reader"} for m, w in db.members]}
            for db in managed.all()]
        rows += [{"identifier": t.identifier, "kind": "table", "engine": "dynamodb", "region": t.region,
                  "status": t.status, "billing_mode": t.billing_mode, "size_bytes": t.size_bytes,
                  "item_count": t.item_count} for t in managed.tables()]
        if managed.tables_unavailable:
            rows.append({"tables_unavailable": TABLES_UNAVAILABLE})
        return rows

    @tool
    def get_database_health(identifier: str) -> Any:
        """Health of one managed database from health-analytics: score, alarms, storage forecast, backups,
        slow statements and session counts, and ranked recommendations. Use it for "why is X red" or "what should I do about X". An Aurora
        instance answers with its cluster's health when the cluster is managed.

        Args:
            identifier: The database (instance or cluster) identifier.
        """
        try:
            managed = scope.current()
        except ScopeUnavailable as exc:
            return _error(str(exc))
        db = managed.get(identifier)
        if db is None:
            if managed.table(identifier) is not None:
                return _error(TABLE_HEALTH_NOT_YET)
            return _error(f"{identifier} is not in scope")
        cluster_managed = db.cluster is not None and managed.contains(db.cluster, db.region, "cluster")
        try:
            return health.database_health(caller, db, cluster_managed=cluster_managed)
        except HealthUnavailable as exc:
            return _error(str(exc))

    @tool
    def get_time_range(lookback_hours: float) -> Any:
        """The current UTC time and an absolute window ending now, for questions like "the past 3 days" or
        "the last 6 hours". Returns now, start_time and end_time (ISO-8601 UTC, ready for --start-time and
        --end-time) and period (seconds, ready for --period on cloudwatch get-metric-statistics). Call it before
        any command that takes a time range; never guess dates.

        Args:
            lookback_hours: How far back the window starts, in hours (for example 72 for the past 3 days).
        """
        try:
            return time_range(lookback_hours, clock())
        except ValueError as exc:
            return _error(str(exc))

    @tool
    def propose_modify_tags(identifier: str, add: dict[str, str] | None = None,
                            remove: list[str] | None = None) -> dict:
        """Propose adding, changing or removing tags on a database. Creates a pending change request.

        Args:
            identifier: The database (instance or cluster) identifier.
            add: Tags to add or change, as {key: value}.
            remove: Tag keys to remove.
        """
        return propose(identifier, lambda: proposer.modify_tags(caller, conversation_id, identifier, add or {}, remove or []))

    @tool
    def propose_create_snapshot(identifier: str) -> dict:
        """Propose a manual snapshot of a database (a cluster snapshot for an Aurora cluster).

        Args:
            identifier: The database (instance or cluster) identifier.
        """
        return propose(identifier, lambda: proposer.create_snapshot(caller, conversation_id, identifier))

    @tool
    def propose_restore_test(identifier: str, snapshot_id: str | None = None) -> dict:
        """Propose a restore test: restore a temporary copy from a snapshot to prove backups work.

        Args:
            identifier: The database (instance or cluster) identifier.
            snapshot_id: The snapshot to restore from; the latest available one if omitted.
        """
        return propose(identifier, lambda: proposer.restore_test(caller, conversation_id, identifier, snapshot_id))

    @tool
    def propose_modify_instance_class(identifier: str, to_class: str) -> dict:
        """Propose resizing one DB instance to another instance class. For an Aurora cluster, name one member.

        Args:
            identifier: The DB instance identifier.
            to_class: The target instance class, for example db.r6g.xlarge.
        """
        return propose(identifier, lambda: proposer.modify_instance_class(caller, conversation_id, identifier, to_class))

    @tool
    def propose_reboot_instance(identifier: str, force_failover: bool = False) -> dict:
        """Propose restarting (rebooting) one DB instance. For an Aurora cluster, name one member. A restart applies
        parameter changes waiting for a reboot.

        Args:
            identifier: The DB instance identifier.
            force_failover: Restart by failing over to the standby (Multi-AZ, non-Aurora instances only).
        """
        return propose(identifier, lambda: proposer.reboot_instance(caller, conversation_id, identifier, force_failover))

    safe_write = [propose_modify_tags, propose_create_snapshot]
    by_role = {Role.READ: [], Role.SAFE_WRITE: safe_write,
               Role.PRIVILEGED: [*safe_write, propose_restore_test, propose_modify_instance_class,
                                 propose_reboot_instance]}
    return [list_managed_databases, get_database_health, get_time_range, *by_role[caller.role]]

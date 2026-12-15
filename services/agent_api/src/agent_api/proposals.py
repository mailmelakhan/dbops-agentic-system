"""Change proposals: build change-request bodies from real AWS values (design §6, §7.2)."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from dbops_core import crs
from dbops_core.identity import Caller
from dbops_core.scope import OutOfScope, ScopedDb, change_scope
from dbops_core.validate import (
    RESERVED_TAG_KEYS,
    InvalidRequest,
    reboot_label,
    restorable_source,
    restore_identifier,
    restore_source_guidance,
    snapshot_name,
    unrestorable_source_message,
    validate_cr,
)
from dbops_core.window import window_state as _window_state

log = logging.getLogger(__name__)
_PREFERRED_CLASSES = ("db.t4g.micro", "db.t4g.small", "db.t4g.medium", "db.t3.micro")
_TIER = {t: crs.RISK_TIER[t] for t in ("modify_tags", "create_snapshot", "restore_test", "modify_instance_class",
                                       "reboot_instance")}
NO_WINDOW = {"required": False, "window": None, "inside_now": None, "next_start": None}


class ProposalError(Exception):
    """A plain refusal returned to the model."""


required_role = crs.required_role


def _aws_read(what: str, fn: Callable[[], Any]) -> Any:
    """Run a boto3 read; AWS failures become a plain refusal (details are logged, not shown to the model)."""
    try:
        return fn()
    except (ClientError, BotoCoreError):
        log.warning("AWS read failed: %s", what, exc_info=True)
        raise ProposalError(f"Couldn't read {what} from AWS") from None


def window_state(window: str, now: datetime) -> tuple[bool, str]:
    """(inside_now, next_start ISO) for a UTC maintenance window; a bad spec is a plain refusal."""
    try:
        return _window_state(window, now)
    except ValueError as exc:
        raise ProposalError(str(exc)) from exc


class Proposer:
    def __init__(self, scope, rds_client_factory: Callable[[str], Any], engine, prices: dict, *,
                 regions: tuple[str, ...] = ("us-east-1",), scope_tag_key: str = "dbops:managed",
                 scope_tag_value: str = "true", clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self._scope = scope
        self._factory = rds_client_factory
        self._engine = engine
        self._prices = prices
        self._regions = tuple(regions)
        self._tag_key = scope_tag_key
        self._tag_value = scope_tag_value
        self._clock = clock

    # ---- shared helpers
    def _check_role(self, caller: Caller, change_type: str) -> None:
        if caller.role.rank < required_role(_TIER[change_type]).rank:
            raise ProposalError(f"Your role ({caller.role.value}) can't propose {change_type}")

    def _resolve(self, identifier: str, *, instance_only: bool = False) -> ScopedDb:
        scope = self._scope.current()
        inst = scope.get(identifier, kind="instance")
        clus = None if instance_only else scope.get(identifier, kind="cluster")
        if instance_only and inst is None:
            clus = scope.get(identifier, kind="cluster")
            if clus is not None:
                return clus
        if inst and clus:
            raise ProposalError(f"{identifier} is both an instance and a cluster; say which")
        db = inst or clus
        if db is None:
            raise ProposalError("unknown database")
        try:
            return change_scope(scope, db.identifier, db.region, db.kind, self._tag_key, self._tag_value)
        except OutOfScope as exc:
            # The same message the executor gives, but chat has no Approve button to press again.
            raise ProposalError(exc.message.removesuffix("then approve again.") + "then ask again.") from exc

    def _stamp(self) -> str:
        return self._clock().astimezone(UTC).strftime("%Y%m%d%H%M")

    def _submit(self, caller: Caller, conversation_id: str | None, change_type: str, db: ScopedDb, *,
                summary: str, params: dict, diff: list[dict], impact: str, rollback: list[str],
                window: dict | None = None) -> dict:
        fields = {
            "change_type": change_type,
            "database": {"identifier": db.identifier, "kind": db.kind, "engine": db.engine,
                         "region": db.region},
            "requested_by": caller.username, "summary": summary, "params": params, "diff": diff,
            "impact": impact, "rollback_plan": rollback, "maintenance_window": window or dict(NO_WINDOW),
            "conversation_id": conversation_id or None,
        }
        try:
            validate_cr({**fields, "risk_tier": crs.RISK_TIER[change_type]}, regions=self._regions,
                        scope_tag_key=self._tag_key)
        except InvalidRequest as exc:
            raise ProposalError(f"This change can't be proposed ({exc})") from exc
        with self._engine.begin() as conn:
            return crs.insert_pending(conn, fields, now=self._clock())

    # ---- tags
    def modify_tags(self, caller: Caller, conversation_id: str | None, identifier: str,
                    add: dict[str, str], remove: list[str]) -> dict:
        self._check_role(caller, "modify_tags")
        if self._tag_key in add or self._tag_key in remove:
            raise ProposalError(f"DB Ops can't change the {self._tag_key} tag")
        for key in RESERVED_TAG_KEYS:
            if key in add or key in remove:
                raise ProposalError(f"DB Ops can't change the {key} tag: it's reserved for DB Ops")
        db = self._resolve(identifier)
        rds = self._factory(db.region)
        tags = _aws_read(f"tags for {db.identifier}",
                         lambda: rds.list_tags_for_resource(ResourceName=db.arn))
        current = {t["Key"]: t["Value"] for t in tags.get("TagList", [])}
        after = {k: v for k, v in current.items() if k not in remove}
        after.update(add)
        diff = [{"field": f"tag:{k}", "before": current.get(k), "after": after.get(k)}
                for k in sorted(set(current) | set(after)) if current.get(k) != after.get(k)]
        if not diff:
            raise ProposalError(f"{db.identifier} already has those tags; nothing to change")
        return self._submit(
            caller, conversation_id, "modify_tags", db,
            summary=f"Change tags on {db.identifier}", params={"before": current, "after": after},
            diff=diff, impact="No downtime; tags only", rollback=["Re-apply the previous tag set"])

    # ---- snapshot
    def create_snapshot(self, caller: Caller, conversation_id: str | None, identifier: str) -> dict:
        self._check_role(caller, "create_snapshot")
        db = self._resolve(identifier)
        if db.kind == "instance" and db.cluster:
            raise ProposalError(f"{db.identifier} is an instance of Aurora cluster {db.cluster}, and RDS can't "
                                f"snapshot a cluster member; snapshot the cluster {db.cluster} instead")
        # the executor's policy reaches only dbops-*; a cluster snapshot's name fits 63 characters
        name = snapshot_name(db.identifier, self._stamp(), db.kind)
        return self._submit(
            caller, conversation_id, "create_snapshot", db,
            summary=f"Snapshot {db.identifier} as {name}",
            params={"snapshot_identifier": name, "snapshot_kind": db.kind},
            diff=[{"field": "snapshot", "before": None, "after": name}],
            impact="No downtime; a brief I/O pause is possible on single-AZ instances",
            rollback=[f"Delete snapshot {name}"])

    # ---- restore test
    def restore_test(self, caller: Caller, conversation_id: str | None, identifier: str,
                     snapshot_id: str | None = None) -> dict:
        self._check_role(caller, "restore_test")
        db = self._resolve(identifier)
        rds = self._factory(db.region)
        snapshot = self._source_snapshot(rds, db, snapshot_id)
        cls = self._smallest_class(rds, db)
        temp = restore_identifier(db.identifier, self._stamp())
        diff: list[dict] = []
        if db.kind == "cluster":
            diff.append({"field": "temporary_cluster", "before": None, "after": temp})
        diff += [
            {"field": "temporary_instance", "before": None, "after": temp},
            {"field": "instance_class", "before": None, "after": cls},
            {"field": "source_snapshot", "before": None, "after": snapshot},
            {"field": "estimated_cost_per_hour", "before": None, "after": self._cost(db, cls)},
        ]
        return self._submit(
            caller, conversation_id, "restore_test", db,
            summary=f"Restore-test {db.identifier} from {snapshot}",
            params={"source_snapshot": snapshot, "temporary_identifier": temp, "instance_class": cls},
            diff=diff, impact="No impact on the source database; a temporary copy runs until deleted",
            rollback=[f"Delete the temporary {'cluster and instance' if db.kind == 'cluster' else 'instance'} {temp}"])

    def _source_snapshot(self, rds: Any, db: ScopedDb, snapshot_id: str | None) -> str:
        if db.kind == "cluster":
            op, key, id_key, filt = ("describe_db_cluster_snapshots", "DBClusterSnapshots",
                                     "DBClusterSnapshotIdentifier", "DBClusterIdentifier")
        else:
            op, key, id_key, filt = ("describe_db_snapshots", "DBSnapshots",
                                     "DBSnapshotIdentifier", "DBInstanceIdentifier")
        rows = _aws_read(f"snapshots for {db.identifier}", lambda: [
            r for page in rds.get_paginator(op).paginate(**{filt: db.identifier})
            for r in page.get(key, [])])
        rows = [r for r in rows if r.get("Status", "available") == "available"]

        def ok(r: dict) -> bool:  # what the executor's IAM policy can restore from (DescribeDB*Snapshots TagList)
            tags = {t["Key"]: t["Value"] for t in r.get("TagList") or []}
            return restorable_source(r[id_key], tags, self._tag_key, self._tag_value)

        if snapshot_id:
            row = next((r for r in rows if r[id_key] == snapshot_id), None)
            if row is None:
                raise ProposalError(f"{db.identifier} has no available snapshot {snapshot_id}")
            if not ok(row):
                raise ProposalError(unrestorable_source_message(snapshot_id, self._tag_key, self._tag_value))
            return snapshot_id
        if not rows:
            raise ProposalError(f"{db.identifier} has no snapshot to restore from")
        usable = [r for r in rows if ok(r)]
        if not usable:
            raise ProposalError(
                f"{db.identifier} has no snapshot DB Ops can restore from: none carries "
                f"{self._tag_key}={self._tag_value} or was taken by DB Ops. "
                f"{restore_source_guidance(self._tag_key, self._tag_value)}")
        return max(usable, key=lambda r: r["SnapshotCreateTime"])[id_key]

    def _smallest_class(self, rds: Any, db: ScopedDb) -> str:
        orderable = _aws_read(f"orderable instance classes for {db.identifier}", lambda: {
            o["DBInstanceClass"]
            for page in rds.get_paginator("describe_orderable_db_instance_options").paginate(Engine=db.engine)
            for o in page.get("OrderableDBInstanceOptions", [])})
        for cls in _PREFERRED_CLASSES:
            if cls in orderable:
                return cls
        raise ProposalError(f"No small instance class is orderable for {db.engine}")

    def _cost(self, db: ScopedDb, cls: str) -> str:
        price = self._prices.get(db.engine, {}).get(db.region, {}).get(cls)
        return f"≈ ${price:.2f}/h (approx.)" if price is not None else "cost estimate unavailable"

    # ---- resize
    def modify_instance_class(self, caller: Caller, conversation_id: str | None, identifier: str,
                              to_class: str) -> dict:
        self._check_role(caller, "modify_instance_class")
        db = self._resolve(identifier, instance_only=True)
        if db.kind == "cluster":
            members = ", ".join(
                f"{m} ({'writer' if w else 'reader'}, {self._member_class(m, db)})" for m, w in db.members)
            raise ProposalError(f"{db.identifier} is an Aurora cluster; resize one instance: {members}")
        rds = self._factory(db.region)
        inst = _aws_read(f"instance {db.identifier}", lambda: rds.describe_db_instances(
            DBInstanceIdentifier=db.identifier))["DBInstances"][0]
        from_class = inst["DBInstanceClass"]
        if to_class == from_class:
            raise ProposalError(f"{db.identifier} is already {from_class}")
        params: dict = {"from_class": from_class, "to_class": to_class}
        if db.cluster:
            params["cluster_identifier"] = db.cluster
            writer = self._is_cluster_writer(rds, db)
            impact = ("Writer instance: ~1–2 min failover to a reader during the change" if writer else
                      "Reader instance: no write downtime; reads on this instance pause while it restarts")
        else:
            impact = "~5–10 min downtime (Multi-AZ failover)"
        pmw = inst["PreferredMaintenanceWindow"]
        inside, next_start = window_state(pmw, self._clock())
        return self._submit(
            caller, conversation_id, "modify_instance_class", db,
            summary=f"Resize {db.identifier} from {from_class} to {to_class}", params=params,
            diff=[{"field": "instance_class", "before": from_class, "after": to_class}], impact=impact,
            rollback=["Snapshot taken automatically before the change", f"Modify back to {from_class}"],
            window={"required": True, "window": pmw, "inside_now": inside, "next_start": next_start})

    # ---- restart
    def reboot_instance(self, caller: Caller, conversation_id: str | None, identifier: str,
                        force_failover: bool = False) -> dict:
        self._check_role(caller, "reboot_instance")
        db = self._resolve(identifier, instance_only=True)
        if db.kind == "cluster":
            members = ", ".join(
                f"{m} ({'writer' if w else 'reader'}, {self._member_class(m, db)})" for m, w in db.members)
            raise ProposalError(f"{db.identifier} is an Aurora cluster; restart one instance: {members}")
        rds = self._factory(db.region)
        inst = _aws_read(f"instance {db.identifier}", lambda: rds.describe_db_instances(
            DBInstanceIdentifier=db.identifier))["DBInstances"][0]
        status = inst.get("DBInstanceStatus", "")
        if status != "available":
            raise ProposalError(f"{db.identifier} is {status or 'in an unknown state'}; it can be restarted once "
                                "it's available")
        aurora = bool(db.cluster)
        if force_failover and aurora:
            raise ProposalError("Aurora instances can't restart with failover; restart without it")
        if force_failover and not inst.get("MultiAZ"):
            raise ProposalError(f"{db.identifier} isn't Multi-AZ, so it has no standby to fail over to")
        if aurora:
            impact = ("Writer instance: writes pause for about a minute while it restarts; its readers may restart too"
                      if self._is_cluster_writer(rds, db) else
                      "Reader instance: reads on this instance pause while it restarts")
        elif force_failover:
            impact = "~1–2 min while it fails over to the standby"
        elif inst.get("MultiAZ"):
            impact = "~1–5 min downtime while it restarts (no failover)"
        else:
            impact = "~1–5 min downtime while it restarts"
        pending = [g["DBParameterGroupName"] for g in inst.get("DBParameterGroups", [])
                   if g.get("ParameterApplyStatus") == "pending-reboot"]
        if pending:
            impact += f"; also applies pending parameter changes in {', '.join(pending)}"
        pmw = inst["PreferredMaintenanceWindow"]
        inside, next_start = window_state(pmw, self._clock())
        return self._submit(
            caller, conversation_id, "reboot_instance", db,
            summary=f"Restart {db.identifier}" + (" with failover to its standby" if force_failover else ""),
            params={"force_failover": force_failover},
            diff=[{"field": "reboot", "before": None, "after": reboot_label(force_failover)}], impact=impact,
            rollback=["None: a restart can't be undone"],
            window={"required": True, "window": pmw, "inside_now": inside, "next_start": next_start})

    def _is_cluster_writer(self, rds: Any, db: ScopedDb) -> bool:
        """Writer status from AWS: the cluster itself may be out of scope when only the member is tagged."""
        clusters = _aws_read(f"cluster {db.cluster}", lambda: rds.describe_db_clusters(
            DBClusterIdentifier=db.cluster))["DBClusters"]
        return any(m.get("DBInstanceIdentifier") == db.identifier and m.get("IsClusterWriter") is True
                   for c in clusters for m in c.get("DBClusterMembers", []))

    def _member_class(self, member: str, cluster: ScopedDb) -> str:
        m = self._scope.current().get(member, region=cluster.region, kind="instance")
        return (m.instance_class if m else None) or "unknown class"

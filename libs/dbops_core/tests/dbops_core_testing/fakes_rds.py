"""In-memory RDS double for step and executor tests.

Resources created through the API start ``creating`` and become ``available`` on ``advance()``.
Deleted resources go ``deleting`` and disappear on ``advance()``; instances modified with ApplyImmediately go
``modifying`` and apply on ``advance()``; without it the change stays in PendingModifiedValues (status
``available``) until ``apply_pending(id)`` simulates the maintenance window. ``fail_next(op, code)`` makes the next call of ``op`` raise a
botocore ``ClientError``. ``calls`` records every call as ``(op, kwargs)``, failed ones included.
Instances and clusters carry their subnet group and security groups (an instance's ``DBSubnetGroup`` is a dict, a
cluster's a plain name, as in AWS); restores take them from the request. A cluster with members, or a
resource still ``creating``, can't be deleted (InvalidDBInstanceState / InvalidDBClusterStateFault).
"""

from datetime import UTC, datetime

from botocore.exceptions import ClientError, ParamValidationError

ACCOUNT = "123456789012"
_NOW = object()  # default for latest_restorable: "now"; an explicit None omits the key


def _pascal(op: str) -> str:
    return "".join(p.capitalize() for p in op.split("_"))


class _Paginator:
    def __init__(self, rds: "FakeRds", op: str):
        self._rds = rds
        self._op = op

    def paginate(self, **kw):
        while True:
            page = getattr(self._rds, self._op)(**kw)
            yield page
            if not page.get("Marker"):
                return
            kw = {**kw, "Marker": page["Marker"]}


class FakeRds:
    def __init__(self, region: str = "us-east-1"):
        self.region = region
        self.instances: dict[str, dict] = {}
        self.clusters: dict[str, dict] = {}
        self.snapshots: dict[str, dict] = {}
        self.cluster_snapshots: dict[str, dict] = {}
        self.tags: dict[str, dict[str, str]] = {}
        self.events: list[dict] = []
        self.orderable: list[dict] = [
            {"Engine": e, "DBInstanceClass": c, "EngineVersion": "16.4"}
            for e in ("postgres", "mysql", "aurora-postgresql")
            for c in ("db.t4g.micro", "db.t4g.small", "db.t4g.medium", "db.t3.micro", "db.r6g.large")]
        self.parameters: dict[str, dict[str, str]] = {}  # parameter group -> {name: value}
        self.pending_actions: dict[str, list[dict]] = {}  # resource ARN -> pending maintenance actions
        self.page_size = 100  # describe_db_parameters page size
        self.calls: list[tuple[str, dict]] = []
        self.request_id: str | None = None  # fixed RequestId for write responses (default fake-req-<n>)
        self.event_time = lambda: _NOW  # the Date of events the fake records itself (tests point it at their clock)
        self._fail: dict[str, list[str]] = {}

    # test hooks -------------------------------------------------------------------------------
    def fail_next(self, op: str, code: str) -> None:
        self._fail.setdefault(op, []).append(code)

    def advance(self) -> None:
        """Move every resource one step: creating/modifying -> available, deleting -> gone."""
        for table in (self.instances, self.clusters, self.snapshots, self.cluster_snapshots):
            for key in list(table):
                item = table[key]
                status_key = self._status_key(item)
                if item[status_key] == "deleting":
                    self.tags.pop(self._arn_of(item), None)
                    del table[key]
                    continue
                if item[status_key] == "rebooting":  # RDS logs the restart once the instance is back
                    self.events.append({"SourceIdentifier": key, "SourceType": "db-instance",
                                        "Date": self.event_time(), "Message": "DB instance restarted",
                                        "EventCategories": ["availability"]})
                if item[status_key] in ("creating", "modifying", "rebooting"):
                    pending = item.pop("PendingModifiedValues", None) or {}
                    item.update(pending)
                    item[status_key] = "available"
        self._sync_members()

    def apply_pending(self, instance_id: str) -> None:
        """Simulate the maintenance window: apply the instance's pending (next-window) changes."""
        inst = self.instances[instance_id.lower()]
        inst.update(inst.pop("PendingModifiedValues", None) or {})

    def add_instance(self, identifier: str, engine: str = "postgres", instance_class: str = "db.t4g.micro",
                     cluster: str | None = None, tags: dict[str, str] | None = None,
                     status: str = "available", window: str = "sun:03:00-sun:03:30",
                     subnet_group: str = "default", security_groups: list[str] | None = None,
                     allocated_gib: int = 100, max_allocated_gib: int | None = None, backup_retention: int = 7,
                     latest_restorable: datetime | None = _NOW, pi_enabled: bool = False,
                     parameter_group: str = "default.postgres16") -> dict:
        identifier = identifier.lower()
        inst = {"DBInstanceIdentifier": identifier, "DBInstanceClass": instance_class, "Engine": engine,
                "DBInstanceStatus": status, "PreferredMaintenanceWindow": window,
                "DBInstanceArn": self._arn("db", identifier), "DBSubnetGroup": {"DBSubnetGroupName": subnet_group},
                "VpcSecurityGroups": self._sgs(security_groups or ["sg-default"]), "PubliclyAccessible": False,
                "MultiAZ": False, "DeletionProtection": False,
                "AllocatedStorage": allocated_gib, "BackupRetentionPeriod": backup_retention,
                "PerformanceInsightsEnabled": pi_enabled, "DbiResourceId": f"db-{identifier.upper()}",
                "DBParameterGroups": [{"DBParameterGroupName": parameter_group, "ParameterApplyStatus": "in-sync"}]}
        self._restorable(inst, latest_restorable, backup_retention)
        if max_allocated_gib is not None:
            inst["MaxAllocatedStorage"] = max_allocated_gib
        if cluster:
            inst["DBClusterIdentifier"] = cluster.lower()
        self.instances[identifier] = inst
        self.tags[inst["DBInstanceArn"]] = dict(tags or {})
        self._sync_members()
        return inst

    def add_cluster(self, identifier: str, engine: str = "aurora-postgresql", tags: dict[str, str] | None = None,
                    status: str = "available", subnet_group: str = "default",
                    security_groups: list[str] | None = None, engine_version: str = "16.4",
                    backup_retention: int = 7, latest_restorable: datetime | None = _NOW) -> dict:
        identifier = identifier.lower()
        cl = {"DBClusterIdentifier": identifier, "Engine": engine, "EngineVersion": engine_version, "Status": status,
              "DBClusterMembers": [], "DBClusterArn": self._arn("cluster", identifier),
              "DBSubnetGroup": subnet_group, "VpcSecurityGroups": self._sgs(security_groups or ["sg-default"]),
              "DeletionProtection": False, "BackupRetentionPeriod": backup_retention}
        self._restorable(cl, latest_restorable, backup_retention)
        self.clusters[identifier] = cl
        self.tags[cl["DBClusterArn"]] = dict(tags or {})
        self._sync_members()
        return cl

    def add_snapshot(self, identifier: str, source: str, kind: str = "instance", status: str = "available",
                     tags: dict[str, str] | None = None) -> dict:
        """A snapshot of `source` (an instance, or a cluster with kind="cluster"), already in `status`."""
        if kind == "cluster":
            src = self.clusters[source.lower()]
            snap = {"DBClusterSnapshotIdentifier": identifier, "DBClusterIdentifier": src["DBClusterIdentifier"],
                    "Engine": src["Engine"], "EngineVersion": src.get("EngineVersion"), "Status": status,
                    "SnapshotType": "manual", "DBClusterSnapshotArn": self._arn("cluster-snapshot", identifier)}
            self.cluster_snapshots[identifier] = snap
        else:
            src = self.instances[source.lower()]
            snap = {"DBSnapshotIdentifier": identifier, "DBInstanceIdentifier": src["DBInstanceIdentifier"],
                    "Engine": src["Engine"], "Status": status, "SnapshotType": "manual",
                    "DBSnapshotArn": self._arn("snapshot", identifier)}
            self.snapshots[identifier] = snap
        self.tags[self._arn_of(snap)] = dict(tags or {})
        return snap

    def add_event(self, source: str, source_type: str, message: str, categories: list[str] | None = None,
                  date: datetime | None = None) -> None:
        self.events.append({"SourceIdentifier": source, "SourceType": source_type, "Message": message,
                            "EventCategories": categories or [], "Date": date or datetime.now(UTC)})

    def set_parameter(self, group: str, name: str, value: str) -> None:
        self.parameters.setdefault(group, {})[name] = value

    def add_pending_action(self, arn: str, action: str, forced_apply_date: datetime | None = None) -> None:
        self.pending_actions.setdefault(arn, []).append({
            "Action": action, "ForcedApplyDate": forced_apply_date, "CurrentApplyDate": forced_apply_date,
            "Description": f"{action} (fake)"})

    @staticmethod
    def _restorable(item: dict, value, retention: int) -> None:
        """Real RDS omits LatestRestorableTime when backups are disabled."""
        value = datetime.now(UTC) if value is _NOW else value
        if value is not None and retention > 0:
            item["LatestRestorableTime"] = value

    # plumbing ---------------------------------------------------------------------------------
    def _arn(self, kind: str, identifier: str) -> str:
        return f"arn:aws:rds:{self.region}:{ACCOUNT}:{kind}:{identifier}"

    @staticmethod
    def _sgs(ids: list[str]) -> list[dict]:
        return [{"VpcSecurityGroupId": g, "Status": "active"} for g in ids]

    @staticmethod
    def _status_key(item: dict) -> str:
        return next(k for k in ("DBInstanceStatus", "Status") if k in item)

    @staticmethod
    def _arn_of(item: dict) -> str:
        return next((item[k] for k in ("DBInstanceArn", "DBClusterArn", "DBSnapshotArn", "DBClusterSnapshotArn")
                     if k in item), "")

    def _enter(self, op: str, kwargs: dict) -> None:
        self.calls.append((op, dict(kwargs)))
        queue = self._fail.get(op)
        if queue:
            self._fail_with(op, queue.pop(0))

    def _meta(self) -> dict:
        return {"RequestId": self.request_id or f"fake-req-{len(self.calls)}", "HTTPStatusCode": 200}

    def _fail_with(self, op: str, code: str, message: str | None = None):
        raise ClientError({"Error": {"Code": code, "Message": message or f"{code} (fake)"}}, _pascal(op))

    def _sync_members(self) -> None:
        for cl in self.clusters.values():
            cl["DBClusterMembers"] = [
                {"DBInstanceIdentifier": i["DBInstanceIdentifier"], "IsClusterWriter": n == 0}
                for n, i in enumerate(i for i in self.instances.values()
                                      if i.get("DBClusterIdentifier") == cl["DBClusterIdentifier"])]

    def _tag_list(self, arn: str) -> list[dict]:
        return [{"Key": k, "Value": v} for k, v in self.tags.get(arn, {}).items()]

    def _view(self, item: dict) -> dict:
        out = {k: (list(v) if isinstance(v, list) else v) for k, v in item.items()}
        if isinstance(out.get("PendingModifiedValues"), dict):
            out["PendingModifiedValues"] = dict(out["PendingModifiedValues"])
        if "DBInstanceIdentifier" in out and "DBSnapshotIdentifier" not in out:
            out.setdefault("PendingModifiedValues", {})
        out["TagList"] = self._tag_list(self._arn_of(item))
        return out

    def _set_tags(self, arn: str, tags: list[dict] | None) -> None:
        self.tags[arn] = {t["Key"]: t["Value"] for t in (tags or [])}

    def get_paginator(self, op: str) -> _Paginator:
        if not op.startswith("describe_") or not hasattr(self, op):
            raise ValueError(f"Operation cannot be paginated: {op}")
        return _Paginator(self, op)

    def can_paginate(self, op: str) -> bool:
        return op.startswith("describe_") and hasattr(self, op)

    @staticmethod
    def _filters(items: list[dict], filters: list[dict] | None, mapping: dict[str, str]) -> list[dict]:
        for f in filters or []:
            field = mapping.get(f["Name"])
            if field is None:
                continue
            wanted = {v.lower() for v in f["Values"]}
            items = [i for i in items if str(i.get(field, "")).lower() in wanted
                     or (f["Name"].endswith("-id") and str(i.get(field, "")).lower().rsplit(":", 1)[-1] in wanted)]
        return items

    # describe ---------------------------------------------------------------------------------
    def describe_db_instances(self, **kw) -> dict:
        self._enter("describe_db_instances", kw)
        ident = kw.get("DBInstanceIdentifier")
        if ident:
            inst = self.instances.get(ident.lower())
            if inst is None:
                self._fail_with("describe_db_instances", "DBInstanceNotFound", f"DBInstance {ident} not found.")
            items = [inst]
        else:
            items = list(self.instances.values())
        items = self._filters(items, kw.get("Filters"), {"db-cluster-id": "DBClusterIdentifier",
                                                         "db-instance-id": "DBInstanceIdentifier"})
        return {"DBInstances": [self._view(i) for i in items]}

    def describe_db_clusters(self, **kw) -> dict:
        self._enter("describe_db_clusters", kw)
        ident = kw.get("DBClusterIdentifier")
        if ident:
            cl = self.clusters.get(ident.lower())
            if cl is None:
                self._fail_with("describe_db_clusters", "DBClusterNotFoundFault", f"DBCluster {ident} not found.")
            items = [cl]
        else:
            items = list(self.clusters.values())
        items = self._filters(items, kw.get("Filters"), {"db-cluster-id": "DBClusterIdentifier"})
        return {"DBClusters": [self._view(c) for c in items]}

    def describe_db_snapshots(self, **kw) -> dict:
        self._enter("describe_db_snapshots", kw)
        items = list(self.snapshots.values())
        if kw.get("DBSnapshotIdentifier"):
            items = [s for s in items if s["DBSnapshotIdentifier"] == kw["DBSnapshotIdentifier"]]
            if not items:
                self._fail_with("describe_db_snapshots", "DBSnapshotNotFound",
                                f"DBSnapshot {kw['DBSnapshotIdentifier']} not found.")
        if kw.get("DBInstanceIdentifier"):
            items = [s for s in items if s["DBInstanceIdentifier"] == kw["DBInstanceIdentifier"].lower()]
        return {"DBSnapshots": [self._view(s) for s in items]}

    def describe_db_cluster_snapshots(self, **kw) -> dict:
        self._enter("describe_db_cluster_snapshots", kw)
        items = list(self.cluster_snapshots.values())
        if kw.get("DBClusterSnapshotIdentifier"):
            ident = kw["DBClusterSnapshotIdentifier"]
            items = [s for s in items if s["DBClusterSnapshotIdentifier"] == ident]
            if not items:
                self._fail_with("describe_db_cluster_snapshots", "DBClusterSnapshotNotFoundFault",
                                f"DBClusterSnapshot {ident} not found.")
        if kw.get("DBClusterIdentifier"):
            items = [s for s in items if s["DBClusterIdentifier"] == kw["DBClusterIdentifier"].lower()]
        return {"DBClusterSnapshots": [self._view(s) for s in items]}

    def describe_events(self, **kw) -> dict:
        self._enter("describe_events", kw)
        items = self.events
        if kw.get("SourceIdentifier"):
            items = [e for e in items if e["SourceIdentifier"] == kw["SourceIdentifier"]]
        if kw.get("SourceType"):
            items = [e for e in items if e["SourceType"] == kw["SourceType"]]
        if kw.get("StartTime"):
            items = [e for e in items if e["Date"] >= kw["StartTime"]]
        return {"Events": [dict(e) for e in items]}

    def describe_orderable_db_instance_options(self, **kw) -> dict:
        self._enter("describe_orderable_db_instance_options", kw)
        items = [o for o in self.orderable
                 if o["Engine"] == kw.get("Engine", o["Engine"])
                 and o["DBInstanceClass"] == kw.get("DBInstanceClass", o["DBInstanceClass"])]
        return {"OrderableDBInstanceOptions": [dict(o) for o in items]}

    def describe_db_parameters(self, **kw) -> dict:
        self._enter("describe_db_parameters", kw)
        group = kw["DBParameterGroupName"]
        if group not in self.parameters and not group.startswith("default."):
            self._fail_with("describe_db_parameters", "DBParameterGroupNotFound", f"DBParameterGroup {group} not found.")
        items = [{"ParameterName": n, "ParameterValue": v, "Source": "system", "ApplyType": "static",
                  "IsModifiable": True} for n, v in sorted(self.parameters.get(group, {}).items())]
        for f in kw.get("Filters") or []:
            if f["Name"] == "parameter-name":
                items = [i for i in items if i["ParameterName"] in f["Values"]]
        start = int(kw.get("Marker") or 0)
        out: dict = {"Parameters": items[start:start + self.page_size]}
        if start + self.page_size < len(items):
            out["Marker"] = str(start + self.page_size)
        return out

    def describe_pending_maintenance_actions(self, **kw) -> dict:
        self._enter("describe_pending_maintenance_actions", kw)
        arns = list(self.pending_actions)
        for f in kw.get("Filters") or []:
            wanted = {v.lower() for v in f["Values"]}
            arns = [a for a in arns if a.lower() in wanted or a.lower().rsplit(":", 1)[-1] in wanted]
        return {"PendingMaintenanceActions": [
            {"ResourceIdentifier": a, "PendingMaintenanceActionDetails": [dict(d) for d in self.pending_actions[a]]}
            for a in arns]}

    # tags -------------------------------------------------------------------------------------
    def list_tags_for_resource(self, **kw) -> dict:
        self._enter("list_tags_for_resource", kw)
        arn = kw["ResourceName"]
        if arn not in self.tags:
            self._fail_with("list_tags_for_resource", "DBInstanceNotFound", f"{arn} not found.")
        return {"TagList": self._tag_list(arn)}

    def add_tags_to_resource(self, **kw) -> dict:
        self._enter("add_tags_to_resource", kw)
        arn = kw["ResourceName"]
        if arn not in self.tags:
            self._fail_with("add_tags_to_resource", "DBInstanceNotFound", f"{arn} not found.")
        self.tags[arn].update({t["Key"]: t["Value"] for t in kw["Tags"]})
        return {"ResponseMetadata": self._meta()}

    def remove_tags_from_resource(self, **kw) -> dict:
        self._enter("remove_tags_from_resource", kw)
        arn = kw["ResourceName"]
        if arn not in self.tags:
            self._fail_with("remove_tags_from_resource", "DBInstanceNotFound", f"{arn} not found.")
        for key in kw["TagKeys"]:
            self.tags[arn].pop(key, None)
        return {"ResponseMetadata": self._meta()}

    # snapshots --------------------------------------------------------------------------------
    def create_db_snapshot(self, **kw) -> dict:
        self._enter("create_db_snapshot", kw)
        src = self.instances.get(kw["DBInstanceIdentifier"].lower())
        if src is None:
            self._fail_with("create_db_snapshot", "DBInstanceNotFound", f"DBInstance {kw['DBInstanceIdentifier']} not found.")
        ident = kw["DBSnapshotIdentifier"]
        if ident in self.snapshots:
            self._fail_with("create_db_snapshot", "DBSnapshotAlreadyExists", f"{ident} already exists.")
        snap = {"DBSnapshotIdentifier": ident, "DBInstanceIdentifier": src["DBInstanceIdentifier"],
                "Engine": src["Engine"], "Status": "creating", "SnapshotType": "manual",
                "DBSnapshotArn": self._arn("snapshot", ident)}
        self.snapshots[ident] = snap
        self._set_tags(snap["DBSnapshotArn"], kw.get("Tags"))
        return {"DBSnapshot": self._view(snap), "ResponseMetadata": self._meta()}

    def create_db_cluster_snapshot(self, **kw) -> dict:
        self._enter("create_db_cluster_snapshot", kw)
        src = self.clusters.get(kw["DBClusterIdentifier"].lower())
        if src is None:
            self._fail_with("create_db_cluster_snapshot", "DBClusterNotFoundFault",
                            f"DBCluster {kw['DBClusterIdentifier']} not found.")
        ident = kw["DBClusterSnapshotIdentifier"]
        if ident in self.cluster_snapshots:
            self._fail_with("create_db_cluster_snapshot", "DBClusterSnapshotAlreadyExistsFault", f"{ident} already exists.")
        snap = {"DBClusterSnapshotIdentifier": ident, "DBClusterIdentifier": src["DBClusterIdentifier"],
                "Engine": src["Engine"], "Status": "creating", "SnapshotType": "manual",
                "DBClusterSnapshotArn": self._arn("cluster-snapshot", ident)}
        self.cluster_snapshots[ident] = snap
        self._set_tags(snap["DBClusterSnapshotArn"], kw.get("Tags"))
        return {"DBClusterSnapshot": self._view(snap), "ResponseMetadata": self._meta()}

    def delete_db_snapshot(self, **kw) -> dict:
        self._enter("delete_db_snapshot", kw)
        snap = self.snapshots.get(kw["DBSnapshotIdentifier"])
        if snap is None:
            self._fail_with("delete_db_snapshot", "DBSnapshotNotFound", f"DBSnapshot {kw['DBSnapshotIdentifier']} not found.")
        snap["Status"] = "deleting"
        return {"DBSnapshot": self._view(snap), "ResponseMetadata": self._meta()}

    def delete_db_cluster_snapshot(self, **kw) -> dict:
        self._enter("delete_db_cluster_snapshot", kw)
        snap = self.cluster_snapshots.get(kw["DBClusterSnapshotIdentifier"])
        if snap is None:
            self._fail_with("delete_db_cluster_snapshot", "DBClusterSnapshotNotFoundFault",
                            f"DBClusterSnapshot {kw['DBClusterSnapshotIdentifier']} not found.")
        snap["Status"] = "deleting"
        return {"DBClusterSnapshot": self._view(snap), "ResponseMetadata": self._meta()}

    # instances and clusters -------------------------------------------------------------------
    def _new_instance(self, op: str, kw: dict, engine: str, instance_class: str) -> dict:
        ident = kw["DBInstanceIdentifier"].lower()
        if ident in self.instances:
            self._fail_with(op, "DBInstanceAlreadyExists", f"DBInstance {ident} already exists.")
        if kw.get("DBClusterIdentifier") and kw["DBClusterIdentifier"].lower() not in self.clusters:
            self._fail_with(op, "DBClusterNotFoundFault", f"DBCluster {kw['DBClusterIdentifier']} not found.")
        inst = self.add_instance(ident, engine=engine, instance_class=instance_class,
                                 cluster=kw.get("DBClusterIdentifier"), status="creating")
        self._set_tags(inst["DBInstanceArn"], kw.get("Tags"))
        return inst

    def _network(self, item: dict, kw: dict, *, dict_subnet: bool) -> None:
        if "DBSubnetGroupName" in kw:
            name = kw["DBSubnetGroupName"]
            item["DBSubnetGroup"] = {"DBSubnetGroupName": name} if dict_subnet else name
        if "VpcSecurityGroupIds" in kw:
            item["VpcSecurityGroups"] = self._sgs(kw["VpcSecurityGroupIds"])

    def create_db_instance(self, **kw) -> dict:
        self._enter("create_db_instance", kw)
        inst = self._new_instance("create_db_instance", kw, kw.get("Engine", "postgres"), kw["DBInstanceClass"])
        return {"DBInstance": self._view(inst), "ResponseMetadata": self._meta()}

    def restore_db_instance_from_db_snapshot(self, **kw) -> dict:
        self._enter("restore_db_instance_from_db_snapshot", kw)
        snap = self.snapshots.get(kw["DBSnapshotIdentifier"])
        if snap is None:
            self._fail_with("restore_db_instance_from_db_snapshot", "DBSnapshotNotFound",
                            f"DBSnapshot {kw['DBSnapshotIdentifier']} not found.")
        source = self.instances.get(snap["DBInstanceIdentifier"])
        cls = kw.get("DBInstanceClass") or (source["DBInstanceClass"] if source else "db.t4g.micro")
        inst = self._new_instance("restore_db_instance_from_db_snapshot", kw, snap["Engine"], cls)
        self._network(inst, kw, dict_subnet=True)
        for key in ("PubliclyAccessible", "MultiAZ", "DeletionProtection"):
            if key in kw:
                inst[key] = kw[key]
        return {"DBInstance": self._view(inst), "ResponseMetadata": self._meta()}

    def restore_db_cluster_from_snapshot(self, **kw) -> dict:
        self._enter("restore_db_cluster_from_snapshot", kw)
        if "Engine" not in kw:  # required by the API (spike 3); botocore refuses before sending
            raise ParamValidationError(report="Missing required parameter in input: \"Engine\"")
        snap = self.cluster_snapshots.get(kw["SnapshotIdentifier"])
        if snap is None:
            self._fail_with("restore_db_cluster_from_snapshot", "DBClusterSnapshotNotFoundFault",
                            f"DBClusterSnapshot {kw['SnapshotIdentifier']} not found.")
        ident = kw["DBClusterIdentifier"].lower()
        if ident in self.clusters:
            self._fail_with("restore_db_cluster_from_snapshot", "DBClusterAlreadyExistsFault", f"{ident} already exists.")
        cl = self.add_cluster(ident, engine=kw["Engine"], status="creating",
                              engine_version=kw.get("EngineVersion") or snap.get("EngineVersion") or "16.4")
        self._network(cl, kw, dict_subnet=False)
        if "DeletionProtection" in kw:
            cl["DeletionProtection"] = kw["DeletionProtection"]
        self._set_tags(cl["DBClusterArn"], kw.get("Tags"))
        return {"DBCluster": self._view(cl), "ResponseMetadata": self._meta()}

    def delete_db_instance(self, **kw) -> dict:
        self._enter("delete_db_instance", kw)
        inst = self.instances.get(kw["DBInstanceIdentifier"].lower())
        if inst is None:
            self._fail_with("delete_db_instance", "DBInstanceNotFound", f"DBInstance {kw['DBInstanceIdentifier']} not found.")
        if inst["DBInstanceStatus"] == "creating":
            self._fail_with("delete_db_instance", "InvalidDBInstanceState",
                            f"Instance {inst['DBInstanceIdentifier']} is not in available state.")
        inst["DBInstanceStatus"] = "deleting"
        return {"DBInstance": self._view(inst), "ResponseMetadata": self._meta()}

    def delete_db_cluster(self, **kw) -> dict:
        self._enter("delete_db_cluster", kw)
        cl = self.clusters.get(kw["DBClusterIdentifier"].lower())
        if cl is None:
            self._fail_with("delete_db_cluster", "DBClusterNotFoundFault", f"DBCluster {kw['DBClusterIdentifier']} not found.")
        if cl["Status"] == "creating":
            self._fail_with("delete_db_cluster", "InvalidDBClusterStateFault",
                            f"Cluster {cl['DBClusterIdentifier']} is not in available state.")
        if cl["DBClusterMembers"]:
            self._fail_with("delete_db_cluster", "InvalidDBClusterStateFault",
                            f"Cluster {cl['DBClusterIdentifier']} still has instances.")
        cl["Status"] = "deleting"
        return {"DBCluster": self._view(cl), "ResponseMetadata": self._meta()}

    def reboot_db_instance(self, **kw) -> dict:
        """`rebooting` until advance(), which records RDS's restart event. ForceFailover needs a Multi-AZ instance."""
        self._enter("reboot_db_instance", kw)
        ident = kw["DBInstanceIdentifier"].lower()
        inst = self.instances.get(ident)
        if inst is None:
            self._fail_with("reboot_db_instance", "DBInstanceNotFound", f"DBInstance {ident} not found.")
        if inst["DBInstanceStatus"] != "available":
            self._fail_with("reboot_db_instance", "InvalidDBInstanceState", "DB instance is not in available state.")
        if kw.get("ForceFailover") and not inst.get("MultiAZ"):
            self._fail_with("reboot_db_instance", "InvalidParameterCombination",
                            "Reboot with failover can only be used for Multi-AZ DB instances.")
        inst["DBInstanceStatus"] = "rebooting"
        for group in inst.get("DBParameterGroups", []):
            if group.get("ParameterApplyStatus") == "pending-reboot":
                group["ParameterApplyStatus"] = "in-sync"
        return {"DBInstance": self._view(inst), "ResponseMetadata": self._meta()}

    def modify_db_instance(self, **kw) -> dict:
        self._enter("modify_db_instance", kw)
        inst = self.instances.get(kw["DBInstanceIdentifier"].lower())
        if inst is None:
            self._fail_with("modify_db_instance", "DBInstanceNotFound", f"DBInstance {kw['DBInstanceIdentifier']} not found.")
        if "PreferredMaintenanceWindow" in kw:
            inst["PreferredMaintenanceWindow"] = kw["PreferredMaintenanceWindow"]
        pending = dict(inst.get("PendingModifiedValues") or {})
        if "DBInstanceClass" in kw:
            if kw["DBInstanceClass"] == inst["DBInstanceClass"] and not kw.get("ApplyImmediately"):
                pending.pop("DBInstanceClass", None)  # resubmitting the current class clears the pending one
            else:
                pending["DBInstanceClass"] = kw["DBInstanceClass"]
        if pending:
            inst["PendingModifiedValues"] = pending
        else:
            inst.pop("PendingModifiedValues", None)
        if kw.get("ApplyImmediately") and pending and inst["DBInstanceStatus"] == "available":
            inst["DBInstanceStatus"] = "modifying"  # advance() applies it, pending ones included
        return {"DBInstance": self._view(inst), "ResponseMetadata": self._meta()}



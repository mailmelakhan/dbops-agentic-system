"""Scope resolver: the single source of the set of databases the agent may see."""

import re
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError

_ARN = re.compile(r"^arn:aws[\w-]*:rds:([^:]+):[^:]*:(db|cluster):(.+)$", re.IGNORECASE)
# A DynamoDB table ARN (not an index, stream, backup or export ARN, which have more path segments).
TABLE_ARN = re.compile(r"^arn:aws[\w-]*:dynamodb:([^:]+):(\d*):table/([^/]+)$")
TABLES_UNAVAILABLE = "Couldn't read the DynamoDB table list from AWS"
_DESCRIBE_WORKERS = 8


class ScopeUnavailable(Exception):
    pass


@dataclass(frozen=True)
class ScopedDb:
    region: str
    identifier: str
    kind: Literal["instance", "cluster"]
    engine: str
    instance_class: str | None
    status: str
    cluster: str | None
    members: tuple[tuple[str, bool], ...]
    arn: str
    tagged: bool  # the resource itself carries the scope tag (members of a tagged cluster may not)


@dataclass(frozen=True)
class ScopedTable:
    """A tagged DynamoDB table. Only agent-api's resolver finds these; RDS lookups never return them."""
    region: str
    identifier: str  # the table name, case-sensitive
    arn: str
    status: str
    billing_mode: str | None
    size_bytes: int | None  # DynamoDB's approximate values, refreshed about every six hours
    item_count: int | None

    @property
    def kind(self) -> str:
        return "table"


class ScopeSet:
    def __init__(self, dbs: Iterable[ScopedDb], tables: Iterable[ScopedTable] = (), tables_unavailable: bool = False):
        self._dbs = list(dbs)
        self._tables = list(tables)
        self.tables_unavailable = tables_unavailable

    def all(self) -> list[ScopedDb]:
        """The RDS databases. Tables are only reached through tables(), table() and contains_table()."""
        return list(self._dbs)

    def tables(self) -> list[ScopedTable]:
        return list(self._tables)

    def table(self, name_or_arn: str, region: str | None = None) -> ScopedTable | None:
        """A table by exact name (case-sensitive) or exact table ARN; None for any other ARN."""
        if not isinstance(name_or_arn, str):
            return None
        value = name_or_arn.strip()
        if value.startswith("arn:"):
            match = [t for t in self._tables if t.arn == value]
        else:
            match = [t for t in self._tables if t.identifier == value]
        for t in match:
            if region is None or t.region == region:
                return t
        return None

    def contains_table(self, name_or_arn: str, region: str | None = None) -> bool:
        return self.table(name_or_arn, region) is not None

    def _find(self, identifier: str, region: str | None, kind: str | None) -> ScopedDb | None:
        m = _ARN.match(identifier.strip())
        if m:
            arn_region, arn_kind, identifier = m.group(1), m.group(2).lower(), m.group(3)
            arn_kind = "instance" if arn_kind == "db" else "cluster"
            if kind is not None and kind != arn_kind:
                return None
            if region is not None and region.lower() != arn_region.lower():
                return None
            region, kind = arn_region, arn_kind
        ident = identifier.strip().lower()
        for want in ((kind,) if kind else ("instance", "cluster")):
            for db in self._dbs:
                if db.identifier == ident and db.kind == want and (
                        region is None or db.region.lower() == region.lower()):
                    return db
        return None

    def contains(self, identifier: str, region: str | None = None,
                 kind: Literal["instance", "cluster"] | None = None) -> bool:
        return self._find(identifier, region, kind) is not None

    def get(self, identifier: str, region: str | None = None,
            kind: Literal["instance", "cluster"] | None = None) -> ScopedDb | None:
        """With kind=None (and no ARN) the instance match wins, else the cluster match."""
        return self._find(identifier, region, kind)


class ScopeResolver:
    def __init__(self, rds_client_factory: Callable[[str], Any], regions: Iterable[str],
                 tag_key: str, tag_value: str, ttl_s: float = 60.0,
                 clock: Callable[[], float] = time.monotonic,
                 dynamodb_client_factory: Callable[[str], Any] | None = None,
                 tagging_client_factory: Callable[[str], Any] | None = None):
        self._factory = rds_client_factory
        self._ddb_factory = dynamodb_client_factory
        self._tagging_factory = tagging_client_factory
        self._regions = tuple(regions)
        self._key = tag_key
        self._value = tag_value
        self._ttl = ttl_s
        self._clock = clock
        self._cached: ScopeSet | None = None
        self._at = 0.0

    def current(self) -> ScopeSet:
        if self._cached is not None and self._clock() - self._at < self._ttl:
            return self._cached
        try:
            dbs = [db for region in self._regions for db in self._resolve_region(region)]
        except (ClientError, BotoCoreError) as exc:
            raise ScopeUnavailable("Couldn't read the database list from AWS") from exc
        tables, unavailable = self._resolve_tables()
        self._cached = ScopeSet(dbs, tables, unavailable)
        self._at = self._clock()
        return self._cached

    def _resolve_tables(self) -> tuple[list[ScopedTable], bool]:
        """(tables, unavailable): all regions or none, so a failure never shows a partial table list."""
        if self._ddb_factory is None or self._tagging_factory is None:
            return [], False
        try:
            return [t for region in self._regions for t in self._tables_in(region)], False
        except (ClientError, BotoCoreError):
            return [], True

    def _tables_in(self, region: str) -> list[ScopedTable]:
        tagging = self._tagging_factory(region)  # type: ignore[misc]
        ddb = self._ddb_factory(region)  # type: ignore[misc]
        pages = tagging.get_paginator("get_resources").paginate(
            ResourceTypeFilters=["dynamodb:table"], TagFilters=[{"Key": self._key, "Values": [self._value]}])
        names = []
        for page in pages:
            for mapping in page.get("ResourceTagMappingList", []):
                m = TABLE_ARN.match(mapping.get("ResourceARN", ""))
                if m and m.group(1) == region:
                    names.append(m.group(3))

        def describe(name: str) -> ScopedTable | None:
            try:
                t = ddb.describe_table(TableName=name)["Table"]
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                    return None  # deleted; the tagging API lags behind
                raise
            return ScopedTable(region=region, identifier=t["TableName"], arn=t.get("TableArn", ""),
                               status=t.get("TableStatus", ""),
                               billing_mode=(t.get("BillingModeSummary") or {}).get("BillingMode", "PROVISIONED"),
                               size_bytes=t.get("TableSizeBytes"), item_count=t.get("ItemCount"))

        if not names:
            return []
        with ThreadPoolExecutor(max_workers=min(_DESCRIBE_WORKERS, len(names))) as pool:
            return [t for t in pool.map(describe, names) if t is not None]

    def _tagged(self, item: dict) -> bool:
        return any(t.get("Key") == self._key and t.get("Value") == self._value
                   for t in item.get("TagList", []))

    def _resolve_region(self, region: str) -> list[ScopedDb]:
        client = self._factory(region)
        instances = [i for page in client.get_paginator("describe_db_instances").paginate()
                     for i in page.get("DBInstances", [])]
        clusters = [c for page in client.get_paginator("describe_db_clusters").paginate()
                    for c in page.get("DBClusters", [])]
        by_id = {i["DBInstanceIdentifier"].lower(): i for i in instances}
        chosen: dict[tuple[str, str], ScopedDb] = {}

        def add_instance(i: dict, tagged: bool) -> None:
            ident = i["DBInstanceIdentifier"].lower()
            cluster = i.get("DBClusterIdentifier")
            chosen[("instance", ident)] = ScopedDb(
                region=region, identifier=ident, kind="instance", engine=i.get("Engine", ""),
                instance_class=i.get("DBInstanceClass"), status=i.get("DBInstanceStatus", ""),
                cluster=cluster.lower() if cluster else None, members=(),
                arn=i.get("DBInstanceArn", ""), tagged=tagged)

        for i in instances:
            if self._tagged(i):
                add_instance(i, True)
        for c in clusters:
            if not self._tagged(c):
                continue
            ident = c["DBClusterIdentifier"].lower()
            members = tuple((m["DBInstanceIdentifier"].lower(), bool(m.get("IsClusterWriter")))
                            for m in c.get("DBClusterMembers", []))
            chosen[("cluster", ident)] = ScopedDb(
                region=region, identifier=ident, kind="cluster", engine=c.get("Engine", ""),
                instance_class=None, status=c.get("Status", ""), cluster=None, members=members,
                arn=c.get("DBClusterArn", ""), tagged=True)
            for member_id, _ in members:
                if member_id in by_id and ("instance", member_id) not in chosen:
                    add_instance(by_id[member_id], False)
        return list(chosen.values())


class OutOfScope(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def untagged_member_message(instance: str, cluster: str, key: str, value: str) -> str:
    return (f"{instance} and its cluster {cluster} must both be tagged {key}={value} before DB Ops can "
            "change this instance. Add the tags in AWS, then approve again.")


def change_scope(scope: ScopeSet, identifier: str, region: str, kind: str, key: str, value: str) -> ScopedDb:
    """The in-scope database a change may touch, else OutOfScope.

    An Aurora member instance is only changeable when it and its cluster both carry the scope tag."""
    db = scope.get(identifier, region, kind)  # type: ignore[arg-type]
    if db is None:
        raise OutOfScope(f"{identifier} is not in scope")
    if db.kind == "instance" and db.cluster and not (
            db.tagged and scope.contains(db.cluster, db.region, "cluster")):
        raise OutOfScope(untagged_member_message(db.identifier, db.cluster, key, value))
    return db

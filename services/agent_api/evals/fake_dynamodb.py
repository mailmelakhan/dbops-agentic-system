"""Fake DynamoDB (table settings only: no items exist here) and a fake Resource Groups Tagging API over it."""

from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError

ACCOUNT = "123456789012"
_CREATED = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def _not_found(name: str, op: str) -> ClientError:
    return ClientError({"Error": {"Code": "ResourceNotFoundException",
                                  "Message": f"Requested resource not found: Table: {name} not found"}}, op)


class FakeDynamoDb:
    def __init__(self, region: str = "us-east-1"):
        self.region = region
        self.tables: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []

    def arn(self, name: str) -> str:
        return f"arn:aws:dynamodb:{self.region}:{ACCOUNT}:table/{name}"

    def add_table(self, name: str, billing_mode: str = "PAY_PER_REQUEST", tags: dict[str, str] | None = None,
                  pitr: bool = True, ttl_attribute: str | None = None, status: str = "ACTIVE", item_count: int = 0,
                  size_bytes: int = 0, read_capacity: int = 0, write_capacity: int = 0,
                  backups: list[datetime] | None = None) -> None:
        self.tables[name] = {"billing_mode": billing_mode, "tags": dict(tags or {}), "pitr": pitr,
                             "ttl": ttl_attribute, "status": status, "items": item_count, "size": size_bytes,
                             "rcu": read_capacity, "wcu": write_capacity, "backups": list(backups or [])}

    def _get(self, name: str, op: str) -> dict[str, Any]:
        self.calls.append(op)
        if name not in self.tables:
            raise _not_found(name, op)
        return self.tables[name]

    @staticmethod
    def _name(value: str) -> str:
        return value.rsplit("table/", 1)[-1] if value.startswith("arn:") else value

    def describe_table(self, TableName: str, **_: Any) -> dict:
        name = self._name(TableName)
        t = self._get(name, "DescribeTable")
        return {"Table": {
            "TableName": name, "TableArn": self.arn(name), "TableId": f"id-{name}", "TableStatus": t["status"],
            "CreationDateTime": _CREATED, "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}],
            "AttributeDefinitions": [{"AttributeName": "pk", "AttributeType": "S"}],
            "BillingModeSummary": {"BillingMode": t["billing_mode"]},
            "ProvisionedThroughput": {"ReadCapacityUnits": t["rcu"], "WriteCapacityUnits": t["wcu"],
                                      "NumberOfDecreasesToday": 0},
            "TableSizeBytes": t["size"], "ItemCount": t["items"], "DeletionProtectionEnabled": True}}

    def describe_continuous_backups(self, TableName: str, **_: Any) -> dict:
        t = self._get(self._name(TableName), "DescribeContinuousBackups")
        pitr = {"PointInTimeRecoveryStatus": "ENABLED" if t["pitr"] else "DISABLED"}
        if t["pitr"]:
            pitr |= {"EarliestRestorableDateTime": _CREATED, "LatestRestorableDateTime": datetime(2026, 12, 10, 11, 55,
                                                                                                   tzinfo=UTC)}
        return {"ContinuousBackupsDescription": {"ContinuousBackupsStatus": "ENABLED",
                                                 "PointInTimeRecoveryDescription": pitr}}

    def describe_time_to_live(self, TableName: str, **_: Any) -> dict:
        t = self._get(self._name(TableName), "DescribeTimeToLive")
        desc = {"TimeToLiveStatus": "ENABLED", "AttributeName": t["ttl"]} if t["ttl"] else {
            "TimeToLiveStatus": "DISABLED"}
        return {"TimeToLiveDescription": desc}

    def list_tags_of_resource(self, ResourceArn: str, **_: Any) -> dict:
        t = self._get(self._name(ResourceArn), "ListTagsOfResource")
        return {"Tags": [{"Key": k, "Value": v} for k, v in t["tags"].items()]}

    def list_backups(self, TableName: str | None = None, **_: Any) -> dict:
        self.calls.append("ListBackups")
        names = [self._name(TableName)] if TableName else list(self.tables)
        rows = []
        for name in names:
            for i, when in enumerate(self.tables.get(name, {}).get("backups", [])):
                arn = self.arn(name)
                rows.append({"TableName": name, "TableId": f"id-{name}", "TableArn": arn,
                             "BackupArn": f"{arn}/backup/{i:020d}", "BackupName": f"{name}-{when:%Y%m%d}",
                             "BackupCreationDateTime": when, "BackupStatus": "AVAILABLE", "BackupType": "USER",
                             "BackupSizeBytes": self.tables[name]["size"]})
        return {"BackupSummaries": rows}

    def list_tables(self, **_: Any) -> dict:
        self.calls.append("ListTables")
        return {"TableNames": sorted(self.tables)}

    def describe_limits(self, **_: Any) -> dict:
        self.calls.append("DescribeLimits")
        return {"AccountMaxReadCapacityUnits": 80000, "AccountMaxWriteCapacityUnits": 80000,
                "TableMaxReadCapacityUnits": 40000, "TableMaxWriteCapacityUnits": 40000}


def _matches(tags: dict[str, str], tag_filter: dict) -> bool:
    """A tag filter: the key is present, and its value is one of Values when Values is given."""
    key = tag_filter["Key"]
    return key in tags and (not tag_filter.get("Values") or tags[key] in tag_filter["Values"])


class FakeTagging:
    """`get_resources` over a FakeDynamoDb's table tags (the only resource type it knows)."""

    def __init__(self, dynamodb: FakeDynamoDb):
        self.dynamodb = dynamodb

    def get_paginator(self, op: str):
        if op != "get_resources":
            raise AttributeError(op)
        ddb = self.dynamodb

        class _Paginator:
            def paginate(self, ResourceTypeFilters=(), TagFilters=(), **_: Any):
                if list(ResourceTypeFilters) not in ([], ["dynamodb:table"]):
                    yield {"ResourceTagMappingList": []}
                    return
                rows = []
                for name, t in ddb.tables.items():
                    if all(_matches(t["tags"], f) for f in TagFilters):
                        rows.append({"ResourceARN": ddb.arn(name),
                                     "Tags": [{"Key": k, "Value": v} for k, v in t["tags"].items()]})
                yield {"ResourceTagMappingList": rows}

        return _Paginator()

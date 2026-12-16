"""Guard: DynamoDB metadata reads and AWS/DynamoDB metrics, for in-scope tables only; never table data."""

import json

import pytest
from agent_api.guard import ALLOWED_OPERATIONS, check_command
from dbops_core.scope import ScopedDb, ScopedTable, ScopeSet

REGIONS = ("us-east-1", "us-west-2")
UNKNOWN = "unknown database"


def _table(name, region="us-east-1"):
    return ScopedTable(region=region, identifier=name, arn=f"arn:aws:dynamodb:{region}:123:table/{name}",
                       status="ACTIVE", billing_mode="PROVISIONED", size_bytes=0, item_count=0)


SCOPE = ScopeSet(
    [ScopedDb(region="us-east-1", identifier="orders", kind="instance", engine="postgres",
              instance_class="db.t3.micro", status="available", cluster=None, members=(),
              arn="arn:aws:rds:us-east-1:123:db:orders", tagged=True)],
    tables=[_table("orders"), _table("Sessions")])
ARN = "arn:aws:dynamodb:us-east-1:123:table/orders"
TIMES = "--start-time 2026-11-20T00:00:00Z --end-time 2026-11-20T01:00:00Z"
GMS = f"aws cloudwatch get-metric-statistics --metric-name ThrottledRequests {TIMES} --period 300 --statistics Sum"
GMD = f"aws cloudwatch get-metric-data {TIMES} --metric-data-queries"


def check(command):
    return check_command(command, SCOPE, REGIONS)


def mdq(namespace, *dims):
    q = [{"Id": "m1", "MetricStat": {"Metric": {"Namespace": namespace, "MetricName": "ThrottledRequests",
                                               "Dimensions": [{"Name": n, "Value": v} for n, v in dims]},
                                    "Period": 300, "Stat": "Sum"}}]
    return "'" + json.dumps(q) + "'"


ALLOWED = [
    "aws dynamodb describe-table --table-name Sessions",
    f"aws dynamodb describe-table --table-name {ARN}",
    "aws dynamodb describe-table --table-name orders --region us-east-1 --output json",
    "aws dynamodb describe-continuous-backups --table-name orders",
    "aws dynamodb describe-time-to-live --table-name orders",
    f"aws dynamodb list-tags-of-resource --resource-arn {ARN}",
    "aws dynamodb list-backups --table-name orders --backup-type USER",
    ("aws dynamodb list-backups --table-name orders --time-range-lower-bound 2026-11-01T00:00:00Z "
    "--time-range-upper-bound 2026-11-20T00:00:00Z"),
    "aws dynamodb list-tables",
    "aws dynamodb describe-limits",
    f"{GMS} --namespace AWS/DynamoDB --dimensions Name=TableName,Value=orders Name=Operation,Value=PutItem",
    (f"{GMS} --namespace AWS/DynamoDB --dimensions Name=TableName,Value=Sessions "
    "Name=GlobalSecondaryIndexName,Value=by-user"),
    f"{GMD} " + mdq("AWS/DynamoDB", ("TableName", "Sessions")),
    "aws cloudwatch list-metrics --namespace AWS/DynamoDB --dimensions Name=TableName,Value=orders",
    # RDS keeps working with a same-named table in scope
    "aws rds describe-db-instances --db-instance-identifier orders",
    f"{GMS} --namespace AWS/RDS --dimensions Name=DBInstanceIdentifier,Value=orders",
]


@pytest.mark.parametrize("command", ALLOWED)
def test_allowed(command):
    assert check(command) is None


def test_every_dynamodb_operation_is_exercised():
    seen = {c.split()[2] for c in ALLOWED if c.split()[1] == "dynamodb"}
    assert seen == ALLOWED_OPERATIONS["dynamodb"]


REFUSED = [
    ("aws dynamodb describe-table --table-name sessions", UNKNOWN),  # names are case-sensitive
    ("aws dynamodb describe-table --table-name legacy", UNKNOWN),
    ("aws dynamodb describe-table", UNKNOWN),
    ("aws dynamodb describe-continuous-backups", UNKNOWN),
    ("aws dynamodb describe-time-to-live", UNKNOWN),
    ("aws dynamodb list-backups", UNKNOWN),
    ("aws dynamodb list-tags-of-resource", UNKNOWN),
    ("aws dynamodb describe-table --table-name Sessions --region us-west-2", UNKNOWN),
    ("aws dynamodb describe-table --table-name arn:aws:dynamodb:us-east-1:999:table/orders", UNKNOWN),
    ("aws dynamodb describe-table --table-name arn:aws:dynamodb:us-west-2:123:table/orders", UNKNOWN),
    (f"aws dynamodb list-tags-of-resource --resource-arn {ARN}/index/g1", UNKNOWN),
    ("aws dynamodb list-tags-of-resource --resource-arn orders", UNKNOWN),
    ("aws dynamodb list-tags-of-resource --resource-arn arn:aws:rds:us-east-1:123:db:orders", UNKNOWN),
    ("aws dynamodb describe-table --table-name orders --table-name legacy", UNKNOWN),
    ("aws dynamodb list-backups --table-name orders --backup-type BOGUS", "flag not allowed: --backup-type"),
    ("aws dynamodb list-tables --limit 5", "flag not allowed: --limit"),
    ("aws dynamodb list-tables --exclusive-start-table-name a", "flag not allowed: --exclusive-start-table-name"),
    ("aws dynamodb list-backups --table-name orders --exclusive-start-backup-arn x",
     "flag not allowed: --exclusive-start-backup-arn"),
    # RDS commands can't reach a table, nor DynamoDB commands an RDS database
    ("aws rds describe-db-instances --db-instance-identifier Sessions", UNKNOWN),
    # metrics
    (f"{GMS} --namespace AWS/DynamoDB --dimensions Name=Operation,Value=PutItem", UNKNOWN),
    (f"{GMS} --namespace AWS/DynamoDB", UNKNOWN),
    (f"{GMS} --namespace AWS/DynamoDB --dimensions Name=TableName,Value=legacy", UNKNOWN),
    (f"{GMS} --namespace AWS/DynamoDB --dimensions Name=TableName,Value=sessions", UNKNOWN),
    (f"{GMS} --namespace AWS/RDS --dimensions Name=TableName,Value=orders", UNKNOWN),
    (f"{GMS} --namespace AWS/DynamoDB --dimensions Name=DBInstanceIdentifier,Value=orders", UNKNOWN),
    (f"{GMS} --namespace AWS/DynamoDB --dimensions Name=TableName,Value=orders Name=Foo,Value=x", UNKNOWN),
    (f"{GMS} --namespace AWS/EC2 --dimensions Name=TableName,Value=orders", UNKNOWN),
    (f"{GMD} " + mdq("AWS/DynamoDB", ("TableName", "legacy")), UNKNOWN),
    (f"{GMD} " + mdq("AWS/DynamoDB", ("Operation", "Query")), UNKNOWN),
    (f"{GMD} " + mdq("AWS/RDS", ("TableName", "orders")), UNKNOWN),
    ("aws cloudwatch list-metrics --namespace AWS/DynamoDB --dimensions Name=TableName,Value=legacy", UNKNOWN),
]


@pytest.mark.parametrize(("command", "reason"), REFUSED)
def test_refused(command, reason):
    assert check(command) == reason


@pytest.mark.parametrize("op", ["scan", "query", "get-item", "batch-get-item", "transact-get-items",
                                "execute-statement", "batch-execute-statement", "execute-transaction",
                                "export-table-to-point-in-time", "put-item", "delete-table", "update-table"])
def test_data_and_write_operations_refused(op):
    assert check(f"aws dynamodb {op} --table-name orders") == f"operation not allowed: dynamodb {op}"


def test_stream_reads_refused():
    assert check("aws dynamodbstreams get-records --shard-iterator x") == \
        "operation not allowed: dynamodbstreams get-records"

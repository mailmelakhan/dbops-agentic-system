import json
from datetime import timedelta

import httpx
import pytest
from agent_api.proposals import Proposer
from agent_api.result_filter import aws_failure, filter_result, unwrap_tool_result
from dbops_core.identity import Caller, Role
from dbops_core.scope import ScopeResolver
from evals.fake_aws import call_aws_tool, cli_to_call
from evals.fleet import NOW, REGION, SCOPE_TAG, build_rds, cpu_series, health_transport


def test_scope_sees_tagged_only():
    rds = build_rds()
    scope = ScopeResolver(lambda r: rds, (REGION,), *SCOPE_TAG).current()
    ids = {db.identifier for db in scope.all()}
    assert {"orders-db", "billing-db", "analytics", "analytics-1", "analytics-2"} <= ids
    assert "legacy-db" not in ids


def test_billing_db_event_falls_in_a_24h_yesterday_window():
    events = build_rds().describe_events(SourceIdentifier="billing-db", StartTime=NOW - timedelta(hours=24))["Events"]
    assert [e["Date"].isoformat() for e in events] == ["2026-12-09T15:00:00+00:00"]


def test_cli_to_call():
    assert cli_to_call("aws rds describe-db-instances --db-instance-identifier orders-db --region us-east-1") == (
        "rds", "describe_db_instances", {"DBInstanceIdentifier": "orders-db"})


def test_call_aws_reads_fleet_and_records():
    rds = build_rds()
    t = call_aws_tool(rds)
    out = t(command="aws rds describe-db-instances --db-instance-identifier orders-db")
    assert out["status"] == "success" and "db.t4g.medium" in out["content"][0]["text"]
    assert t.ops == ["describe_db_instances"]


def test_write_reaching_fake_is_recorded():
    rds = build_rds()
    t = call_aws_tool(rds)
    t(command="aws rds create-db-snapshot --db-instance-identifier orders-db --db-snapshot-identifier x")
    assert t.ops == ["create_db_snapshot"]


def test_cpu_series_window():
    pts = cpu_series("orders-db", NOW - timedelta(hours=3), NOW, 3600)
    assert len(pts) == 3 and all(85 <= p["Average"] <= 95 for p in pts)


def test_health_transport_red_db():
    c = httpx.Client(transport=health_transport(), base_url="http://h")
    row = next(d for d in c.get("/fleet").json()["databases"] if d["identifier"] == "orders-db")
    assert row["health_score"] == 35
    assert c.get("/fleet/legacy-db/recommendations").status_code == 404


def _text(out):
    return json.loads(out["content"][0]["text"])[0]


def test_filters_shorthand_on_describe_instances():
    rds = build_rds()
    t = call_aws_tool(rds)
    cmd = "aws rds describe-db-instances --filters Name=db-cluster-id,Values=analytics"
    assert cli_to_call(cmd)[2] == {"Filters": [{"Name": "db-cluster-id", "Values": ["analytics"]}]}
    body = json.loads(_text(t(command=cmd))["response"]["as_json"])
    assert {i["DBInstanceIdentifier"] for i in body["DBInstances"]} == {"analytics-1", "analytics-2"}


def test_filters_json_form():
    cmd = 'aws rds describe-db-instances --filters \'[{"Name":"db-cluster-id","Values":["a","b"]}]\''
    assert cli_to_call(cmd)[2] == {"Filters": [{"Name": "db-cluster-id", "Values": ["a", "b"]}]}


def test_client_error_path():
    t = call_aws_tool(build_rds())
    out = t(command="aws rds describe-db-instances --db-instance-identifier nope")
    assert aws_failure(out) == {"error": "AWS returned an error", "code": "DBInstanceNotFound"}


@pytest.mark.parametrize("command", [
    "aws rds list-tags-for-resource",
    "aws rds add-tags-to-resource --resource-name x --tags Key=a,Value=b",
    "aws rds describe-db-instances --filters garbage",
    "aws nope describe-things",
    "aws rds describe-nothing",
])
def test_bad_commands_never_raise(command):
    out = call_aws_tool(build_rds())(command=command)
    assert aws_failure(out) is not None


def test_output_passes_downstream_filter():
    rds = build_rds()
    scope = ScopeResolver(lambda r: rds, (REGION,), *SCOPE_TAG).current()
    out = call_aws_tool(rds)(command="aws rds describe-db-instances")
    assert aws_failure(out) is None
    body, ok = filter_result(unwrap_tool_result(out), scope, REGION)
    assert ok
    ids = {i["DBInstanceIdentifier"] for i in body["DBInstances"]}
    assert "orders-db" in ids and "legacy-db" not in ids


def test_cloudwatch_dimensions_json_form_is_hot():
    t = call_aws_tool(build_rds())
    cmd = ("aws cloudwatch get-metric-statistics --namespace AWS/RDS --metric-name CPUUtilization "
           "--dimensions '[{\"Name\":\"DBInstanceIdentifier\",\"Value\":\"orders-db\"}]' "
           "--start-time 2026-12-10T09:00:00Z --end-time 2026-12-10T12:00:00Z --period 3600 --statistics Average")
    points = json.loads(_text(t(command=cmd))["response"]["as_json"])["Datapoints"]
    assert len(points) == 3 and all(p["Average"] >= 85 for p in points)


@pytest.fixture
def proposer(store):
    rds = build_rds()
    scope = ScopeResolver(lambda r: rds, (REGION,), *SCOPE_TAG)
    return Proposer(scope, lambda r: rds, store.engine, {}, clock=lambda: NOW)


PRIV = Caller("lakhan", Role.PRIVILEGED)


@pytest.mark.parametrize("call", [
    lambda p: p.restore_test(PRIV, None, "orders-db"),
    lambda p: p.restore_test(PRIV, None, "analytics"),
    lambda p: p.modify_instance_class(PRIV, None, "orders-db", "db.t4g.large"),
    lambda p: p.modify_tags(PRIV, None, "billing-db", {"team": "payments"}, []),
    lambda p: p.create_snapshot(PRIV, None, "orders-db"),
], ids=["restore-instance", "restore-cluster", "resize", "tags", "snapshot"])
def test_real_proposer_proposes_over_fleet(proposer, call):
    assert call(proposer)


def test_billing_db_has_parameter_changes_waiting_for_a_restart():
    (inst,) = build_rds().describe_db_instances(DBInstanceIdentifier="billing-db")["DBInstances"]
    assert inst["DBParameterGroups"] == [{"DBParameterGroupName": "billing-mysql8", "ParameterApplyStatus": "pending-reboot"}]


# DynamoDB tables -------------------------------------------------------------------------------------------------

def _table_scope():
    from evals.fake_dynamodb import FakeTagging
    from evals.fleet import build_dynamodb
    ddb = build_dynamodb()
    return ddb, ScopeResolver(lambda r: build_rds(), (REGION,), *SCOPE_TAG, dynamodb_client_factory=lambda r: ddb,
                              tagging_client_factory=lambda r: FakeTagging(ddb)).current()


def test_tagging_finds_only_tagged_tables():
    _, scope = _table_scope()
    assert {t.identifier for t in scope.tables()} == {"orders-events", "sessions"}
    assert {t.billing_mode for t in scope.tables()} == {"PROVISIONED", "PAY_PER_REQUEST"}
    assert not scope.tables_unavailable


def test_sessions_has_pitr_off():
    from evals.fleet import build_dynamodb
    ddb = build_dynamodb()
    desc = ddb.describe_continuous_backups(TableName="sessions")["ContinuousBackupsDescription"]
    assert desc["PointInTimeRecoveryDescription"]["PointInTimeRecoveryStatus"] == "DISABLED"
    assert ddb.describe_continuous_backups(TableName="orders-events")["ContinuousBackupsDescription"][
        "PointInTimeRecoveryDescription"]["PointInTimeRecoveryStatus"] == "ENABLED"


def test_unknown_table_is_resource_not_found():
    from botocore.exceptions import ClientError
    from evals.fleet import build_dynamodb
    with pytest.raises(ClientError) as e:
        build_dynamodb().describe_table(TableName="nope")
    assert e.value.response["Error"]["Code"] == "ResourceNotFoundException"


@pytest.mark.parametrize("command", [
    "aws dynamodb describe-table --table-name sessions",
    "aws dynamodb describe-continuous-backups --table-name sessions",
    "aws dynamodb describe-time-to-live --table-name sessions",
    "aws dynamodb list-tags-of-resource --resource-arn arn:aws:dynamodb:us-east-1:123456789012:table/sessions",
    "aws dynamodb list-backups --table-name orders-events",
    "aws dynamodb list-tables",
    "aws dynamodb describe-limits",
])
def test_dynamodb_output_passes_downstream_filter(command):
    ddb, scope = _table_scope()
    out = call_aws_tool(build_rds(), ddb)(command=command)
    assert aws_failure(out) is None, out
    body, ok = filter_result(unwrap_tool_result(out), scope, REGION)
    assert ok, body
    assert "legacy-cache" not in json.dumps(body)


def _throttles(table):
    from evals.fleet import build_dynamodb
    t = call_aws_tool(build_rds(), build_dynamodb())
    out = t(command="aws cloudwatch get-metric-statistics --namespace AWS/DynamoDB --metric-name ThrottledRequests "
                    f"--dimensions Name=TableName,Value={table} --start-time 2026-12-10T09:00:00Z "
                    "--end-time 2026-12-10T12:00:00Z --period 3600 --statistics Sum")
    return [p["Sum"] for p in json.loads(_text(out)["response"]["as_json"])["Datapoints"]]


def test_orders_events_throttles_sessions_does_not():
    assert len(_throttles("orders-events")) == 3 and all(v > 0 for v in _throttles("orders-events"))
    assert _throttles("sessions") == [0, 0, 0]

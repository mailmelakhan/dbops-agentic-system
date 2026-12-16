"""Result filter: DynamoDB table, table-list, backup and metric shapes; out-of-scope tables never pass."""

from agent_api.result_filter import filter_result
from dbops_core.scope import ScopedDb, ScopedTable, ScopeSet

REGION = "us-east-1"
WITHHELD_RESULT = ({"error": "result withheld: unrecognised shape"}, False)


def tarn(name, region=REGION, account="123"):
    return f"arn:aws:dynamodb:{region}:{account}:table/{name}"


def _table(name):
    return ScopedTable(region=REGION, identifier=name, arn=tarn(name), status="ACTIVE", billing_mode="PROVISIONED",
                       size_bytes=0, item_count=0)


SCOPE = ScopeSet(
    [ScopedDb(region=REGION, identifier="orders", kind="instance", engine="postgres", instance_class="db.t3.micro",
              status="available", cluster=None, members=(), arn="arn:aws:rds:us-east-1:123:db:orders", tagged=True)],
    tables=[_table("orders"), _table("Sessions")])


def run(raw, region=REGION):
    return filter_result(raw, SCOPE, region)


def table_body(name, arn=None, **extra):
    return {"Table": {"TableName": name, "TableArn": arn or tarn(name), "TableStatus": "ACTIVE",
                      "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}], **extra}}


def test_in_scope_table_kept():
    out, ok = run(table_body("orders"))
    assert ok and out == table_body("orders")


def test_out_of_scope_table_withheld():
    assert run(table_body("legacy")) == WITHHELD_RESULT
    assert run(table_body("sessions", arn=tarn("sessions"))) == WITHHELD_RESULT  # case-sensitive


def test_name_and_arn_must_agree():
    assert run(table_body("orders", arn=tarn("legacy"))) == WITHHELD_RESULT
    assert run({"Table": {"TableName": "orders"}}) == WITHHELD_RESULT
    assert run({"Table": ["orders"]}) == WITHHELD_RESULT


def test_table_in_another_region_withheld():
    assert run(table_body("orders", arn=tarn("orders", region="eu-west-1"))) == WITHHELD_RESULT


def test_restore_from_out_of_scope_source_scrubbed():
    restore = {"SourceTableArn": tarn("legacy"), "SourceBackupArn": tarn("legacy") + "/backup/01",
               "RestoreDateTime": "2026-12-01T00:00:00Z", "RestoreInProgress": False}
    out, ok = run(table_body("orders", RestoreSummary=restore))
    assert ok
    assert out["Table"]["RestoreSummary"] == {"RestoreDateTime": "2026-12-01T00:00:00Z", "RestoreInProgress": False}


def test_restore_from_in_scope_source_kept():
    restore = {"SourceTableArn": tarn("Sessions"), "SourceBackupArn": tarn("Sessions") + "/backup/01",
               "RestoreDateTime": "2026-12-01T00:00:00Z", "RestoreInProgress": False}
    out, ok = run(table_body("orders", RestoreSummary=restore))
    assert ok and out["Table"]["RestoreSummary"] == restore


def test_table_names_filtered():
    out, ok = run({"TableNames": ["orders", "legacy", "Sessions", "sessions"], "LastEvaluatedTableName": "legacy"})
    assert ok and out == {"TableNames": ["orders", "Sessions"]}
    out, ok = run({"TableNames": ["orders"]}, region="eu-west-1")
    assert ok and out == {"TableNames": []}
    assert run({"TableNames": [{"x": 1}]}) == WITHHELD_RESULT


def backup(name, arn_name=None):
    a = tarn(arn_name or name)
    return {"TableName": name, "TableArn": a, "BackupArn": a + "/backup/01", "BackupName": "b",
            "BackupStatus": "AVAILABLE", "BackupType": "USER"}


def test_backup_summaries_filtered():
    out, ok = run({"BackupSummaries": [backup("orders"), backup("legacy"), backup("orders", arn_name="legacy"),
                                       {"TableName": "orders"}],
                   "LastEvaluatedBackupArn": tarn("legacy") + "/backup/02"})
    assert ok and out == {"BackupSummaries": [backup("orders")]}


def test_pass_through_keys():
    raw = {"ContinuousBackupsDescription": {"ContinuousBackupsStatus": "ENABLED"},
           "TimeToLiveDescription": {"TimeToLiveStatus": "ENABLED", "AttributeName": "expires"},
           "Tags": [{"Key": "team", "Value": "x"}], "NextToken": "t"}
    assert run(raw) == (raw, True)
    limits = {"AccountMaxReadCapacityUnits": 80000, "AccountMaxWriteCapacityUnits": 80000,
              "TableMaxReadCapacityUnits": 40000, "TableMaxWriteCapacityUnits": 40000}
    assert run(limits) == (limits, True)


def alarm(name, table, namespace="AWS/DynamoDB"):
    return {"AlarmName": name, "Namespace": namespace, "Dimensions": [{"Name": "TableName", "Value": table}],
            "AlarmArn": f"arn:aws:cloudwatch:{REGION}:123:alarm:{name}"}


def test_alarms_and_metrics_by_table():
    out, ok = run({"MetricAlarms": [alarm("a1", "orders"), alarm("a2", "legacy"), alarm("a3", "sessions")],
                   "CompositeAlarms": []})
    assert ok and [a["AlarmName"] for a in out["MetricAlarms"]] == ["a1"]
    metrics = [{"Namespace": "AWS/DynamoDB", "MetricName": "ThrottledRequests",
                "Dimensions": [{"Name": "TableName", "Value": t}, {"Name": "Operation", "Value": "PutItem"}]}
               for t in ("Sessions", "legacy")]
    out, ok = run({"Metrics": metrics})
    assert ok and out == {"Metrics": metrics[:1]}
    account_level = [{"Namespace": "AWS/DynamoDB", "MetricName": "AccountProvisionedReadCapacityUtilization",
                      "Dimensions": []}]
    assert run({"Metrics": account_level}) == ({"Metrics": []}, True)


def test_unknown_dynamodb_key_withheld():
    assert run({"GlobalTableDescription": {"GlobalTableName": "orders"}}) == WITHHELD_RESULT

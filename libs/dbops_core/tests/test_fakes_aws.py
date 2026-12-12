from datetime import UTC, datetime, timedelta

import pytest
from botocore.exceptions import ClientError
from dbops_core_testing.fakes_aws import FakeCloudWatch, FakePI, FakeSNS, FakeSQS

T0 = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
DIMS = {"DBInstanceIdentifier": "pg-1"}


def _query(qid="q1", period=3600, stat="Average", metric="CPUUtilization"):
    return {"Id": qid, "MetricStat": {"Metric": {"Namespace": "AWS/RDS", "MetricName": metric, "Dimensions": [
        {"Name": "DBInstanceIdentifier", "Value": "pg-1"}]}, "Period": period, "Stat": stat}}


def test_get_metric_data_buckets_minutes_into_hours_newest_first():
    cw = FakeCloudWatch("us-east-1")
    cw.put_series("AWS/RDS", "CPUUtilization", DIMS, [(T0 + timedelta(minutes=m), float(m % 60)) for m in range(120)])
    res = cw.get_metric_data(MetricDataQueries=[_query()], StartTime=T0, EndTime=T0 + timedelta(hours=2))
    r = res["MetricDataResults"][0]
    assert r["Id"] == "q1" and r["StatusCode"] == "Complete"
    assert r["Timestamps"] == [T0 + timedelta(hours=1), T0]
    assert r["Values"] == [29.5, 29.5]
    mx = cw.get_metric_data(MetricDataQueries=[_query(stat="Maximum")], StartTime=T0, EndTime=T0 + timedelta(hours=1))
    assert mx["MetricDataResults"][0]["Values"] == [59.0]
    assert cw.calls[0][0] == "get_metric_data"


def test_get_metric_data_pages_past_500_and_limits_queries():
    cw = FakeCloudWatch("us-east-1")
    cw.put_series("AWS/RDS", "CPUUtilization", DIMS, [(T0 + timedelta(minutes=m), 1.0) for m in range(600)])
    kw = {"MetricDataQueries": [_query(period=60)], "StartTime": T0, "EndTime": T0 + timedelta(hours=11)}
    first = cw.get_metric_data(**kw)
    assert len(first["MetricDataResults"][0]["Values"]) == 500 and first["NextToken"]
    second = cw.get_metric_data(**kw, NextToken=first["NextToken"])
    assert len(second["MetricDataResults"][0]["Values"]) == 100 and "NextToken" not in second
    with pytest.raises(AssertionError):
        cw.get_metric_data(MetricDataQueries=[_query(f"q{i}") for i in range(501)], StartTime=T0, EndTime=T0)


def test_alarms_prefix_state_tags_and_fail_next():
    cw = FakeCloudWatch("us-east-1")
    for name in ("dbops-a", "dbops-b", "other"):
        cw.put_metric_alarm(AlarmName=name, Threshold=1.0)
    assert {a["AlarmName"] for a in cw.describe_alarms(AlarmNamePrefix="dbops-")["MetricAlarms"]} == {"dbops-a", "dbops-b"}
    alarm = cw.describe_alarms(AlarmNamePrefix="other")["MetricAlarms"][0]
    assert alarm["StateValue"] == "INSUFFICIENT_DATA" and alarm["Threshold"] == 1.0
    cw.set_alarm_state(AlarmName="other", StateValue="ALARM", StateReason="test")
    assert cw.describe_alarms(AlarmNamePrefix="other")["MetricAlarms"][0]["StateValue"] == "ALARM"
    cw.tag_resource(ResourceARN=alarm["AlarmArn"], Tags=[{"Key": "k", "Value": "v"}])
    assert cw.list_tags_for_resource(ResourceARN=alarm["AlarmArn"])["Tags"] == [{"Key": "k", "Value": "v"}]
    cw.delete_alarms(AlarmNames=["dbops-a"])
    assert len(cw.describe_alarms()["MetricAlarms"]) == 2
    cw.page_size = 1
    page = cw.describe_alarms()
    assert len(page["MetricAlarms"]) == 1 and page["NextToken"]
    cw.fail_next("describe_alarms", "Throttling")
    with pytest.raises(ClientError):
        cw.describe_alarms()


def test_pi_shapes_and_errors():
    pi = FakePI()
    pi.set_load("db-X", 2.0, [("select 1", 1.5), ("select 2", 0.25), ("select 3", 0.75)])
    keys = pi.describe_dimension_keys(ServiceType="RDS", Identifier="db-X", Metric="db.load.avg",
                                      GroupBy={"Group": "db.sql_tokenized", "Limit": 2},
                                      StartTime=T0, EndTime=T0 + timedelta(hours=1))["Keys"]
    assert [k["Dimensions"]["db.sql_tokenized.statement"] for k in keys] == ["select 1", "select 3"]
    assert keys[0]["Total"] == 1.5
    pts = pi.get_resource_metrics(ServiceType="RDS", Identifier="db-X", StartTime=T0, EndTime=T0 + timedelta(hours=1),
                                  PeriodInSeconds=60, MetricQueries=[{"Metric": "db.load.avg"}])["MetricList"][0]
    assert pts["Key"] == {"Metric": "db.load.avg"} and pts["DataPoints"][0]["Value"] == 2.0
    pi.disable("db-X")
    for call in (lambda: pi.get_resource_metrics(ServiceType="RDS", Identifier="db-X", StartTime=T0, EndTime=T0,
                                                 PeriodInSeconds=60, MetricQueries=[{"Metric": "db.load.avg"}]),
                 lambda: pi.describe_dimension_keys(ServiceType="RDS", Identifier="pg-1", Metric="db.load.avg",
                                                    GroupBy={"Group": "db.sql_tokenized"}, StartTime=T0, EndTime=T0)):
        with pytest.raises(ClientError) as e:
            call()
        assert e.value.response["Error"]["Code"] == "NotAuthorizedException"



_PI_STMTS = [
    {"id": "S1", "text": "UPDATE t SET a = ?", "load": 1.0,
     "stats": {"calls_per_sec": 2.0, "db.sql_tokenized.stats.rows_per_call.avg": 1.0},
     "users": {"app": 0.75, "batch": 0.25}, "waits": {"CPU": 0.4, "Lock:tuple": 0.6}},
    {"id": "S2", "text": "SELECT ?", "load": 0.5, "stats": None, "users": {"batch": 0.5}, "waits": {"CPU": 0.5}},
]
_KW = {"ServiceType": "RDS", "Identifier": "db-X", "StartTime": T0, "EndTime": T0 + timedelta(minutes=3)}


def test_pi_statements_honour_partition_by_and_additional_metrics():
    pi = FakePI()
    pi.set_statements("db-X", _PI_STMTS)
    extra = ["db.sql_tokenized.stats.calls_per_sec.avg", "db.sql_tokenized.stats.rows_per_call.avg"]
    res = pi.describe_dimension_keys(**_KW, Metric="db.load.avg", GroupBy={"Group": "db.sql_tokenized", "Limit": 25},
                                     PartitionBy={"Group": "db.user"}, AdditionalMetrics=extra)
    names = [pk["Dimensions"]["db.user.name"] for pk in res["PartitionKeys"]]
    assert sorted(names) == ["app", "batch"]
    s1, s2 = res["Keys"]
    assert s1["Dimensions"] == {"db.sql_tokenized.id": "S1", "db.sql_tokenized.statement": "UPDATE t SET a = ?"}
    assert s1["Total"] == 1.0 and dict(zip(names, s1["Partitions"])) == {"app": 0.75, "batch": 0.25}
    assert s1["AdditionalMetrics"] == dict(zip(extra, [2.0, 1.0]))  # short or full stat names
    assert "AdditionalMetrics" not in s2 and dict(zip(names, s2["Partitions"])) == {"app": 0.0, "batch": 0.5}
    waits = pi.describe_dimension_keys(**_KW, Metric="db.load.avg", GroupBy={"Group": "db.sql_tokenized", "Limit": 1},
                                       PartitionBy={"Group": "db.wait_event"})
    assert [k["Dimensions"]["db.sql_tokenized.id"] for k in waits["Keys"]] == ["S1"]
    assert {pk["Dimensions"]["db.wait_event.name"] for pk in waits["PartitionKeys"]} == {"CPU", "Lock:tuple"}
    assert "AdditionalMetrics" not in waits["Keys"][0]
    assert [op for op, _ in pi.calls] == ["describe_dimension_keys"] * 2


def test_pi_counters_available_metrics_and_grouped_load():
    pi = FakePI()
    pi.set_statements("db-X", _PI_STMTS)
    pi.set_counters("db-X", {"db.User.numbackends": [3.0, 4.0, 5.0], "db.Concurrency.deadlocks": [0.0, 1.0, 0.0]})
    avail = pi.list_available_resource_metrics(ServiceType="RDS", Identifier="db-X", MetricTypes=["db"])
    assert {m["Metric"] for m in avail["Metrics"]} == {"db.User.numbackends", "db.Concurrency.deadlocks"}
    res = pi.get_resource_metrics(**_KW, PeriodInSeconds=60, MetricQueries=[
        {"Metric": "db.load.avg"}, {"Metric": "db.load.avg", "GroupBy": {"Group": "db.wait_event", "Limit": 10}},
        {"Metric": "db.User.numbackends.avg"}, {"Metric": "db.Concurrency.deadlocks.sum"}])
    by_key = {(e["Key"]["Metric"], tuple((e["Key"].get("Dimensions") or {}).values())):
              [p["Value"] for p in e["DataPoints"]] for e in res["MetricList"]}
    assert by_key[("db.load.avg", ())] == [1.5] * 3  # the statements' load when no set_load
    assert by_key[("db.load.avg", ("CPU",))] == [0.9] * 3
    assert by_key[("db.load.avg", ("Lock:tuple",))] == [0.6] * 3
    assert by_key[("db.User.numbackends.avg", ())] == [3.0, 4.0, 5.0]
    assert by_key[("db.Concurrency.deadlocks.sum", ())] == [0.0, 1.0, 0.0]
    stamps = [p["Timestamp"] for e in res["MetricList"] if e["Key"]["Metric"] == "db.User.numbackends.avg"
              for p in e["DataPoints"]]
    assert stamps == [T0, T0 + timedelta(minutes=1), T0 + timedelta(minutes=2)]
    with pytest.raises(ClientError) as e:  # a counter PI doesn't report for this instance
        pi.get_resource_metrics(**_KW, PeriodInSeconds=60, MetricQueries=[{"Metric": "db.state.idle_count.avg"}])
    assert e.value.response["Error"]["Code"] == "InvalidArgumentException"
    pi.disable("db-X")
    with pytest.raises(ClientError) as e:
        pi.list_available_resource_metrics(ServiceType="RDS", Identifier="db-X", MetricTypes=["db"])
    assert e.value.response["Error"]["Code"] == "NotAuthorizedException"
    assert [op for op, _ in pi.calls] == ["list_available_resource_metrics", "get_resource_metrics",
                                          "get_resource_metrics", "list_available_resource_metrics"]


def test_pi_set_load_overrides_total_and_keeps_part4_shape():
    pi = FakePI()
    pi.set_load("db-X", 2.0, [("select 1", 1.5)])
    res = pi.get_resource_metrics(**_KW, PeriodInSeconds=60, MetricQueries=[{"Metric": "db.load.avg"}])
    assert len(res["MetricList"]) == 1 and [p["Value"] for p in res["MetricList"][0]["DataPoints"]] == [2.0] * 3
    keys = pi.describe_dimension_keys(**_KW, Metric="db.load.avg", GroupBy={"Group": "db.sql_tokenized", "Limit": 25},
                                      PartitionBy={"Group": "db.user"})
    assert keys["Keys"][0]["Dimensions"]["db.sql_tokenized.statement"] == "select 1"
    assert pi.list_available_resource_metrics(ServiceType="RDS", Identifier="db-X", MetricTypes=["db"])["Metrics"] == []


def test_sqs_redelivers_undeleted_message_after_make_visible():
    sqs = FakeSQS()
    mid = sqs.send("q", "hello")
    got = sqs.receive_message(QueueUrl="q", WaitTimeSeconds=0, MaxNumberOfMessages=10)["Messages"]
    assert got[0]["MessageId"] == mid and got[0]["Body"] == "hello"
    assert not sqs.receive_message(QueueUrl="q", WaitTimeSeconds=0, MaxNumberOfMessages=10).get("Messages")
    sqs.make_visible()
    again = sqs.receive_message(QueueUrl="q", WaitTimeSeconds=0, MaxNumberOfMessages=10)["Messages"]
    assert again[0]["MessageId"] == mid
    sqs.delete_message(QueueUrl="q", ReceiptHandle=again[0]["ReceiptHandle"])
    assert sqs.deleted == {mid}
    sqs.make_visible()
    assert not sqs.receive_message(QueueUrl="q", WaitTimeSeconds=0, MaxNumberOfMessages=10).get("Messages")


def test_sqs_change_visibility_zero_makes_visible():
    sqs = FakeSQS()
    sqs.send("q", "x")
    msg = sqs.receive_message(QueueUrl="q", WaitTimeSeconds=0, MaxNumberOfMessages=1)["Messages"][0]
    sqs.change_message_visibility(QueueUrl="q", ReceiptHandle=msg["ReceiptHandle"], VisibilityTimeout=0)
    assert len(sqs.receive_message(QueueUrl="q", WaitTimeSeconds=0, MaxNumberOfMessages=1)["Messages"]) == 1


def test_sns_publish_and_fail_next():
    sns = FakeSNS()
    sns.publish(TopicArn="arn:t", Subject="s", Message="m")
    assert sns.published == [{"TopicArn": "arn:t", "Subject": "s", "Message": "m"}]
    sns.fail_next("AuthorizationError")
    with pytest.raises(ClientError) as e:
        sns.publish(TopicArn="arn:t", Subject="s", Message="m")
    assert e.value.response["Error"]["Code"] == "AuthorizationError"
    assert len(sns.published) == 1
    sns.publish(TopicArn="arn:t", Subject="s", Message="m2")
    assert len(sns.published) == 2

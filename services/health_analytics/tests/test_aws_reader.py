from datetime import UTC, datetime, timedelta

import pytest
from dbops_core.scope import ScopedDb
from dbops_core_testing.fakes_aws import FakeCloudWatch, FakePI
from dbops_core_testing.fakes_rds import FakeRds
from health_analytics import denominators
from health_analytics.aws import AwsReader, CredentialFailure, client_factory, is_credential_error
from health_analytics.model import PiReading

REGION = "us-east-1"
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
GIB = 1024**3


@pytest.fixture
def aws():
    return FakeRds(), FakeCloudWatch(), FakePI()


def _reader(aws) -> AwsReader:
    rds, cw, pi = aws
    return AwsReader(lambda r: rds, lambda r: cw, lambda r: pi, "env", window_days=7, fit_days=14)


def _inst(item: dict) -> ScopedDb:
    cluster = item.get("DBClusterIdentifier")
    return ScopedDb(region=REGION, identifier=item["DBInstanceIdentifier"], kind="instance", engine=item["Engine"],
                    instance_class=item["DBInstanceClass"], status=item["DBInstanceStatus"], cluster=cluster,
                    members=(), arn=item["DBInstanceArn"], tagged=cluster is None)


def _cluster(item: dict, members: tuple = ()) -> ScopedDb:
    return ScopedDb(region=REGION, identifier=item["DBClusterIdentifier"], kind="cluster", engine=item["Engine"],
                    instance_class=None, status=item["Status"], cluster=None, members=members,
                    arn=item["DBClusterArn"], tagged=True)


def _series(cw, metric: str, ident: str, value: float, minutes: int = 60, dim: str = "DBInstanceIdentifier"):
    pts = [(NOW - timedelta(minutes=m), value) for m in range(1, minutes + 1)]
    cw.put_series("AWS/RDS", metric, {dim: ident}, pts)


def _read(aws, dbs):
    return _reader(aws).read_region(REGION, dbs, NOW)


def test_fields_mapped(aws):
    rds, _, _ = aws
    restorable = datetime(2026, 12, 8, 11, 55, tzinfo=UTC)
    a = rds.add_instance("orders", tags={"env": "prod"}, instance_class="db.m5.large", allocated_gib=200,
                         max_allocated_gib=500, backup_retention=5, latest_restorable=restorable)
    b = rds.add_instance("billing", status="modifying")
    due = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
    rds.add_pending_action(a["DBInstanceArn"], "system-update", forced_apply_date=due)
    out = _read(aws, [_inst(a), _inst(b)])
    assert set(out) == {(REGION, "instance", "orders"), (REGION, "instance", "billing")}
    r = out[(REGION, "instance", "orders")]
    assert (r.status, r.engine, r.instance_class, r.env) == ("available", "postgres", "db.m5.large", "prod")
    assert (r.allocated_gib, r.max_allocated_gib, r.backup_retention) == (200, 500, 5)
    assert r.latest_restorable == restorable and r.latest_restorable.tzinfo is not None
    assert r.forced_maintenance_due == due and r.forced_maintenance_due.tzinfo is not None
    assert r.class_memory_bytes == 8 * GIB
    assert r.errors == []
    other = out[(REGION, "instance", "billing")]
    assert (other.env, other.status, other.max_allocated_gib, other.forced_maintenance_due) == (
        "untagged", "modifying", None, None)
    assert other.pi is not None and other.pi.enabled is False


def test_one_describe_per_region(aws):
    rds, _, _ = aws
    dbs = [_inst(rds.add_instance(f"db{i}")) for i in range(3)]
    _read(aws, dbs)
    ops = [op for op, _ in rds.calls]
    assert ops.count("describe_db_instances") == 1
    assert ops.count("describe_pending_maintenance_actions") == 1
    assert "describe_db_clusters" not in ops


def test_latency_converted_to_ms_and_series_oldest_first(aws):
    rds, cw, _ = aws
    a = rds.add_instance("orders")
    _series(cw, "ReadLatency", "orders", 0.004)
    _series(cw, "WriteLatency", "orders", 0.010)
    pts = [(NOW - timedelta(minutes=m), float(m)) for m in range(1, 61)]  # older = larger
    cw.put_series("AWS/RDS", "CPUUtilization", {"DBInstanceIdentifier": "orders"}, pts)
    r = _read(aws, [_inst(a)])[(REGION, "instance", "orders")]
    assert r.minute["read_latency_ms"] == pytest.approx([4.0] * 60)
    assert r.minute["write_latency_ms"] == pytest.approx([10.0] * 60)
    assert r.minute["cpu"] == [float(m) for m in range(60, 0, -1)]
    assert r.hourly["cpu"]  # the same data also feeds the hourly means
    assert "commit_latency_ms" not in r.minute


def test_storage_used_bytes_derived_from_free_minimum(aws):
    rds, cw, _ = aws
    a = rds.add_instance("orders", allocated_gib=100)
    day = NOW.replace(hour=0, minute=0)
    pts = []
    for d in range(3):  # two points a day; the Minimum free gives the Maximum used
        base = day - timedelta(days=2 - d)
        pts += [(base + timedelta(hours=1), (60 - d) * GIB), (base + timedelta(hours=2), (50 - d) * GIB)]
    cw.put_series("AWS/RDS", "FreeStorageSpace", {"DBInstanceIdentifier": "orders"}, pts)
    _series(cw, "FreeStorageSpace", "orders", 40 * GIB, minutes=5)
    r = _read(aws, [_inst(a)])[(REGION, "instance", "orders")]
    assert r.daily_used_bytes == [50 * GIB, 51 * GIB, 60 * GIB]
    assert r.hourly_used_bytes == [41 * GIB, 51 * GIB, 42 * GIB, 52 * GIB, 60 * GIB]  # last 48 h only
    assert r.minute["free_storage_bytes"][-1] == 40 * GIB


def test_metric_pages_merged_by_id(aws):
    rds, cw, _ = aws
    cw.page_size = 7
    a = rds.add_instance("orders")
    b = rds.add_instance("billing")
    _series(cw, "CPUUtilization", "orders", 10.0)
    _series(cw, "CPUUtilization", "billing", 20.0)
    out = _read(aws, [_inst(a), _inst(b)])
    assert out[(REGION, "instance", "orders")].minute["cpu"] == [10.0] * 60
    assert out[(REGION, "instance", "billing")].minute["cpu"] == [20.0] * 60
    assert any(c[1].get("NextToken") for c in cw.calls if c[0] == "get_metric_data")


def test_aurora_member_metrics_and_cluster_reading(aws):
    rds, cw, _ = aws
    cl = rds.add_cluster("shop", tags={"env": "prod"}, backup_retention=3)
    m = rds.add_instance("shop-1", engine="aurora-postgresql", instance_class="db.r6g.large", cluster="shop")
    rds.add_pending_action(cl["DBClusterArn"], "system-update", forced_apply_date=datetime(2026, 12, 9, tzinfo=UTC))
    _series(cw, "CommitLatency", "shop-1", 3.0)
    _series(cw, "ReadLatency", "shop-1", 0.002)
    out = _read(aws, [_cluster(cl, (("shop-1", True),)), _inst(m)])
    member = out[(REGION, "instance", "shop-1")]
    assert member.minute["commit_latency_ms"] == pytest.approx([3.0] * 60)
    assert member.minute["read_latency_ms"] == pytest.approx([2.0] * 60)
    assert "free_storage_bytes" not in member.minute and member.daily_used_bytes == []
    queried = {q["MetricStat"]["Metric"]["MetricName"] for op, kw in cw.calls if op == "get_metric_data"
               for q in kw["MetricDataQueries"]}
    assert "FreeStorageSpace" not in queried and "CommitLatency" in queried
    cluster = out[(REGION, "cluster", "shop")]
    assert (cluster.status, cluster.backup_retention, cluster.env) == ("available", 3, "prod")
    assert cluster.latest_restorable is not None and cluster.latest_restorable.tzinfo is not None
    assert cluster.forced_maintenance_due == datetime(2026, 12, 9, tzinfo=UTC)
    assert cluster.minute == {} and cluster.hourly == {} and cluster.pi is None
    assert cluster.errors == []


def test_max_connections_from_parameter_group_formula(aws):
    rds, _, _ = aws
    rds.set_parameter("default.postgres16", "max_connections", "LEAST({DBInstanceClassMemory/9531392},5000)")
    rds.set_parameter("default.postgres16", "shared_buffers", "{DBInstanceClassMemory/32768}")
    rds.set_parameter("custom-pg", "max_connections", "200")
    a = rds.add_instance("orders", instance_class="db.m5.large")
    b = rds.add_instance("billing", instance_class="db.t4g.micro")
    c = rds.add_instance("custom", parameter_group="custom-pg")
    d = rds.add_instance("weird", instance_class="db.nope.large")
    out = _read(aws, [_inst(a), _inst(b), _inst(c), _inst(d)])
    assert out[(REGION, "instance", "orders")].max_connections == 8 * GIB // 9531392
    assert out[(REGION, "instance", "billing")].max_connections == denominators.max_connections(
        "LEAST({DBInstanceClassMemory/9531392},5000)", GIB)
    assert out[(REGION, "instance", "custom")].max_connections == 200
    weird = out[(REGION, "instance", "weird")]
    assert weird.max_connections is None and weird.class_memory_bytes is None
    calls = [kw for op, kw in rds.calls if op == "describe_db_parameters"]
    assert sorted(kw["DBParameterGroupName"] for kw in calls) == ["custom-pg", "default.postgres16"]
    assert all(kw["Filters"] == [{"Name": "parameter-name", "Values": ["max_connections"]}] for kw in calls)


def test_parameter_group_error_marks_its_dbs(aws):
    rds, _, _ = aws
    a = rds.add_instance("orders", parameter_group="missing-group")
    b = rds.add_instance("billing")
    out = _read(aws, [_inst(a), _inst(b)])
    assert out[(REGION, "instance", "orders")].max_connections is None
    assert any("DBParameterGroupNotFound" in e for e in out[(REGION, "instance", "orders")].errors)
    assert out[(REGION, "instance", "billing")].errors == []


def test_get_metric_data_chunked(aws):
    rds, cw, _ = aws
    dbs = [_inst(rds.add_instance(f"db{i:03d}")) for i in range(30)]
    _read(aws, dbs)
    calls = [kw for op, kw in cw.calls if op == "get_metric_data"]
    assert len(calls) >= 2
    for kw in calls:
        assert 0 < len(kw["MetricDataQueries"]) <= 500
        assert all(q["Id"].startswith("q") and q["Id"][1:].isdigit() for q in kw["MetricDataQueries"])
        assert len({q["Id"] for q in kw["MetricDataQueries"]}) == len(kw["MetricDataQueries"])


def test_one_window_split_into_chunks_of_500(aws):
    rds, cw, _ = aws
    dbs = [_inst(rds.add_instance(f"db{i:03d}")) for i in range(100)]
    _read(aws, dbs)
    minute = [kw for op, kw in cw.calls if op == "get_metric_data" and kw["EndTime"] - kw["StartTime"]
              == timedelta(hours=1)]
    assert len(minute) == 2
    assert sum(len(kw["MetricDataQueries"]) for kw in minute) > 500
    assert all(len(kw["MetricDataQueries"]) <= 500 for kw in minute)


def test_metric_error_marks_affected_dbs_without_failing(aws):
    rds, cw, _ = aws
    a = rds.add_instance("orders")
    cw.fail_next("get_metric_data", "InternalFailure")
    r = _read(aws, [_inst(a)])[(REGION, "instance", "orders")]
    assert any("InternalFailure" in e for e in r.errors)
    assert r.status == "available"


def test_one_db_error_marks_only_it(aws):
    rds, _, pi = aws
    a = rds.add_instance("orders", pi_enabled=True)
    b = rds.add_instance("billing", pi_enabled=True)
    for x in (a, b):
        pi.set_load(x["DbiResourceId"], 1.0, [("select 1", 0.5)])
    pi.fail_next("describe_dimension_keys", "ThrottlingException")  # the first PI read fails, the other doesn't
    out = _read(aws, [_inst(a), _inst(b)])
    bad = [r for r in out.values() if r.errors]
    good = [r for r in out.values() if not r.errors]
    assert len(bad) == 1 and len(good) == 1
    assert any("ThrottlingException" in e for e in bad[0].errors)
    assert bad[0].pi == PiReading(enabled=True, unavailable=True)  # not "PI is off"
    assert good[0].pi is not None and good[0].pi.enabled and good[0].pi.statements == [("select 1", 0.5)]
    assert good[0].pi.unavailable is False


def test_pi_not_authorized_is_unavailable_not_incomplete(aws):
    """R23: PI NotAuthorizedException on a PI-enabled instance (e.g. a customer-managed KMS key) = PI unavailable."""
    rds = aws[0]
    a = rds.add_instance("orders", pi_enabled=True)  # FakePI has no load for it: NotAuthorizedException
    r = _read(aws, [_inst(a)])[(REGION, "instance", "orders")]
    assert r.errors == []
    assert r.pi == PiReading(enabled=True, unavailable=True)


def test_pi_share_and_truncation(aws):
    rds, _, pi = aws
    a = rds.add_instance("orders", pi_enabled=True)
    long_sql = "select " + "x" * 900
    pi.set_load(a["DbiResourceId"], 2.0, [("select 1", 1.0), (long_sql, 0.5)])
    r = _read(aws, [_inst(a)])[(REGION, "instance", "orders")]
    assert r.pi.enabled is True
    assert r.pi.statements[0] == ("select 1", pytest.approx(0.5))
    text, share = r.pi.statements[1]
    assert len(text) == 500 and share == pytest.approx(0.25)
    ids = {kw["Identifier"] for _, kw in pi.calls}
    assert ids == {"db-ORDERS"}


def test_pi_zero_load_gives_no_shares(aws):
    rds, _, pi = aws
    a = rds.add_instance("orders", pi_enabled=True)
    pi.set_load(a["DbiResourceId"], 0.0, [("select 1", 0.0)])
    r = _read(aws, [_inst(a)])[(REGION, "instance", "orders")]
    assert r.pi.enabled is True and r.pi.statements == [] and r.errors == []


def test_pi_off_makes_no_pi_calls(aws):
    rds, _, pi = aws
    a = rds.add_instance("orders", pi_enabled=False)
    r = _read(aws, [_inst(a)])[(REGION, "instance", "orders")]
    assert r.pi is not None and r.pi.enabled is False
    assert pi.calls == []


@pytest.mark.parametrize("code", ["ExpiredToken", "SignatureDoesNotMatch", "IncompleteSignature",
                                  "InvalidSignatureException"])
@pytest.mark.parametrize("target", ["rds", "cw", "pi"])
def test_credential_error_raises(aws, target, code):
    rds, cw, pi = aws
    a = rds.add_instance("orders", pi_enabled=True)
    pi.set_load(a["DbiResourceId"], 1.0, [])
    if target == "rds":
        rds.fail_next("describe_db_instances", code)
    elif target == "cw":
        cw.fail_next("get_metric_data", code)
    else:
        pi.fail_next("describe_dimension_keys", code)
    with pytest.raises(CredentialFailure):
        _read(aws, [_inst(a)])


def test_access_denied_is_a_per_database_error(aws):
    rds, _, _ = aws
    a = rds.add_instance("orders")
    b = rds.add_instance("billing")
    rds.fail_next("describe_db_instances", "AccessDenied")
    out = _read(aws, [_inst(a), _inst(b)])
    for ident in ("orders", "billing"):
        r = out[(REGION, "instance", ident)]
        assert r.errors == ["rds describe_db_instances: AccessDenied"]
        assert r.status == "available" and r.allocated_gib is None


def test_metric_windows_pinned():
    rds, cw, pi = FakeRds(), FakeCloudWatch(), FakePI()
    a = rds.add_instance("orders")
    now = datetime(2026, 12, 8, 12, 37, tzinfo=UTC)
    AwsReader(lambda r: rds, lambda r: cw, lambda r: pi, "env", window_days=7, fit_days=14).read_region(
        REGION, [_inst(a)], now)
    windows = set()
    for op, kw in cw.calls:
        if op == "get_metric_data":
            periods = {q["MetricStat"]["Period"] for q in kw["MetricDataQueries"]}
            stats = {q["MetricStat"]["Stat"] for q in kw["MetricDataQueries"]}
            assert len(periods) == 1 and len(stats) == 1
            windows.add((kw["StartTime"], kw["EndTime"], periods.pop(), stats.pop()))
    hour = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    midnight = datetime(2026, 12, 8, tzinfo=UTC)
    assert windows == {
        (now - timedelta(hours=1), now, 60, "Average"),
        (hour - timedelta(hours=7 * 24 - 1), now, 3600, "Average"),
        (midnight - timedelta(days=13), now, 86400, "Minimum"),
        (hour - timedelta(hours=47), now, 3600, "Minimum"),
    }


def test_missing_db_is_an_error_not_a_crash(aws):
    rds, _, _ = aws
    a = rds.add_instance("orders")
    ghost = ScopedDb(region=REGION, identifier="ghost", kind="instance", engine="postgres",
                     instance_class="db.t4g.micro", status="available", cluster=None, members=(),
                     arn="arn:aws:rds:us-east-1:123456789012:db:ghost", tagged=True)
    out = _read(aws, [_inst(a), ghost])
    assert out[(REGION, "instance", "orders")].errors == []
    g = out[(REGION, "instance", "ghost")]
    assert g.errors and g.status == "available" and g.env == "untagged"


def _alarm(cw, name: str, ident: str, *, namespace="AWS/RDS", dim="DBInstanceIdentifier", state="OK", **extra):
    cw.put_metric_alarm(AlarmName=name, Namespace=namespace, MetricName="CPUUtilization",
                        Dimensions=[{"Name": dim, "Value": ident}], Threshold=85.0, Statistic="Average",
                        ComparisonOperator="GreaterThanThreshold", **extra)
    cw.alarms[name]["StateValue"] = state
    cw.alarms[name]["StateUpdatedTimestamp"] = datetime(2026, 12, 8, 11, 0, tzinfo=UTC)


def test_alarm_filtering_and_mapping(aws):
    rds, cw, _ = aws
    a = rds.add_instance("orders")
    b = rds.add_instance("billing")
    _alarm(cw, "dbops-orders-cpu-critical", "orders", state="ALARM")
    _alarm(cw, "my-orders-cpu", "orders", AlarmDescription="team alarm")
    _alarm(cw, "dbops-billing-cpu-warning", "billing")
    _alarm(cw, "ec2-orders", "orders", namespace="AWS/EC2")
    cw.put_metric_alarm(AlarmName="dbops-orders-cpu-anomaly", ThresholdMetricId="ad1",
                        ComparisonOperator="GreaterThanUpperThreshold", Metrics=[
                            {"Id": "m1", "ReturnData": True, "MetricStat": {"Metric": {
                                "Namespace": "AWS/RDS", "MetricName": "CPUUtilization",
                                "Dimensions": [{"Name": "DBInstanceIdentifier", "Value": "orders"}]},
                                "Period": 60, "Stat": "Average"}},
                            {"Id": "ad1", "Expression": "ANOMALY_DETECTION_BAND(m1, 3)"}])
    cw.alarms["dbops-orders-cpu-anomaly"]["StateUpdatedTimestamp"] = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    out = _read(aws, [_inst(a), _inst(b)])
    alarms = {x["name"]: x for x in out[(REGION, "instance", "orders")].alarms}
    assert set(alarms) == {"dbops-orders-cpu-critical", "my-orders-cpu", "dbops-orders-cpu-anomaly"}
    crit = alarms["dbops-orders-cpu-critical"]
    assert set(crit) == {"name", "metric", "state", "since", "threshold", "description", "level"}
    assert (crit["metric"], crit["state"], crit["threshold"], crit["level"]) == (
        "CPUUtilization", "ALARM", 85.0, "critical")
    assert crit["since"] == "2026-12-08T11:00:00.000Z"
    user = alarms["my-orders-cpu"]
    assert (user["level"], user["description"]) == ("warning", "team alarm")
    anomaly = alarms["dbops-orders-cpu-anomaly"]
    assert anomaly["threshold"] is None and anomaly["description"] == "outside the 3σ anomaly band"
    assert anomaly["metric"] == "CPUUtilization" and anomaly["level"] == "warning"
    assert [x["name"] for x in out[(REGION, "instance", "billing")].alarms] == ["dbops-billing-cpu-warning"]
    assert [op for op, _ in cw.calls].count("describe_alarms") == 1


def test_cluster_alarm_goes_to_cluster_reading(aws):
    rds, cw, _ = aws
    cl = rds.add_cluster("shop")
    m = rds.add_instance("shop-1", engine="aurora-postgresql", instance_class="db.r6g.large", cluster="shop")
    _alarm(cw, "cluster-cpu", "shop", dim="DBClusterIdentifier")
    out = _read(aws, [_cluster(cl, (("shop-1", True),)), _inst(m)])
    assert [x["name"] for x in out[(REGION, "cluster", "shop")].alarms] == ["cluster-cpu"]
    assert out[(REGION, "instance", "shop-1")].alarms == []


def test_alarm_read_error_marks_every_reading(aws):
    rds, cw, _ = aws
    a = rds.add_instance("orders")
    cw.fail_next("describe_alarms", "Throttling")
    r = _read(aws, [_inst(a)])[(REGION, "instance", "orders")]
    assert any("Throttling" in e for e in r.errors)


def test_client_factory_caches_and_uses_adaptive_retries():
    make = client_factory("rds")
    c = make("us-east-1")
    assert make("us-east-1") is c and make("eu-west-1") is not c
    assert c.meta.config.retries["mode"] == "adaptive"


def test_is_credential_error():
    from botocore.exceptions import ClientError, NoCredentialsError
    assert is_credential_error(NoCredentialsError())
    assert is_credential_error(ClientError({"Error": {"Code": "ExpiredToken"}}, "DescribeDBInstances"))
    assert is_credential_error(ClientError({"Error": {"Code": "SignatureDoesNotMatch"}}, "DescribeDBInstances"))
    assert not is_credential_error(ClientError({"Error": {"Code": "Throttling"}}, "DescribeDBInstances"))
    assert not is_credential_error(ClientError({"Error": {"Code": "AccessDenied"}}, "DescribeDBInstances"))
    assert not is_credential_error(ClientError({"Error": {"Code": "NotAuthorizedException"}}, "GetResourceMetrics"))

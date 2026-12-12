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
    assert good[0].pi is not None and good[0].pi.enabled and good[0].pi.unavailable is False
    assert [s.text for s in good[0].pi_samples] == ["select 1"] and good[0].pi_window is not None
    assert bad[0].pi_samples == [] and bad[0].pi_window is None


def test_pi_not_authorized_is_unavailable_not_incomplete(aws):
    """R23: PI NotAuthorizedException on a PI-enabled instance (e.g. a customer-managed KMS key) = PI unavailable."""
    rds = aws[0]
    a = rds.add_instance("orders", pi_enabled=True)  # FakePI has no load for it: NotAuthorizedException
    r = _read(aws, [_inst(a)])[(REGION, "instance", "orders")]
    assert r.errors == []
    assert r.pi == PiReading(enabled=True, unavailable=True)


def test_pi_samples_keep_text_as_pi_returns_it(aws):
    """The reader no longer builds PiReading.statements (the poller does, from stored samples): it keeps PI's
    tokenized text as returned and the loads, for the poller to store."""
    rds, _, pi = aws
    a = rds.add_instance("orders", pi_enabled=True)
    pi.set_load(a["DbiResourceId"], 2.0, [("select 1", 1.0), ("select ?...", 0.5)])
    r = _read(aws, [_inst(a)])[(REGION, "instance", "orders")]
    assert r.pi.enabled is True and r.pi.statements == []
    assert [(s.text, s.load_aas, s.shortened) for s in r.pi_samples] == [("select 1", 1.0, False),
                                                                         ("select ?...", 0.5, True)]
    assert r.pi_total_load == pytest.approx(2.0)
    ids = {kw["Identifier"] for _, kw in pi.calls}
    assert ids == {"db-ORDERS"}


def test_pi_zero_load_gives_no_shares(aws):
    rds, _, pi = aws
    a = rds.add_instance("orders", pi_enabled=True)
    pi.set_load(a["DbiResourceId"], 0.0, [("select 1", 0.0)])
    r = _read(aws, [_inst(a)])[(REGION, "instance", "orders")]
    assert r.pi.enabled is True and r.pi.statements == [] and r.errors == []
    assert r.pi_total_load == 0.0 and r.pi_window is not None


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


# Performance Insights windows, statements and session counters (part 5, spec §6) ------------------------------

PG_STATS = "db.sql_tokenized.stats."
STMTS = [
    {"id": "AKID1", "text": "UPDATE orders SET status = ? WHERE id = ?", "load": 1.0,
     "stats": {"calls_per_sec": 2.0, "avg_latency_per_call": 150.0, "rows_per_call": 1.0},
     "users": {"orders_svc": 0.8, "reporting": 0.2}, "waits": {"Lock:transactionid": 0.6, "CPU": 0.4}},
    {"id": "AKID2", "text": "SELECT * FROM t WHERE a = ?", "load": 0.5,
     "stats": {"calls_per_sec": 10.0, "avg_latency_per_call": 5.0, "rows_per_call": 3.0},
     "users": {"reporting": 0.5}, "waits": {"CPU": 0.5}},
]
PG_COUNTERS = {"db.Locks.num_blocked_sessions": [1.0, 2.0, 3.0], "db.state.idle_in_transaction_max_time": [10.0] * 3,
               "db.state.idle_in_transaction_count": [1.0] * 3, "db.state.idle_count": [4.0] * 3,
               "db.User.numbackends": [10.0] * 3}
KEY = (REGION, "instance", "abc")


@pytest.fixture
def pi_db(aws):
    """A PI-enabled Postgres instance `abc` (DbiResourceId db-ABC) with two statements and session counters."""
    rds, _, pi = aws
    item = rds.add_instance("abc", pi_enabled=True)
    pi.set_statements("db-ABC", STMTS)
    pi.set_counters("db-ABC", PG_COUNTERS)
    return _inst(item)


def _pi_ops(pi, op):
    return [kw for o, kw in pi.calls if o == op]


def test_pi_window_starts_at_last_stored_end(aws, pi_db):
    out = _reader(aws).read_region(REGION, [pi_db], NOW, pi_since={"db-ABC": NOW - timedelta(minutes=5)})
    r = out[KEY]
    assert r.pi_window == (NOW - timedelta(minutes=5), NOW)
    assert r.resource_id == "db-ABC"
    pi = aws[2]
    for op in ("describe_dimension_keys", "get_resource_metrics"):
        assert {(kw["StartTime"], kw["EndTime"]) for kw in _pi_ops(pi, op)} == {(NOW - timedelta(minutes=5), NOW)}


def test_pi_window_capped_at_one_hour(aws, pi_db):
    out = _reader(aws).read_region(REGION, [pi_db], NOW, pi_since={"db-ABC": NOW - timedelta(hours=3)})
    assert out[KEY].pi_window == (NOW - timedelta(hours=1), NOW)


def test_pi_window_first_poll_is_last_hour(aws, pi_db):
    out = _reader(aws).read_region(REGION, [pi_db], NOW)
    assert out[KEY].pi_window == (NOW - timedelta(hours=1), NOW)
    out = _reader(aws).read_region(REGION, [pi_db], NOW, pi_since={"db-OTHER": NOW})
    assert out[KEY].pi_window == (NOW - timedelta(hours=1), NOW)


def test_zero_length_window_reads_nothing(aws, pi_db):
    out = _reader(aws).read_region(REGION, [pi_db], NOW, pi_since={"db-ABC": NOW})
    r = out[KEY]
    assert r.pi_window is None and r.pi_samples == [] and r.sessions is None and r.pi_total_load is None
    assert r.pi == PiReading(enabled=True) and r.resource_id == "db-ABC" and r.errors == []
    assert aws[2].calls == []


def test_statement_calls_use_tokenized_group_limit_25_and_partitions(aws, pi_db):
    _read(aws, [pi_db])
    pi = aws[2]
    calls = _pi_ops(pi, "describe_dimension_keys")
    assert len(calls) == 2
    assert all(kw["GroupBy"] == {"Group": "db.sql_tokenized", "Limit": 25} for kw in calls)
    assert all(kw["Metric"] == "db.load.avg" and kw["ServiceType"] == "RDS" for kw in calls)
    by_partition = {kw["PartitionBy"]["Group"]: kw for kw in calls}
    assert set(by_partition) == {"db.user", "db.wait_event"}
    assert sorted(by_partition["db.user"]["AdditionalMetrics"]) == sorted(
        PG_STATS + s for s in ("calls_per_sec.avg", "avg_latency_per_call.avg", "rows_per_call.avg"))
    assert "AdditionalMetrics" not in by_partition["db.wait_event"]
    [grm] = _pi_ops(pi, "get_resource_metrics")
    assert grm["PeriodInSeconds"] == 60


def test_statement_samples_stats_and_total_load(aws, pi_db):
    r = _read(aws, [pi_db])[KEY]
    assert r.stats_available is True
    assert [s.statement_id for s in r.pi_samples] == ["AKID1", "AKID2"]
    first = r.pi_samples[0]
    assert first.text == STMTS[0]["text"] and first.load_aas == 1.0
    assert first.calls == pytest.approx(2.0 * 3600)  # calls/sec x the one-hour window
    assert first.total_ms == pytest.approx(2.0 * 3600 * 150.0)
    assert first.users[0] == {"user": "orders_svc", "aas": 0.8}
    assert first.waits[0] == {"wait_event": "Lock:transactionid", "aas": 0.6}
    assert r.pi_total_load == pytest.approx(1.5)  # set_statements alone: the statements' load
    assert r.pi.enabled is True and r.pi.unavailable is False and r.pi.statements == []
    assert r.sessions is not None and r.sessions.blocked == [1.0, 2.0, 3.0]
    assert r.sessions.blocked_source == "counter" and r.sessions.idle == [4.0] * 3


def test_pi_total_load_is_mean_of_ungrouped_load(aws):
    rds, _, pi = aws
    a = rds.add_instance("abc", pi_enabled=True)
    pi.set_load("db-ABC", 2.5, [("select 1", 1.0)])
    r = _read(aws, [_inst(a)])[KEY]
    assert r.pi_total_load == pytest.approx(2.5)
    assert [s.text for s in r.pi_samples] == ["select 1"]


def test_engine_without_stats_stores_statements_without_stats(aws):
    rds, _, pi = aws
    a = rds.add_instance("abc", engine="sqlserver-ee", pi_enabled=True)
    pi.set_statements("db-ABC", [dict(STMTS[0], stats=None)])
    r = _read(aws, [_inst(a)])[KEY]
    assert r.stats_available is False and r.pi_samples[0].calls is None
    [users] = [kw for kw in _pi_ops(pi, "describe_dimension_keys") if kw["PartitionBy"]["Group"] == "db.user"]
    assert "AdditionalMetrics" not in users
    assert _pi_ops(pi, "list_available_resource_metrics") == []
    [grm] = _pi_ops(pi, "get_resource_metrics")
    assert grm["MetricQueries"] == [{"Metric": "db.load.avg"}]


def test_never_requests_untokenized_sql(aws, pi_db):
    _read(aws, [pi_db])
    pi = aws[2]
    assert pi.calls
    assert not any("db.sql" == kw.get("GroupBy", {}).get("Group") for _, kw in pi.calls)
    assert not any(op == "get_dimension_key_details" for op, _ in pi.calls)
    for _, kw in pi.calls:
        for name in kw.get("AdditionalMetrics", []):
            assert name.startswith("db.sql_tokenized.")
        for q in kw.get("MetricQueries", []):
            assert not q["Metric"].startswith("db.sql")


def test_available_metrics_cached_for_a_day(aws, pi_db):
    reader = _reader(aws)
    pi = aws[2]
    reader.read_region(REGION, [pi_db], NOW)
    reader.read_region(REGION, [pi_db], NOW + timedelta(hours=1))
    assert len(_pi_ops(pi, "list_available_resource_metrics")) == 1
    reader.read_region(REGION, [pi_db], NOW + timedelta(hours=25))
    lists = _pi_ops(pi, "list_available_resource_metrics")
    assert len(lists) == 2
    assert all(kw["MetricTypes"] == ["db"] and kw["Identifier"] == "db-ABC" for kw in lists)


def test_only_available_counters_requested(aws):
    rds, _, pi = aws
    a = rds.add_instance("abc", pi_enabled=True)
    pi.set_statements("db-ABC", STMTS)
    # RDS for PostgreSQL: no db.Locks.num_blocked_sessions or db.state.idle_count
    pi.set_counters("db-ABC", {"db.Transactions.blocked_transactions": [2.0], "db.User.numbackends": [5.0]})
    r = _read(aws, [_inst(a)])[KEY]
    [grm] = _pi_ops(pi, "get_resource_metrics")
    assert grm["MetricQueries"] == [{"Metric": "db.load.avg"}, {"Metric": "db.Transactions.blocked_transactions.avg"},
                                    {"Metric": "db.User.numbackends.avg"}]
    assert r.sessions.blocked == [2.0] and r.sessions.idle is None and "idle" in r.sessions.unavailable
    assert r.errors == []


def test_mysql_requests_lock_wait_load_and_no_index_stat_never(aws):
    rds, _, pi = aws
    a = rds.add_instance("abc", engine="mysql", pi_enabled=True)
    pi.set_statements("db-ABC", [{"id": "M1", "text": "SELECT ?", "load": 0.5,
                                  "stats": {"count_star_per_sec": 1.0, "sum_timer_wait_per_call": 20.0,
                                            "sum_rows_examined_per_call": 100.0},
                                  "users": {"app": 0.5}, "waits": {"synch/cond/innodb/row_lock_wait": 0.3,
                                                                   "CPU": 0.2}}])
    pi.set_counters("db-ABC", {"db.Users.Threads_connected": [10.0], "db.Users.Threads_running": [4.0]})
    r = _read(aws, [_inst(a)])[KEY]
    names = [n for kw in _pi_ops(pi, "describe_dimension_keys") for n in kw.get("AdditionalMetrics", [])]
    assert names and not any("no_index" in n for n in names)
    assert r.stats_available and r.pi_samples[0].total_ms == pytest.approx(3600 * 20.0)
    # the lock-wait load is per minute, cut to the last 5 minutes like every session signal
    assert r.sessions.blocked_source == "lock_wait_load" and r.sessions.blocked == [pytest.approx(0.3)] * 5
    assert r.sessions.idle == [6.0]
    assert r.pi_total_load == pytest.approx(0.5)


def test_pi_not_authorized_still_unavailable_not_incomplete(aws):
    rds = aws[0]
    a = rds.add_instance("abc", pi_enabled=True)  # FakePI knows nothing of it: NotAuthorizedException
    r = _read(aws, [_inst(a)])[KEY]
    assert r.errors == [] and r.pi == PiReading(enabled=True, unavailable=True)
    assert r.pi_window is None and r.sessions is None and r.pi_samples == []


@pytest.mark.parametrize("op", ["list_available_resource_metrics", "describe_dimension_keys", "get_resource_metrics"])
def test_pi_error_marks_data_incomplete(aws, pi_db, op):
    aws[2].fail_next(op, "ThrottlingException")
    r = _read(aws, [pi_db])[KEY]
    assert any("ThrottlingException" in e for e in r.errors)
    assert r.pi == PiReading(enabled=True, unavailable=True)
    assert r.pi_window is None and r.pi_samples == [] and r.sessions is None and r.pi_total_load is None


def test_failed_available_metrics_read_is_not_cached(aws, pi_db):
    reader = _reader(aws)
    pi = aws[2]
    pi.fail_next("list_available_resource_metrics", "ThrottlingException")
    reader.read_region(REGION, [pi_db], NOW)
    r = reader.read_region(REGION, [pi_db], NOW + timedelta(minutes=5))[KEY]
    assert len(_pi_ops(pi, "list_available_resource_metrics")) == 2 and r.errors == []


# Final-review fixes ---------------------------------------------------------------------------------------------

def test_parser_error_on_one_instance_marks_only_it(aws, monkeypatch):
    """A parser that raises for one instance: the region read still returns, the other instance is filled, and the
    failing one is PI-unavailable and data_incomplete with nothing half-filled."""
    from health_analytics import aws as aws_mod

    rds, _, pi = aws
    good, bad = rds.add_instance("abc", pi_enabled=True), rds.add_instance("xyz", engine="mysql", pi_enabled=True)
    pi.set_statements("db-ABC", STMTS)
    pi.set_counters("db-ABC", PG_COUNTERS)
    pi.set_statements("db-XYZ", STMTS)
    real = aws_mod.parse_counters

    def parse(metric_list, family, available):
        if family == "mysql":
            raise KeyError("Value")
        return real(metric_list, family, available)

    monkeypatch.setattr(aws_mod, "parse_counters", parse)
    out = _read(aws, [_inst(good), _inst(bad)])
    ok = out[KEY]
    assert ok.errors == [] and ok.pi_window is not None and ok.sessions is not None and ok.pi_samples
    r = out[(REGION, "instance", "xyz")]
    assert r.pi == PiReading(enabled=True, unavailable=True)
    assert r.errors == ["pi: reading the Performance Insights response failed (KeyError)"]
    assert r.pi_window is None and r.pi_samples == [] and r.sessions is None and r.pi_total_load is None
    assert r.stats_available is False


def test_short_window_session_checks_use_the_last_five_minutes(aws, cfg):
    """A 60 s sample window (after /refresh): the session counters are still read over the last 5 minutes, so one
    spiking minute is a median of 0, not a blocked-sessions alarm. Total load stays the sample window's mean."""
    from health_analytics.checks import blocked_sessions_check

    rds, _, pi = aws
    a = rds.add_instance("abc", pi_enabled=True)
    pi.set_statements("db-ABC", STMTS)
    pi.set_counters("db-ABC", {"db.Locks.num_blocked_sessions": [0.0, 0.0, 0.0, 0.0, 30.0]})
    real = pi.get_resource_metrics

    def grm(**kw):  # the minutes before the sample window carry a much higher load
        out = real(**kw)
        for m in out["MetricList"]:
            if m["Key"] == {"Metric": "db.load.avg"}:
                for p in m["DataPoints"]:
                    p["Value"] = 1.0 if p["Timestamp"] >= NOW - timedelta(seconds=60) else 100.0
        return out

    pi.get_resource_metrics = grm
    # the fake's series end at EndTime: the spike is the latest minute
    r = _reader(aws).read_region(REGION, [_inst(a)], NOW, pi_since={"db-ABC": NOW - timedelta(seconds=60)})[KEY]
    assert r.pi_window == (NOW - timedelta(seconds=60), NOW)
    [kw] = _pi_ops(pi, "get_resource_metrics")
    assert (kw["StartTime"], kw["EndTime"]) == (NOW - timedelta(minutes=5), NOW)
    assert r.sessions.blocked == [0.0, 0.0, 0.0, 0.0, 30.0]
    assert r.pi_total_load == pytest.approx(1.0)
    c = blocked_sessions_check(r, cfg)
    assert (c.level, c.value) == ("ok", 0)


def test_long_window_session_series_hold_only_the_last_five_minutes(aws, pi_db):
    pi = aws[2]
    pi.set_counters("db-ABC", {**PG_COUNTERS, "db.Locks.num_blocked_sessions": [float(i) for i in range(60)],
                               "db.Concurrency.deadlocks": [1.0] * 60})
    r = _read(aws, [pi_db])[KEY]
    assert r.sessions.blocked == [55.0, 56.0, 57.0, 58.0, 59.0]
    assert r.sessions.deadlocks == 5.0  # the last 5 minutes, like the other session signals


def test_counter_error_drops_the_available_metrics_cache(aws, pi_db):
    reader = _reader(aws)
    pi = aws[2]
    pi.fail_next("get_resource_metrics", "InvalidArgumentException")
    r = reader.read_region(REGION, [pi_db], NOW)[KEY]
    assert any("InvalidArgumentException" in e for e in r.errors)
    assert (REGION, "db-ABC") not in reader._available
    r = reader.read_region(REGION, [pi_db], NOW + timedelta(minutes=5))[KEY]
    assert len(_pi_ops(pi, "list_available_resource_metrics")) == 2 and r.errors == []


def test_partition_by_sends_limit_25(aws, pi_db):
    _read(aws, [pi_db])
    calls = _pi_ops(aws[2], "describe_dimension_keys")
    assert sorted(kw["PartitionBy"]["Group"] for kw in calls) == ["db.user", "db.wait_event"]
    assert all(kw["PartitionBy"]["Limit"] == 25 for kw in calls)


def test_fake_pi_honours_partition_limit():
    pi = FakePI()
    users = {f"u{i:02d}": 0.01 * (i + 1) for i in range(12)}
    pi.set_statements("db-A", [{"id": "S", "text": "SELECT 1", "load": 1.0, "stats": None, "users": users,
                                "waits": {}}])
    kw = {"ServiceType": "RDS", "Identifier": "db-A", "StartTime": NOW - timedelta(minutes=5), "EndTime": NOW,
          "Metric": "db.load.avg", "GroupBy": {"Group": "db.sql_tokenized", "Limit": 25}}
    default = pi.describe_dimension_keys(**kw, PartitionBy={"Group": "db.user"})
    assert len(default["PartitionKeys"]) == 10 and len(default["Keys"][0]["Partitions"]) == 10
    assert default["PartitionKeys"][0] == {"Dimensions": {"db.user.name": "u11"}}  # the most loaded first
    wide = pi.describe_dimension_keys(**kw, PartitionBy={"Group": "db.user", "Limit": 25})
    assert len(wide["PartitionKeys"]) == 12


def test_no_dead_pi_text_constant():
    from health_analytics import aws as aws_mod
    assert not hasattr(aws_mod, "PI_TEXT_MAX")

"""The only place health-analytics reads AWS: RDS, CloudWatch and Performance Insights into `DbReading`s (spec 7.1).

Per region: one paginated DescribeDBInstances / DescribeDBClusters, one DescribeAlarms and one
DescribePendingMaintenanceActions; DescribeDBParameters once per distinct parameter group; GetMetricData in chunks of
at most 500 queries per time window. Per PI-enabled instance: DescribeDimensionKeys and GetResourceMetrics.
An AWS error affects only the readings it concerns (appended to their `errors`); a credential error anywhere raises
`CredentialFailure`.
"""

import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    CredentialRetrievalError,
    InvalidConfigError,
    LoginError,
    MissingDependencyException,
    NoAuthTokenError,
    NoCredentialsError,
    PartialCredentialsError,
    ProfileNotFound,
    SSOTokenLoadError,
    TokenRetrievalError,
    UnauthorizedSSOTokenError,
)
from dbops_core.db import iso
from dbops_core.scope import ScopedDb

from health_analytics import denominators
from health_analytics.checks import alarm_level
from health_analytics.model import DbReading, PiReading

# Copied from executor.aws (not imported): botocore raises these before any request is sent.
CREDENTIAL_ERRORS = (NoCredentialsError, PartialCredentialsError, CredentialRetrievalError, MissingDependencyException,
                     TokenRetrievalError, SSOTokenLoadError, UnauthorizedSSOTokenError, NoAuthTokenError,
                     ProfileNotFound, InvalidConfigError, LoginError)
# AWS's answers for credentials that loaded but are expired or unknown. PI's NotAuthorizedException is not one of
# these: it means "PI unavailable for this database" (R23), recorded on the reading, not as an error.
# SignatureDoesNotMatch is what the query-protocol services (RDS, CloudWatch) return for a wrong secret key.
CREDENTIAL_CODES = frozenset({"ExpiredToken", "ExpiredTokenException", "InvalidClientTokenId",
                              "UnrecognizedClientException", "SignatureDoesNotMatch", "IncompleteSignature",
                              "InvalidSignatureException"})

AwsError = (ClientError, BotoCoreError)

MAX_QUERIES = 500  # GetMetricData's limit per call
PI_TOP = 5
PI_TEXT_MAX = 500
ANOMALY_DESCRIPTION = "outside the 3σ anomaly band"
_GIB = denominators.GIB

# (reading key, CloudWatch metric, scale to the reading's unit)
_COMMON = (("cpu", "CPUUtilization", 1.0), ("memory_bytes", "FreeableMemory", 1.0),
           ("connections", "DatabaseConnections", 1.0), ("read_latency_ms", "ReadLatency", 1000.0),
           ("write_latency_ms", "WriteLatency", 1000.0))
_AURORA = (("commit_latency_ms", "CommitLatency", 1.0),)  # already milliseconds
_STANDALONE = (("free_storage_bytes", "FreeStorageSpace", 1.0),)

Key = tuple[str, str, str]


class CredentialFailure(Exception):
    """The service's AWS credentials could not be loaded or were rejected: the whole poll fails."""


def client_factory(service: str) -> Callable[[str], Any]:
    """One cached client per region, all from one boto3 Session (Session.client() isn't thread-safe)."""
    config = Config(retries={"mode": "adaptive"})
    session = boto3.session.Session()
    clients: dict[str, Any] = {}
    lock = threading.Lock()

    def client(region: str) -> Any:
        with lock:
            if region not in clients:
                clients[region] = session.client(service, region_name=region, config=config)
            return clients[region]

    return client


def _code(exc: BaseException) -> str:
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", "Unknown"))
    return type(exc).__name__


def is_credential_error(exc: BaseException | None) -> bool:
    """True when exc, or anything in its cause/context chain, is a credential failure."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, CREDENTIAL_ERRORS) or (isinstance(exc, ClientError) and _code(exc) in CREDENTIAL_CODES):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def _utc(ts: datetime | None) -> datetime | None:
    if ts is None:
        return None
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def _pages(call: Callable[..., dict], token: str, **kw) -> Iterator[dict]:
    """Follow a Marker/NextToken until AWS stops returning one."""
    while True:
        page = call(**kw)
        yield page
        nxt = page.get(token)
        if not nxt:
            return
        kw = {**kw, token: nxt}


class AwsReader:
    def __init__(self, rds: Callable[[str], Any], cloudwatch: Callable[[str], Any], pi: Callable[[str], Any],
                 env_tag_key: str, *, window_days: int = 7, fit_days: int = 14):
        self._rds, self._cw, self._pi = rds, cloudwatch, pi
        self._env_key = env_tag_key
        self._window_days, self._fit_days = window_days, fit_days

    # ------------------------------------------------------------------------------------------
    def read_region(self, region: str, dbs: list[ScopedDb], now: datetime) -> dict[Key, DbReading]:
        now = _utc(now)
        readings: dict[Key, DbReading] = {
            (region, db.kind, db.identifier): DbReading(db=db, status=db.status, instance_class=db.instance_class,
                                                         engine=db.engine, env="untagged")
            for db in dbs}
        raw = self._describe(region, readings)
        self._maintenance(region, readings, raw)
        self._parameters(region, readings, raw)
        self._metrics(region, readings, now)
        self._alarms(region, readings)
        self._performance_insights(region, readings, raw, now)
        return readings

    @staticmethod
    def _fail(exc: Exception, what: str, targets: list[DbReading]) -> None:
        if is_credential_error(exc):
            raise CredentialFailure(f"{what}: {_code(exc)}") from exc
        message = f"{what}: {_code(exc)}"
        for r in targets:
            if message not in r.errors:
                r.errors.append(message)

    # RDS ----------------------------------------------------------------------------------------
    def _describe(self, region: str, readings: dict[Key, DbReading]) -> dict[Key, dict]:
        client = self._rds(region)
        raw: dict[Key, dict] = {}
        for kind, op, items, id_field in (("instance", "describe_db_instances", "DBInstances", "DBInstanceIdentifier"),
                                          ("cluster", "describe_db_clusters", "DBClusters", "DBClusterIdentifier")):
            wanted = [r for (_, k, _), r in readings.items() if k == kind]
            if not wanted:
                continue
            try:
                found = {item[id_field].lower(): item for page in _pages(getattr(client, op), "Marker")
                         for item in page.get(items, [])}
            except AwsError as exc:
                self._fail(exc, f"rds {op}", wanted)
                continue
            for r in wanted:
                item = found.get(r.db.identifier.lower())
                if item is None:
                    r.errors.append(f"rds: {kind} {r.db.identifier} not found")
                    continue
                raw[(region, kind, r.db.identifier)] = item
                self._fill(r, item)
        return raw

    def _fill(self, r: DbReading, item: dict) -> None:
        tags = {t["Key"]: t["Value"] for t in item.get("TagList", [])}
        r.env = tags.get(self._env_key) or "untagged"
        r.engine = item.get("Engine", r.engine)
        r.backup_retention = item.get("BackupRetentionPeriod")
        r.latest_restorable = _utc(item.get("LatestRestorableTime"))
        if r.db.kind == "cluster":
            r.status = item.get("Status", r.status)
            return
        r.status = item.get("DBInstanceStatus", r.status)
        r.instance_class = item.get("DBInstanceClass", r.instance_class)
        r.allocated_gib = item.get("AllocatedStorage")
        r.max_allocated_gib = item.get("MaxAllocatedStorage")
        r.class_memory_bytes = denominators.class_memory_bytes(r.instance_class) if r.instance_class else None
        if not item.get("PerformanceInsightsEnabled"):
            r.pi = PiReading(enabled=False)

    def _maintenance(self, region: str, readings: dict[Key, DbReading], raw: dict[Key, dict]) -> None:
        try:
            actions = [a for page in _pages(self._rds(region).describe_pending_maintenance_actions, "Marker")
                       for a in page.get("PendingMaintenanceActions", [])]
        except AwsError as exc:
            self._fail(exc, "rds describe_pending_maintenance_actions", list(readings.values()))
            return
        due: dict[str, datetime] = {}
        for a in actions:
            for d in a.get("PendingMaintenanceActionDetails", []):
                forced = _utc(d.get("ForcedApplyDate"))
                arn = a.get("ResourceIdentifier", "")
                if forced is not None and (arn not in due or forced < due[arn]):
                    due[arn] = forced
        for key, r in readings.items():
            item = raw.get(key, {})
            arn = item.get("DBInstanceArn") or item.get("DBClusterArn") or r.db.arn
            r.forced_maintenance_due = due.get(arn)

    def _parameters(self, region: str, readings: dict[Key, DbReading], raw: dict[Key, dict]) -> None:
        by_group: dict[str, list[DbReading]] = {}
        for key, item in raw.items():
            if key[1] != "instance":
                continue
            for g in item.get("DBParameterGroups", [])[:1]:
                by_group.setdefault(g["DBParameterGroupName"], []).append(readings[key])
        client = self._rds(region)
        for group, members in by_group.items():
            try:
                value = next((p.get("ParameterValue")
                              for page in _pages(client.describe_db_parameters, "Marker", DBParameterGroupName=group,
                                                 Filters=[{"Name": "parameter-name", "Values": ["max_connections"]}])
                              for p in page.get("Parameters", []) if p.get("ParameterName") == "max_connections"),
                             None)
            except AwsError as exc:
                self._fail(exc, f"rds describe_db_parameters {group}", members)
                continue
            for r in members:
                r.max_connections = denominators.max_connections(value, r.class_memory_bytes)

    # CloudWatch metrics ---------------------------------------------------------------------------
    def _metrics(self, region: str, readings: dict[Key, DbReading], now: datetime) -> None:
        hour = now.replace(minute=0, second=0, microsecond=0)
        day = hour.replace(hour=0)
        instances = [r for (_, kind, _), r in readings.items() if kind == "instance"]
        series: list[tuple[DbReading, str, float]] = []
        for r in instances:
            extra = _AURORA if r.engine.startswith("aurora") else _STANDALONE
            series += [(r, *m) for m in _COMMON + extra]
        storage = [(r, "used", "FreeStorageSpace") for r in instances
                   if not r.engine.startswith("aurora") and r.allocated_gib]
        windows = [  # (start, period, stat, [(reading, field, metric, scale)])
            (now - timedelta(hours=1), 60, "Average", [(r, "minute", m, k, s) for r, k, m, s in series]),
            (hour - timedelta(hours=self._window_days * 24 - 1), 3600, "Average",
             [(r, "hourly", m, k, s) for r, k, m, s in series]),
            (day - timedelta(days=self._fit_days - 1), 86400, "Minimum",
             [(r, "daily_used_bytes", m, None, 1.0) for r, _, m in storage]),
            (hour - timedelta(hours=47), 3600, "Minimum",  # 48 buckets, aligned with the hourly window
             [(r, "hourly_used_bytes", m, None, 1.0) for r, _, m in storage]),
        ]
        cw = self._cw(region)
        n = 0
        for start, period, stat, wanted in windows:
            for i in range(0, len(wanted), MAX_QUERIES):
                chunk = {f"q{n + j}": w for j, w in enumerate(wanted[i:i + MAX_QUERIES])}
                n += len(chunk)
                queries = [{"Id": qid, "ReturnData": True, "MetricStat": {
                    "Metric": {"Namespace": "AWS/RDS", "MetricName": metric,
                               "Dimensions": [{"Name": "DBInstanceIdentifier", "Value": r.db.identifier}]},
                    "Period": period, "Stat": stat}} for qid, (r, _, metric, _, _) in chunk.items()]
                try:
                    points = self._get_metric_data(cw, queries, start, now)
                except AwsError as exc:
                    self._fail(exc, "cloudwatch get_metric_data", list({id(w[0]): w[0] for w in chunk.values()}
                                                                         .values()))
                    continue
                for qid, (r, field, _, key, scale) in chunk.items():
                    values = [v for _, v in sorted(points.get(qid, []))]
                    if key is not None:
                        if values:
                            getattr(r, field)[key] = [v * scale for v in values]
                    else:  # used bytes = allocated - free (the Minimum free gives the Maximum used)
                        setattr(r, field, [r.allocated_gib * _GIB - v for v in values])

    @staticmethod
    def _get_metric_data(cw: Any, queries: list[dict], start: datetime, end: datetime) -> dict[str, list]:
        """Pages are cut by datapoints across all queries, so merge them by query Id."""
        merged: dict[str, list[tuple[datetime, float]]] = {}
        for page in _pages(cw.get_metric_data, "NextToken", MetricDataQueries=queries, StartTime=start, EndTime=end):
            for res in page.get("MetricDataResults", []):
                merged.setdefault(res["Id"], []).extend(zip(res.get("Timestamps", []), res.get("Values", []),
                                                            strict=False))
        return merged

    # CloudWatch alarms ----------------------------------------------------------------------------
    def _alarms(self, region: str, readings: dict[Key, DbReading]) -> None:
        try:
            alarms = [a for page in _pages(self._cw(region).describe_alarms, "NextToken")
                      for a in page.get("MetricAlarms", [])]
        except AwsError as exc:
            self._fail(exc, "cloudwatch describe_alarms", list(readings.values()))
            return
        dim_for = {"instance": "DBInstanceIdentifier", "cluster": "DBClusterIdentifier"}
        by_dim = {(dim_for[kind], ident.lower()): r for (_, kind, ident), r in readings.items()}
        for a in alarms:
            metric = _alarm_metric(a)
            if metric is None or metric.get("Namespace") != "AWS/RDS":
                continue
            targets = {id(r): r for d in metric.get("Dimensions", [])
                       if (r := by_dim.get((d.get("Name"), str(d.get("Value", "")).lower()))) is not None}
            for r in targets.values():
                r.alarms.append(_alarm_row(a, metric))

    # Performance Insights -------------------------------------------------------------------------
    def _performance_insights(self, region: str, readings: dict[Key, DbReading], raw: dict[Key, dict],
                              now: datetime) -> None:
        start = now - timedelta(hours=1)
        for key, item in raw.items():
            if key[1] != "instance" or not item.get("PerformanceInsightsEnabled"):
                continue
            r = readings[key]
            try:
                r.pi = self._pi_reading(self._pi(region), item["DbiResourceId"], start, now)
            except AwsError as exc:
                r.pi = PiReading(enabled=True, unavailable=True)  # PI is on: never reported as off
                if _code(exc) != "NotAuthorizedException":  # R23: not authorised = unavailable, not incomplete
                    self._fail(exc, "pi", [r])

    @staticmethod
    def _pi_reading(pi: Any, resource_id: str, start: datetime, end: datetime) -> PiReading:
        keys = pi.describe_dimension_keys(ServiceType="RDS", Identifier=resource_id, StartTime=start, EndTime=end,
                                          Metric="db.load.avg", GroupBy={"Group": "db.sql_tokenized",
                                                                         "Limit": PI_TOP}).get("Keys", [])
        metrics = pi.get_resource_metrics(ServiceType="RDS", Identifier=resource_id, StartTime=start, EndTime=end,
                                          PeriodInSeconds=60, MetricQueries=[{"Metric": "db.load.avg"}])
        values = [p["Value"] for m in metrics.get("MetricList", []) for p in m.get("DataPoints", [])
                  if p.get("Value") is not None]
        total = sum(values) / len(values) if values else 0.0
        if total <= 0:
            return PiReading(enabled=True)
        ranked = sorted(keys, key=lambda k: -(k.get("Total") or 0.0))[:PI_TOP]
        return PiReading(enabled=True, statements=[
            (str(k.get("Dimensions", {}).get("db.sql_tokenized.statement", ""))[:PI_TEXT_MAX],
             min(1.0, (k.get("Total") or 0.0) / total)) for k in ranked])


def _alarm_metric(a: dict) -> dict | None:
    """The alarm's metric: top-level for a plain alarm, the MetricStat entry for a metric-math (anomaly) alarm."""
    if a.get("MetricName"):
        return {"Namespace": a.get("Namespace"), "MetricName": a["MetricName"], "Dimensions": a.get("Dimensions", [])}
    for m in a.get("Metrics", []):
        if m.get("MetricStat"):
            return m["MetricStat"]["Metric"]
    return None


def _alarm_row(a: dict, metric: dict) -> dict:
    anomaly = bool(a.get("ThresholdMetricId"))
    since = a.get("StateUpdatedTimestamp")
    row = {"name": a["AlarmName"], "metric": metric.get("MetricName"), "state": a.get("StateValue"),
           "since": iso(_utc(since)) if since else None,
           "threshold": None if anomaly else a.get("Threshold"),
           "description": ANOMALY_DESCRIPTION if anomaly else (a.get("AlarmDescription") or "")}
    row["level"] = alarm_level(row)
    return row

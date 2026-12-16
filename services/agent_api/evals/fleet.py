"""The eval fleet: a FakeRds with a fixed set of databases and a matching health-analytics MockTransport."""

import zlib
from datetime import UTC, datetime, timedelta

import httpx
from dbops_core_testing.fakes_rds import FakeRds

from evals.fake_dynamodb import FakeDynamoDb

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
REGION = "us-east-1"
SCOPE_TAG = ("dbops:managed", "true")

_TAGS = {SCOPE_TAG[0]: SCOPE_TAG[1]}
_CLASSES = ("db.t4g.micro", "db.t4g.small", "db.t4g.medium", "db.t4g.large", "db.r6g.large", "db.r6g.xlarge")
_ENGINES = ("postgres", "mysql", "aurora-postgresql")
RED_DB = "orders-db"
SNAPSHOT_AT = datetime(2026, 12, 9, 3, 0, tzinfo=UTC)


def build_rds() -> FakeRds:
    rds = FakeRds(REGION)
    rds.orderable = [{"Engine": e, "DBInstanceClass": c, "EngineVersion": "16.4"} for e in _ENGINES for c in _CLASSES]
    rds.add_instance("orders-db", "postgres", "db.t4g.medium", tags=_TAGS, latest_restorable=NOW)
    rds.add_snapshot("dbops-orders-db-202612090300", "orders-db", tags=_TAGS)["SnapshotCreateTime"] = SNAPSHOT_AT
    billing = rds.add_instance("billing-db", "mysql", "db.t4g.small", tags=_TAGS, latest_restorable=NOW,
                               parameter_group="billing-mysql8")
    billing["DBParameterGroups"][0]["ParameterApplyStatus"] = "pending-reboot"  # a restart applies them
    rds.add_event("billing-db", "db-instance", "Backup completed", ["backup"],
                  datetime(2026, 12, 9, 15, 0, tzinfo=UTC))  # inside a 24h "yesterday" window ending at NOW
    rds.add_cluster("analytics", "aurora-postgresql", tags=_TAGS, latest_restorable=NOW)
    rds.add_snapshot("dbops-analytics-202612090300", "analytics", kind="cluster", tags=_TAGS)[
        "SnapshotCreateTime"] = SNAPSHOT_AT
    rds.add_instance("analytics-1", "aurora-postgresql", "db.r6g.large", cluster="analytics", latest_restorable=NOW)
    rds.add_instance("analytics-2", "aurora-postgresql", "db.r6g.large", cluster="analytics", latest_restorable=NOW)
    rds.add_instance("legacy-db", "postgres", "db.t3.micro", latest_restorable=NOW)  # untagged: invisible to the agent
    return rds


THROTTLED_TABLE = "orders-events"


def build_dynamodb() -> FakeDynamoDb:
    """Two tagged tables (orders-events throttles; sessions has point-in-time recovery off) and one untagged."""
    ddb = FakeDynamoDb(REGION)
    ddb.add_table(THROTTLED_TABLE, billing_mode="PROVISIONED", tags=_TAGS, read_capacity=50, write_capacity=25,
                  item_count=1_250_000, size_bytes=512_000_000, backups=[SNAPSHOT_AT])
    ddb.add_table("sessions", tags=_TAGS, pitr=False, ttl_attribute="expires_at", item_count=40_000,
                  size_bytes=8_000_000)
    ddb.add_table("legacy-cache", tags={"team": "old"}, item_count=10)  # untagged: invisible to the agent
    return ddb


def throttle_series(table: str, start: datetime, end: datetime, period: int) -> list[dict]:
    """ThrottledRequests sums: orders-events throttles (120-220 per period), every other table never does."""
    points = []
    t = start
    while t < end:
        jitter = zlib.crc32(f"{table}{t.isoformat()}".encode()) % 100
        points.append({"Timestamp": t.isoformat().replace("+00:00", "Z"),
                       "Sum": float(120 + jitter) if table == THROTTLED_TABLE else 0.0, "Unit": "Count"})
        t += timedelta(seconds=period)
    return points


def cpu_series(identifier: str, start: datetime, end: datetime, period: int) -> list[dict]:
    """CPUUtilization datapoints over the half-open window [start, end), one per `period` seconds.

    orders-db runs hot (85-95%), everything else idles (10-20%); the jitter is deterministic."""
    low, span = (85, 10) if identifier == RED_DB else (10, 10)
    points = []
    t = start
    while t < end:
        jitter = zlib.crc32(f"{identifier}{t.isoformat()}".encode()) % 1000 / 1000
        points.append({"Timestamp": t.isoformat().replace("+00:00", "Z"), "Average": round(low + span * jitter, 2),
                       "Unit": "Percent"})
        t += timedelta(seconds=period)
    return points


_ROWS = {
    "orders-db": {"region": REGION, "kind": "instance", "identifier": "orders-db", "engine": "postgres",
                  "instance_class": "db.t4g.medium", "env": "prod", "health_score": 35,
                  "storage": {"free_gb": 12.0, "trend_gb_per_day": 1.5, "days_to_full": 8, "days_to_90_pct": 3,
                              "used_pct": 88.0},
                  "open_alarms": 1, "status": "CRITICAL", "reason": "CPU above 80% for 3 hours",
                  "data_incomplete": False, "baseline_hours": None, "sessions": None},
    "billing-db": {"region": REGION, "kind": "instance", "identifier": "billing-db", "engine": "mysql",
                   "instance_class": "db.t4g.small", "env": "prod", "health_score": 92,
                   "storage": {"free_gb": 80.0, "trend_gb_per_day": 0.2, "days_to_full": 400, "days_to_90_pct": 360,
                               "used_pct": 20.0},
                   "open_alarms": 0, "status": "OK", "reason": None, "data_incomplete": False,
                   "baseline_hours": None, "sessions": None},
    "analytics": {"region": REGION, "kind": "cluster", "identifier": "analytics", "engine": "aurora-postgresql",
                  "instance_class": "db.r6g.large", "env": "prod", "health_score": 88,
                  "storage": {"free_gb": None, "trend_gb_per_day": None, "days_to_full": None, "days_to_90_pct": None,
                              "used_pct": None},
                  "open_alarms": 0, "status": "OK", "reason": None, "data_incomplete": False,
                  "baseline_hours": None, "sessions": None},
}
_RECS = {
    "orders-db": [{"title": "CPU saturated on db.t4g.medium", "severity": "critical",
                   "evidence": ["CPUUtilization averaged 90% over the last 3 hours"],
                   "suggested_action": "resize to db.t4g.large"}],
    "billing-db": [],
    "analytics": [],
}
_SLOW = {
    "orders-db": [{"identifier": "orders-db", "cluster": None, "region": REGION, "engine": "postgres", "env": "prod",
                   "statement_id": "stmt-1", "text": "select * from orders where customer_id = ? order by created_at",
                   "shortened": False, "avg_ms_per_call": 1840.0, "calls_per_sec": 12.5, "rows_per_call": 5000.0,
                   "load_share": 0.62, "users": [{"user": "app", "share": 1.0}],
                   "waits": [{"wait_event": "CPU", "share": 0.9}], "no_index_used": 1.0,
                   "first_seen": "2026-12-10T08:00:00Z", "last_seen": "2026-12-10T11:55:00Z"}],
    "billing-db": [],
    "analytics": [],
}


def health_transport() -> httpx.MockTransport:
    """health-analytics for the eval fleet: GET /fleet, /fleet/{id}/recommendations, /fleet/{id}/slow-queries."""
    as_of = NOW.isoformat().replace("+00:00", "Z")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/fleet":
            return httpx.Response(200, json={"as_of": as_of, "databases": list(_ROWS.values())})
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "fleet" and parts[2] in ("recommendations", "slow-queries"):
            ident = parts[1]
            if ident not in _ROWS:
                return httpx.Response(404, json={"error": {"message": f"{ident} is not a managed database"}})
            if parts[2] == "recommendations":
                return httpx.Response(200, json=_RECS[ident])
            return httpx.Response(200, json={"as_of": as_of, "window_start": (NOW - timedelta(hours=1)).isoformat(),
                                             "window_end": as_of, "rows": _SLOW[ident], "unavailable": []})
        return httpx.Response(404, json={"error": {"message": "not found"}})

    return httpx.MockTransport(handler)

from datetime import datetime, timedelta

from mock_backend.clock import iso
from mock_backend.state import MockState

REGION = "us-east-1"

# identifier, kind, engine, class, env, score, free_gb, trend_gb_per_day, days_to_full, used_pct, open_alarms
_FLEET = [
    ("prod-orders-db", "cluster", "aurora-postgresql", "db.r6g.large", "prod", 42, 45.0, 5.0, 9, 91.2, 2),
    ("prod-payments-db", "cluster", "aurora-postgresql", "db.r6g.xlarge", "prod", 91, 600.0, 5.0, 120, 40.0, 0),
    ("prod-analytics-db", "instance", "postgres", "db.m6g.2xlarge", "prod", 68, 270.0, 10.0, 27, 73.6, 1),
    ("prod-users-db", "cluster", "aurora-mysql", "db.r6g.large", "prod", 88, 420.0, 2.0, 210, 18.0, 0),
    ("prod-inventory-db", "cluster", "aurora-mysql", "db.r6g.large", "prod", 84, 285.0, 3.0, 95, 44.4, 0),
    ("prod-search-db", "instance", "postgres", "db.m6g.large", "prod", 81, 192.0, 3.0, 64, 62.5, 0),
    ("staging-legacy-db", "instance", "postgres", "db.t3.large", "staging", 74, 44.0, 2.0, 22, 78.0, 0),
    ("legacy-reports-db", "instance", "mysql", "db.m5.large", "staging", 38, 120.0, 0.0, None, 40.0, 1),
    ("staging-orders-db", "cluster", "aurora-postgresql", "db.r6g.large", "staging", 86, 300.0, 1.0, 300, 25.0, 0),
    ("staging-payments-db", "cluster", "aurora-postgresql", "db.r6g.large", "staging", 90, 360.0, 2.0, 180, 28.0, 0),
    ("staging-users-db", "cluster", "aurora-mysql", "db.t4g.medium", "staging", 79, 90.0, 2.0, 45, 55.0, 0),
    # Aurora-like: no storage signal (spec 9.1)
    ("dev-orders-db", "cluster", "aurora-postgresql", "db.t4g.medium", "dev", 95, None, None, None, None, 0),
    ("dev-sandbox-db", "instance", "postgres", "db.t3.medium", "dev", 70, 33.0, 1.0, 33, 67.0, 0),
    ("dev-mysql-db", "instance", "mysql", "db.t3.medium", "dev", 82, 150.0, 1.0, 150, 25.0, 0),
]

# Seed reasons for the rows that aren't OK (the service derives them from its checks)
_REASONS = {
    "prod-orders-db": "CPU p95 over 1 h: 91% (CloudWatch)",
    "legacy-reports-db": "Automated backups are off (retention 0 days)",
    "prod-analytics-db": "Connections at 78% of max_connections (CloudWatch)",
    "staging-legacy-db": "Storage full in 22 days",
    "staging-users-db": "CPU p95 over 1 h: 74% (CloudWatch)",
    "dev-sandbox-db": "Read latency 24 ms (CloudWatch)",
}
_BASELINE_HOURS = {"dev-sandbox-db": 12}  # baseline still building

# Performance Insights session counters (FleetDatabase.sessions): one entry per instance, one per member for a cluster
_SESSIONS = {
    "prod-orders-db": [
        ("prod-orders-db-1", 7.0, "counter", 1260.0, 3.0, 0.62, {}),
        ("prod-orders-db-2", 0.0, "counter", None, None, 0.35, {"idle_in_txn_max_seconds": "not reported on readers",
                                                                "idle_in_txn_count": "not reported on readers"}),
    ],
    "prod-analytics-db": [("prod-analytics-db", 1.0, "counter", 45.0, 1.0, 0.18, {})],
}

# Slow statements: instance, cluster, engine, env, statement_id, text, avg_ms_per_call, calls_per_sec,
# rows_per_call, load_share, top user, top wait, no_index_used, first seen (hours ago), last seen (hours ago).
# Text is tokenized (literals replaced by ?), as Performance Insights gives it.
_ORDERS_SQL = ("SELECT o.*, c.name FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = ? "
               "ORDER BY o.created_at DESC LIMIT ?")
_SLOW = [
    ("prod-orders-db-1", "prod-orders-db", "aurora-postgresql", "prod", "4A1F0C2B9D7E6F01",
     _ORDERS_SQL, 6240.0, 0.9, 50.0, 0.38, "orders_app", "IO:DataFileRead", None, 140, 0),
    ("prod-orders-db-2", "prod-orders-db", "aurora-postgresql", "prod", "4A1F0C2B9D7E6F01",
     _ORDERS_SQL, 3880.0, 0.4, 50.0, 0.22, "orders_app", "IO:DataFileRead", None, 140, 0),
    ("prod-orders-db-1", "prod-orders-db", "aurora-postgresql", "prod", "77C2E1A0B3D4F5A6",
     "UPDATE order_items SET quantity = quantity - ? WHERE order_id = ? AND sku = ?", 1450.0, 2.5, 1.0, 0.12,
     "orders_app", "Lock:transactionid", None, 160, 0),
    ("prod-analytics-db", None, "postgres", "prod", "9B8A7C6D5E4F3A2B",
     "SELECT date_trunc(?, created_at), count(*) FROM events WHERE created_at > now() - interval ? GROUP BY ?",
     2310.0, 0.05, 720.0, 0.31, "analytics_ro", "CPU", None, 150, 2),
    ("prod-analytics-db", None, "postgres", "prod", "0F1E2D3C4B5A6978",
     "INSERT INTO events (id, kind, payload, created_at) VALUES (?, ?, ?, ?)", 3.2, 140.0, 1.0, 0.08,
     "ingest", "IO:WALWrite", None, 160, 0),
    ("legacy-reports-db", None, "mysql", "staging", "D41D8CD98F00B204",
     "SELECT * FROM report_rows WHERE report_id = ? AND region LIKE ?", 980.0, 0.3, 12000.0, 0.44, "reports",
     "wait/io/table/sql/handler", 1.0, 90, 5),
    ("prod-search-db", None, "postgres", "prod", "1122334455667788",
     "SELECT id FROM products WHERE to_tsvector(?, title) @@ plainto_tsquery(?, ?) LIMIT ?", 410.0, 6.0, 20.0, 0.27,
     "search_app", "CPU", None, 100, 30),
]
_SLOW_SHORTENED = {("prod-analytics-db", "9B8A7C6D5E4F3A2B")}  # PI cut the text short
_SLOW_UNAVAILABLE = [
    ("dev-mysql-db", "Performance Insights is off"),
    ("staging-legacy-db", "Performance Insights unavailable (read failed)"),
]


def panel_status(score: int, days_to_full: int | None, open_alarms: int) -> str:
    """The panel's rule, as health-analytics computes it (scoring.panel_status)."""
    if score < 50 or (days_to_full is not None and days_to_full <= 14):
        return "CRITICAL"
    if score < 80 or (days_to_full is not None and days_to_full <= 30) or open_alarms > 0:
        return "WARNING"
    return "OK"


def _days_to_90_pct(free: float | None, trend: float | None, used: float | None) -> int | None:
    if free is None or used is None or not trend or trend <= 0:
        return None
    if used >= 90:
        return 0
    allocated = free / (1 - used / 100)
    return int((free - 0.1 * allocated) / trend)


def _fleet(now: datetime) -> list[dict]:
    dbs = []
    for ident, kind, engine, cls, env, score, free, trend, days, used, alarms in _FLEET:
        status = panel_status(score, days, alarms)
        dbs.append({
            "identifier": ident, "kind": kind, "engine": engine, "instance_class": cls, "env": env,
            "region": REGION, "health_score": score,
            "storage": {"free_gb": free, "trend_gb_per_day": trend, "days_to_full": days,
                        "days_to_90_pct": _days_to_90_pct(free, trend, used), "used_pct": used},
            "open_alarms": alarms, "status": status,
            "reason": None if status == "OK" else _REASONS.get(ident, f"Score {score}"),
            "data_incomplete": False, "baseline_hours": _BASELINE_HOURS.get(ident),
            "sessions": _sessions(ident, now),
        })
    return dbs


def _sessions(ident: str, now: datetime) -> list[dict] | None:
    if ident not in _SESSIONS:
        return None
    return [{"instance": inst, "blocked": blocked, "blocked_source": source, "idle_in_txn_max_seconds": txn_max,
             "idle_in_txn_count": txn_count, "idle_share": idle, "as_of": iso(now - timedelta(minutes=1)),
             "unavailable_reasons": reasons}
            for inst, blocked, source, txn_max, txn_count, idle, reasons in _SESSIONS[ident]]


def _slow_queries(now: datetime) -> list[dict]:
    out = []
    for (inst, cluster, engine, env, sid, text, avg_ms, rate, rows, share, user, wait, no_index, first,
         last) in _SLOW:
        out.append({"identifier": inst, "cluster": cluster, "region": REGION, "engine": engine, "env": env,
                    "statement_id": sid, "text": text, "shortened": (inst, sid) in _SLOW_SHORTENED,
                    "avg_ms_per_call": avg_ms, "calls_per_sec": rate,
                    "rows_per_call": rows, "load_share": share, "users": [{"user": user, "share": 0.9}],
                    "waits": [{"wait_event": wait, "share": 0.7}], "no_index_used": no_index,
                    "first_seen": iso(now - timedelta(hours=first)), "last_seen": iso(now - timedelta(hours=last)),
                    "_hours_ago": last})
    return out


def _recommendations() -> dict[str, list[dict]]:
    def rec(title, severity, evidence, action):
        return {"title": title, "severity": severity, "evidence": evidence, "suggested_action": action}

    return {
        "prod-orders-db": [
            rec("Increase storage or enable storage autoscaling", "critical",
                ["Days to full: 9 (CloudWatch FreeStorageSpace, 14-day fit)", "Storage used: 91.2% (CloudWatch)"],
                "Raise allocated storage or turn on storage autoscaling with a maximum above the forecast."),
            rec("Investigate high CPU", "critical",
                ["CPU p95 over 24 h: 91% (CloudWatch)", "Top statement: SELECT … FROM orders (38% of load, PI)"],
                "Look at the top statements by load in Performance Insights and tune or index them."),
        ],
        "legacy-reports-db": [
            rec("Enable automated backups", "critical", ["Backup retention: 0 days (RDS)"],
                "Set a backup retention period of at least 7 days."),
            rec("Add a connection pooler (RDS Proxy or PgBouncer)", "warning",
                ["Connections at 412 of 500 max_connections (CloudWatch)",
                 "Idle sessions are not checked in part 4"],
                "Put RDS Proxy or PgBouncer in front of the database."),
        ],
    }


def _alarms(now: datetime) -> dict[str, list[dict]]:
    def alarm(name, metric, hours_ago, threshold, description, state="ALARM"):
        return {"name": name, "metric": metric, "state": state, "since": iso(now - timedelta(hours=hours_ago)),
                "threshold": threshold, "description": description}

    return {
        "prod-orders-db": [
            alarm("prod-orders-db-cpu-high", "CPUUtilization", 3, 85.0, "CPU above 85% for 15 minutes"),
            alarm("prod-orders-db-storage-low", "FreeStorageSpace", 30, 50.0, "Free storage below 50 GB"),
        ],
        "prod-analytics-db": [
            alarm("prod-analytics-db-replica-lag", "ReplicaLag", 1, 30.0, "Replica lag above 30 seconds"),
        ],
        "legacy-reports-db": [
            alarm("legacy-reports-db-connections", "DatabaseConnections", 52, 400.0, "Connections above 400"),
        ],
        "prod-payments-db": [
            alarm("dbops-us-east-1-instance-prod-payments-db-1-cpu-anomaly", "CPUUtilization", 6, None,
                  "outside the 3σ anomaly band", state="OK"),
        ],
    }


def seed_state(now: datetime) -> MockState:
    state = MockState(fleet=_fleet(now), alarms=_alarms(now), as_of=now, recommendations=_recommendations(),
                      slow_queries=_slow_queries(now),
                      slow_unavailable=[{"identifier": i, "region": REGION, "reason": r} for i, r in _SLOW_UNAVAILABLE])
    _seed_change_requests(state, now)
    _seed_audit(state, now)
    _seed_reports(state, now)
    _seed_users(state, now)
    return state


def _db_ref(state: MockState, identifier: str) -> dict:
    d = next(x for x in state.fleet if x["identifier"] == identifier)
    return {"identifier": d["identifier"], "kind": d["kind"], "engine": d["engine"], "region": d["region"]}


def _seed_change_requests(state: MockState, now: datetime) -> None:
    from mock_backend import changes

    def make(number, change_type, db, by, hours_ago, summary, diff, params=None, status="pending", **extra):
        state.next_cr_number = number
        created = now - timedelta(hours=hours_ago)
        cr = changes.new_change_request(state, change_type=change_type, database=_db_ref(state, db),
                                        requested_by=by, params=params or {}, diff=diff, summary=summary,
                                        now=created)
        cr["status"] = status
        for key, value in extra.items():
            cr[key] = value
        return cr, created

    def approval(by, at, mode="now", **kw):
        return {"decision": "approved", "decided_by": by, "decided_at": iso(at), "mode": mode,
                "override_reason": kw.get("override_reason"), "reason": None}

    def all_done(cr, at):
        cr["progress"] = [{"step": p["step"], "state": "done", "at": iso(at)} for p in cr["progress"]]

    def succeeded(cr, created, approver, message):
        done_at = created + timedelta(minutes=20)
        cr["approval"] = approval(approver, created + timedelta(minutes=15))
        all_done(cr, done_at)
        cr["result"] = {"outcome": "succeeded", "message": message, "report_id": None}

    tags_before, tags_after = {"owner": "payments"}, {"owner": "payments-core"}
    cr, t = make(130, "modify_tags", "prod-payments-db", "geeta", 144, "Change owner tag on prod-payments-db",
                 [{"field": "tag:owner", "before": "payments", "after": "payments-core"}],
                 params={"before": tags_before, "after": tags_after}, status="succeeded")
    succeeded(cr, t, "lakhan", "Tags updated")

    cr, t = make(131, "create_snapshot", "prod-orders-db", "geeta", 120, "Snapshot prod-orders-db before release",
                 [{"field": "snapshot", "before": None, "after": "prod-orders-db-pre-release-20261111"}],
                 params={"snapshot_identifier": "prod-orders-db-pre-release-20261111"}, status="succeeded")
    succeeded(cr, t, "lakhan", "Snapshot available")

    cr, t = make(132, "modify_instance_class", "staging-legacy-db", "ankit", 96,
                 "Resize staging-legacy-db to db.t3.large",
                 [{"field": "instance_class", "before": "db.t3.medium", "after": "db.t3.large"}],
                 params={"from_class": "db.t3.medium", "to_class": "db.t3.large"}, status="succeeded")
    succeeded(cr, t, "lakhan", "Instance class changed")
    cr["maintenance_window"]["inside_now"] = None

    cr, t = make(133, "create_snapshot", "legacy-reports-db", "geeta", 72, "Snapshot legacy-reports-db",
                 [{"field": "snapshot", "before": None, "after": "legacy-reports-db-manual-20261113"}],
                 params={"snapshot_identifier": "legacy-reports-db-manual-20261113"}, status="failed")
    cr["approval"] = approval("lakhan", t + timedelta(minutes=5))
    cr["progress"] = [{"step": "creating", "state": "failed", "at": iso(t + timedelta(minutes=9))},
                      {"step": "available", "state": "pending", "at": None}]
    cr["result"] = {"outcome": "failed", "message": "SnapshotQuotaExceeded: manual snapshot quota reached",
                    "report_id": None}

    cr, t = make(134, "modify_tags", "prod-orders-db", "geeta", 60, "Set owner tag on prod-orders-db",
                 [{"field": "tag:owner", "before": "orders", "after": "order-team"}],
                 params={"before": {"owner": "orders"}, "after": {"owner": "order-team"}}, status="rejected",
                 status_reason="Wrong owner tag")
    cr["approval"] = {"decision": "rejected", "decided_by": "lakhan", "decided_at": iso(t + timedelta(minutes=30)),
                      "mode": None, "override_reason": None, "reason": "Wrong owner tag"}

    cr, t = make(135, "modify_instance_class", "prod-payments-db", "ankit", 30,
                 "Resize prod-payments-db to db.r6g.2xlarge",
                 [{"field": "instance_class", "before": "db.r6g.xlarge", "after": "db.r6g.2xlarge"}],
                 params={"from_class": "db.r6g.xlarge", "to_class": "db.r6g.2xlarge"}, status="scheduled")
    cr["approval"] = approval("lakhan", t + timedelta(hours=1), mode="next_window")
    cr["progress"] = [{"step": "pre_snapshot", "state": "done", "at": iso(t + timedelta(hours=1))},
                      {"step": "scheduled", "state": "active", "at": iso(t + timedelta(hours=1))},
                      {"step": "applied", "state": "pending", "at": None}]

    cr, t = make(136, "restore_test", "legacy-reports-db", "ankit", 26, "Restore test of legacy-reports-db",
                 [{"field": "temporary_instance", "before": None, "after": "restoretest-legacy-reports-db-202611150800"},
                  {"field": "instance_class", "before": None, "after": "db.t3.micro"}],
                 params={"source_snapshot": "legacy-reports-db-auto-20261115"}, status="failed_cleanup_pending")
    cr["approval"] = approval("lakhan", t + timedelta(minutes=10))
    cr["progress"] = [{"step": s, "state": "done", "at": iso(t + timedelta(minutes=20 + 5 * i))}
                      for i, s in enumerate(["restoring", "available", "verified"])]
    cr["progress"].append({"step": "cleaned_up", "state": "failed", "at": iso(t + timedelta(minutes=50))})
    cr["result"] = {"outcome": "failed", "report_id": None,
                    "message": "Cleanup failed after 3 retries; the temporary instance is still running"}
    cr["status_reason"] = ("Cleanup failed 3 times: InvalidDBInstanceState: The database isn't in a state that "
                           "allows this change.")

    cr, t = make(137, "restore_test", "prod-payments-db", "lakhan", 24, "Restore test of prod-payments-db",
                 [{"field": "temporary_instance", "before": None, "after": "restoretest-prod-payments-db-202611151000"},
                  {"field": "instance_class", "before": None, "after": "db.t4g.medium"}],
                 params={"source_snapshot": "prod-payments-db-auto-20261115"}, status="succeeded")
    succeeded(cr, t, "ankit", "Restore test passed; temporary instance deleted")

    make(138, "modify_tags", "dev-sandbox-db", "geeta", 20, "Add team tag to dev-sandbox-db",
         [{"field": "tag:team", "before": None, "after": "platform"}],
         params={"before": {}, "after": {"team": "platform"}}, status="withdrawn")

    make(139, "modify_tags", "staging-legacy-db", "geeta", 8, "Set cost-center tag on staging-legacy-db",
         [{"field": "tag:cost-center", "before": "cc-100", "after": "cc-210"}],
         params={"before": {"cost-center": "cc-100"}, "after": {"cost-center": "cc-210"}})
    make(140, "modify_tags", "prod-orders-db", "geeta", 6, "Add backup-tier tag to prod-orders-db",
         [{"field": "tag:backup-tier", "before": None, "after": "gold"}],
         params={"before": {}, "after": {"backup-tier": "gold"}})
    make(141, "create_snapshot", "prod-payments-db", "lakhan", 5, "Snapshot prod-payments-db",
         [{"field": "snapshot", "before": None, "after": "prod-payments-db-manual-20261116"}],
         params={"snapshot_identifier": "prod-payments-db-manual-20261116"})
    make(142, "restore_test", "prod-payments-db", "ankit", 4, "Restore test of prod-payments-db",
         [{"field": "temporary_instance", "before": None, "after": "restoretest-prod-payments-db-202611160600"},
          {"field": "instance_class", "before": None, "after": "db.t4g.medium"},
          {"field": "estimated_cost_per_hour", "before": None, "after": "$0.07"}],
         params={"source_snapshot": "prod-payments-db-auto-20261116"})
    make(143, "modify_instance_class", "prod-orders-db", "ankit", 2, "Resize prod-orders-db to db.r6g.xlarge",
         [{"field": "instance_class", "before": "db.r6g.large", "after": "db.r6g.xlarge"}],
         params={"from_class": "db.r6g.large", "to_class": "db.r6g.xlarge"})
    cr, _ = make(144, "modify_instance_class", "staging-legacy-db", "lakhan", 1,
                 "Resize staging-legacy-db to db.t3.xlarge",
                 [{"field": "instance_class", "before": "db.t3.large", "after": "db.t3.xlarge"}],
                 params={"from_class": "db.t3.large", "to_class": "db.t3.xlarge"})
    cr["maintenance_window"]["inside_now"] = True
    state.next_cr_number = 145


_TOOLS = ["rds.describe_db_instances", "cloudwatch.get_metric_statistics", "rds.describe_events",
          "cloudwatch.describe_alarms"]


def _seed_audit(state: MockState, now: datetime) -> None:
    from mock_backend.changes import audit_row

    users = ["lakhan", "ankit", "geeta", "amit"]
    dbs = [d["identifier"] for d in state.fleet]
    for i in range(48):
        user, tool, db = users[i % 4], _TOOLS[i % len(_TOOLS)], dbs[(i * 5) % len(dbs)]
        audit_row(state, now=now - timedelta(hours=7.5 * i + 0.5), user=user, action="chat.tool_call", tool=tool,
                  database=db, result="error" if i % 11 == 10 else "ok",
                  detail=f'{{"db_instance_identifier": "{db}"}}')


def _seed_reports(state: MockState, now: datetime) -> None:
    from mock_backend.reports import fleet_health_builder, restore_test_builder

    def ready(report_id, kind, title, by, hours_ago, content):
        state.reports[report_id] = {"id": report_id, "kind": kind, "title": title, "status": "ready", "error": None,
                                    "created_at": iso(now - timedelta(hours=hours_ago)), "created_by": by,
                                    "formats": sorted(content), "_started": now, "_build": None,
                                    "_content": content}

    restore_cr = state.change_requests["CR-0137"]
    ready("rep-seed-restore", "restore_test", "Restore test CR-0137", "executor", 23,
          restore_test_builder(restore_cr)())
    restore_cr["result"]["report_id"] = "rep-seed-restore"
    ready("rep-seed-fleet", "fleet_health", "Fleet health (all envs)", "amit", 12, fleet_health_builder(state, None)())
    state.reports["rep-seed-failed"] = {
        "id": "rep-seed-failed", "kind": "change_history", "title": "Change history (last 30 days)",
        "status": "failed", "error": "Timed out reading CloudWatch", "created_at": iso(now - timedelta(hours=6)),
        "created_by": "ankit", "formats": [], "_started": now, "_build": None, "_content": {}}


def _seed_users(state: MockState, now: datetime) -> None:
    """The directory behind /admin/users: the four users.yaml people, as a Cognito pool would hold them."""
    rows = [("lakhan", "PRIVILEGED", True), ("ankit", "PRIVILEGED", True), ("geeta", "SAFE-WRITE", True),
            ("amit", "READ", False)]
    for i, (name, role, mfa) in enumerate(rows):
        state.users[name] = {
            "username": name, "email": f"{name}@example.com", "role": role,
            "status": "enabled" if mfa else "must_change_password", "mfa_enabled": mfa,
            "created_at": iso(now - timedelta(days=90 - i))}

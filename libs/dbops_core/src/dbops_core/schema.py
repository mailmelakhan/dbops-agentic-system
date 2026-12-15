"""Tables shared by agent-api and the executor. Schema changes go through Alembic (dbops_core/migrations)."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

metadata = sa.MetaData()
JSONType = sa.JSON().with_variant(JSONB(), "postgresql")
TS = sa.DateTime(timezone=True)

# Postgres only; sqlite computes max+1 inside the insert transaction.
cr_number_seq = sa.Sequence("cr_number_seq", metadata=metadata)
audit_number_seq = sa.Sequence("audit_number_seq", metadata=metadata)

conversations = sa.Table(
    "conversations", metadata,
    sa.Column("id", sa.String, primary_key=True),
    sa.Column("username", sa.String, nullable=False, index=True),
    sa.Column("title", sa.String, nullable=False),
    sa.Column("created_at", TS, nullable=False),
    sa.Column("updated_at", TS, nullable=False),
    sa.Column("deleted_at", TS, nullable=True),  # hidden by its owner; the rows stay (hide-chat design)
)
messages = sa.Table(
    "messages", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("conversation_id", sa.String, sa.ForeignKey("conversations.id"), nullable=False, index=True),
    sa.Column("role", sa.String, nullable=False),
    sa.Column("text", sa.Text, nullable=False),
    sa.Column("tool_steps", JSONType, nullable=False),
    sa.Column("change_request_ids", JSONType, nullable=False),
    sa.Column("run_id", sa.String, nullable=True),
    sa.Column("created_at", TS, nullable=False),
)
runs = sa.Table(
    "runs", metadata,
    sa.Column("run_id", sa.String, primary_key=True),
    sa.Column("conversation_id", sa.String, sa.ForeignKey("conversations.id"), nullable=False, index=True),
    sa.Column("username", sa.String, nullable=False),
    sa.Column("status", sa.String, nullable=False),
    sa.Column("error", sa.Text, nullable=True),
    sa.Column("cancel_requested", sa.Boolean, nullable=False, default=False),
    sa.Column("started_at", TS, nullable=False),
    sa.Column("ended_at", TS, nullable=True),
)
run_events = sa.Table(
    "run_events", metadata,
    sa.Column("run_id", sa.String, sa.ForeignKey("runs.run_id"), primary_key=True),
    sa.Column("seq", sa.Integer, primary_key=True),
    sa.Column("payload", JSONType, nullable=False),
    sa.Column("created_at", TS, nullable=False),
)
_one_active = sa.Index(
    "runs_one_active", runs.c.conversation_id, unique=True,
    postgresql_where=runs.c.status == "running", sqlite_where=runs.c.status == "running",
)

change_requests = sa.Table(
    "change_requests", metadata,
    sa.Column("id", sa.String, primary_key=True),
    sa.Column("change_type", sa.String, nullable=False),
    sa.Column("risk_tier", sa.String, nullable=False),
    sa.Column("database", JSONType, nullable=False),  # {identifier, kind, engine, region}
    sa.Column("requested_by", sa.String, nullable=False),
    sa.Column("requested_via", sa.String, nullable=False),
    sa.Column("conversation_id", sa.String, nullable=True),
    sa.Column("created_at", TS, nullable=False),
    sa.Column("summary", sa.Text, nullable=False),
    sa.Column("params", JSONType, nullable=False),
    sa.Column("diff", JSONType, nullable=False),
    sa.Column("impact", sa.Text, nullable=False),
    sa.Column("rollback_plan", JSONType, nullable=False),
    sa.Column("maintenance_window", JSONType, nullable=False),
    sa.Column("status", sa.String, nullable=False, index=True),
    sa.Column("approval", JSONType, nullable=True),
    sa.Column("progress", JSONType, nullable=False),
    sa.Column("result", JSONType, nullable=True),
    sa.Column("rollback_of", sa.String, nullable=True),
    sa.Column("status_reason", sa.Text, nullable=True),
    sa.Column("lock_key", sa.String, nullable=True),
    sa.Column("updated_at", TS, nullable=False),
    sa.Column("version", sa.Integer, nullable=False, default=1, server_default="1"),
)
_lock_key = sa.Index("change_requests_lock_key", change_requests.c.lock_key, unique=True)

jobs = sa.Table(
    "jobs", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("cr_id", sa.String, sa.ForeignKey("change_requests.id"), nullable=False, index=True),
    sa.Column("kind", sa.String, nullable=False),  # execute | watch_scheduled | cancel | cleanup_retry
    sa.Column("step", sa.Integer, nullable=False, default=0, server_default="0"),
    sa.Column("step_state", JSONType, nullable=False),
    sa.Column("next_run_at", TS, nullable=False),
    sa.Column("lease_owner", sa.String, nullable=True),
    sa.Column("lease_until", TS, nullable=True),
    sa.Column("status", sa.String, nullable=False),  # active | done | failed
    sa.Column("created_at", TS, nullable=False),
    sa.Column("updated_at", TS, nullable=False),
)
_jobs_due = sa.Index("jobs_status_next_run_at", jobs.c.status, jobs.c.next_run_at)

audit = sa.Table(
    "audit", metadata,
    sa.Column("id", sa.String, primary_key=True),  # aud-<sequence>
    sa.Column("ts", TS, nullable=False),
    sa.Column("user", sa.String, nullable=False),
    sa.Column("action", sa.String, nullable=False),
    sa.Column("tool", sa.String, nullable=True),
    sa.Column("database", sa.String, nullable=True),
    sa.Column("result", sa.String, nullable=False),  # ok | error | denied
    sa.Column("change_request_id", sa.String, nullable=True),
    sa.Column("detail", sa.Text, nullable=False),
)
_audit_ts = sa.Index("audit_ts", audit.c.ts)
_audit_facets = sa.Index("audit_user_database_tool", audit.c.user, audit.c.database, audit.c.tool)

reports = sa.Table(
    "reports", metadata,
    sa.Column("id", sa.String, primary_key=True),
    sa.Column("kind", sa.String, nullable=False),
    sa.Column("title", sa.String, nullable=False),
    sa.Column("status", sa.String, nullable=False),
    sa.Column("error", sa.Text, nullable=True),
    sa.Column("created_at", TS, nullable=False),
    sa.Column("created_by", sa.String, nullable=False),
    sa.Column("formats", JSONType, nullable=False),
)
report_files = sa.Table(
    "report_files", metadata,
    sa.Column("report_id", sa.String, sa.ForeignKey("reports.id"), primary_key=True),
    sa.Column("format", sa.String, primary_key=True),
    sa.Column("content", sa.Text, nullable=False),
)

# part 4: health-analytics
health_current = sa.Table(
    "health_current", metadata,
    sa.Column("region", sa.String, primary_key=True),
    sa.Column("kind", sa.String, primary_key=True),
    sa.Column("identifier", sa.String, primary_key=True),
    sa.Column("parent_cluster", sa.String, nullable=True),  # set on Aurora members
    sa.Column("fleet_row", sa.Boolean, nullable=False),  # true for standalone instances and clusters
    sa.Column("payload", JSONType, nullable=False),  # FleetDatabase dict
    sa.Column("checks", JSONType, nullable=False),  # list of CheckResult dicts
    sa.Column("recommendations", JSONType, nullable=False),
    sa.Column("alarms", JSONType, nullable=False),  # contract Alarm dicts plus level
    sa.Column("inputs", JSONType, nullable=False),  # alarm inputs
    sa.Column("polled_at", TS, nullable=False),
    sa.Column("missing_since_poll", sa.Integer, nullable=True),
    sa.Column("updated_at", TS, nullable=False),
)
health_polls = sa.Table(
    "health_polls", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("started_at", TS, nullable=False, index=True),
    sa.Column("ended_at", TS, nullable=True),
    sa.Column("ok", sa.Boolean, nullable=True),
    sa.Column("error", sa.Text, nullable=True),
    sa.Column("db_count", sa.Integer, nullable=True),
)
alerts = sa.Table(
    "alerts", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("sqs_message_id", sa.String, nullable=False),
    sa.Column("region", sa.String, nullable=False),
    sa.Column("alarm_name", sa.String, nullable=False),
    sa.Column("database", sa.String, nullable=False),
    sa.Column("metric", sa.String, nullable=False),
    sa.Column("level", sa.String, nullable=False),
    sa.Column("state", sa.String, nullable=False),
    sa.Column("previous_state", sa.String, nullable=False),
    sa.Column("at", TS, nullable=False),
    sa.Column("reason", sa.Text, nullable=False),
    sa.Column("published", sa.Boolean, nullable=False, default=False, server_default=sa.false()),
    sa.Column("published_at", TS, nullable=True),
    sa.Column("created_at", TS, nullable=False),
)
_alerts_sqs_message_id = sa.Index("alerts_sqs_message_id", alerts.c.sqs_message_id, unique=True)
_alerts_dedupe = sa.Index("alerts_database_metric_level_created_at", alerts.c.database, alerts.c.metric,
                          alerts.c.level, alerts.c.created_at)
refresh_requests = sa.Table(
    "refresh_requests", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),  # always 1
    sa.Column("last_at", TS, nullable=False),
)

# part 5: slow queries (Performance Insights samples)
slow_query_windows = sa.Table(
    "slow_query_windows", metadata,
    sa.Column("resource_id", sa.String, primary_key=True),
    sa.Column("window_end", TS, primary_key=True),
    sa.Column("region", sa.String, nullable=False),
    sa.Column("identifier", sa.String, nullable=False),
    sa.Column("cluster", sa.String, nullable=True),
    sa.Column("engine", sa.String, nullable=False),
    sa.Column("window_start", TS, nullable=False),
    sa.Column("total_load_aas", sa.Float, nullable=True),
    sa.Column("stats_available", sa.Boolean, nullable=False),
    sa.Column("poll_id", sa.Integer, nullable=False),
    sa.Index("ix_slow_query_windows_region_identifier_window_end", "region", "identifier", "window_end"),
)
slow_query_statements = sa.Table(
    "slow_query_statements", metadata,
    sa.Column("region", sa.String, primary_key=True),
    sa.Column("resource_id", sa.String, primary_key=True),
    sa.Column("statement_id", sa.String, primary_key=True),
    sa.Column("text", sa.Text, nullable=False),
    sa.Column("shortened", sa.Boolean, nullable=False),
    sa.Column("engine", sa.String, nullable=False),
    sa.Column("first_seen", TS, nullable=False),
    sa.Column("last_seen", TS, nullable=False),
)
slow_query_samples = sa.Table(
    "slow_query_samples", metadata,
    sa.Column("resource_id", sa.String, primary_key=True),
    sa.Column("window_end", TS, primary_key=True),
    sa.Column("statement_id", sa.String, primary_key=True),
    sa.Column("calls", sa.Float, nullable=True),
    sa.Column("total_ms", sa.Float, nullable=True),
    sa.Column("rows", sa.Float, nullable=True),
    sa.Column("load_aas", sa.Float, nullable=False),
    sa.Column("users", JSONType, nullable=False),
    sa.Column("waits", JSONType, nullable=False),
    sa.Column("no_index_used", sa.Float, nullable=True),
    sa.ForeignKeyConstraint(["resource_id", "window_end"],
                            ["slow_query_windows.resource_id", "slow_query_windows.window_end"],
                            ondelete="CASCADE"),
    sa.Index("ix_slow_query_samples_resource_id_window_end", "resource_id", "window_end"),
)

# One row per user whose tokens issued at or before revoked_at are rejected (see dbops_core.revocations).
auth_revocations = sa.Table(
    "auth_revocations", metadata,
    sa.Column("username", sa.String, primary_key=True),
    sa.Column("revoked_at", TS, nullable=False),
    sa.Column("reason", sa.String, nullable=False),
)

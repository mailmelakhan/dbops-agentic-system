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

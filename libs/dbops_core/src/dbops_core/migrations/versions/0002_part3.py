"""part 3: change_requests, jobs, audit, reports, report_files and the id sequences"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE SEQUENCE IF NOT EXISTS cr_number_seq")
        op.execute("CREATE SEQUENCE IF NOT EXISTS audit_number_seq")

    op.create_table(
        "change_requests",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("change_type", sa.String, nullable=False),
        sa.Column("risk_tier", sa.String, nullable=False),
        sa.Column("database", JSONType, nullable=False),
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
        sa.Column("status", sa.String, nullable=False),
        sa.Column("approval", JSONType, nullable=True),
        sa.Column("progress", JSONType, nullable=False),
        sa.Column("result", JSONType, nullable=True),
        sa.Column("rollback_of", sa.String, nullable=True),
        sa.Column("status_reason", sa.Text, nullable=True),
        sa.Column("lock_key", sa.String, nullable=True),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
    )
    op.create_index("ix_change_requests_status", "change_requests", ["status"])
    op.create_index("change_requests_lock_key", "change_requests", ["lock_key"], unique=True)

    op.create_table(
        "jobs",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("cr_id", sa.String, sa.ForeignKey("change_requests.id"), nullable=False),
        sa.Column("kind", sa.String, nullable=False),
        sa.Column("step", sa.Integer, nullable=False, server_default="0"),
        sa.Column("step_state", JSONType, nullable=False),
        sa.Column("next_run_at", TS, nullable=False),
        sa.Column("lease_owner", sa.String, nullable=True),
        sa.Column("lease_until", TS, nullable=True),
        sa.Column("status", sa.String, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_index("ix_jobs_cr_id", "jobs", ["cr_id"])
    op.create_index("jobs_status_next_run_at", "jobs", ["status", "next_run_at"])

    op.create_table(
        "audit",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("ts", TS, nullable=False),
        sa.Column("user", sa.String, nullable=False),
        sa.Column("action", sa.String, nullable=False),
        sa.Column("tool", sa.String, nullable=True),
        sa.Column("database", sa.String, nullable=True),
        sa.Column("result", sa.String, nullable=False),
        sa.Column("change_request_id", sa.String, nullable=True),
        sa.Column("detail", sa.Text, nullable=False),
    )
    op.create_index("audit_ts", "audit", ["ts"])
    op.create_index("audit_user_database_tool", "audit", ["user", "database", "tool"])

    op.create_table(
        "reports",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("kind", sa.String, nullable=False),
        sa.Column("title", sa.String, nullable=False),
        sa.Column("status", sa.String, nullable=False),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("created_by", sa.String, nullable=False),
        sa.Column("formats", JSONType, nullable=False),
    )
    op.create_table(
        "report_files",
        sa.Column("report_id", sa.String, sa.ForeignKey("reports.id"), primary_key=True),
        sa.Column("format", sa.String, primary_key=True),
        sa.Column("content", sa.Text, nullable=False),
    )


def downgrade() -> None:
    for table in ("report_files", "reports", "audit", "jobs", "change_requests"):
        op.drop_table(table)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP SEQUENCE IF EXISTS audit_number_seq")
        op.execute("DROP SEQUENCE IF EXISTS cr_number_seq")

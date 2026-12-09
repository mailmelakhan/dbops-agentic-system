"""part 4: health_current, health_polls, alerts, refresh_requests"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "health_current",
        sa.Column("region", sa.String, primary_key=True),
        sa.Column("kind", sa.String, primary_key=True),
        sa.Column("identifier", sa.String, primary_key=True),
        sa.Column("parent_cluster", sa.String, nullable=True),
        sa.Column("fleet_row", sa.Boolean, nullable=False),
        sa.Column("payload", JSONType, nullable=False),
        sa.Column("checks", JSONType, nullable=False),
        sa.Column("recommendations", JSONType, nullable=False),
        sa.Column("alarms", JSONType, nullable=False),
        sa.Column("inputs", JSONType, nullable=False),
        sa.Column("polled_at", TS, nullable=False),
        sa.Column("missing_since_poll", sa.Integer, nullable=True),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_table(
        "health_polls",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("started_at", TS, nullable=False),
        sa.Column("ended_at", TS, nullable=True),
        sa.Column("ok", sa.Boolean, nullable=True),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("db_count", sa.Integer, nullable=True),
    )
    op.create_index("ix_health_polls_started_at", "health_polls", ["started_at"])
    op.create_table(
        "alerts",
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
        sa.Column("published", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("published_at", TS, nullable=True),
        sa.Column("created_at", TS, nullable=False),
    )
    op.create_index("alerts_sqs_message_id", "alerts", ["sqs_message_id"], unique=True)
    op.create_index("alerts_database_metric_level_created_at", "alerts",
                    ["database", "metric", "level", "created_at"])
    op.create_table(
        "refresh_requests",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("last_at", TS, nullable=False),
    )


def downgrade() -> None:
    for table in ("refresh_requests", "alerts", "health_polls", "health_current"):
        op.drop_table(table)

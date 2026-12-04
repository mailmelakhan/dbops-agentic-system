"""part 2 baseline: conversations, messages, runs, run_events

Each table is created only if absent, so databases that part 2's metadata.create_all already populated adopt
Alembic without change.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("conversations"):
        op.create_table(
            "conversations",
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("username", sa.String, nullable=False),
            sa.Column("title", sa.String, nullable=False),
            sa.Column("created_at", TS, nullable=False),
            sa.Column("updated_at", TS, nullable=False),
        )
        op.create_index("ix_conversations_username", "conversations", ["username"])
    if not insp.has_table("messages"):
        op.create_table(
            "messages",
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("conversation_id", sa.String, sa.ForeignKey("conversations.id"), nullable=False),
            sa.Column("role", sa.String, nullable=False),
            sa.Column("text", sa.Text, nullable=False),
            sa.Column("tool_steps", JSONType, nullable=False),
            sa.Column("change_request_ids", JSONType, nullable=False),
            sa.Column("run_id", sa.String, nullable=True),
            sa.Column("created_at", TS, nullable=False),
        )
        op.create_index("ix_messages_conversation_id", "messages", ["conversation_id"])
    if not insp.has_table("runs"):
        op.create_table(
            "runs",
            sa.Column("run_id", sa.String, primary_key=True),
            sa.Column("conversation_id", sa.String, sa.ForeignKey("conversations.id"), nullable=False),
            sa.Column("username", sa.String, nullable=False),
            sa.Column("status", sa.String, nullable=False),
            sa.Column("error", sa.Text, nullable=True),
            sa.Column("cancel_requested", sa.Boolean, nullable=False),
            sa.Column("started_at", TS, nullable=False),
            sa.Column("ended_at", TS, nullable=True),
        )
        op.create_index("ix_runs_conversation_id", "runs", ["conversation_id"])
        op.create_index("runs_one_active", "runs", ["conversation_id"], unique=True,
                        postgresql_where=sa.text("status = 'running'"), sqlite_where=sa.text("status = 'running'"))
    if not insp.has_table("run_events"):
        op.create_table(
            "run_events",
            sa.Column("run_id", sa.String, sa.ForeignKey("runs.run_id"), primary_key=True),
            sa.Column("seq", sa.Integer, primary_key=True),
            sa.Column("payload", JSONType, nullable=False),
            sa.Column("created_at", TS, nullable=False),
        )


def downgrade() -> None:
    for table in ("run_events", "runs", "messages", "conversations"):
        op.drop_table(table)

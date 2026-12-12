"""part 5: slow_query_windows, slow_query_statements, slow_query_samples"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "slow_query_windows",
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
    )
    op.create_index("ix_slow_query_windows_region_identifier_window_end", "slow_query_windows",
                    ["region", "identifier", "window_end"])
    op.create_table(
        "slow_query_statements",
        sa.Column("region", sa.String, primary_key=True),
        sa.Column("resource_id", sa.String, primary_key=True),
        sa.Column("statement_id", sa.String, primary_key=True),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("shortened", sa.Boolean, nullable=False),
        sa.Column("engine", sa.String, nullable=False),
        sa.Column("first_seen", TS, nullable=False),
        sa.Column("last_seen", TS, nullable=False),
    )
    op.create_table(
        "slow_query_samples",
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
    )
    op.create_index("ix_slow_query_samples_resource_id_window_end", "slow_query_samples",
                    ["resource_id", "window_end"])


def downgrade() -> None:
    for table in ("slow_query_samples", "slow_query_statements", "slow_query_windows"):
        op.drop_table(table)

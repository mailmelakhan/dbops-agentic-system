"""hide-chat: conversations.deleted_at (a user's deleted chat is hidden, not erased)"""
import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("conversations", sa.Column("deleted_at", TS, nullable=True))


def downgrade() -> None:
    op.drop_column("conversations", "deleted_at")

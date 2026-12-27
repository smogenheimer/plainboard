"""A link between projects has its own limit of messages in 24 hours (0: none); the existing ones keep 50."""

import sqlalchemy as sa
from alembic import op

revision = "0144"
down_revision = "0143"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("issue_sources") as batch:
        batch.add_column(sa.Column("daily_limit", sa.Integer(), nullable=False, server_default="50"))


def downgrade() -> None:
    with op.batch_alter_table("issue_sources") as batch:
        batch.drop_column("daily_limit")

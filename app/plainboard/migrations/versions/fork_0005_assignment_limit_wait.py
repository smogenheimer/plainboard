"""an assignment held by a usage limit or an overload says why, until when and on which subscription (#5)

Revision ID: fork_0005
Revises: fork_0004

What the ticket and the chat show while it waits, and what makes one notice per waiting period and the
backoff after an overload. Empty when nothing holds it.
"""
from alembic import op
import sqlalchemy as sa

revision = "fork_0005"
down_revision = "fork_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("assignments") as batch:
        batch.add_column(sa.Column("limit_wait", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("assignments") as batch:
        batch.drop_column("limit_wait")

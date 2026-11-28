"""an assignment held by a usage limit or an overload says why, until when and on which subscription (#5)

Revision ID: fork_0006
Revises: fork_0005

What the ticket and the chat show while it waits, and what makes one notice per waiting period and the
backoff after an overload. Empty when nothing holds it.

Was fork_0005 on the agents branch until the supervisor migration from main took that number (#382). A
database stamped with that old fork_0005 already has the column, so it is only added when missing; the
supervisor schema such a database lacks is added by fork_0007.
"""
from alembic import op
import sqlalchemy as sa

revision = "fork_0006"
down_revision = "fork_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "limit_wait" in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("assignments")}:
        return
    with op.batch_alter_table("assignments") as batch:
        batch.add_column(sa.Column("limit_wait", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("assignments") as batch:
        batch.drop_column("limit_wait")

"""review gate: a green train waits for the user's review (#31)

Revision ID: fork_0004
Revises: fork_0003
"""
from alembic import op
import sqlalchemy as sa

revision = "fork_0004"
down_revision = "fork_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("repositories") as batch:
        batch.add_column(sa.Column("review_gate", sa.Boolean(), nullable=False, server_default=sa.false()))
    with op.batch_alter_table("trains") as batch:
        batch.add_column(sa.Column("review_decision_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("trains") as batch:
        batch.drop_column("review_decision_id")
    with op.batch_alter_table("repositories") as batch:
        batch.drop_column("review_gate")

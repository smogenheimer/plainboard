"""Plain Budget (#24): the share of each usage window a subscription may be used for, and a project's own lower one.

Revision ID: fork_0010
Revises: fork_0009
"""
import sqlalchemy as sa
from alembic import op

revision = "fork_0010"
down_revision = "fork_0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("budgets", sa.JSON(), nullable=True))
    op.add_column("projects", sa.Column("budgets", sa.JSON(), nullable=True))
    op.add_column("projects", sa.Column("limit_budget", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("limit_budget")
        batch.drop_column("budgets")
    with op.batch_alter_table("accounts") as batch:
        batch.drop_column("budgets")

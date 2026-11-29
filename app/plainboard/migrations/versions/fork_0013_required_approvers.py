"""required approvers: a green train waits for approving reviews on GitHub (#28)

Revision ID: fork_0013
Revises: fork_0012
"""
from alembic import op
import sqlalchemy as sa

revision = "fork_0013"
down_revision = "fork_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("repositories") as batch:
        batch.add_column(sa.Column("required_approvers", sa.JSON(), nullable=True))
    with op.batch_alter_table("trains") as batch:
        batch.add_column(sa.Column("approval_waits", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("approval_skipped_by", sa.String(length=200), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("trains") as batch:
        batch.drop_column("approval_skipped_by")
        batch.drop_column("approval_waits")
    with op.batch_alter_table("repositories") as batch:
        batch.drop_column("required_approvers")

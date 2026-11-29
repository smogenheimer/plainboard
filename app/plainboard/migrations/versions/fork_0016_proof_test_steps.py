"""tickets: needs visual proof (#34) and test steps (#32)

Revision ID: fork_0016
Revises: fork_0015
"""
from alembic import op
import sqlalchemy as sa

revision = "fork_0016"
down_revision = "fork_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("needs_visual_proof", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("test_steps", sa.Text(), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("tasks") as batch:
        batch.drop_column("test_steps")
        batch.drop_column("needs_visual_proof")

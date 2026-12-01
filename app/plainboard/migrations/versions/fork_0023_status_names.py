"""The board's own names of the five statuses and of their plain parts (#51): projects.status_names.

Revision ID: fork_0023
Revises: fork_0022
"""
import sqlalchemy as sa
from alembic import op

revision = "fork_0023"
down_revision = "fork_0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("status_names", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("status_names")

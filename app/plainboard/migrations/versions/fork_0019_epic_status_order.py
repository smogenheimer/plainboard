"""Epics (#47) get the statuses and priorities of tickets, their own order and an archive.

Revision ID: fork_0019
Revises: fork_0018
"""
import sqlalchemy as sa
from alembic import op

revision = "fork_0019"
down_revision = "fork_0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("epics") as batch:
        batch.alter_column("status", type_=sa.String(length=20), existing_type=sa.String(length=10), existing_nullable=False)
        batch.add_column(sa.Column("priority", sa.String(length=10), nullable=False, server_default="medium"))
        batch.add_column(sa.Column("position", sa.Float(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("archived_at", sa.DateTime(), nullable=True))
    op.execute("UPDATE epics SET status = 'todo' WHERE status <> 'done'")
    op.execute("UPDATE epics SET position = number * 1024")
    with op.batch_alter_table("epics") as batch:
        batch.alter_column("priority", server_default=None, existing_type=sa.String(length=10), existing_nullable=False)
        batch.alter_column("position", server_default=None, existing_type=sa.Float(), existing_nullable=False)


def downgrade() -> None:
    op.execute("UPDATE epics SET status = 'open' WHERE status <> 'done'")
    with op.batch_alter_table("epics") as batch:
        batch.drop_column("archived_at")
        batch.drop_column("position")
        batch.drop_column("priority")
        batch.alter_column("status", type_=sa.String(length=10), existing_type=sa.String(length=20), existing_nullable=False)

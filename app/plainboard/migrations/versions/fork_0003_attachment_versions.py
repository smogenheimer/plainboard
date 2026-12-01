"""attachment versions on a ticket (#21)

Revision ID: fork_0003
Revises: fork_0002

A new screenshot used to land next to the old ones, and reviewing meant comparing file names. An attachment now
names the earlier version it replaces; a chain of them is one slot, and the newest is current. Files from before
stay single versions.
"""
from alembic import op

from plainboard.migrations.constraints import drop_foreign_keys
import sqlalchemy as sa

revision = "fork_0003"
down_revision = "fork_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("attachments") as batch:
        batch.add_column(sa.Column("replaces_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_attachments_replaces_id", "attachments", ["replaces_id"], ["id"], ondelete="SET NULL")
        batch.create_index("ix_attachments_replaces_id", ["replaces_id"])


def downgrade() -> None:
    with op.batch_alter_table("attachments") as batch:
        batch.drop_index("ix_attachments_replaces_id")
        drop_foreign_keys(batch, "attachments", "replaces_id")
        batch.drop_column("replaces_id")

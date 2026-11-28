"""Record whether a limited turn will retry.

Revision ID: fork_0008
Revises: fork_0007
"""
import sqlalchemy as sa
from alembic import op

revision = "fork_0008"
down_revision = "fork_0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("retrying_limit", sa.Boolean(), nullable=False, server_default=sa.false()))
    # Older rows encoded exhaustion in their error text.
    op.execute(sa.text(
        "UPDATE runs SET retrying_limit = TRUE WHERE limited AND status = 'failed' "
        "AND assignment_id IS NOT NULL AND trigger IN ('assignment', 'wake') "
        "AND COALESCE(error, '') NOT LIKE 'limit retries exhausted:%'"
    ))


def downgrade() -> None:
    with op.batch_alter_table("runs") as batch:
        batch.drop_column("retrying_limit")

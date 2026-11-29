"""Record whether a limited turn will retry.

Revision ID: fork_0009
Revises: fork_0008

Was fork_0008 on the agents branch until main's merge of upstream 0106 took fork_0006 and the three agents
migrations moved up by one. A database stamped with that old fork_0008 already has the column, so it is only
added when missing.
"""
import sqlalchemy as sa
from alembic import op

revision = "fork_0009"
down_revision = "fork_0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "retrying_limit" in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("runs")}:
        return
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

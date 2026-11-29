"""tasks.preferred_agent_id: the member a ticket should go to when it starts, a wish for the manager (#30)

Revision ID: fork_0017
Revises: fork_0016
"""
import sqlalchemy as sa
from alembic import op

from plainboard.migrations.constraints import drop_foreign_keys

revision = "fork_0017"
down_revision = "fork_0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("preferred_agent_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_tasks_preferred_agent_id_agents", "agents", ["preferred_agent_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    with op.batch_alter_table("tasks") as batch:
        drop_foreign_keys(batch, "tasks", "preferred_agent_id")
        batch.drop_column("preferred_agent_id")

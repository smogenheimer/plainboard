"""Epics (#47): a larger goal that holds tickets (epics, tasks.epic_id, projects.epic_counter).

Revision ID: fork_0018
Revises: fork_0017
"""
import sqlalchemy as sa
from alembic import op

from plainboard.migrations.constraints import drop_foreign_keys

revision = "fork_0018"
down_revision = "fork_0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "epics",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("project_id", "number"),
    )
    op.create_index("ix_epics_project_id", "epics", ["project_id"])
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("epic_counter", sa.Integer(), nullable=False, server_default="0"))
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("epic_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_tasks_epic_id_epics", "epics", ["epic_id"], ["id"], ondelete="SET NULL")
        batch.create_index("ix_tasks_epic_id", ["epic_id"])


def downgrade() -> None:
    with op.batch_alter_table("tasks") as batch:
        drop_foreign_keys(batch, "tasks", "epic_id")
        batch.drop_index("ix_tasks_epic_id")
        batch.drop_column("epic_id")
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("epic_counter")
    op.drop_index("ix_epics_project_id", "epics")
    op.drop_table("epics")

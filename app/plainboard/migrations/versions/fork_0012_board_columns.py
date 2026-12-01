"""Custom board columns inside the five statuses (#26), and the manager's proposals of column changes.

Revision ID: fork_0012
Revises: fork_0011
"""
import sqlalchemy as sa
from alembic import op

from plainboard.migrations.constraints import drop_foreign_keys

revision = "fork_0012"
down_revision = "fork_0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "board_columns",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_board_columns_project_id", "board_columns", ["project_id"])
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("column_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_tasks_column_id_board_columns", "board_columns", ["column_id"], ["id"], ondelete="SET NULL")
        batch.create_index("ix_tasks_column_id", ["column_id"])
    with op.batch_alter_table("decisions") as batch:
        batch.add_column(sa.Column("column_changes", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("decisions") as batch:
        batch.drop_column("column_changes")
    with op.batch_alter_table("tasks") as batch:
        drop_foreign_keys(batch, "tasks", "column_id")
        batch.drop_index("ix_tasks_column_id")
        batch.drop_column("column_id")
    op.drop_index("ix_board_columns_project_id", "board_columns")
    op.drop_table("board_columns")

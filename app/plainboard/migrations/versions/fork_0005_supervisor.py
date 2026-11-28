"""supervisor: the hidden system project, its agent and its proposals (#27, #28)

Revision ID: fork_0005
Revises: fork_0004
"""
from alembic import op
import sqlalchemy as sa

revision = "fork_0005"
down_revision = "fork_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("system", sa.Boolean(), nullable=False, server_default=sa.false()))
    # At most one system project, also when two first uses race (services/supervisor.project).
    op.create_index("uq_projects_system", "projects", ["system"], unique=True, sqlite_where=sa.text("system"), postgresql_where=sa.text("system"))
    with op.batch_alter_table("agents") as batch:
        batch.add_column(sa.Column("supervisor", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "proposals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=True),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("runs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("result", sa.Text(), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_proposals_project_id", "proposals", ["project_id"])
    op.create_index("ix_proposals_status", "proposals", ["status"])


def downgrade() -> None:
    op.drop_index("ix_proposals_status", "proposals")
    op.drop_index("ix_proposals_project_id", "proposals")
    op.drop_table("proposals")
    with op.batch_alter_table("agents") as batch:
        batch.drop_column("supervisor")
    op.drop_index("uq_projects_system", "projects")
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("system")

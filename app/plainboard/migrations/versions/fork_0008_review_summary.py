"""review gate: a train's diff summary per branch, and one review request per ticket of the train (#31)

Revision ID: fork_0008
Revises: fork_0007

Was fork_0006 on the agents branch until the supervisor migration from main took fork_0005 and the limit wait
moved to fork_0006 (#382). Databases stamped with the old agents numbering (old fork_0005 = limit wait, old
fork_0006 = this migration) never ran the supervisor migration, though Alembic counts it as done. This step
runs on every path to the head, so it adds each part of this and of the supervisor schema only when missing.
It moved once more, from fork_0007 to fork_0008, when main's merge of upstream 0106 took fork_0006.
"""
from alembic import op
import sqlalchemy as sa

revision = "fork_0008"
down_revision = "fork_0007"
branch_labels = None
depends_on = None


def _columns(inspector: sa.Inspector, table: str) -> set[str]:
    return {c["name"] for c in inspector.get_columns(table)}


def _indexes(inspector: sa.Inspector, table: str) -> set[str]:
    return {i["name"] for i in inspector.get_indexes(table)}


def _supervisor_schema() -> None:
    """What fork_0005 (supervisor, #27, #28) creates, for a database that skipped it."""
    inspector = sa.inspect(op.get_bind())
    if "system" not in _columns(inspector, "projects"):
        with op.batch_alter_table("projects") as batch:
            batch.add_column(sa.Column("system", sa.Boolean(), nullable=False, server_default=sa.false()))
    if "uq_projects_system" not in _indexes(inspector, "projects"):
        op.create_index("uq_projects_system", "projects", ["system"], unique=True, sqlite_where=sa.text("system"), postgresql_where=sa.text("system"))
    if "supervisor" not in _columns(inspector, "agents"):
        with op.batch_alter_table("agents") as batch:
            batch.add_column(sa.Column("supervisor", sa.Boolean(), nullable=False, server_default=sa.false()))
    if not inspector.has_table("proposals"):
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


def upgrade() -> None:
    _supervisor_schema()
    inspector = sa.inspect(op.get_bind())
    if "summary" not in _columns(inspector, "trains"):
        with op.batch_alter_table("trains") as batch:
            batch.add_column(sa.Column("summary", sa.JSON(), nullable=True))
    if "train_id" not in _columns(inspector, "decisions"):
        with op.batch_alter_table("decisions") as batch:
            batch.add_column(sa.Column("train_id", sa.Integer(), nullable=True))
            batch.create_index("ix_decisions_train_id", ["train_id"])


def downgrade() -> None:
    with op.batch_alter_table("decisions") as batch:
        batch.drop_index("ix_decisions_train_id")
        batch.drop_column("train_id")
    with op.batch_alter_table("trains") as batch:
        batch.drop_column("summary")

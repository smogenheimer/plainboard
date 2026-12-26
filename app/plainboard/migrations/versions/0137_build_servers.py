"""Build servers and the builds that run on them (build_servers, builds, projects.build_settings)."""

import sqlalchemy as sa
from alembic import op

revision = "0137"
down_revision = "0136"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "build_servers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("share", sa.String(20), nullable=False, server_default="all"),
        sa.Column("user_ids", sa.JSON(), nullable=False),
        sa.Column("project_ids", sa.JSON(), nullable=False),
        sa.Column("limits", sa.JSON(), nullable=False),
        sa.Column("machine", sa.JSON(), nullable=False),
        sa.Column("version", sa.String(64), nullable=False, server_default=""),
        sa.Column("last_seen_at", sa.DateTime(), nullable=True),
        sa.Column("paused_until", sa.DateTime(), nullable=True),
        sa.Column("paused_reason", sa.String(300), nullable=False, server_default=""),
        sa.Column("pauses", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("broken", sa.JSON(), nullable=False),
        sa.Column("forget", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "builds",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(32), nullable=False, unique=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("repository_id", sa.Integer(), sa.ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_id", sa.Integer(), sa.ForeignKey("agents.id", ondelete="SET NULL"), nullable=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("slot", sa.String(100), nullable=False),
        sa.Column("command", sa.Text(), nullable=False),
        sa.Column("sources", sa.JSON(), nullable=False),
        sa.Column("here", sa.JSON(), nullable=False),
        sa.Column("seconds", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("end", sa.String(20), nullable=True),
        sa.Column("exit_code", sa.Integer(), nullable=True),
        sa.Column("stop", sa.String(20), nullable=False, server_default=""),
        sa.Column("server_id", sa.Integer(), sa.ForeignKey("build_servers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("server_name", sa.String(100), nullable=False, server_default=""),
        sa.Column("on_runner", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("fails", sa.JSON(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False, server_default=""),
        sa.Column("memory_mb", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cpus", sa.Float(), nullable=False, server_default="0"),
        sa.Column("disk_mb", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("peak_memory_mb", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cpu_seconds", sa.Float(), nullable=False, server_default="0"),
        sa.Column("grew_mb", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_builds_project_status", "builds", ["project_id", "status"])
    for column in ("repository_id", "agent_id", "task_id", "status", "server_id"):
        op.create_index(f"ix_builds_{column}", "builds", [column])
    op.add_column("projects", sa.Column("build_settings", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("projects", "build_settings")
    op.drop_table("builds")
    op.drop_table("build_servers")

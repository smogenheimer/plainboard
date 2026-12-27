"""Linked projects: an issue source of kind "project" with its peer, how such an issue was closed, and the reporting
project's own copy of what it reported."""

import sqlalchemy as sa
from alembic import op

revision = "0134"
down_revision = "0133"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("issue_sources") as batch:
        batch.add_column(sa.Column("peer_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("issue_sources_peer_id_fkey", "projects", ["peer_id"], ["id"], ondelete="SET NULL")
        batch.create_index("ix_issue_sources_peer_id", ["peer_id"])
        batch.create_index("uq_issue_sources_project_id_peer_id", ["project_id", "peer_id"], unique=True)
    op.add_column("issues", sa.Column("closed_as", sa.String(10), nullable=False, server_default=""))
    op.create_table(
        "issue_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.Integer(), sa.ForeignKey("issue_sources.id", ondelete="SET NULL"), nullable=True),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="SET NULL"), nullable=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True),
        sa.Column("target_name", sa.String(200), nullable=False, server_default=""),
        sa.Column("author", sa.String(200), nullable=False, server_default=""),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("files", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False, server_default="open"),
        sa.Column("news", sa.String(20), nullable=False, server_default=""),
        sa.Column("reopened", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    for column in ("project_id", "source_id", "issue_id", "task_id"):
        op.create_index(f"ix_issue_reports_{column}", "issue_reports", [column])
    op.create_table(
        "issue_report_comments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("report_id", sa.Integer(), sa.ForeignKey("issue_reports.id", ondelete="CASCADE"), nullable=False),
        sa.Column("own", sa.Boolean(), nullable=False),
        sa.Column("author", sa.String(200), nullable=False, server_default=""),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("files", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_issue_report_comments_report_id", "issue_report_comments", ["report_id"])


def downgrade() -> None:
    op.drop_table("issue_report_comments")
    op.drop_table("issue_reports")
    op.drop_column("issues", "closed_as")
    with op.batch_alter_table("issue_sources") as batch:
        batch.drop_index("uq_issue_sources_project_id_peer_id")
        batch.drop_index("ix_issue_sources_peer_id")
        batch.drop_constraint("issue_sources_peer_id_fkey", type_="foreignkey")
        batch.drop_column("peer_id")

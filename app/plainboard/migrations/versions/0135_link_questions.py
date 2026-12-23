"""Questions between the managers of linked projects: each project's own copy with its messages."""

import sqlalchemy as sa
from alembic import op

revision = "0135"
down_revision = "0134"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "link_questions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.Integer(), sa.ForeignKey("issue_sources.id", ondelete="SET NULL"), nullable=True),
        sa.Column("peer_id", sa.Integer(), sa.ForeignKey("link_questions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True),
        sa.Column("asked", sa.Boolean(), nullable=False),
        sa.Column("project_name", sa.String(200), nullable=False, server_default=""),
        sa.Column("author", sa.String(200), nullable=False, server_default=""),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("state", sa.String(20), nullable=False, server_default="open"),
        sa.Column("news", sa.String(20), nullable=False, server_default=""),
        sa.Column("follow_ups", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("answered_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    for column in ("project_id", "source_id", "peer_id", "task_id"):
        op.create_index(f"ix_link_questions_{column}", "link_questions", [column])
    op.create_table(
        "link_question_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("question_id", sa.Integer(), sa.ForeignKey("link_questions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("own", sa.Boolean(), nullable=False),
        sa.Column("author", sa.String(200), nullable=False, server_default=""),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_link_question_messages_question_id", "link_question_messages", ["question_id"])


def downgrade() -> None:
    op.drop_table("link_question_messages")
    op.drop_table("link_questions")

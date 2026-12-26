"""Support agents: files and images people send with a question (support_files), and what an agent takes."""

import sqlalchemy as sa
from alembic import op

revision = "0142"
down_revision = "0141"
branch_labels = None
depends_on = None

COLUMNS = ("files_storage_mb", "max_files", "max_file_mb", "images", "file_types")


def upgrade() -> None:
    with op.batch_alter_table("support_agents") as batch:
        batch.add_column(sa.Column("file_types", sa.JSON(), nullable=False, server_default="[]"))
        batch.add_column(sa.Column("images", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("max_file_mb", sa.Integer(), nullable=False, server_default="5"))
        batch.add_column(sa.Column("max_files", sa.Integer(), nullable=False, server_default="5"))
        batch.add_column(sa.Column("files_storage_mb", sa.Integer(), nullable=False, server_default="200"))
    op.create_table(
        "support_files",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("support_agent_id", sa.Integer(), sa.ForeignKey("support_agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("message_id", sa.Integer(), sa.ForeignKey("support_messages.id", ondelete="CASCADE"), nullable=True),
        sa.Column("request_id", sa.Integer(), sa.ForeignKey("support_requests.id", ondelete="CASCADE"), nullable=True),
        sa.Column("conversation", sa.String(200), nullable=False, server_default=""),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False, server_default=""),
        sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stored", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lines", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("width", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("height", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("storage_name", sa.String(40), nullable=False, server_default=""),
        sa.Column("refused", sa.String(30), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_support_files_conversation", "support_files", ["support_agent_id", "conversation"])
    op.create_index("ix_support_files_message_id", "support_files", ["message_id"])
    op.create_index("ix_support_files_request_id", "support_files", ["request_id"])


def downgrade() -> None:
    op.drop_table("support_files")
    with op.batch_alter_table("support_agents") as batch:
        for name in COLUMNS:
            batch.drop_column(name)

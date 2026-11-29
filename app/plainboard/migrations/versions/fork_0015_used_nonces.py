"""used nonces: one-time upload addresses for MCP clients (#40)

Revision ID: fork_0015
Revises: fork_0014
"""
from alembic import op
import sqlalchemy as sa

revision = "fork_0015"
down_revision = "fork_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "used_nonces",
        sa.Column("nonce", sa.String(length=64), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("nonce"),
    )
    op.create_index("ix_used_nonces_used_at", "used_nonces", ["used_at"])


def downgrade() -> None:
    op.drop_index("ix_used_nonces_used_at", table_name="used_nonces")
    op.drop_table("used_nonces")

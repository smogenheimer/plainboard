"""Signals (#227): signal_keys, signals, signal_rules, attachments.signal_id, projects.signal_retention_days

Revision ID: 0115
Revises: 0114
"""
import sqlalchemy as sa
from alembic import op

revision = "0115"
down_revision = "0114"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "signal_keys",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False, server_default=""),
        sa.Column("key_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("hint", sa.String(8), nullable=False, server_default=""),
        sa.Column("created_by", sa.String(100), nullable=False, server_default=""),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("usage_day", sa.String(10), nullable=False, server_default=""),
        sa.Column("signals_today", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_signal_keys_project_id", "signal_keys", ["project_id"])
    op.create_table(
        "signals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("key_id", sa.Integer(), sa.ForeignKey("signal_keys.id", ondelete="SET NULL"), nullable=True),
        sa.Column("source", sa.String(200), nullable=False, server_default=""),
        sa.Column("category", sa.String(80), nullable=False, server_default=""),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("severity", sa.String(10), nullable=False, server_default="info"),
        sa.Column("dedupe_key", sa.String(200), nullable=True),
        sa.Column("count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="new"),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_signals_project_id", "signals", ["project_id"])
    op.create_index("ix_signals_key_id", "signals", ["key_id"])
    op.create_table(
        "signal_rules",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source", sa.String(200), nullable=False, server_default=""),
        sa.Column("category", sa.String(80), nullable=False, server_default=""),
        sa.Column("severity", sa.String(10), nullable=False, server_default=""),
        sa.Column("title_contains", sa.String(200), nullable=False, server_default=""),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("value", sa.String(80), nullable=False, server_default=""),
        sa.Column("created_by", sa.String(100), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("hits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_hit_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_signal_rules_project_id", "signal_rules", ["project_id"])
    with op.batch_alter_table("attachments") as batch:
        batch.add_column(sa.Column("signal_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("attachments_signal_id_fkey", "signals", ["signal_id"], ["id"], ondelete="CASCADE")
        batch.create_index("ix_attachments_signal_id", ["signal_id"])
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("signal_retention_days", sa.Integer(), nullable=False, server_default="30"))


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("signal_retention_days")
    with op.batch_alter_table("attachments") as batch:
        batch.drop_index("ix_attachments_signal_id")
        batch.drop_constraint("attachments_signal_id_fkey", type_="foreignkey")
        batch.drop_column("signal_id")
    op.drop_table("signal_rules")
    op.drop_table("signals")
    op.drop_table("signal_keys")

"""Support agents check messages before a turn: the settings, and what the check found for each message and request."""

import sqlalchemy as sa
from alembic import op

revision = "0143"
down_revision = "0142"
branch_labels = None
depends_on = None

COLUMNS = {
    "support_agents": lambda: (
        sa.Column("check_mode", sa.String(20), nullable=False, server_default=""),
        sa.Column("check_model", sa.String(100), nullable=False, server_default=""),
        sa.Column("check_threshold", sa.Float(), nullable=False, server_default="0.7"),
        sa.Column("check_fail_open", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("check_key_enc", sa.Text(), nullable=True),
        sa.Column("check_purpose", sa.Text(), nullable=False, server_default=""),
        sa.Column("check_refusal", sa.Text(), nullable=False, server_default=""),
    ),
    "support_messages": lambda: (
        sa.Column("asked", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("checked", sa.String(20), nullable=False, server_default=""),
        sa.Column("category", sa.String(40), nullable=False, server_default=""),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="0"),
        sa.Column("check_error", sa.String(300), nullable=False, server_default=""),
    ),
    "support_requests": lambda: (
        sa.Column("checked", sa.String(20), nullable=False, server_default=""),
        sa.Column("category", sa.String(40), nullable=False, server_default=""),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="0"),
        sa.Column("check_error", sa.String(300), nullable=False, server_default=""),
        sa.Column("check_note", sa.String(500), nullable=False, server_default=""),
        sa.Column("check_model", sa.String(100), nullable=False, server_default=""),
        sa.Column("check_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("also_refused", sa.JSON(), nullable=False, server_default="[]"),
    ),
}


def upgrade() -> None:
    for table, columns in COLUMNS.items():
        with op.batch_alter_table(table) as batch:
            for column in columns():
                batch.add_column(column)


def downgrade() -> None:
    for table, columns in COLUMNS.items():
        with op.batch_alter_table(table) as batch:
            for column in columns():
                batch.drop_column(column.name)

"""Builds agents start themselves: who waits for one, its folder and result files, and what similar commands need."""

import sqlalchemy as sa
from alembic import op

revision = "0138"
down_revision = "0137"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("builds", sa.Column("owner", sa.String(60), nullable=False, server_default=""))
    op.add_column("builds", sa.Column("subdir", sa.String(1000), nullable=False, server_default=""))
    op.add_column("builds", sa.Column("results", sa.JSON(), nullable=True))
    op.add_column("builds", sa.Column("log_no", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("builds", sa.Column("family", sa.String(200), nullable=False, server_default=""))


def downgrade() -> None:
    for column in ("family", "log_no", "results", "subdir", "owner"):
        op.drop_column("builds", column)

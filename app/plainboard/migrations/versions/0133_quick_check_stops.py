"""Remember that a combined quick check was stopped at its time limit, and how often in a row for a branch."""

import sqlalchemy as sa
from alembic import op

revision = "0133"
down_revision = "0132"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("trains", sa.Column("stopped_at", sa.DateTime(), nullable=True))
    op.add_column("landings", sa.Column("quick_stops", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("landings", "quick_stops")
    op.drop_column("trains", "stopped_at")

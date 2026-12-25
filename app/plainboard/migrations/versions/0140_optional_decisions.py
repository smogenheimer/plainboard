"""Optional decisions: the team doesn't wait, with a recommendation and a time limit after which the manager decides."""

import sqlalchemy as sa
from alembic import op

revision = "0140"
down_revision = "0139"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("decisions", sa.Column("optional", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("decisions", sa.Column("recommended_option", sa.Integer(), nullable=True))
    op.add_column("decisions", sa.Column("decide_by", sa.DateTime(), nullable=True))
    op.add_column("decisions", sa.Column("reminded_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    for column in ("reminded_at", "decide_by", "recommended_option", "optional"):
        op.drop_column("decisions", column)

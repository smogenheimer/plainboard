"""A project whose last build server is gone: which it was, and whether its manager knows."""

import sqlalchemy as sa
from alembic import op

revision = "0141"
down_revision = "0140"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("build_watch", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("projects", "build_watch")

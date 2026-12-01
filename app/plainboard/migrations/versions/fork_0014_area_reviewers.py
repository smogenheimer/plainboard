"""area reviewers: risky branches wait for the review of their area's reviewer (#29)

Revision ID: fork_0014
Revises: fork_0013
"""
from alembic import op
import sqlalchemy as sa

revision = "fork_0014"
down_revision = "fork_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("agents") as batch:
        batch.add_column(sa.Column("reviews", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("reviews_risky", sa.JSON(), nullable=True))
    with op.batch_alter_table("assignments") as batch:
        batch.add_column(sa.Column("risky", sa.Boolean(), nullable=False, server_default=sa.false()))
    with op.batch_alter_table("landings") as batch:
        batch.add_column(sa.Column("review", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("landings") as batch:
        batch.drop_column("review")
    with op.batch_alter_table("assignments") as batch:
        batch.drop_column("risky")
    with op.batch_alter_table("agents") as batch:
        batch.drop_column("reviews_risky")
        batch.drop_column("reviews")

"""review gate: a train's diff summary per branch, and one review request per ticket of the train (#31)

Revision ID: fork_0006
Revises: fork_0005
"""
from alembic import op
import sqlalchemy as sa

revision = "fork_0006"
down_revision = "fork_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("trains") as batch:
        batch.add_column(sa.Column("summary", sa.JSON(), nullable=True))
    with op.batch_alter_table("decisions") as batch:
        batch.add_column(sa.Column("train_id", sa.Integer(), nullable=True))
        batch.create_index("ix_decisions_train_id", ["train_id"])


def downgrade() -> None:
    with op.batch_alter_table("decisions") as batch:
        batch.drop_index("ix_decisions_train_id")
        batch.drop_column("train_id")
    with op.batch_alter_table("trains") as batch:
        batch.drop_column("summary")

"""Merge upstream 0126 (issue sources gone) with the fork's head.

Revision ID: fork_0030
Revises: 0126, fork_0029
"""

revision = "fork_0030"
down_revision = ("0126", "fork_0029")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

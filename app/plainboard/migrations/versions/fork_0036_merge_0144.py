"""Merge upstream 0144 (message limit per link between projects) with the fork's head.

Revision ID: fork_0036
Revises: 0144, fork_0035
"""

revision = "fork_0036"
down_revision = ("0144", "fork_0035")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

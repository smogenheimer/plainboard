"""Merge upstream 0135 (linked projects, questions between linked managers) with the fork's head.

Revision ID: fork_0033
Revises: 0135, fork_0032
"""

revision = "fork_0033"
down_revision = ("0135", "fork_0032")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

"""Merge upstream 0106 (cleanup effort) with the fork's migrations.

Revision ID: fork_0005
Revises: 0106, fork_0004
"""

revision = "fork_0005"
down_revision = ("0106", "fork_0004")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

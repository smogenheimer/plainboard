"""Merge upstream 0107 (OIDC) and 0108 (actions) with the fork's column-name migration.

Revision ID: fork_0023
Revises: 0108, fork_0022
"""

revision = "fork_0023"
down_revision = ("0108", "fork_0022")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

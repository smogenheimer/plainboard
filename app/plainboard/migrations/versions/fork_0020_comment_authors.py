"""Comments from before authors were stored (#35) get theirs: the one member of the project with the comment's name.

Until now such a comment was editable by any member of that name (services/board.may_edit_comment), and so were
imported ones and those of deleted people, which have no stored author either. Now only a stored author counts; a name
that no member or several members have leaves the comment to the owners.

Revision ID: fork_0020
Revises: fork_0019
"""
import sqlalchemy as sa
from alembic import op

revision = "fork_0020"
down_revision = "fork_0019"
branch_labels = None
depends_on = None

_NAMED = """
    FROM project_members pm JOIN users u ON u.id = pm.user_id JOIN tasks t ON t.project_id = pm.project_id
    WHERE t.id = comments.task_id AND u.name = comments.author_name
"""
BACKFILL = sa.text(
    f"UPDATE comments SET author_user_id = (SELECT MIN(pm.user_id) {_NAMED}) "
    "WHERE author_kind = 'user' AND author_user_id IS NULL AND author_name IS NOT NULL "
    f"AND (SELECT COUNT(*) {_NAMED}) = 1"
)


def upgrade() -> None:
    op.execute(BACKFILL)


def downgrade() -> None:
    pass  # the authors stay: the older code reads them too

"""A board column's name is unique in its project whatever the case (#26), also when two requests add it at once.

Names that are there twice already (only such a race made them) get a number: "Testing", "Testing 2".

Revision ID: fork_0021
Revises: fork_0020
"""
import sqlalchemy as sa
from alembic import op

revision = "fork_0021"
down_revision = "fork_0020"
branch_labels = None
depends_on = None

NAME_MAX = 60


def number_duplicates(conn: sa.Connection) -> None:
    rows = conn.execute(sa.text("SELECT id, project_id, name FROM board_columns ORDER BY id")).all()
    taken = {(project_id, name.lower()) for _, project_id, name in rows}
    seen: set[tuple[int, str]] = set()
    for column_id, project_id, name in rows:
        if (project_id, name.lower()) not in seen:
            seen.add((project_id, name.lower()))
            continue
        n = 2
        while (project_id, (new := f"{name[: NAME_MAX - len(str(n)) - 1]} {n}").lower()) in taken:
            n += 1
        taken.add((project_id, new.lower()))
        seen.add((project_id, new.lower()))
        conn.execute(sa.text("UPDATE board_columns SET name = :name WHERE id = :id"), {"name": new, "id": column_id})


def upgrade() -> None:
    number_duplicates(op.get_bind())
    op.create_index("uq_board_columns_project_name", "board_columns", ["project_id", sa.text("lower(name)")], unique=True)


def downgrade() -> None:
    op.drop_index("uq_board_columns_project_name", table_name="board_columns")

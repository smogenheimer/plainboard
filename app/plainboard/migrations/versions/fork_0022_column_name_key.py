"""A board column's name is unique in its project by Python's casefold (#26), not SQL's lower(): on SQLite lower()
folds only ASCII, so "Ärger" and "ärger" both passed the index of fork_0021.

Each column gets name_key, the casefolded name; names that are the same by it get a number ("Ärger 2").

Revision ID: fork_0022
Revises: fork_0021
"""
import sqlalchemy as sa
from alembic import op

revision = "fork_0022"
down_revision = "fork_0021"
branch_labels = None
depends_on = None

NAME_MAX = 60


def fill_keys(conn: sa.Connection) -> None:
    """Sets name_key of every column; one whose key another column of its project has first gets a number."""
    rows = conn.execute(sa.text("SELECT id, project_id, name FROM board_columns ORDER BY id")).all()
    taken = {(project_id, name.casefold()) for _, project_id, name in rows}
    seen: set[tuple[int, str]] = set()
    for column_id, project_id, name in rows:
        if (project_id, name.casefold()) in seen:
            n = 2
            while (project_id, (new := f"{name[: NAME_MAX - len(str(n)) - 1]} {n}").casefold()) in taken:
                n += 1
            taken.add((project_id, new.casefold()))
            name = new
        seen.add((project_id, name.casefold()))
        conn.execute(sa.text("UPDATE board_columns SET name = :name, name_key = :key WHERE id = :id"), {"name": name, "key": name.casefold(), "id": column_id})


def upgrade() -> None:
    op.add_column("board_columns", sa.Column("name_key", sa.String(240), nullable=False, server_default=""))
    fill_keys(op.get_bind())
    op.drop_index("uq_board_columns_project_name", table_name="board_columns")
    op.create_index("uq_board_columns_project_name_key", "board_columns", ["project_id", "name_key"], unique=True)


def number_for_lower(conn: sa.Connection) -> None:
    """Names the database's lower() makes the same (on PostgreSQL by its locale, e.g. "İ" and "i") get a number, so
    that fork_0021's index on lower(name) can be made again."""
    lower = lambda name: conn.execute(sa.text("SELECT lower(:name)"), {"name": name}).scalar()  # noqa: E731
    rows = conn.execute(sa.text("SELECT id, project_id, name, lower(name) FROM board_columns ORDER BY id")).all()
    taken = {(project_id, low) for _, project_id, _, low in rows}
    seen: set[tuple[int, str]] = set()
    for column_id, project_id, name, low in rows:
        if (project_id, low) in seen:
            n = 2
            while (project_id, low := lower(new := f"{name[: NAME_MAX - len(str(n)) - 1]} {n}")) in taken:
                n += 1
            taken.add((project_id, low))
            conn.execute(sa.text("UPDATE board_columns SET name = :name WHERE id = :id"), {"name": new, "id": column_id})
        seen.add((project_id, low))


def downgrade() -> None:
    op.drop_index("uq_board_columns_project_name_key", table_name="board_columns")
    with op.batch_alter_table("board_columns") as batch:
        batch.drop_column("name_key")
    number_for_lower(op.get_bind())
    # After the batch: on SQLite it rebuilds the table, and reflection leaves an expression index out.
    op.create_index("uq_board_columns_project_name", "board_columns", ["project_id", sa.text("lower(name)")], unique=True)

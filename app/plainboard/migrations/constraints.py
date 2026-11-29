"""Constraints a downgrade drops by their columns instead of by the name a migration gave them.

A new PostgreSQL database gets its tables from the models and is stamped at the head (migrate._upgrade), so
there a foreign key has PostgreSQL's own name (<table>_<column>_fkey), not the one its migration chose.
"""

import sqlalchemy as sa
from alembic import op


def drop_foreign_keys(batch, table: str, *columns: str) -> None:
    """Drop the foreign keys of `table` on exactly these columns, whatever they are called."""
    for fk in sa.inspect(op.get_bind()).get_foreign_keys(table):
        if fk["constrained_columns"] == list(columns) and fk["name"]:
            batch.drop_constraint(fk["name"], type_="foreignkey")

"""Editing comments (#35): who wrote a comment, and when and by whom it was last edited.

Revision ID: fork_0011
Revises: fork_0010
"""
import sqlalchemy as sa
from alembic import op

revision = "fork_0011"
down_revision = "fork_0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("comments") as batch:
        batch.add_column(sa.Column("author_user_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("edited_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("edited_by", sa.String(length=100), nullable=True))
        batch.create_foreign_key("fk_comments_author_user_id_users", "users", ["author_user_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    # A new PostgreSQL database gets its tables from the models and is stamped at the head, so there the key
    # has PostgreSQL's own name (comments_author_user_id_fkey): drop it by its column, whatever it is called.
    names = [fk["name"] for fk in sa.inspect(op.get_bind()).get_foreign_keys("comments") if fk["constrained_columns"] == ["author_user_id"] and fk["name"]]
    with op.batch_alter_table("comments") as batch:
        for name in names:
            batch.drop_constraint(name, type_="foreignkey")
        batch.drop_column("edited_by")
        batch.drop_column("edited_at")
        batch.drop_column("author_user_id")

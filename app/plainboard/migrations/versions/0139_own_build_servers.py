"""Build servers of people (build_servers.owner_id), and which servers a build was given to (builds.given)."""

import sqlalchemy as sa
from alembic import op

revision = "0139"
down_revision = "0138"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("build_servers") as batch:
        batch.add_column(sa.Column("owner_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_build_servers_owner_id", "users", ["owner_id"], ["id"], ondelete="CASCADE")
    op.add_column("builds", sa.Column("given", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("builds", "given")
    with op.batch_alter_table("build_servers") as batch:
        batch.drop_constraint("fk_build_servers_owner_id", type_="foreignkey")
        batch.drop_column("owner_id")

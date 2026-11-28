"""one kind of request to the user: decisions take over the ticket's user action (#17)

Revision ID: fork_0002
Revises: fork_0001

A ticket said what the user had to do in a plain text column (tasks.user_action) next to its decisions. Now a
decision has a kind (decision, action, review), and each user action becomes an open decision of kind action,
asked by the project's manager. The column goes.
"""
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

revision = "fork_0002"
down_revision = "fork_0001"
branch_labels = None
depends_on = None

decisions = sa.table(
    "decisions",
    sa.column("project_id", sa.Integer),
    sa.column("task_id", sa.Integer),
    sa.column("kind", sa.String),
    sa.column("requested_by_agent_id", sa.Integer),
    sa.column("question", sa.Text),
    sa.column("details", sa.Text),
    sa.column("options", sa.JSON),
    sa.column("attachment_ids", sa.JSON),
    sa.column("status", sa.String),
    sa.column("answer_text", sa.Text),
    sa.column("created_at", sa.DateTime),
    sa.column("updated_at", sa.DateTime),
)


def upgrade() -> None:
    with op.batch_alter_table("decisions") as batch:
        batch.add_column(sa.Column("kind", sa.String(20), nullable=False, server_default="decision"))
    bind = op.get_bind()
    managers = dict(bind.execute(sa.text("SELECT project_id, id FROM agents WHERE is_manager = :yes"), {"yes": True}).all())
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    rows = [
        {
            "project_id": project_id, "task_id": task_id, "kind": "action", "requested_by_agent_id": managers.get(project_id),
            "question": action, "details": "", "options": [], "attachment_ids": [], "status": "open", "answer_text": "",
            "created_at": now, "updated_at": now,
        }
        for task_id, project_id, action in bind.execute(sa.text("SELECT id, project_id, user_action FROM tasks WHERE user_action <> ''")).all()
    ]
    if rows:
        op.bulk_insert(decisions, rows)
    with op.batch_alter_table("tasks") as batch:
        batch.drop_column("user_action")


def downgrade() -> None:
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("user_action", sa.String(500), nullable=False, server_default=""))
    bind = op.get_bind()
    for task_id, question in bind.execute(sa.text("SELECT task_id, question FROM decisions WHERE kind = 'action' AND status = 'open'")).all():
        bind.execute(sa.text("UPDATE tasks SET user_action = :q WHERE id = :id"), {"q": question[:500], "id": task_id})
    bind.execute(sa.text("DELETE FROM decisions WHERE kind = 'action'"))
    with op.batch_alter_table("decisions") as batch:
        batch.drop_column("kind")

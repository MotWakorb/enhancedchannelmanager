"""Per-task "send to webhook" toggle on scheduled tasks (0m06f.7.1).

``scheduled_tasks.send_to_webhook`` gates every generic webhook alert method
for a task's results, as ``send_to_discord`` gates every Discord one. Existing
rows get 1 (on): before this column a webhook received every task result the
task-level gates let through, so on keeps their delivery unchanged.

Revision ID: 0059
Revises: 0058
"""
from alembic import op
import sqlalchemy as sa

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("scheduled_tasks")}
    if "send_to_webhook" not in columns:
        op.add_column(
            "scheduled_tasks",
            sa.Column("send_to_webhook", sa.Boolean(), nullable=False, server_default=sa.true()),
        )


def downgrade() -> None:
    with op.batch_alter_table("scheduled_tasks") as batch_op:
        batch_op.drop_column("send_to_webhook")

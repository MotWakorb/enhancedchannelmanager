"""M3U digest delivery to generic webhooks (0m06f.7.2).

``m3u_digest_settings.send_to_webhook`` sends the digest to every enabled
generic webhook alert method whose filters take Info alerts in the M3U
refreshes category. Existing rows get 0 (off): the digest has never gone to
webhooks, so off keeps their delivery unchanged.

Revision ID: 0060
Revises: 0059
"""
from alembic import op
import sqlalchemy as sa

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("m3u_digest_settings")}
    if "send_to_webhook" not in columns:
        op.add_column(
            "m3u_digest_settings",
            sa.Column("send_to_webhook", sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    with op.batch_alter_table("m3u_digest_settings") as batch_op:
        batch_op.drop_column("send_to_webhook")

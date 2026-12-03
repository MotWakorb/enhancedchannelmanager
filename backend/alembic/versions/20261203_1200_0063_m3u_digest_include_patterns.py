"""M3U digest include patterns (GH #1069, bead enhancedchannelmanager-w17a3).

``m3u_digest_settings.include_group_patterns`` / ``include_stream_patterns``
are JSON arrays of regex patterns that scope the digest to chosen groups and
streams. Both are nullable with no default, like the exclude pattern columns
on the same table: existing rows get NULL, which means no include scoping, so
every existing digest reports exactly what it did before.

Revision ID: 0063
Revises: 0062
"""
from alembic import op
import sqlalchemy as sa

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None

_COLUMNS = ("include_group_patterns", "include_stream_patterns")


def upgrade() -> None:
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("m3u_digest_settings")}
    for name in _COLUMNS:
        if name not in existing:
            op.add_column("m3u_digest_settings", sa.Column(name, sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("m3u_digest_settings") as batch_op:
        for name in reversed(_COLUMNS):
            batch_op.drop_column(name)

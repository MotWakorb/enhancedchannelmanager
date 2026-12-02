"""Store probe download throughput separately from media bitrate (GH-1029 / 0m06f.6.4).

The probe now measures bitrate in media time. Its wall-clock delivery rate,
which used to overwrite ``video_bitrate``, is kept in its own nullable column.
Existing rows get NULL; nothing is backfilled, because no stored value was a
throughput reading that could be told apart from metadata.

Revision ID: 0058
Revises: 0057
"""
from alembic import op
import sqlalchemy as sa

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("stream_stats")}
    if "download_throughput_bps" not in columns:
        op.add_column("stream_stats", sa.Column("download_throughput_bps", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("stream_stats", "download_throughput_bps")

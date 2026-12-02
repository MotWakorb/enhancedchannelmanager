"""Store probe download throughput and the media span of a measured bitrate (GH-1029 / 0m06f.6.4).

The probe now measures bitrate in media time. Its wall-clock delivery rate,
which used to overwrite ``video_bitrate``, is kept in its own nullable column,
``download_throughput_bps``. ``bitrate_media_seconds`` records the media span
a bitrate was measured over; it is set only with a media-time measurement, so
it doubles as the "measured, not metadata" marker Smart Sort ranks on.

Existing rows get NULL in both; nothing is backfilled, because no stored
value was a throughput reading or a media-time measurement that could be told
apart from metadata.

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
    if "bitrate_media_seconds" not in columns:
        op.add_column("stream_stats", sa.Column("bitrate_media_seconds", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("stream_stats", "bitrate_media_seconds")
    op.drop_column("stream_stats", "download_throughput_bps")

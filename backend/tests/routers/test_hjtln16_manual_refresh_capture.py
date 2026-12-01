"""The manual M3U refresh captures changes through the shared capture
(bead enhancedchannelmanager-hjtln.16).

``routers.m3u._capture_m3u_changes_after_refresh`` had its own capture code.
Unlike ``tasks.m3u_refresh.capture_m3u_changes`` it:

- did not record the refresh's ``updated_at`` on its snapshot, so the change
  monitor then saw an uncaptured timestamp and captured again;
- collected data its own way (per-group count probes, names for every group
  rather than the enabled ones), so that second capture could diff two
  differently collected inventories and log changes that were not real;
- took no per-account lock and did not skip a refresh already captured;
- was followed by the immediate digest whether or not anything changed.

The manual path now calls the shared capture, passing the finished account,
and sends the digest only when that capture found changes. The real capture
and change detector run against the test database; only Dispatcharr is faked.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from models import M3UChangeLog, M3USnapshot

ACCOUNT_ID = 7
T1 = "2026-11-30T10:00:00Z"
T2 = "2026-12-01T10:00:00Z"

GROUPS = [{"id": 1, "name": "Sports"}, {"id": 2, "name": "News"}]
FULL_ROWS = (
    [{"channel_group": 1, "name": f"Sports {i}"} for i in range(4)]
    + [{"channel_group": 2, "name": f"News {i}"} for i in range(3)]
)


def _account(updated_at, status="success"):
    return {
        "id": ACCOUNT_ID,
        "name": "Infinity",
        "updated_at": updated_at,
        "status": status,
        "channel_groups": [
            {"channel_group": 1, "enabled": True},
            {"channel_group": 2, "enabled": True},
        ],
    }


def _client(polls, rows=FULL_ROWS):
    """Poll reads walk ``polls``; any later read returns the last one."""
    readings = list(polls)
    client = MagicMock()

    async def get_m3u_account(_id):
        return dict(readings.pop(0) if len(readings) > 1 else readings[0])

    client.get_m3u_account = AsyncMock(side_effect=get_m3u_account)
    client.get_channel_groups = AsyncMock(return_value=GROUPS)

    async def get_streams(page=1, page_size=500, **_kwargs):
        await asyncio.sleep(0)
        start = (page - 1) * page_size
        return {"count": len(rows), "results": rows[start:start + page_size]}

    client.get_streams = AsyncMock(side_effect=get_streams)
    client.get_stream_groups_with_counts = AsyncMock(return_value=[
        {"name": "Sports", "count": 4}, {"name": "News", "count": 3},
    ])
    return client


@pytest.fixture
def session_factory(test_engine):
    return sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)


def _snapshot(session_factory, updated_at, news_count):
    from m3u_change_detector import M3UChangeDetector

    db = session_factory()
    try:
        M3UChangeDetector(db).create_snapshot(
            m3u_account_id=ACCOUNT_ID,
            groups_data=[
                {"name": "Sports", "stream_count": 4, "enabled": True},
                {"name": "News", "stream_count": news_count, "enabled": True},
            ],
            total_streams=4 + news_count,
            dispatcharr_updated_at=updated_at,
            stream_names_by_group={
                "Sports": [f"Sports {i}" for i in range(4)],
                **({"News": [f"News {i}" for i in range(news_count)]} if news_count else {}),
            },
        )
    finally:
        db.close()


def _snapshot_timestamps(session_factory):
    db = session_factory()
    try:
        return [
            s.dispatcharr_updated_at
            for s in db.query(M3USnapshot)
            .filter(M3USnapshot.m3u_account_id == ACCOUNT_ID)
            .order_by(M3USnapshot.id)
            .all()
        ]
    finally:
        db.close()


def _change_logs(session_factory):
    db = session_factory()
    try:
        return db.query(M3UChangeLog).filter(M3UChangeLog.m3u_account_id == ACCOUNT_ID).all()
    finally:
        db.close()


async def _run_poller(client, session_factory):
    from routers import m3u as m3u_router
    import tasks.m3u_refresh as refresh_module

    mocks = {"alert": AsyncMock(), "digest": AsyncMock(), "watermark": MagicMock()}
    with patch.object(m3u_router, "get_client", return_value=client), \
         patch.object(refresh_module, "get_client", return_value=client), \
         patch.object(m3u_router, "get_session", side_effect=session_factory), \
         patch("database.get_session", side_effect=session_factory), \
         patch.object(m3u_router, "send_alert", new=mocks["alert"]), \
         patch.object(m3u_router, "send_immediate_digest", new=mocks["digest"]), \
         patch.object(m3u_router, "journal", MagicMock()), \
         patch.object(m3u_router, "_advance_refresh_watermark", mocks["watermark"]), \
         patch.object(m3u_router, "_rebind_restore_placeholders", new=AsyncMock()), \
         patch.object(m3u_router, "_reconcile_profiles_after_refresh", new=AsyncMock(return_value=None)), \
         patch.object(m3u_router.asyncio, "sleep", new=AsyncMock()):
        await m3u_router._poll_m3u_refresh_completion(
            ACCOUNT_ID, "Infinity", T1, initial_status="success",
        )
    return mocks


class TestManualRefreshUsesTheSharedCapture:

    @pytest.mark.asyncio
    async def test_a_manual_refresh_records_its_timestamp_and_sends_the_digest_for_changes(
        self, session_factory,
    ):
        _snapshot(session_factory, T1, news_count=0)
        client = _client([_account(T2, "parsing"), _account(T2, "success")])

        mocks = await _run_poller(client, session_factory)

        # The snapshot carries the refresh's timestamp, so the monitor does
        # not capture this refresh a second time.
        assert _snapshot_timestamps(session_factory) == [T1, T2]
        assert {(log.change_type, log.group_name, log.count) for log in _change_logs(session_factory)} == {
            ("streams_added", "News", 3),
        }
        mocks["digest"].assert_awaited_once_with(ACCOUNT_ID)
        # The shared capture's single bulk pull, not per-group count probes.
        client.get_stream_groups_with_counts.assert_not_awaited()
        assert mocks["alert"].await_args.kwargs["notification_type"] == "success"

    @pytest.mark.asyncio
    async def test_no_digest_when_the_refresh_changed_nothing(self, session_factory):
        _snapshot(session_factory, T1, news_count=3)
        client = _client([_account(T2, "parsing"), _account(T2, "success")])

        mocks = await _run_poller(client, session_factory)

        assert _change_logs(session_factory) == []
        mocks["digest"].assert_not_awaited()
        assert mocks["alert"].await_args.kwargs["notification_type"] == "success"

    @pytest.mark.asyncio
    async def test_a_refresh_already_captured_is_not_captured_again(self, session_factory):
        """The change monitor got there first: same timestamp, no second pull,
        no second snapshot, no second digest."""
        _snapshot(session_factory, T1, news_count=0)
        _snapshot(session_factory, T2, news_count=3)
        client = _client([_account(T2, "parsing"), _account(T2, "success")])

        mocks = await _run_poller(client, session_factory)

        client.get_streams.assert_not_awaited()
        assert _snapshot_timestamps(session_factory) == [T1, T2]
        mocks["digest"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_capture_failure_skips_the_digest_and_leaves_the_refresh_uncaptured(
        self, session_factory,
    ):
        _snapshot(session_factory, T1, news_count=0)
        client = _client([_account(T2, "parsing"), _account(T2, "success")])
        client.get_streams = AsyncMock(side_effect=RuntimeError("upstream 502"))

        mocks = await _run_poller(client, session_factory)

        mocks["digest"].assert_not_awaited()
        # Nothing claims T2, so the change monitor retries the capture.
        assert _snapshot_timestamps(session_factory) == [T1]
        # The refresh itself finished; its completion work still ran.
        assert mocks["alert"].await_args.kwargs["notification_type"] == "success"
        mocks["watermark"].assert_called_once()

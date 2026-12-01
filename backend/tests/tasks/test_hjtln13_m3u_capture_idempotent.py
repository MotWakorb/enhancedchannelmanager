"""M3U change capture runs once per finished refresh (bead enhancedchannelmanager-hjtln.13).

Two paths capture an account's M3U changes and send the immediate digest:
the scheduled refresh task (after its wait for completion, bead hjtln.12) and
the M3U change monitor (when the account's ``updated_at`` no longer matches the
latest snapshot). Before this bead:

- the monitor captured whenever the timestamp differed, even while the account
  reported a refresh in progress (``fetching``/``parsing``). The inventory it
  pulled was the half-imported one, so the change log recorded a partial diff
  and the next capture recorded the rest: two digests for one refresh;
- nothing keyed a capture on the refresh it belonged to, so the refresh task
  and the monitor could both capture the same ``updated_at``, writing a second
  snapshot and re-pulling the whole inventory;
- ``capture_m3u_changes`` swallows its own errors and returns None, which the
  monitor read as "no changes" and stamped the new timestamp onto the old
  snapshot. The failed capture was then never retried and its changes were
  never logged.

These tests run the real ``capture_m3u_changes`` and ``M3UChangeDetector``
against the test database; only Dispatcharr is faked.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from models import M3UChangeLog, M3USnapshot

ACCOUNT_ID = 11
T1 = "2026-11-30T10:00:00Z"
T2 = "2026-12-01T10:00:00Z"

GROUPS = [{"id": 1, "name": "Sports"}, {"id": 2, "name": "News"}]
FULL_ROWS = (
    [{"channel_group": 1, "name": f"Sports {i}"} for i in range(4)]
    + [{"channel_group": 2, "name": f"News {i}"} for i in range(3)]
)
# A refresh still importing: News has not been parsed yet.
PARTIAL_ROWS = [{"channel_group": 1, "name": f"Sports {i}"} for i in range(4)]


def _account(updated_at, status="success"):
    return {
        "id": ACCOUNT_ID,
        "name": "Prov",
        "is_active": True,
        "updated_at": updated_at,
        "status": status,
        "channel_groups": [
            {"channel_group": 1, "enabled": True},
            {"channel_group": 2, "enabled": True},
        ],
    }


def _client(account, rows):
    """A Dispatcharr fake whose stream pull yields to the loop, so two
    captures can interleave the way two concurrent tasks do."""
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[account])
    client.get_m3u_account = AsyncMock(return_value=account)
    client.get_channel_groups = AsyncMock(return_value=GROUPS)

    async def get_streams(page=1, page_size=500, **_kwargs):
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        start = (page - 1) * page_size
        return {"count": len(rows), "results": rows[start:start + page_size]}

    client.get_streams = AsyncMock(side_effect=get_streams)
    return client


@pytest.fixture
def session_factory(test_engine):
    return sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)


@pytest.fixture
def baseline(session_factory):
    """The account's last capture: T1, with only Sports imported."""
    from m3u_change_detector import M3UChangeDetector

    db = session_factory()
    try:
        M3UChangeDetector(db).create_snapshot(
            m3u_account_id=ACCOUNT_ID,
            groups_data=[
                {"name": "Sports", "stream_count": 4, "enabled": True},
                {"name": "News", "stream_count": 0, "enabled": True},
            ],
            total_streams=4,
            dispatcharr_updated_at=T1,
            stream_names_by_group={"Sports": [f"Sports {i}" for i in range(4)]},
        )
    finally:
        db.close()


def _snapshots(session_factory):
    db = session_factory()
    try:
        return (
            db.query(M3USnapshot)
            .filter(M3USnapshot.m3u_account_id == ACCOUNT_ID)
            .order_by(M3USnapshot.id)
            .all()
        )
    finally:
        db.close()


def _change_logs(session_factory):
    db = session_factory()
    try:
        return db.query(M3UChangeLog).filter(M3UChangeLog.m3u_account_id == ACCOUNT_ID).all()
    finally:
        db.close()


def _patches(client, session_factory):
    import tasks.m3u_refresh as refresh_module

    return [
        patch.object(refresh_module, "get_client", return_value=client),
        patch("database.get_session", side_effect=session_factory),
    ]


async def _capture(client, session_factory, **kwargs):
    from tasks.m3u_refresh import capture_m3u_changes

    patches = _patches(client, session_factory)
    for p in patches:
        p.start()
    try:
        return await capture_m3u_changes(ACCOUNT_ID, "Prov", **kwargs)
    finally:
        for p in patches:
            p.stop()


async def _poll_monitor(client, session_factory, digest):
    """One change-monitor pass, with the real capture and a counted digest."""
    from tasks.m3u_change_monitor import M3UChangeMonitorTask

    patches = _patches(client, session_factory) + [
        patch("tasks.m3u_change_monitor.get_client", return_value=client),
        patch("tasks.m3u_change_monitor.get_session", side_effect=session_factory),
        patch("tasks.m3u_digest.send_immediate_digest", digest),
        patch(
            "services.profile_reconcile.reconcile_all_selected_groups",
            AsyncMock(return_value={}),
        ),
    ]
    for p in patches:
        p.start()
    try:
        return await M3UChangeMonitorTask().execute()
    finally:
        for p in patches:
            p.stop()


class TestNoCaptureMidRefresh:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["fetching", "parsing"])
    async def test_capture_skips_an_account_that_is_still_refreshing(
        self, session_factory, baseline, status,
    ):
        account = _account(T2, status)
        client = _client(account, PARTIAL_ROWS)

        result = await _capture(client, session_factory, dispatcharr_updated_at=T2)

        assert result is None
        # Nothing was pulled and nothing was recorded against the half import.
        client.get_streams.assert_not_awaited()
        assert [s.dispatcharr_updated_at for s in _snapshots(session_factory)] == [T1]
        assert _change_logs(session_factory) == []

    @pytest.mark.asyncio
    async def test_monitor_waits_for_the_refresh_to_finish_then_captures_once(
        self, session_factory, baseline,
    ):
        digest = AsyncMock()

        # Poll 1: the timestamp has moved but a refresh is still parsing.
        await _poll_monitor(_client(_account(T2, "parsing"), PARTIAL_ROWS), session_factory, digest)

        digest.assert_not_awaited()
        assert _change_logs(session_factory) == []
        # The old snapshot keeps its timestamp, so the next poll still sees a change.
        assert [s.dispatcharr_updated_at for s in _snapshots(session_factory)] == [T1]

        # Poll 2: the refresh has finished.
        await _poll_monitor(_client(_account(T2, "success"), FULL_ROWS), session_factory, digest)

        digest.assert_awaited_once_with(ACCOUNT_ID)
        logs = _change_logs(session_factory)
        assert {(log.change_type, log.group_name, log.count) for log in logs} == {
            ("streams_added", "News", 3),
        }
        assert [s.dispatcharr_updated_at for s in _snapshots(session_factory)] == [T1, T2]

        # Poll 3: nothing new; no second capture, no second digest.
        await _poll_monitor(_client(_account(T2, "success"), FULL_ROWS), session_factory, digest)
        digest.assert_awaited_once()
        assert len(_change_logs(session_factory)) == 1
        assert len(_snapshots(session_factory)) == 2


class TestOneCapturePerRefresh:

    @pytest.mark.asyncio
    async def test_a_second_capture_of_the_same_timestamp_is_a_no_op(
        self, session_factory, baseline,
    ):
        account = _account(T2)
        first = await _capture(
            _client(account, FULL_ROWS), session_factory,
            dispatcharr_updated_at=T2, account_data=account,
        )
        assert first is not None

        client = _client(account, FULL_ROWS)
        second = await _capture(client, session_factory, dispatcharr_updated_at=T2)

        assert second is None
        client.get_streams.assert_not_awaited()
        assert [s.dispatcharr_updated_at for s in _snapshots(session_factory)] == [T1, T2]
        assert len(_change_logs(session_factory)) == 1

    @pytest.mark.asyncio
    async def test_concurrent_captures_of_one_refresh_capture_it_once(
        self, session_factory, baseline,
    ):
        """The refresh task and the monitor racing on the same refresh. The
        idempotency check alone does not cover this: both read T1 before
        either writes T2, so the capture has to be serialised per account."""
        account = _account(T2)
        refresh_client = _client(account, FULL_ROWS)
        monitor_client = _client(account, FULL_ROWS)

        from tasks.m3u_refresh import capture_m3u_changes
        import tasks.m3u_refresh as refresh_module

        clients = iter([refresh_client, monitor_client])
        with patch.object(refresh_module, "get_client", side_effect=lambda: next(clients)), \
             patch("database.get_session", side_effect=session_factory):
            results = await asyncio.gather(
                capture_m3u_changes(
                    ACCOUNT_ID, "Prov", dispatcharr_updated_at=T2, account_data=account,
                ),
                capture_m3u_changes(ACCOUNT_ID, "Prov", dispatcharr_updated_at=T2),
            )

        assert sum(r is not None for r in results) == 1
        assert refresh_client.get_streams.await_count + monitor_client.get_streams.await_count == 1
        assert [s.dispatcharr_updated_at for s in _snapshots(session_factory)] == [T1, T2]
        assert len(_change_logs(session_factory)) == 1

    @pytest.mark.asyncio
    async def test_a_capture_without_a_timestamp_is_not_deduplicated(
        self, session_factory, baseline,
    ):
        """No timestamp means no key: each capture runs (the detector then
        finds no change against the previous one)."""
        account = _account(None)
        account.pop("updated_at")
        await _capture(_client(account, FULL_ROWS), session_factory, account_data=account)
        client = _client(account, FULL_ROWS)
        second = await _capture(client, session_factory, account_data=account)

        assert second is None
        client.get_streams.assert_awaited()
        assert len(_snapshots(session_factory)) == 3
        assert len(_change_logs(session_factory)) == 1


class TestFailedCaptureIsRetried:

    @pytest.mark.asyncio
    async def test_monitor_does_not_mark_a_failed_capture_as_captured(
        self, session_factory, baseline,
    ):
        digest = AsyncMock()
        broken = _client(_account(T2), FULL_ROWS)
        broken.get_streams = AsyncMock(side_effect=RuntimeError("upstream 502"))

        await _poll_monitor(broken, session_factory, digest)

        digest.assert_not_awaited()
        assert [s.dispatcharr_updated_at for s in _snapshots(session_factory)] == [T1]

        await _poll_monitor(_client(_account(T2), FULL_ROWS), session_factory, digest)

        digest.assert_awaited_once_with(ACCOUNT_ID)
        assert len(_change_logs(session_factory)) == 1

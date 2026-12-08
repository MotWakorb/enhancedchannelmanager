"""A snapshot channel deleted since the run no longer holds the restore open
(bead enhancedchannelmanager-hjtln.36).

A Channel Pipeline snapshot restore writes each snapshot channel back to its
pre-run state. When Dispatcharr answered 404 for one of them (the channel was
deleted after the run), the restore listed it in ``failed_channels`` and kept
the run open, flagged ``rollback_incomplete`` (bead hjtln.19). No retry can
ever bring that channel back, so the run stayed flagged for good, and the
retention exemptions of beads hjtln.19 and hjtln.35 kept its saved entities,
snapshot and journal rows forever.

Now a channel Dispatcharr confirms is gone (HTTP 404, the rule the no-snapshot
rollback already uses for ``channel_deleted``) is reported in
``skipped_channels`` with reason ``channel_deleted`` and does not hold the run
open. Any other failure (a 5xx, a network error, 408/409/425/429, a refused
write) still lands in ``failed_channels`` and keeps the run retryable.

These tests go through the real ``restore_snapshot``, ``rollback_execution``
and ``CleanupTask`` on a real SQLite database. Only Dispatcharr is faked.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from channel_pipeline_engine import ChannelPipelineEngine, _permanent_rollback_failure
from config import DispatcharrSettings
from dispatcharr_client import DispatcharrClient
from models import ChannelPipelineExecution, ChannelPipelineSnapshot, JournalEntry
from tasks.cleanup import CleanupTask
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, _http_error, _status, db,
)
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (
    FakeDispatcharr as _BaseFakeDispatcharr,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import (
    BAD_GATEWAY, _fail_first, _record_run,
)

GONE = 11


class FakeDispatcharr(_BaseFakeDispatcharr):
    """The shared fake, plus the one-row channel list read the restore uses
    to check the connection before it trusts a 404."""

    def __init__(self, channels, existing_streams):
        super().__init__(channels, existing_streams)
        self.get_channels = AsyncMock(side_effect=self._list)

    async def _list(self, page=1, page_size=100, **_):
        ids = sorted(self.channels)[:page_size]
        return {
            "count": len(self.channels), "next": None, "previous": None,
            "results": [{"id": cid} for cid in ids],
        }


def _flag(db, execution_id):
    session = db()
    try:
        execution = session.get(ChannelPipelineExecution, execution_id)
        return execution.rollback_incomplete, execution.get_rollback_not_reverted()
    finally:
        session.close()


def _snapshot_channels():
    return [
        {"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 20]},
        {"id": GONE, "name": "Gone Sports", "stream_ids": [30]},
    ]


def _fail_channel(method, channel_id, error):
    """Wrap the fake's update so writes to ``channel_id`` raise ``error``."""
    async def wrapper(cid, payload):
        if cid == channel_id:
            raise error
        return await method(cid, payload)

    return wrapper


SKIPPED_GONE = {
    "id": GONE, "name": "Gone Sports", "reason": "channel_deleted", "statusCode": 404,
}


class TestADeletedChannelLetsTheRestoreComplete:

    @pytest.mark.asyncio
    async def test_a_deleted_channel_is_skipped_and_the_run_is_rolled_back(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        # GONE is not in Dispatcharr any more: the fake 404s its write.
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is True
        assert result["restored_channels"] == 1
        assert result["failed_channels"] == []
        assert result["skipped_channels"] == [SKIPPED_GONE]
        assert client.channels[CHANNEL] == [10, 20]
        assert _status(db, execution_id) == "rolled_back"
        assert _flag(db, execution_id) == (False, None)

    @pytest.mark.asyncio
    async def test_a_flagged_run_whose_only_leftover_is_now_deleted_clears_the_flag(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        client = FakeDispatcharr(
            {CHANNEL: [10, 40], GONE: [31]}, existing_streams={10, 20, 30, 31, 40},
        )
        # Attempt 1: GONE's write hits a 502, so the run is flagged.
        client.update_channel.side_effect = _fail_channel(client._update, GONE, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id, confirm=True)

        assert first["success"] is False
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert [f["id"] for f in left["failed_channels"]] == [GONE]

        # Somebody deletes GONE before the retry: nothing is left to restore.
        del client.channels[GONE]
        client.update_channel.side_effect = client._update

        second = await engine.rollback_execution(execution_id, confirm=True)

        assert second["success"] is True
        assert second["failed_channels"] == []
        assert second["skipped_channels"] == [SKIPPED_GONE]
        assert _flag(db, execution_id) == (False, None)
        assert _status(db, execution_id) == "rolled_back"


class TestOnlyAConfirmedDeletionIsSkipped:

    @pytest.mark.asyncio
    # Each error names GONE's own URL, so only its status can decide it.
    @pytest.mark.parametrize("error", [BAD_GATEWAY] + [
        _http_error(status, "PATCH", f"/api/channels/channels/{GONE}/")
        for status in (500, 503, 408, 409, 425, 429, 401, 403, 410, 422)
    ], ids=["network", "500", "503", "408", "409", "425", "429", "401", "403", "410", "422"])
    async def test_a_transient_error_still_holds_the_run_open(self, db, error):
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        client = FakeDispatcharr(
            {CHANNEL: [10, 40], GONE: [31]}, existing_streams={10, 20, 30, 31, 40},
        )
        client.update_channel.side_effect = _fail_channel(client._update, GONE, error)

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is False
        assert result["skipped_channels"] == []
        assert [(f["id"], f["name"]) for f in result["failed_channels"]] == [(GONE, "Gone Sports")]
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert [f["id"] for f in left["failed_channels"]] == [GONE]
        assert _status(db, execution_id) == "completed"

    @pytest.mark.asyncio
    async def test_a_refused_write_is_still_a_failure(self, db):
        # Dispatcharr refuses the write (400) though every stream it names
        # exists: the channel exists, so it is a real leftover, not a deleted
        # channel. (A 400 for a stream that no longer exists is restored
        # without that stream since bead hjtln.38.)
        execution_id = _record_run(
            db, snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 40]}],
        )
        client = FakeDispatcharr({CHANNEL: [10]}, existing_streams={10, 40})
        client.update_channel.side_effect = _http_error(
            400, "PATCH", f"/api/channels/channels/{CHANNEL}/",
        )

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is False
        assert result["skipped_channels"] == []
        assert [f["id"] for f in result["failed_channels"]] == [CHANNEL]
        assert _flag(db, execution_id)[0] is True


class TestMixedDeletedAndFailingChannels:

    @pytest.mark.asyncio
    async def test_the_failing_channel_holds_the_run_and_the_deleted_one_is_skipped(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        # GONE is deleted; CHANNEL's write hits a 502.
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})
        client.update_channel.side_effect = _fail_channel(client._update, CHANNEL, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        first = await engine.restore_snapshot(execution_id)

        assert first["success"] is False
        assert [(f["id"], f["name"]) for f in first["failed_channels"]] == [(CHANNEL, "ch-3")]
        assert first["skipped_channels"] == [SKIPPED_GONE]
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        # The record keeps what a retry can still revert, nothing else.
        assert [f["id"] for f in left["failed_channels"]] == [CHANNEL]
        assert _status(db, execution_id) == "completed"

        # The retry lands CHANNEL; GONE is skipped again and the run closes.
        client.update_channel.side_effect = client._update
        second = await engine.restore_snapshot(execution_id)

        assert second["success"] is True
        assert second["skipped_channels"] == [SKIPPED_GONE]
        assert _flag(db, execution_id) == (False, None)
        assert _status(db, execution_id) == "rolled_back"


# ---------------------------------------------------------------------------
# Retention is released once the flag clears
# ---------------------------------------------------------------------------


OLD = 120  # days: past journal_days (90), auto_creation_blob_days (30) and the snapshot age (30)


def _old_run_with_snapshot_and_journal(factory):
    session = factory()
    try:
        started = datetime.utcnow() - timedelta(days=OLD)
        execution = ChannelPipelineExecution(
            mode="execute", triggered_by="api", status="completed",
            started_at=started, completed_at=started,
            execution_log='[{"stream": "s"}]',
        )
        execution.set_created_entities([])
        execution.set_modified_entities([
            {"type": "channel", "id": CHANNEL, "previous": {"streams": [10, 20]}},
        ])
        session.add(execution)
        session.commit()
        execution_id = execution.id
        snapshot = ChannelPipelineSnapshot(
            execution_id=execution_id,
            snapshot_time=started,
            channel_count=2,
        )
        snapshot.set_channels_data({"channels": _snapshot_channels()})
        session.add(snapshot)
        rows = []
        for action in ("merge_stream", "remove_stream"):
            entry = JournalEntry(
                timestamp=started, category="auto_creation", action_type=action,
                entity_id=CHANNEL, entity_name="ch-3", description=action,
                user_initiated=False, batch_id=str(execution_id),
            )
            session.add(entry)
            session.flush()
            rows.append(entry.id)
        session.commit()
        return execution_id, snapshot.id, rows
    finally:
        session.close()


async def _cleanup(session):
    task = CleanupTask()
    task.vacuum_db = False
    settings = SimpleNamespace(auto_creation_snapshot_days=30, auto_creation_snapshot_max=50)
    with patch("tasks.cleanup.get_session", return_value=session), \
         patch("config.get_settings", return_value=settings):
        return await task.execute()


def _retained(factory, execution_id, snapshot_id, rows):
    session = factory()
    try:
        execution = session.get(ChannelPipelineExecution, execution_id)
        return {
            "blobs": execution.modified_entities is not None,
            "snapshot": session.get(ChannelPipelineSnapshot, snapshot_id) is not None,
            "journal_rows": session.query(JournalEntry.id).filter(
                JournalEntry.id.in_(rows)
            ).count(),
        }
    finally:
        session.close()


class TestRetentionIsReleased:

    @pytest.mark.asyncio
    async def test_cleanup_purges_the_run_once_a_deleted_channel_lets_the_restore_finish(
        self, db, test_engine,
    ):
        factory = sessionmaker(bind=test_engine, expire_on_commit=False)
        execution_id, snapshot_id, rows = _old_run_with_snapshot_and_journal(factory)
        client = FakeDispatcharr(
            {CHANNEL: [10, 40], GONE: [31]}, existing_streams={10, 20, 30, 31, 40},
        )
        client.update_channel.side_effect = _fail_channel(client._update, GONE, BAD_GATEWAY)
        engine = ChannelPipelineEngine(client)

        # A transient failure flags the run: cleanup keeps everything.
        await engine.restore_snapshot(execution_id)
        assert _flag(db, execution_id)[0] is True
        await _cleanup(factory())
        assert _retained(factory, execution_id, snapshot_id, rows) == {
            "blobs": True, "snapshot": True, "journal_rows": 2,
        }

        # GONE is deleted; the retry skips it and finishes.
        del client.channels[GONE]
        client.update_channel.side_effect = client._update
        retry = await engine.restore_snapshot(execution_id)
        assert retry["success"] is True
        assert _flag(db, execution_id) == (False, None)

        # Nothing exempts the run now: the next cleanup purges its saved
        # entities, its snapshot and its journal rows.
        await _cleanup(factory())
        assert _retained(factory, execution_id, snapshot_id, rows) == {
            "blobs": False, "snapshot": False, "journal_rows": 0,
        }


# ---------------------------------------------------------------------------
# A broken connection is not a deletion
# ---------------------------------------------------------------------------


API_KEY = "test-only-hjtln36-api-key-5c1e"


def _real_client(handler, *, url="http://dispatcharr.test", auth_method="api_key"):
    """The real client over a mock transport answering with ``handler``."""
    if auth_method == "api_key":
        settings = DispatcharrSettings(url=url, auth_method="api_key", api_key=API_KEY)
    else:
        settings = DispatcharrSettings(
            url=url, auth_method="password", username="ecm", password="test-only-pw",
        )
    client = DispatcharrClient(settings)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


def _everything_404(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404, text="<html>Not Found</html>")


def _assert_held_open(db, execution_id, result, failed_ids):
    assert result["success"] is False
    assert result["skipped_channels"] == []
    assert sorted(f["id"] for f in result["failed_channels"]) == sorted(failed_ids)
    flagged, left = _flag(db, execution_id)
    assert flagged is True
    assert sorted(f["id"] for f in left["failed_channels"]) == sorted(failed_ids)
    assert _status(db, execution_id) == "completed"


class TestABrokenConnectionIsNotADeletion:

    @pytest.mark.asyncio
    async def test_api_key_mode_at_a_wrong_url_prefix_skips_nothing(self, db):
        # Every request 404s, including the channel PATCHes, whose paths still
        # end in /api/channels/channels/{id}/. Only the connection check can
        # tell this from deleted channels.
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        client = _real_client(_everything_404, url="http://dispatcharr.test/wrong-prefix")
        try:
            result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)
        finally:
            await client._client.aclose()

        assert result["restored_channels"] == 0
        _assert_held_open(db, execution_id, result, [CHANNEL, GONE])

    @pytest.mark.asyncio
    async def test_password_mode_with_a_login_404_skips_nothing(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        client = _real_client(_everything_404, auth_method="password")
        try:
            result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)
        finally:
            await client._client.aclose()

        assert result["restored_channels"] == 0
        _assert_held_open(db, execution_id, result, [CHANNEL, GONE])

    @pytest.mark.asyncio
    async def test_a_failed_connection_check_keeps_every_404_a_failure(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 20, 30, 40})
        client.get_channels.side_effect = BAD_GATEWAY

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["restored_channels"] == 1
        _assert_held_open(db, execution_id, result, [GONE])

    @pytest.mark.asyncio
    async def test_the_connection_check_runs_for_each_trusted_404(self, db):
        # A passed check is not kept (bead hjtln.39): a connection can break
        # partway through, so each 404 gets its own check.
        execution_id = _record_run(db, snapshot_channels=[
            {"id": CHANNEL, "name": "ch-3", "stream_ids": [10]},
            {"id": GONE, "name": "Gone Sports", "stream_ids": [30]},
            {"id": 12, "name": "Gone News", "stream_ids": [31]},
        ])
        client = FakeDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 30, 31, 40})

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is True
        assert [s["id"] for s in result["skipped_channels"]] == [GONE, 12]
        assert client.get_channels.await_count == 2

    @pytest.mark.asyncio
    async def test_a_restore_without_a_404_does_not_check(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        client = FakeDispatcharr(
            {CHANNEL: [10, 40], GONE: [31]}, existing_streams={10, 20, 30, 31, 40},
        )

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is True
        client.get_channels.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_real_client_skips_a_channel_only_its_own_url_404s(self, db):
        # Healthy connection: the list read and CHANNEL's write land, only
        # GONE's own resource answers 404.
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == f"/api/channels/channels/{GONE}/":
                return httpx.Response(404, json={"detail": "Not found."})
            if request.url.path == "/api/channels/channels/":
                return httpx.Response(200, json={"count": 1, "next": None, "results": [{"id": CHANNEL}]})
            return httpx.Response(200, json={"id": CHANNEL})

        execution_id = _record_run(db, snapshot_channels=_snapshot_channels())
        client = _real_client(handler)
        try:
            result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)
        finally:
            await client._client.aclose()

        assert result["success"] is True
        assert result["skipped_channels"] == [SKIPPED_GONE]
        assert _flag(db, execution_id) == (False, None)
        assert _status(db, execution_id) == "rolled_back"


def _error_at(status, path, method="PATCH"):
    request = httpx.Request(method, f"http://dispatcharr.test{path}")
    return httpx.HTTPStatusError(
        f"{status} error", request=request, response=httpx.Response(status, request=request),
    )


class TestTheDeletionRuleNamesTheChannelsOwnResource:

    def test_a_404_on_the_channels_own_url_is_a_deletion(self):
        error = _error_at(404, f"/api/channels/channels/{GONE}/")
        assert _permanent_rollback_failure(error, GONE) == ("channel_deleted", 404)

    @pytest.mark.parametrize("path", [
        "/api/accounts/token/",
        f"/api/channels/channels/{GONE + 1}/",
        f"/api/channels/channels/{GONE}/streams/",
        "/api/channels/groups/4/",
        "/api/channels/channels/",
    ])
    def test_a_404_anywhere_else_is_retryable(self, path):
        assert _permanent_rollback_failure(_error_at(404, path), GONE) is None

    def test_a_404_without_a_channel_is_retryable(self):
        error = _error_at(404, f"/api/channels/channels/{GONE}/")
        assert _permanent_rollback_failure(error) is None

    def test_a_404_without_a_request_is_retryable(self):
        error = RuntimeError("404")
        error.response = SimpleNamespace(status_code=404)
        assert _permanent_rollback_failure(error, GONE) is None

    def test_other_permanent_4xx_are_still_rejected(self):
        assert _permanent_rollback_failure(_error_at(400, "/anything/"), GONE) == ("rejected", 400)


class TestNoSnapshotRollbackLogin404:
    """The rule is shared: the no-snapshot rollback must not take a login 404
    for a deleted channel either."""

    @pytest.mark.asyncio
    async def test_a_login_404_leaves_the_rollback_retryable(self, db):
        execution_id = _record_run(db, modified=[{
            "type": "channel", "id": CHANNEL, "name": "ch-3",
            "previous": {"tvg_id": "old.us"}, "written": {"tvg_id": "new.us"},
        }])
        client = _real_client(_everything_404, auth_method="password")
        try:
            result = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        finally:
            await client._client.aclose()

        assert result["success"] is False
        assert result["retryable"] is True
        assert [s["reason"] for s in result["skipped_field_restores"]] == ["restore_failed"]
        assert [e["reason"] for e in result["entities_not_reverted"]] == ["restore_failed"]
        assert _flag(db, execution_id)[0] is True
        assert _status(db, execution_id) == "completed"

    @pytest.mark.asyncio
    async def test_a_channel_404_on_its_own_url_is_still_channel_deleted(self, db):
        execution_id = _record_run(db, modified=[{
            "type": "channel", "id": CHANNEL, "name": "ch-3",
            "previous": {"tvg_id": "old.us"}, "written": {"tvg_id": "new.us"},
        }])
        # The channel list reads fine; only the channel's own URL 404s. (When
        # everything 404s, a wrong URL prefix cannot be told from a deleted
        # channel, so that is a failure since bead hjtln.39.)
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/channels/channels/":
                return httpx.Response(200, json={"count": 0, "next": None, "results": []})
            return httpx.Response(404, json={"detail": "Not found."})

        client = _real_client(handler)
        try:
            result = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        finally:
            await client._client.aclose()

        # The channel's own GET 404s on a working connection, so the field
        # is skipped as channel_deleted and does not hold the run open.
        assert result["success"] is True
        assert [s["reason"] for s in result["skipped_field_restores"]] == ["channel_deleted"]
        assert _status(db, execution_id) == "rolled_back"

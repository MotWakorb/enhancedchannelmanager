"""The scheduled M3U refresh task waits for a refresh to FINISH
(bead enhancedchannelmanager-hjtln.12).

``tasks/m3u_refresh.py`` treated a refresh as complete as soon as the account's
``updated_at`` moved. Dispatcharr saves the account when a refresh STARTS
(status ``fetching``), so the task moved on while the import was still running:

- change capture diffed the pre-refresh inventory, so the M3U change log and
  the digest built from it missed what the refresh changed;
- the run ended and advanced the refresh watermark, so the run-on-refresh
  Channel Pipeline fired against streams that were still being imported;
- no stream cache was dropped at all, so the UI served pre-refresh data.

Bead 3p7jg fixed the same rule in the manual-refresh poller in
``routers/m3u.py``. The rule now lives in ``tasks.m3u_refresh``
(``classify_refresh_poll``) and both paths use it. Dispatcharr is an in-memory fake here, and sleeps are patched.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cache import Cache

INITIAL = "2026-08-02T10:00:00Z"


def _account(updated_at, status=None):
    row = {"id": 1, "name": "Prov", "updated_at": updated_at, "channel_groups": []}
    if status is not None:
        row["status"] = status
    return row


def _warm_cache():
    cache = Cache(default_ttl=300)
    cache.set("streams:p1:ps500:s:g:m:sort:eTrue:aFalse", {"count": 10, "results": []})
    cache.set("stream_groups_with_counts", [{"name": "Sports", "count": 9}])
    cache.set("channel_groups", [{"id": 1, "name": "Sports"}])
    cache.set("unrelated", "keep")
    return cache


async def _run(polls, *, capture_result=None, max_wait=None, cache=None, clock=None, initial=None):
    """Run the task over one account: an initial read, then ``polls``."""
    from tasks.m3u_refresh import M3URefreshTask
    import tasks.m3u_refresh as task_module

    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[{"id": 1, "name": "Prov", "is_active": True}])
    client.get_channel_groups = AsyncMock(return_value=[{"id": 1, "name": "Sports"}])
    client.refresh_m3u_account = AsyncMock(return_value=None)
    reads = iter([initial or _account(INITIAL, "success"), *polls])
    client.get_m3u_account = AsyncMock(side_effect=lambda _id: next(reads))

    seen = {}
    cache = cache if cache is not None else _warm_cache()

    async def capture(*args, **kwargs):
        seen["cache_keys_at_capture"] = sorted(cache._cache.keys())
        seen["capture_kwargs"] = kwargs
        return capture_result

    mocks = {
        "capture": AsyncMock(side_effect=capture),
        "watermark": MagicMock(),
        "digest": AsyncMock(),
    }
    extra = []
    if max_wait is not None:
        extra.append(patch.object(task_module, "MAX_WAIT_SECONDS", max_wait))
    if clock is not None:
        extra.append(patch.object(task_module, "_clock", side_effect=clock))

    with patch.object(task_module, "get_client", return_value=client), \
         patch.object(task_module, "get_cache", return_value=cache), \
         patch.object(task_module, "capture_m3u_changes", mocks["capture"]), \
         patch.object(task_module, "_advance_refresh_watermark", mocks["watermark"]), \
         patch.object(task_module, "send_immediate_digest", mocks["digest"]), \
         patch.object(task_module, "POLL_INTERVAL_SECONDS", 0), \
         patch.object(task_module.asyncio, "sleep", new=AsyncMock()):
        for p in extra:
            p.start()
        try:
            task = M3URefreshTask()
            result = await task.execute()
        finally:
            for p in extra:
                p.stop()
    return result, mocks, seen, client, cache


class TestCompletionWaitsForTheStatus:

    @pytest.mark.asyncio
    async def test_a_moved_timestamp_while_fetching_or_parsing_is_not_completion(self):
        result, mocks, seen, client, _ = await _run([
            _account("2026-08-02T10:00:05Z", "fetching"),  # saved at refresh START
            _account("2026-08-02T10:00:20Z", "parsing"),
            _account("2026-08-02T10:01:10Z", "success"),
        ])

        assert client.get_m3u_account.await_count == 4
        mocks["capture"].assert_awaited_once()
        # Captured against the FINISHED account, not the one saved at start.
        assert seen["capture_kwargs"]["dispatcharr_updated_at"] == "2026-08-02T10:01:10Z"
        assert seen["capture_kwargs"]["account_data"]["status"] == "success"
        mocks["watermark"].assert_called_once()
        assert result.success is True

    @pytest.mark.asyncio
    async def test_completion_drops_the_stream_caches_before_capture(self):
        _result, _mocks, seen, _client, cache = await _run([
            _account("2026-08-02T10:00:05Z", "parsing"),
            _account("2026-08-02T10:01:10Z", "success"),
        ])

        assert seen["cache_keys_at_capture"] == ["unrelated"]
        assert cache.get("unrelated") == "keep"

    @pytest.mark.asyncio
    async def test_an_account_without_a_status_field_completes_on_the_timestamp(self):
        result, mocks, _seen, client, _ = await _run([
            {"id": 1, "updated_at": "2026-08-02T10:00:05Z", "channel_groups": []},
        ])

        assert client.get_m3u_account.await_count == 2
        mocks["capture"].assert_awaited_once()
        assert result.success is True

    @pytest.mark.asyncio
    async def test_no_timestamp_completes_after_the_grace_period(self):
        """No usable timestamp at all: uncertain, so capture must still run."""
        ticks = iter([0])  # the wait starts at 0, every later reading is 31s
        result, mocks, seen, _client, _ = await _run(
            [{"id": 1, "channel_groups": []}],
            initial={"id": 1, "name": "Prov", "channel_groups": []},
            clock=lambda: next(ticks, 31),
        )

        mocks["capture"].assert_awaited_once()
        assert seen["capture_kwargs"]["dispatcharr_updated_at"] is None
        assert result.success is True


class TestErrorAndTimeoutAreNotCompletion:

    @pytest.mark.asyncio
    async def test_an_error_status_is_a_failed_refresh(self):
        result, mocks, _seen, _client, cache = await _run([
            _account("2026-08-02T10:00:05Z", "fetching"),
            _account("2026-08-02T10:00:30Z", "error"),
        ])

        mocks["capture"].assert_not_awaited()
        mocks["watermark"].assert_not_called()
        mocks["digest"].assert_not_awaited()
        assert sorted(cache._cache.keys()) == ["unrelated"]
        assert result.success is False
        assert result.failed_count == 1

    @pytest.mark.asyncio
    async def test_a_timeout_drops_the_caches_but_captures_nothing(self):
        result, mocks, _seen, _client, cache = await _run([], max_wait=0)

        mocks["capture"].assert_not_awaited()
        mocks["watermark"].assert_not_called()
        assert sorted(cache._cache.keys()) == ["unrelated"]
        assert result.success is False
        assert result.failed_count == 1
        assert "timed out" in " ".join(result.details["errors"])

    def test_the_wait_bound_is_the_routers(self):
        import tasks.m3u_refresh as task_module
        from routers import m3u as m3u_router

        assert task_module.MAX_WAIT_SECONDS == 900
        assert task_module.MAX_WAIT_SECONDS == m3u_router.M3U_REFRESH_MAX_WAIT_SECONDS


class TestTheDigestFollowsTheCapture:
    """Capture now runs against the finished account, recording the timestamp
    the change monitor compares against, so the monitor no longer recaptures
    (and sends the immediate digest for) what a scheduled refresh changed. The
    task sends it itself, as the monitor does: only when changes were found."""

    @pytest.mark.asyncio
    async def test_detected_changes_send_the_immediate_digest(self):
        _result, mocks, _seen, _client, _ = await _run(
            [_account("2026-08-02T10:01:10Z", "success")],
            capture_result={"groups_added": ["New"]},
        )

        mocks["digest"].assert_awaited_once_with(1)

    @pytest.mark.asyncio
    async def test_no_changes_send_no_digest(self):
        _result, mocks, _seen, _client, _ = await _run(
            [_account("2026-08-02T10:01:10Z", "success")], capture_result=None,
        )

        mocks["digest"].assert_not_awaited()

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
        """The real upstream shape (Dispatcharr 9914e65, apps/m3u/tasks.py):
        ``updated_at`` is written only on SUCCESS; every error path saves only
        ``status`` and ``last_message``. So the timestamp does NOT move on an
        error, and the error has to be read from the status alone."""
        result, mocks, _seen, client, cache = await _run([
            _account(INITIAL, "fetching"),
            _account(INITIAL, "error"),
        ])

        assert client.get_m3u_account.await_count == 3  # did not wait out the bound
        mocks["capture"].assert_not_awaited()
        mocks["watermark"].assert_not_called()
        mocks["digest"].assert_not_awaited()
        assert sorted(cache._cache.keys()) == ["unrelated"]
        assert result.success is False
        assert result.failed_count == 1

    @pytest.mark.asyncio
    async def test_an_error_read_straight_after_the_trigger_fails_too(self):
        """Error with no in-progress reading seen, from a non-error start."""
        result, mocks, _seen, client, _ = await _run([_account(INITIAL, "error")])

        assert client.get_m3u_account.await_count == 2
        mocks["capture"].assert_not_awaited()
        assert result.failed_count == 1

    @pytest.mark.asyncio
    async def test_a_stale_error_from_the_previous_refresh_is_not_this_ones(self):
        """The account was already in ``error`` before the trigger. Until this
        refresh is seen running, an ``error`` reading is the old one."""
        result, mocks, seen, client, _ = await _run(
            [
                _account(INITIAL, "error"),
                _account(INITIAL, "fetching"),
                _account("2026-08-02T10:01:10Z", "success"),
            ],
            initial=_account(INITIAL, "error"),
        )

        assert client.get_m3u_account.await_count == 4
        mocks["capture"].assert_awaited_once()
        assert result.success is True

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


async def _run_two_accounts(outcome_by_account):
    """Run the task over accounts 1 and 2, each wait ending as given."""
    from tasks.m3u_refresh import M3URefreshTask, RefreshWait
    import tasks.m3u_refresh as task_module

    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[
        {"id": 1, "name": "A", "is_active": True},
        {"id": 2, "name": "B", "is_active": True},
    ])
    client.get_channel_groups = AsyncMock(return_value=[])
    client.refresh_m3u_account = AsyncMock(return_value=None)
    client.get_m3u_account = AsyncMock(side_effect=lambda aid: _account(INITIAL, "success"))

    async def wait(_client, account_id, _initial_updated, **_kwargs):
        outcome = outcome_by_account[account_id]
        # "timed_out" = timed out after the refresh was seen running;
        # "timed_out_unseen" = timed out without ever seeing it run.
        seen_running = outcome == "timed_out"
        if outcome == "timed_out_unseen":
            outcome = "timed_out"
        account = _account("2026-08-02T10:01:10Z", "success") if outcome == "complete" else None
        return RefreshWait(outcome, account, 1.0, seen_running=seen_running)

    watermark = MagicMock()
    with patch.object(task_module, "get_client", return_value=client), \
         patch.object(task_module, "get_cache", return_value=Cache(default_ttl=300)), \
         patch.object(task_module, "wait_for_refresh_completion", side_effect=wait), \
         patch.object(task_module, "capture_m3u_changes", AsyncMock(return_value=None)), \
         patch.object(task_module, "_advance_refresh_watermark", watermark), \
         patch.object(task_module, "send_immediate_digest", AsyncMock()):
        result = await M3URefreshTask().execute()
    return result, watermark


class TestTheWatermarkIsHeldWhileAnAccountMayStillBeImporting:
    """DEFAULTED (PO to review), refining ADR-011's partial-success rule.

    ADR-011 advances the refresh watermark when at least one account
    completed, so one FAILED account does not suppress the run-on-refresh
    pipeline for the rest. A TIMED-OUT account is different: it may still be
    importing, and the pipeline would run against its half-imported streams.
    So a timeout of a refresh that was SEEN RUNNING holds the watermark; an
    error does not, and neither does a timeout that never saw the refresh run
    (narrowed after the confirmation review: an account stuck in a stale
    ``error`` would otherwise hold the watermark for every account while one
    provider is down, which is the GH #473 coupling ADR-011 removed)."""

    @pytest.mark.asyncio
    async def test_a_timeout_holds_the_watermark_even_when_another_account_completed(self):
        result, watermark = await _run_two_accounts({1: "complete", 2: "timed_out"})

        watermark.assert_not_called()
        assert result.success_count == 1 and result.failed_count == 1

    @pytest.mark.asyncio
    async def test_a_timeout_never_seen_running_follows_partial_success(self):
        result, watermark = await _run_two_accounts({1: "complete", 2: "timed_out_unseen"})

        watermark.assert_called_once()
        assert result.success_count == 1 and result.failed_count == 1

    @pytest.mark.asyncio
    async def test_an_error_still_follows_adr_011_partial_success(self):
        _result, watermark = await _run_two_accounts({1: "complete", 2: "failed"})

        watermark.assert_called_once()

    @pytest.mark.asyncio
    async def test_all_complete_advances_the_watermark(self):
        _result, watermark = await _run_two_accounts({1: "complete", 2: "complete"})

        watermark.assert_called_once()


T_DONE = "2026-08-02T10:05:00Z"


async def _run_dead_and_good(dead_initial, dead_reading):
    """The confirmation reviewer's probe (``probe_h12_err_err.py``) through the
    REAL wait loop: account 1 ("Dead") reads ``dead_reading`` on every poll,
    account 2 ("Good") completes. Each clock read is one 5s poll interval, so
    the 900s bound is reached without sleeping."""
    import itertools
    from tasks.m3u_refresh import M3URefreshTask
    import tasks.m3u_refresh as task_module

    reads = {
        1: itertools.chain([dead_initial], itertools.repeat(dead_reading)),
        2: iter([
            {"id": 2, "status": "success", "updated_at": INITIAL},
            {"id": 2, "status": "success", "updated_at": T_DONE},
        ]),
    }
    polls = {1: 0, 2: 0}

    def get(account_id):
        polls[account_id] += 1
        return dict(next(reads[account_id]))

    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(return_value=[
        {"id": 1, "name": "Dead", "is_active": True},
        {"id": 2, "name": "Good", "is_active": True},
    ])
    client.get_channel_groups = AsyncMock(return_value=[])
    client.refresh_m3u_account = AsyncMock(return_value=None)
    client.get_m3u_account = AsyncMock(side_effect=get)
    tick = {"t": 0.0}

    def clock():
        tick["t"] += 5.0
        return tick["t"]

    watermark = MagicMock()
    with patch.object(task_module, "get_client", return_value=client), \
         patch.object(task_module, "get_cache", return_value=Cache(default_ttl=300)), \
         patch.object(task_module, "capture_m3u_changes", AsyncMock(return_value=None)), \
         patch.object(task_module, "_advance_refresh_watermark", watermark), \
         patch.object(task_module, "send_immediate_digest", AsyncMock()), \
         patch.object(task_module, "_clock", side_effect=clock), \
         patch.object(task_module.asyncio, "sleep", new=AsyncMock()):
        result = await M3URefreshTask().execute()
    return result, watermark, polls


class TestAProviderThatStaysDownDoesNotHoldEveryoneElse:
    """Confirmation review of bead hjtln.12. An account already in ``error``
    that fails again inside one poll interval never shows ``fetching`` to the
    poller. Every reading is the old ``error`` with the old timestamp."""

    @pytest.mark.asyncio
    async def test_the_reviewers_probe_advances_the_watermark(self):
        """Probe shape exactly: no ``last_message`` to tell the readings apart,
        so the dead account times out, but it was never seen running, so it is
        a failure of that account and ADR-011 partial success applies."""
        stale = {"id": 1, "status": "error", "updated_at": INITIAL}
        result, watermark, _polls = await _run_dead_and_good(stale, stale)

        watermark.assert_called_once()
        assert result.details["refreshed"] == ["Good"]
        assert result.failed_count == 1
        assert any(e.startswith("Dead:") for e in result.details["errors"])

    @pytest.mark.asyncio
    async def test_a_changed_last_message_is_a_new_error_and_fails_quickly(self):
        initial = {"id": 1, "status": "error", "updated_at": INITIAL,
                   "last_message": "Error: 403 Forbidden at 09:00"}
        reading = {"id": 1, "status": "error", "updated_at": INITIAL,
                   "last_message": "Error: 403 Forbidden at 10:00"}
        result, watermark, polls = await _run_dead_and_good(initial, reading)

        assert polls[1] == 2  # the initial read and ONE poll, not 900s of them
        assert result.failed_count == 1
        assert not any("timed out" in e for e in result.details["errors"])
        watermark.assert_called_once()

    @pytest.mark.asyncio
    async def test_an_unchanged_stale_error_times_out_but_holds_nothing(self):
        stale = {"id": 1, "status": "error", "updated_at": INITIAL,
                 "last_message": "Error: 403 Forbidden at 09:00"}
        result, watermark, polls = await _run_dead_and_good(stale, stale)

        assert polls[1] > 100  # waited out the bound: nothing proved a new error
        dead_errors = [e for e in result.details["errors"] if e.startswith("Dead:")]
        assert len(dead_errors) == 1
        # Nothing was seen running, so nothing "may still be in progress".
        assert "no refresh was observed within 900s" in dead_errors[0]
        assert "the account is still in error" in dead_errors[0]
        assert "may still be in progress" not in dead_errors[0]
        watermark.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_timeout_seen_running_keeps_the_in_progress_wording(self):
        initial = {"id": 1, "status": "success", "updated_at": INITIAL}
        running = {"id": 1, "status": "parsing", "updated_at": INITIAL}
        result, watermark, _polls = await _run_dead_and_good(initial, running)

        dead_errors = [e for e in result.details["errors"] if e.startswith("Dead:")]
        assert dead_errors == ["Dead: refresh timed out after 900s; it may still be in progress"]
        watermark.assert_not_called()  # seen running: the run is held


class TestTheRouterPollerUsesTheSameErrorRule:
    """The manual-refresh poller shares ``classify_refresh_poll``, so an error
    that leaves ``updated_at`` untouched ends its wait too, with an error
    alert and none of the completion work."""

    @pytest.mark.asyncio
    async def test_an_error_with_an_unchanged_timestamp_ends_the_wait(self):
        from routers import m3u as m3u_router

        reads = iter([_account(INITIAL, "fetching"), _account(INITIAL, "error")])
        client = MagicMock()
        client.get_m3u_account = AsyncMock(side_effect=lambda _id: next(reads))
        alert, capture, watermark = AsyncMock(), AsyncMock(), MagicMock()
        with patch.object(m3u_router, "get_client", return_value=client), \
             patch.object(m3u_router, "get_cache", return_value=Cache(default_ttl=300)), \
             patch.object(m3u_router, "send_alert", new=alert), \
             patch.object(m3u_router, "_capture_m3u_changes_after_refresh", new=capture), \
             patch.object(m3u_router, "_advance_refresh_watermark", watermark), \
             patch.object(m3u_router.asyncio, "sleep", new=AsyncMock()):
            await m3u_router._poll_m3u_refresh_completion(
                1, "Prov", INITIAL, initial_status="success",
            )

        assert client.get_m3u_account.await_count == 2
        alert.assert_awaited_once()
        assert alert.await_args.kwargs["notification_type"] == "error"
        capture.assert_not_awaited()
        watermark.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_stale_error_with_a_new_message_ends_the_wait(self):
        from routers import m3u as m3u_router

        reading = {"id": 1, "status": "error", "updated_at": INITIAL, "last_message": "new"}
        client = MagicMock()
        client.get_m3u_account = AsyncMock(return_value=reading)
        alert = AsyncMock()
        with patch.object(m3u_router, "get_client", return_value=client), \
             patch.object(m3u_router, "get_cache", return_value=Cache(default_ttl=300)), \
             patch.object(m3u_router, "send_alert", new=alert), \
             patch.object(m3u_router, "_capture_m3u_changes_after_refresh", new=AsyncMock()), \
             patch.object(m3u_router, "_advance_refresh_watermark", MagicMock()), \
             patch.object(m3u_router.asyncio, "sleep", new=AsyncMock()):
            await m3u_router._poll_m3u_refresh_completion(
                1, "Prov", INITIAL, initial_status="error", initial_last_message="old",
            )

        assert client.get_m3u_account.await_count == 1
        assert alert.await_args.kwargs["notification_type"] == "error"

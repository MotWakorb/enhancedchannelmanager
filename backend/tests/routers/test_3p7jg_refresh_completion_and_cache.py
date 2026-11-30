"""The manual M3U refresh poller waits for the refresh to FINISH, then drops
every cache that holds pre-refresh stream data (bead enhancedchannelmanager-3p7jg).

The reported symptom: after Save & Refresh on a group selection, the Streams
panel kept showing the full pre-refresh inventory for a long time with nothing
in the UI saying work was outstanding. Two ECM-side causes are pinned here:

1. ``_poll_m3u_refresh_completion`` declared the refresh complete as soon as
   the account's ``updated_at`` moved. Dispatcharr saves the account when the
   refresh STARTS (status ``fetching``), so "complete" fired at the start: the
   success alert went out early and the cache invalidation ran before any new
   stream data existed, after which the old data was cached again.
2. On completion only ``stream_groups_with_counts`` was invalidated. The
   ``streams:`` pages and the ``channel_groups`` list stayed cached for up to
   the default TTL.

No real refresh is triggered: Dispatcharr is an in-memory fake, and sleeps are
patched out.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cache import Cache


def _account(updated_at, status):
    return {"id": 7, "name": "Infinity", "updated_at": updated_at, "status": status}


async def _run_poller(sequence, cache):
    """Run the poller against a fake whose account reads walk ``sequence``.

    Returns the alerts it sent and how many account reads it made.
    """
    from routers import m3u as m3u_router

    reads = iter(sequence)
    client = MagicMock()
    client.get_m3u_account = AsyncMock(side_effect=lambda _id: next(reads))
    alerts = AsyncMock()
    seen_at_completion = {}

    async def capture(*_args, **_kwargs):
        # What the cache held at the moment completion work began.
        seen_at_completion["keys"] = sorted(cache._cache.keys())

    with patch.object(m3u_router, "get_client", return_value=client), \
         patch.object(m3u_router, "get_cache", return_value=cache), \
         patch.object(m3u_router, "send_alert", new=alerts), \
         patch.object(m3u_router, "send_immediate_digest", new=AsyncMock()), \
         patch.object(m3u_router, "journal", MagicMock()), \
         patch.object(m3u_router, "_advance_refresh_watermark", MagicMock()), \
         patch.object(m3u_router, "_capture_m3u_changes_after_refresh", new=AsyncMock(side_effect=capture)), \
         patch.object(m3u_router, "_rebind_restore_placeholders", new=AsyncMock()), \
         patch.object(m3u_router, "_reconcile_profiles_after_refresh", new=AsyncMock(return_value=None)), \
         patch.object(m3u_router.asyncio, "sleep", new=AsyncMock()):
        await m3u_router._poll_m3u_refresh_completion(7, "Infinity", "2026-08-02T10:00:00Z")
    return alerts, client.get_m3u_account.await_count, seen_at_completion


def _warm_cache():
    cache = Cache(default_ttl=300)
    cache.set("streams:p1:ps500:s:gUSA | Local ABC:m:sort:eTrue:aFalse", {"count": 36468, "results": []})
    cache.set("streams:p1:ps1:s:g:m:sort:eTrue:aFalse", {"count": 36468, "results": []})
    cache.set("stream_groups_with_counts", [{"name": "USA | Sports", "count": 900}])
    cache.set("stream_groups_with_counts:7", [{"name": "USA | Sports", "count": 900}])
    cache.set("channel_groups", [{"id": 1, "name": "USA | Sports"}])
    cache.set("unrelated", "keep")
    return cache


@pytest.mark.asyncio
async def test_a_moved_timestamp_while_still_fetching_or_parsing_is_not_completion():
    cache = _warm_cache()
    sequence = [
        _account("2026-08-02T10:00:05Z", "fetching"),  # saved at refresh START
        _account("2026-08-02T10:00:20Z", "parsing"),
        _account("2026-08-02T10:00:50Z", "parsing"),
        _account("2026-08-02T10:01:10Z", "success"),
    ]

    alerts, reads, _ = await _run_poller(sequence, cache)

    assert reads == 4
    alerts.assert_awaited_once()
    assert alerts.await_args.kwargs["notification_type"] == "success"


@pytest.mark.asyncio
async def test_completion_drops_every_cache_holding_pre_refresh_stream_data():
    cache = _warm_cache()
    sequence = [_account("2026-08-02T10:00:05Z", "parsing"), _account("2026-08-02T10:01:10Z", "success")]

    _, _, seen = await _run_poller(sequence, cache)

    assert seen["keys"] == ["unrelated"]
    assert cache.get("unrelated") == "keep"


@pytest.mark.asyncio
async def test_an_account_without_a_status_field_still_completes_on_the_timestamp():
    """Older payloads with no ``status``: the timestamp rule is all there is."""
    cache = _warm_cache()
    sequence = [{"id": 7, "updated_at": "2026-08-02T10:00:05Z"}]

    alerts, reads, seen = await _run_poller(sequence, cache)

    assert reads == 1
    alerts.assert_awaited_once()
    assert seen["keys"] == ["unrelated"]


@pytest.mark.asyncio
async def test_an_error_status_after_the_timestamp_moved_ends_the_wait():
    cache = _warm_cache()
    sequence = [_account("2026-08-02T10:00:05Z", "fetching"), _account("2026-08-02T10:00:30Z", "error")]

    alerts, reads, _ = await _run_poller(sequence, cache)

    assert reads == 2
    alerts.assert_awaited_once()

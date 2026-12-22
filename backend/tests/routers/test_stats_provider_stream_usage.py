"""
Tests for GET /api/stats/providers/stream-usage (GH-482, bd-n5cwp).

Per-provider stream-assignment usage: how many of a provider's streams are
wired into ECM channels — configuration data, not viewing telemetry. Two
metrics: ``assigned_streams`` (distinct streams assigned to >=1 channel,
primary) and ``total_assignments`` (SUM of channel-memberships, secondary —
counts reuse across channels).

The endpoint (routers/stats.py) reuses
``routers.streams._get_stream_channel_index`` for the reverse
stream_id -> [channel_id] index, so mocks must cover BOTH
``routers.stats.get_client``/``get_cache`` (the endpoint's own calls: M3U
accounts, per-provider count, by-ids resolution, response cache) AND
``routers.streams.get_client``/``get_cache`` (the imported index-builder's
own client/cache calls — it lives in a different module namespace).

Mocks: get_client(), get_cache() at both router module levels (per
backend/CLAUDE.md).
"""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch


def _channels_page(channels, count=None):
    """Build a single-page get_channels() response envelope."""
    return {"count": count if count is not None else len(channels), "results": channels}


def _passthrough_cache():
    """A MagicMock cache whose get() always misses (forces a fresh fetch)."""
    cache = MagicMock()
    cache.get.return_value = None
    return cache


def _patch_both(mock_client, mock_cache):
    """Patch get_client/get_cache on both routers.stats and routers.streams
    (the endpoint calls routers.stats directly; the imported
    _get_stream_channel_index helper resolves get_client/get_cache from its
    OWN module, routers.streams)."""
    return (
        patch("routers.stats.get_client", return_value=mock_client),
        patch("routers.stats.get_cache", return_value=mock_cache),
        patch("routers.streams.get_client", return_value=mock_client),
        patch("routers.streams.get_cache", return_value=mock_cache),
    )


class TestProviderStreamUsageEmpty:
    @pytest.mark.asyncio
    async def test_no_accounts_returns_empty_data(self, async_client):
        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.return_value = []
        mock_client.get_channels.return_value = _channels_page([])
        mock_cache = _passthrough_cache()

        p1, p2, p3, p4 = _patch_both(mock_client, mock_cache)
        with p1, p2, p3, p4:
            response = await async_client.get("/api/stats/providers/stream-usage")

        assert response.status_code == 200
        body = response.json()
        assert body["data"] == []
        assert body["meta"]["total_rows"] == 0
        assert body["pagination"] is None


class TestProviderStreamUsageBasic:
    @pytest.mark.asyncio
    async def test_multi_provider_counts(self, async_client):
        """Two providers, each with a mix of assigned and unassigned streams."""
        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.return_value = [
            {"id": 1, "name": "Provider A"},
            {"id": 2, "name": "Provider B"},
        ]

        # Provider A has 5 streams total, Provider B has 3.
        async def fake_get_streams(m3u_account=None, page_size=None, **kwargs):
            counts = {1: 5, 2: 3}
            return {"count": counts.get(m3u_account, 0), "results": []}

        mock_client.get_streams.side_effect = fake_get_streams

        # Channel 100 has stream 10 (provider A) and stream 20 (provider B).
        # Channel 200 has stream 10 again (provider A) — reuse.
        mock_client.get_channels.return_value = _channels_page([
            {"id": 100, "streams": [10, 20]},
            {"id": 200, "streams": [10]},
        ])
        mock_client.get_streams_by_ids.return_value = [
            {"id": 10, "m3u_account": 1},
            {"id": 20, "m3u_account": 2},
        ]
        mock_cache = _passthrough_cache()

        p1, p2, p3, p4 = _patch_both(mock_client, mock_cache)
        with p1, p2, p3, p4:
            response = await async_client.get("/api/stats/providers/stream-usage")

        assert response.status_code == 200
        data = response.json()["data"]
        by_id = {row["provider_id"]: row for row in data}

        # Provider A: 5 total streams, 1 distinct assigned stream (id 10),
        # but 2 total assignment slots (channel 100 AND channel 200).
        assert by_id[1]["provider_name"] == "Provider A"
        assert by_id[1]["total_streams"] == 5
        assert by_id[1]["assigned_streams"] == 1
        assert by_id[1]["total_assignments"] == 2
        assert by_id[1]["utilization_pct"] == 20.0

        # Provider B: 3 total streams, 1 distinct assigned stream (id 20),
        # 1 total assignment slot.
        assert by_id[2]["provider_name"] == "Provider B"
        assert by_id[2]["total_streams"] == 3
        assert by_id[2]["assigned_streams"] == 1
        assert by_id[2]["total_assignments"] == 1
        # Endpoint rounds utilization_pct to 1 decimal place.
        assert by_id[2]["utilization_pct"] == round(100 / 3, 1)

        # Sorted by assigned_streams desc (tie -> name); both tied at 1, so
        # "Provider A" sorts before "Provider B".
        assert [row["provider_id"] for row in data] == [1, 2]

    @pytest.mark.asyncio
    async def test_no_assigned_streams_for_a_provider(self, async_client):
        """A provider with streams but none assigned to any channel."""
        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.return_value = [{"id": 1, "name": "Idle Provider"}]
        mock_client.get_streams.return_value = {"count": 10, "results": []}
        mock_client.get_channels.return_value = _channels_page([])
        mock_client.get_streams_by_ids.return_value = []
        mock_cache = _passthrough_cache()

        p1, p2, p3, p4 = _patch_both(mock_client, mock_cache)
        with p1, p2, p3, p4:
            response = await async_client.get("/api/stats/providers/stream-usage")

        data = response.json()["data"]
        assert len(data) == 1
        assert data[0]["total_streams"] == 10
        assert data[0]["assigned_streams"] == 0
        assert data[0]["total_assignments"] == 0
        assert data[0]["utilization_pct"] == 0.0


class TestProviderStreamUsageUnknownBucket:
    @pytest.mark.asyncio
    async def test_assigned_stream_with_no_m3u_account_is_unknown_bucket(self, async_client):
        """A stream assigned to a channel but with no m3u_account (or one not
        in the current accounts list) surfaces as an explicit 'Unknown'
        bucket rather than being silently dropped."""
        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.return_value = [{"id": 1, "name": "Provider A"}]
        mock_client.get_streams.return_value = {"count": 5, "results": []}
        mock_client.get_channels.return_value = _channels_page([
            {"id": 100, "streams": [99]},
        ])
        mock_client.get_streams_by_ids.return_value = [
            {"id": 99, "m3u_account": None},
        ]
        mock_cache = _passthrough_cache()

        p1, p2, p3, p4 = _patch_both(mock_client, mock_cache)
        with p1, p2, p3, p4:
            response = await async_client.get("/api/stats/providers/stream-usage")

        data = response.json()["data"]
        unknown = [row for row in data if row["provider_id"] is None]
        assert len(unknown) == 1
        assert unknown[0]["provider_name"] == "Unknown"
        assert unknown[0]["assigned_streams"] == 1
        assert unknown[0]["total_assignments"] == 1
        # Unknown bucket has no catalog-size context — total_streams stays 0.
        assert unknown[0]["total_streams"] == 0


class TestProviderStreamUsageCaching:
    @pytest.mark.asyncio
    async def test_returns_cached_result_without_fetching(self, async_client):
        cached_envelope = {
            "data": [{"provider_id": 1, "provider_name": "Cached", "total_streams": 1,
                      "assigned_streams": 1, "total_assignments": 1, "utilization_pct": 100.0}],
            "meta": {"total_rows": 1},
            "pagination": None,
        }
        mock_cache = MagicMock()
        mock_cache.get.return_value = cached_envelope
        mock_client = AsyncMock()

        with patch("routers.stats.get_client", return_value=mock_client), \
             patch("routers.stats.get_cache", return_value=mock_cache):
            response = await async_client.get("/api/stats/providers/stream-usage")

        assert response.status_code == 200
        assert response.json() == cached_envelope
        mock_client.get_m3u_accounts.assert_not_called()

    @pytest.mark.asyncio
    async def test_bypass_cache_forces_refetch(self, async_client):
        """With bypass_cache=true, a stale cached envelope under THIS
        endpoint's own key must be ignored — but the shared cache mock must
        still miss cleanly for the unrelated assignment-index key so
        _get_stream_channel_index computes a fresh index rather than
        misinterpreting the stale envelope as an index."""
        from routers.stats import PROVIDER_STREAM_USAGE_CACHE_KEY

        stale_envelope = {"data": [{"provider_id": 1}], "meta": {}, "pagination": None}

        def cache_get(key, ttl=None):
            return stale_envelope if key == PROVIDER_STREAM_USAGE_CACHE_KEY else None

        mock_cache = MagicMock()
        mock_cache.get.side_effect = cache_get
        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.return_value = []
        mock_client.get_channels.return_value = _channels_page([])

        p1, p2, p3, p4 = _patch_both(mock_client, mock_cache)
        with p1, p2, p3, p4:
            response = await async_client.get(
                "/api/stats/providers/stream-usage?bypass_cache=true"
            )

        assert response.status_code == 200
        mock_client.get_m3u_accounts.assert_called_once()
        # bypass_cache=true means the response is NOT the stale envelope.
        assert response.json() != stale_envelope


class TestProviderStreamUsageResilience:
    @pytest.mark.asyncio
    async def test_per_provider_count_failure_defaults_to_zero(self, async_client):
        """One provider's count-only fetch raises — the endpoint still
        returns 200 with that provider's total_streams at 0, rather than
        failing the whole response."""
        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.return_value = [
            {"id": 1, "name": "Flaky Provider"},
            {"id": 2, "name": "Healthy Provider"},
        ]

        async def fake_get_streams(m3u_account=None, page_size=None, **kwargs):
            if m3u_account == 1:
                raise Exception("upstream timeout")
            return {"count": 7, "results": []}

        mock_client.get_streams.side_effect = fake_get_streams
        mock_client.get_channels.return_value = _channels_page([])
        mock_cache = _passthrough_cache()

        p1, p2, p3, p4 = _patch_both(mock_client, mock_cache)
        with p1, p2, p3, p4:
            response = await async_client.get("/api/stats/providers/stream-usage")

        assert response.status_code == 200
        data = response.json()["data"]
        by_id = {row["provider_id"]: row for row in data}
        assert by_id[1]["total_streams"] == 0
        assert by_id[2]["total_streams"] == 7


# =============================================================================
# Bead enhancedchannelmanager-3s8xh.2: stream-usage took 13.9s on a large
# instance. Every upstream call ran one after another (one count per provider,
# then one by-ids lookup per 100 assigned streams), nothing shared an
# in-flight computation, and a miss always made the caller wait for the whole
# thing. These pin bounded concurrency, single flight and stale-while-
# revalidate, mirroring GET /api/streams/stale-ids (3s8xh.1).
# =============================================================================


class _DictCache:
    """Minimal stand-in for cache.Cache: a dict that ignores ``ttl``.

    Expiry is simulated by which keys a test seeds: seeding only the
    last-good key models "the fresh entry has expired, the last good result
    has not"."""

    def __init__(self, initial=None):
        self.data = dict(initial or {})

    def get(self, key, ttl=None):
        return self.data.get(key)

    def set(self, key, value):
        self.data[key] = value


def _usage_envelope(name):
    return {
        "data": [{"provider_id": 1, "provider_name": name, "total_streams": 1,
                  "assigned_streams": 1, "total_assignments": 1, "utilization_pct": 100.0}],
        "meta": {"total_rows": 1},
        "pagination": None,
    }


class _InFlight:
    """Counts concurrent awaits of an async fake."""

    def __init__(self, delay=0.02):
        self.delay = delay
        self.now = 0
        self.peak = 0

    async def hold(self):
        import asyncio
        self.now += 1
        self.peak = max(self.peak, self.now)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.now -= 1


@pytest.fixture(autouse=True)
def _reset_stream_usage_refresh_state():
    """The stream-usage refresh is a module-level single flight; never let
    one test's in-flight task leak into the next."""
    import routers.stats as stats_router

    stats_router._stream_usage_refresh_task = None
    yield
    stats_router._stream_usage_refresh_task = None


class TestProviderStreamUsageConcurrency:
    @pytest.mark.asyncio
    async def test_provider_counts_are_fetched_concurrently_and_bounded(self, async_client):
        import routers.stats as stats_router

        gauge = _InFlight()
        accounts = [{"id": i, "name": f"P{i}"} for i in range(1, 18)]

        async def fake_get_streams(m3u_account=None, page_size=None, **kwargs):
            await gauge.hold()
            return {"count": 10, "results": []}

        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.return_value = accounts
        mock_client.get_streams.side_effect = fake_get_streams
        mock_client.get_channels.return_value = _channels_page([])
        mock_cache = _passthrough_cache()

        p1, p2, p3, p4 = _patch_both(mock_client, mock_cache)
        with p1, p2, p3, p4:
            response = await async_client.get("/api/stats/providers/stream-usage")

        assert response.status_code == 200
        assert all(row["total_streams"] == 10 for row in response.json()["data"])
        assert mock_client.get_streams.call_count == 17
        assert gauge.peak > 1, "provider counts must not run one after another"
        assert gauge.peak <= stats_router.PROVIDER_STREAM_USAGE_CONCURRENCY

    @pytest.mark.asyncio
    async def test_assigned_stream_lookups_are_concurrent_bounded_and_complete(self, async_client):
        import routers.stats as stats_router

        gauge = _InFlight()
        # 1050 assigned streams across 3 channels -> 11 by-ids batches of <=100.
        channels = [
            {"id": 100, "streams": list(range(0, 500))},
            {"id": 200, "streams": list(range(500, 1050))},
            {"id": 300, "streams": [0, 1]},  # reuse: streams 0 and 1 twice
        ]
        batches_seen = []

        async def fake_by_ids(ids):
            batches_seen.append(list(ids))
            await gauge.hold()
            return [{"id": i, "m3u_account": 1 if i < 700 else 2} for i in ids]

        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.return_value = [
            {"id": 1, "name": "A"}, {"id": 2, "name": "B"},
        ]
        mock_client.get_streams.return_value = {"count": 2000, "results": []}
        mock_client.get_channels.return_value = _channels_page(channels)
        mock_client.get_streams_by_ids.side_effect = fake_by_ids
        mock_cache = _passthrough_cache()

        p1, p2, p3, p4 = _patch_both(mock_client, mock_cache)
        with p1, p2, p3, p4:
            response = await async_client.get("/api/stats/providers/stream-usage")

        assert response.status_code == 200
        by_id = {row["provider_id"]: row for row in response.json()["data"]}
        assert by_id[1]["assigned_streams"] == 700
        assert by_id[1]["total_assignments"] == 702
        assert by_id[2]["assigned_streams"] == 350
        assert by_id[2]["total_assignments"] == 350
        assert len(batches_seen) == 11
        assert all(len(b) <= 100 for b in batches_seen)
        assert sorted(i for b in batches_seen for i in b) == list(range(1050))
        assert gauge.peak > 1, "by-ids batches must not run one after another"
        assert gauge.peak <= stats_router.PROVIDER_STREAM_USAGE_CONCURRENCY


class TestProviderStreamUsageRefresh:
    @pytest.mark.asyncio
    async def test_concurrent_callers_share_one_computation(self, async_client):
        import asyncio
        release = asyncio.Event()

        async def slow_accounts():
            await release.wait()
            return [{"id": 1, "name": "Shared"}]

        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.side_effect = slow_accounts
        mock_client.get_streams.return_value = {"count": 3, "results": []}
        mock_client.get_channels.return_value = _channels_page([])
        cache = _DictCache()

        p1, p2, p3, p4 = _patch_both(mock_client, cache)
        with p1, p2, p3, p4:
            requests = [
                asyncio.ensure_future(async_client.get("/api/stats/providers/stream-usage"))
                for _ in range(3)
            ]
            await asyncio.sleep(0.05)
            release.set()
            responses = await asyncio.gather(*requests)

        assert [r.status_code for r in responses] == [200, 200, 200]
        assert all(r.json()["data"][0]["provider_name"] == "Shared" for r in responses)
        assert mock_client.get_m3u_accounts.call_count == 1

    @pytest.mark.asyncio
    async def test_expired_result_serves_last_good_while_refreshing(self, async_client):
        import asyncio
        import routers.stats as stats_router
        release = asyncio.Event()

        async def slow_accounts():
            await release.wait()
            return [{"id": 1, "name": "Fresh"}]

        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.side_effect = slow_accounts
        mock_client.get_streams.return_value = {"count": 1, "results": []}
        mock_client.get_channels.return_value = _channels_page([])
        cache = _DictCache({
            stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY: _usage_envelope("Old"),
        })

        p1, p2, p3, p4 = _patch_both(mock_client, cache)
        with p1, p2, p3, p4:
            response = await asyncio.wait_for(
                async_client.get("/api/stats/providers/stream-usage"), timeout=2
            )
            assert response.status_code == 200
            assert response.json()["data"][0]["provider_name"] == "Old"

            task = stats_router._stream_usage_refresh_task
            assert task is not None and not task.done()
            release.set()
            await task

        key = stats_router.PROVIDER_STREAM_USAGE_CACHE_KEY
        last_good = stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY
        assert cache.data[key]["data"][0]["provider_name"] == "Fresh"
        assert cache.data[last_good]["data"][0]["provider_name"] == "Fresh"

    @pytest.mark.asyncio
    async def test_failed_refresh_keeps_serving_last_good(self, async_client):
        import asyncio
        import routers.stats as stats_router

        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.side_effect = Exception("Dispatcharr unreachable")
        cache = _DictCache({
            stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY: _usage_envelope("Old"),
        })

        p1, p2, p3, p4 = _patch_both(mock_client, cache)
        with p1, p2, p3, p4:
            first = await async_client.get("/api/stats/providers/stream-usage")
            task = stats_router._stream_usage_refresh_task
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            second = await async_client.get("/api/stats/providers/stream-usage")

        assert first.status_code == 200
        assert second.status_code == 200
        assert second.json()["data"][0]["provider_name"] == "Old"
        assert stats_router.PROVIDER_STREAM_USAGE_CACHE_KEY not in cache.data

    @pytest.mark.asyncio
    async def test_first_call_over_budget_returns_503_then_cache_fills(self, async_client):
        import asyncio
        import routers.stats as stats_router
        release = asyncio.Event()

        async def slow_accounts():
            await release.wait()
            return [{"id": 1, "name": "Late"}]

        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.side_effect = slow_accounts
        mock_client.get_streams.return_value = {"count": 1, "results": []}
        mock_client.get_channels.return_value = _channels_page([])
        cache = _DictCache()

        p1, p2, p3, p4 = _patch_both(mock_client, cache)
        with p1, p2, p3, p4, \
                patch.object(stats_router, "PROVIDER_STREAM_USAGE_WAIT_SECONDS", 0.05):
            first = await async_client.get("/api/stats/providers/stream-usage")
            assert first.status_code == 503
            assert first.headers.get("retry-after") == str(
                stats_router.PROVIDER_STREAM_USAGE_RETRY_AFTER_SECONDS
            )
            task = stats_router._stream_usage_refresh_task
            assert task is not None and not task.done(), "the computation must keep running"
            release.set()
            await task
            second = await async_client.get("/api/stats/providers/stream-usage")

        assert second.status_code == 200
        assert second.json()["data"][0]["provider_name"] == "Late"
        assert mock_client.get_m3u_accounts.call_count == 1

    @pytest.mark.asyncio
    async def test_bypass_cache_failure_is_500_not_last_good(self, async_client):
        import routers.stats as stats_router

        mock_client = AsyncMock()
        mock_client.get_m3u_accounts.side_effect = Exception("Dispatcharr unreachable")
        cache = _DictCache({
            stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY: _usage_envelope("Old"),
        })

        p1, p2, p3, p4 = _patch_both(mock_client, cache)
        with p1, p2, p3, p4:
            response = await async_client.get(
                "/api/stats/providers/stream-usage?bypass_cache=true"
            )

        assert response.status_code == 500


# =============================================================================
# Bead enhancedchannelmanager-pwrjw: a by-ids batch (or a provider count) that
# failed used to leave a quietly incomplete answer that was cached as fresh
# for 5 minutes and promoted to the 24h last-good copy. A partial result is
# now never cached, never replaces a good last-good copy, and when it is all
# there is to serve it says so (meta.partial / meta.unresolved_streams).
# =============================================================================


def _partial_client(fail_batch_containing=0):
    """Two providers, 150 assigned streams -> 2 by-ids batches; the batch
    holding ``fail_batch_containing`` raises."""
    channels = [{"id": 100, "streams": list(range(0, 150))}]

    async def fake_by_ids(ids):
        if fail_batch_containing in ids:
            raise Exception("upstream 502")
        return [{"id": i, "m3u_account": 1} for i in ids]

    mock_client = AsyncMock()
    mock_client.get_m3u_accounts.return_value = [{"id": 1, "name": "A"}]
    mock_client.get_streams.return_value = {"count": 1000, "results": []}
    mock_client.get_channels.return_value = _channels_page(channels)
    mock_client.get_streams_by_ids.side_effect = fake_by_ids
    return mock_client


class TestProviderStreamUsagePartial:
    @pytest.mark.asyncio
    async def test_complete_result_is_marked_complete_and_cached(self, async_client):
        import routers.stats as stats_router

        mock_client = _partial_client(fail_batch_containing=-1)  # nothing fails
        cache = _DictCache()
        p1, p2, p3, p4 = _patch_both(mock_client, cache)
        with p1, p2, p3, p4:
            response = await async_client.get("/api/stats/providers/stream-usage")

        assert response.status_code == 200
        meta = response.json()["meta"]
        assert meta["partial"] is False
        assert meta["unresolved_streams"] == 0
        assert stats_router.PROVIDER_STREAM_USAGE_CACHE_KEY in cache.data
        assert stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY in cache.data

    @pytest.mark.asyncio
    async def test_failed_batch_with_nothing_cached_returns_marked_partial_uncached(
        self, async_client
    ):
        import routers.stats as stats_router

        mock_client = _partial_client(fail_batch_containing=0)  # first 100 fail
        cache = _DictCache()
        p1, p2, p3, p4 = _patch_both(mock_client, cache)
        with p1, p2, p3, p4:
            response = await async_client.get("/api/stats/providers/stream-usage")

        assert response.status_code == 200
        body = response.json()
        assert body["meta"]["partial"] is True
        assert body["meta"]["unresolved_streams"] == 100
        by_id = {row["provider_id"]: row for row in body["data"]}
        assert by_id[1]["assigned_streams"] == 50
        # Unresolved streams are not misfiled as "no upstream provider".
        assert None not in by_id
        assert stats_router.PROVIDER_STREAM_USAGE_CACHE_KEY not in cache.data
        assert stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY not in cache.data

    @pytest.mark.asyncio
    async def test_failed_batch_does_not_replace_last_good(self, async_client):
        import asyncio
        import routers.stats as stats_router

        mock_client = _partial_client(fail_batch_containing=120)
        good = _usage_envelope("Good")
        cache = _DictCache({stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY: good})
        p1, p2, p3, p4 = _patch_both(mock_client, cache)
        with p1, p2, p3, p4:
            first = await async_client.get("/api/stats/providers/stream-usage")
            task = stats_router._stream_usage_refresh_task
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            second = await async_client.get("/api/stats/providers/stream-usage")

        # The background refresh ran (and hit the failing batch).
        assert mock_client.get_streams_by_ids.await_count >= 2
        assert first.json()["data"][0]["provider_name"] == "Good"
        assert second.json()["data"][0]["provider_name"] == "Good"
        assert cache.data[stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY] == good
        assert stats_router.PROVIDER_STREAM_USAGE_CACHE_KEY not in cache.data

    @pytest.mark.asyncio
    async def test_waiting_caller_gets_last_good_over_a_partial_result(self, async_client):
        """A caller that had nothing to serve and waited for the computation:
        if a good copy landed meanwhile, a partial result does not win."""
        import routers.stats as stats_router

        mock_client = _partial_client(fail_batch_containing=0)
        good = _usage_envelope("Good")
        cache = _DictCache()
        original_accounts = mock_client.get_m3u_accounts

        async def accounts_and_seed():
            # Another path stored a good copy while this computation ran.
            cache.data[stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY] = good
            return [{"id": 1, "name": "A"}]

        original_accounts.side_effect = accounts_and_seed
        p1, p2, p3, p4 = _patch_both(mock_client, cache)
        with p1, p2, p3, p4:
            response = await async_client.get("/api/stats/providers/stream-usage")

        assert response.status_code == 200
        assert response.json() == good

    @pytest.mark.asyncio
    async def test_bypass_cache_returns_the_marked_partial_not_last_good(self, async_client):
        import routers.stats as stats_router

        mock_client = _partial_client(fail_batch_containing=0)
        good = _usage_envelope("Good")
        cache = _DictCache({stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY: good})
        p1, p2, p3, p4 = _patch_both(mock_client, cache)
        with p1, p2, p3, p4:
            response = await async_client.get(
                "/api/stats/providers/stream-usage?bypass_cache=true"
            )

        assert response.status_code == 200
        assert response.json()["meta"]["partial"] is True
        assert cache.data[stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY] == good

    @pytest.mark.asyncio
    async def test_failed_provider_count_marks_partial_and_is_not_cached(self, async_client):
        import routers.stats as stats_router

        mock_client = _partial_client(fail_batch_containing=-1)
        mock_client.get_streams.side_effect = Exception("upstream timeout")
        cache = _DictCache()
        p1, p2, p3, p4 = _patch_both(mock_client, cache)
        with p1, p2, p3, p4:
            response = await async_client.get("/api/stats/providers/stream-usage")

        assert response.status_code == 200
        assert response.json()["meta"]["partial"] is True
        assert stats_router.PROVIDER_STREAM_USAGE_CACHE_KEY not in cache.data
        assert stats_router.PROVIDER_STREAM_USAGE_LAST_GOOD_KEY not in cache.data

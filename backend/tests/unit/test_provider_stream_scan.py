"""Tests for provider_stream_scan.scan_provider_streams (bead enhancedchannelmanager-3s8xh.1).

The helper replaces a strictly sequential 1000-per-page walk of Dispatcharr's
stream list with a bounded concurrent one. These tests pin: every page is
visited exactly once, at most ``concurrency`` page requests are in flight, a
server that caps page size below the request is still walked to the end, and a
failed page fails the whole scan (no silently partial result).
"""
import asyncio
import json
from pathlib import Path

import pytest

from provider_stream_scan import scan_provider_streams

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "dispatcharr_streams_list_filters_recorded.json"
)


class _PagedClient:
    """Fake client serving ``total`` streams, ``served_page_size`` per page.

    ``served_page_size`` can be smaller than the requested page size, the way a
    server-side max_page_size caps a request. Tracks in-flight requests.
    """

    def __init__(self, total, served_page_size=None, delay=0.01, fail_page=None):
        self.total = total
        self.served_page_size = served_page_size
        self.delay = delay
        self.fail_page = fail_page
        self.in_flight = 0
        self.max_in_flight = 0
        self.pages_requested: list[int] = []
        self.kwargs_seen: list[dict] = []

    async def get_streams(self, page=1, page_size=100, **kwargs):
        self.pages_requested.append(page)
        self.kwargs_seen.append(kwargs)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.delay)
            if page == self.fail_page:
                raise RuntimeError("upstream page failure")
            size = self.served_page_size or page_size
            start = (page - 1) * size
            ids = range(start, min(start + size, self.total))
            return {
                "count": self.total,
                "results": [{"id": i, "is_stale": i % 7 == 0} for i in ids],
            }
        finally:
            self.in_flight -= 1


@pytest.mark.asyncio
async def test_visits_every_page_once_and_returns_fetched_count():
    client = _PagedClient(total=10_500)
    seen: list[int] = []

    fetched = await scan_provider_streams(
        client, lambda _page, streams: seen.extend(s["id"] for s in streams),
        page_size=1000, concurrency=4,
    )

    assert fetched == 10_500
    assert sorted(seen) == list(range(10_500))
    assert sorted(client.pages_requested) == list(range(1, 12))


@pytest.mark.asyncio
async def test_bounds_in_flight_page_requests():
    client = _PagedClient(total=20_000, delay=0.02)

    await scan_provider_streams(client, lambda _p, _s: None, page_size=1000, concurrency=3)

    assert client.max_in_flight == 3


@pytest.mark.asyncio
async def test_fetches_later_pages_concurrently_not_sequentially():
    """The defect being fixed: 1 request at a time. With a cap of 4 and many
    pages, more than one request must actually overlap."""
    client = _PagedClient(total=8000, delay=0.02)

    await scan_provider_streams(client, lambda _p, _s: None, page_size=1000, concurrency=4)

    assert client.max_in_flight > 1


@pytest.mark.asyncio
async def test_server_capped_page_size_still_walks_to_the_end():
    """Page count comes from the size the server actually served, not the
    size requested, so a capped server is not truncated after page 1."""
    client = _PagedClient(total=25, served_page_size=10)
    seen: list[int] = []

    fetched = await scan_provider_streams(
        client, lambda _p, streams: seen.extend(s["id"] for s in streams),
        page_size=1000, concurrency=4,
    )

    assert fetched == 25
    assert sorted(seen) == list(range(25))


@pytest.mark.asyncio
async def test_page_numbers_reach_the_callback():
    client = _PagedClient(total=2500)
    pages: list[int] = []

    await scan_provider_streams(client, lambda page, _s: pages.append(page), page_size=1000)

    assert sorted(pages) == [1, 2, 3]


@pytest.mark.asyncio
async def test_single_page_makes_one_request():
    client = _PagedClient(total=3)

    fetched = await scan_provider_streams(client, lambda _p, _s: None, page_size=1000)

    assert fetched == 3
    assert client.pages_requested == [1]


@pytest.mark.asyncio
async def test_empty_inventory_makes_one_request():
    client = _PagedClient(total=0)

    fetched = await scan_provider_streams(client, lambda _p, _s: None, page_size=1000)

    assert fetched == 0
    assert client.pages_requested == [1]


@pytest.mark.asyncio
async def test_failed_page_fails_the_whole_scan():
    client = _PagedClient(total=6000, fail_page=4)

    with pytest.raises(RuntimeError, match="upstream page failure"):
        await scan_provider_streams(client, lambda _p, _s: None, page_size=1000, concurrency=2)


@pytest.mark.asyncio
async def test_max_pages_bounds_the_walk():
    client = _PagedClient(total=50_000)

    await scan_provider_streams(
        client, lambda _p, _s: None, page_size=1000, concurrency=4, max_pages=5,
    )

    assert sorted(client.pages_requested) == [1, 2, 3, 4, 5]


@pytest.mark.asyncio
async def test_sends_no_is_stale_filter_dispatcharr_ignores_it():
    """Recorded evidence (Dispatcharr 0.34.1): the streams list declares no
    is_stale parameter and ignores is_stale=true (count stays 8 of 8). Sending
    it would look like a filter while scanning everything, so the scan sends
    only paging parameters."""
    recorded = json.loads(FIXTURE.read_text())
    declared = {p["name"] for p in recorded["schema_get_parameters"]}
    assert "is_stale" not in declared
    probe = {r["query"]: r for r in recorded["live_list_probe"]["results"]}
    assert probe["is_stale=true"]["count"] == recorded["live_list_probe"]["seeded"]["total"]
    assert probe["hide_stale=true"]["stale_in_page"] == 0

    client = _PagedClient(total=1500)
    await scan_provider_streams(client, lambda _p, _s: None, page_size=1000)

    assert all(kwargs == {} for kwargs in client.kwargs_seen)

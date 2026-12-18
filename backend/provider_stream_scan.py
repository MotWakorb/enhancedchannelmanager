"""Bounded concurrent walk of Dispatcharr's provider stream list.

Bead enhancedchannelmanager-3s8xh.1. ``GET /api/streams/stale-ids`` and
``GET /api/stream-stats/stale`` both read every provider stream to find the
ones Dispatcharr flags ``is_stale``. They walked ``/api/channels/streams/``
one 1000-row page at a time, so on a large instance the walk alone ran past
the 30s request budget.

There is no server-side shortcut. Dispatcharr 0.34.1's stream list declares no
``is_stale`` parameter and silently ignores ``is_stale=true`` (it returns every
stream); its only stale-related parameter is ``hide_stale``, which *excludes*
stale streams. Evidence: ``backend/tests/fixtures/
dispatcharr_streams_list_filters_recorded.json`` and docs/dispatcharr_api.md
"Stream list: no stale-only filter". So the walk stays a full scan, made
faster: page 1 is read alone to learn the total and the page size the server
actually serves, then the remaining pages are fetched with at most
``concurrency`` requests in flight (the same semaphore-bounded shape as the
debug-bundle walk in routers/channel_pipeline.py).
"""
import asyncio
import logging
import math
from typing import Callable

logger = logging.getLogger(__name__)

STREAM_SCAN_PAGE_SIZE = 1000
STREAM_SCAN_CONCURRENCY = 4
# Hard stop so a misbehaving upstream ``count`` cannot fan out without limit
# (precedent: routers/epg.py _CHANNELS_FETCH_MAX_PAGES).
STREAM_SCAN_MAX_PAGES = 1000

PageHandler = Callable[[int, list[dict]], None]


async def scan_provider_streams(
    client,
    on_page: PageHandler,
    *,
    page_size: int = STREAM_SCAN_PAGE_SIZE,
    concurrency: int = STREAM_SCAN_CONCURRENCY,
    max_pages: int = STREAM_SCAN_MAX_PAGES,
) -> int:
    """Call ``on_page(page_number, streams)`` for every page of provider streams.

    Pages after the first can complete in any order; callers that need
    Dispatcharr's order key their results by ``page_number``. Any failed page
    fails the whole scan (sibling requests are cancelled), so a caller never
    mistakes a partial walk for the full inventory. Returns the number of
    streams read.
    """
    first = await client.get_streams(page=1, page_size=page_size)
    first_streams = first.get("results", []) or []
    on_page(1, first_streams)
    total = first.get("count", 0) or 0
    fetched = len(first_streams)
    if not first_streams or fetched >= total:
        return fetched

    # A server may cap page_size below the request; size the walk on what it
    # actually served so a capped server is not truncated after page 1.
    served = len(first_streams)
    last_page = math.ceil(total / served)
    if last_page > max_pages:
        logger.warning(
            "[STREAM-SCAN] Provider stream scan capped at %d pages (count=%d, page size %d)",
            max_pages, total, served,
        )
        last_page = max_pages

    gate = asyncio.Semaphore(max(1, concurrency))
    counts: list[int] = []

    async def _fetch(page: int) -> None:
        async with gate:
            result = await client.get_streams(page=page, page_size=page_size)
        streams = result.get("results", []) or []
        on_page(page, streams)
        counts.append(len(streams))

    try:
        async with asyncio.TaskGroup() as group:
            for page in range(2, last_page + 1):
                group.create_task(_fetch(page))
    except ExceptionGroup as failures:
        # Surface the upstream error itself (callers log and map it), not
        # the TaskGroup wrapper; the group stays attached as the cause.
        raise failures.exceptions[0] from failures

    return fetched + sum(counts)

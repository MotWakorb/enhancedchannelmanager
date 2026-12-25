"""
M3U Refresh Task.

Scheduled task to refresh M3U accounts (playlists) from providers.
"""
import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional, Dict

from cache import get_cache
from config import get_settings, save_settings
from dispatcharr_client import get_client
from log_utils import redact_exception, redact_exception_text, stored_exception_text
from operator_names import UNNAMED_M3U_ACCOUNT, display_name, usable_name
from task_scheduler import TaskScheduler, TaskResult, ScheduleConfig, ScheduleType
from task_registry import register_task
from tasks.m3u_digest import send_immediate_digest

logger = logging.getLogger(__name__)


class RefreshOutcomeError(RuntimeError):
    """A refresh that did not complete, in ECM's own words.

    The message is fixed text plus an elapsed time and the account's status
    as :func:`refresh_status_label` renders it (one of Dispatcharr's known
    statuses, or ``"unknown"``; never the raw upstream value), so the
    per-account error stored in the task result keeps it
    (enhancedchannelmanager-f88y3.14); every other failure stores only the
    safe ``stored_exception_text`` mapping.
    """


#: The M3U account statuses Dispatcharr defines (``M3UAccountStatus`` in
#: ``frontend/src/types``). Only these are rendered into stored text.
KNOWN_ACCOUNT_STATUSES = frozenset({
    "idle", "fetching", "parsing", "error", "success", "pending_setup", "disabled",
})


def refresh_status_label(status) -> str:
    """``status`` if it is a status Dispatcharr defines, else ``"unknown"``.

    The value comes straight from the upstream account row, unbounded and
    unvalidated, and lands in the stored per-account refresh error (review
    item S8-4 on bead enhancedchannelmanager-f88y3.14).
    """
    if isinstance(status, str) and status in KNOWN_ACCOUNT_STATUSES:
        return status
    return "unknown"


# ---------------------------------------------------------------------------
# Refresh completion: ONE rule for the scheduled task and the manual-refresh
# poller in ``routers.m3u`` (beads 3p7jg, hjtln.12).
#
# A refresh is finished when the timestamp has moved AND the status has left
# ``fetching``/``parsing``. In Dispatcharr 9914e65 ``updated_at`` is written
# only on success, so an ``error`` status is a refresh that ended and FAILED
# whether or not the timestamp moved (unless it is the stale status from
# before the trigger; see ``classify_refresh_poll``). An account with no
# ``status`` field completes on the timestamp alone, and one with no timestamp
# at all is assumed complete after a grace period, as long as it does not
# report itself as still running.
#
# It lives here rather than in its own module so the router can share it
# without a new application file; ``routers.m3u`` already imports from
# ``tasks``.
# ---------------------------------------------------------------------------

#: Dispatcharr account statuses that mean a refresh is still running. The
#: frontend's M3U Manager reads the same two values as "refreshing".
REFRESH_IN_PROGRESS_STATUSES = frozenset({"fetching", "parsing"})

#: 15 minutes. Completion waits for the status to leave fetching/parsing, so a
#: large playlist's real import time has to fit inside this bound.
M3U_REFRESH_MAX_WAIT_SECONDS = 900

#: With no usable timestamp, how long to wait before assuming completion.
NO_TIMESTAMP_GRACE_SECONDS = 30

REFRESH_COMPLETE = "complete"
REFRESH_ASSUMED_COMPLETE = "assumed_complete"
REFRESH_FAILED = "failed"
REFRESH_TIMED_OUT = "timed_out"
REFRESH_CANCELLED = "cancelled"

# Polling configuration for the scheduled task. Module-level so a test can
# shorten them; the bound is the router's.
POLL_INTERVAL_SECONDS = 5  # How often to check if refresh is complete
MAX_WAIT_SECONDS = M3U_REFRESH_MAX_WAIT_SECONDS


def _clock() -> float:
    """Monotonic seconds; a seam so a test can move time without sleeping."""
    return time.monotonic()


def account_display_name(account: dict) -> str:
    """The account's name for operator-facing text (enhancedchannelmanager-78qyx).

    Operator-facing text names the account, never its ID number. An account
    Dispatcharr returns with no usable name is described in words; the ID
    stays in the logs and machine fields.
    """
    return display_name(account, UNNAMED_M3U_ACCOUNT)


def account_refresh_timestamp(account: dict):
    """The account's last-saved timestamp, ``updated_at`` or ``last_refresh``."""
    return account.get("updated_at") or account.get("last_refresh")


#: ``initial_last_message`` was not read, so a changed message proves nothing.
LAST_MESSAGE_UNREAD = object()


def refresh_is_running(account: dict) -> bool:
    """Whether this reading shows a refresh in progress."""
    return account.get("status") in REFRESH_IN_PROGRESS_STATUSES


def classify_refresh_poll(
    account: dict,
    initial_updated,
    elapsed: float,
    *,
    initial_status: Optional[str] = None,
    seen_running: bool = False,
    initial_last_message=LAST_MESSAGE_UNREAD,
) -> Optional[str]:
    """One poll reading of an account under refresh: an outcome, or None to keep waiting.

    AN ERROR IS READ FROM THE STATUS ALONE (review of bead hjtln.12). In
    Dispatcharr (9914e65, ``apps/m3u/tasks.py``) ``updated_at`` is written
    only on SUCCESS; every error path saves just ``status`` and
    ``last_message``. Requiring the timestamp to move before believing an
    ``error`` meant a failed refresh waited out the whole bound.

    An ``error`` reading is this refresh's error unless it may be the previous
    one: when the account was already in ``error`` before the trigger
    (``initial_status``) and this refresh has not yet been seen running
    (``seen_running``, which the caller accumulates over its readings), the
    reading may be the stale status. A ``last_message`` different from the one
    read before the trigger (``initial_last_message``) proves a new error even
    then: Dispatcharr saves ``status`` and ``last_message`` together on every
    error path, so a refresh that fails again inside one poll interval is
    reported as failed at once. Only an error whose message is ALSO unchanged
    is treated as stale, and the wait goes on.
    """
    current_updated = account_refresh_timestamp(account)
    status = account.get("status")
    still_running = status in REFRESH_IN_PROGRESS_STATUSES
    moved = bool(current_updated) and current_updated != initial_updated
    message_changed = (
        initial_last_message is not LAST_MESSAGE_UNREAD
        and account.get("last_message") != initial_last_message
    )
    if still_running:
        return None
    if status == "error" and (
        moved or seen_running or initial_status != "error" or message_changed
    ):
        return REFRESH_FAILED
    if status == "error":
        return None
    if moved:
        return REFRESH_COMPLETE
    if elapsed > NO_TIMESTAMP_GRACE_SECONDS and not initial_updated and not still_running:
        return REFRESH_ASSUMED_COMPLETE
    return None


@dataclass(frozen=True)
class RefreshWait:
    """How a wait for one account's refresh ended.

    ``account`` is the reading that decided it (None on a timeout or cancel);
    ``elapsed`` is seconds since the wait began. ``seen_running`` says whether
    any reading showed the refresh in progress; a timeout without it is not
    evidence that anything is still importing. ``last_status`` is the status
    the last reading reported (None before any reading), so a timeout can say
    what the account was doing.
    """

    outcome: str
    account: Optional[dict]
    elapsed: float
    seen_running: bool = False
    last_status: Optional[str] = None


async def wait_for_refresh_completion(
    client,
    account_id: int,
    initial_updated,
    *,
    max_wait: float,
    poll_interval: float,
    should_stop: Optional[Callable[[], bool]] = None,
    initial_status: Optional[str] = None,
    initial_last_message=LAST_MESSAGE_UNREAD,
) -> RefreshWait:
    """Poll ``account_id`` until its refresh finishes, fails, or ``max_wait`` passes.

    ``initial_status`` is the account's status read before the trigger; see
    :func:`classify_refresh_poll`. A failure to read the account propagates;
    the caller decides what that means (the router stops quietly, the task
    counts the account as failed).
    """
    start = _clock()
    seen_running = False
    last_status: Optional[str] = None
    while True:
        elapsed = _clock() - start
        if elapsed >= max_wait:
            return RefreshWait(REFRESH_TIMED_OUT, None, elapsed, seen_running, last_status)
        if should_stop is not None and should_stop():
            return RefreshWait(REFRESH_CANCELLED, None, elapsed, seen_running, last_status)
        await asyncio.sleep(poll_interval)
        account = await client.get_m3u_account(account_id)
        last_status = account.get("status")
        seen_running = seen_running or refresh_is_running(account)
        outcome = classify_refresh_poll(
            account, initial_updated, elapsed,
            initial_status=initial_status, seen_running=seen_running,
            initial_last_message=initial_last_message,
        )
        if outcome is not None:
            return RefreshWait(outcome, account, _clock() - start, seen_running)


def invalidate_refreshed_stream_caches(cache=None) -> None:
    """Drop every cache entry that holds pre-refresh stream data.

    A refresh changes which streams exist and which groups they are in, so
    the stream pages, the group counts and the channel-group list are all
    stale at once. Run on completion AND on failure or timeout: whatever
    state the refresh is in, the cached pre-refresh data is no longer
    trustworthy.
    """
    cache = cache if cache is not None else get_cache()
    cache.invalidate_prefix("stream_groups_with_counts")
    cache.invalidate_prefix("streams:")
    cache.invalidate("channel_groups")

# Page size for the bulk stream pull used to build per-group counts/names.
# Larger pages mean fewer round-trips and a lower burst RPM against Dispatcharr's
# uWSGI workers (each request costs a COUNT(*) + auth/middleware pass regardless
# of size). 1000 keeps response sizes/memory modest while halving the pulls vs
# 500; going much higher risks request timeouts on the largest accounts (bd-iwfr7).
STREAM_PULL_PAGE_SIZE = 1000
# Maximum number of stream names captured per group for the snapshot diff.
MAX_STREAM_NAMES = 500


async def get_streams_grouped(
    api_client,
    account_id: int,
    group_lookup: Dict[int, str],
    enabled_group_names: set,
) -> tuple[Dict[str, int], Dict[str, list]]:
    """Pull ALL streams for an M3U account in a single paginated loop and group
    them client-side by channel group name.

    This replaces both the per-group count probes (one
    ``GET /api/channels/streams/?page_size=1`` per group) and the per-group
    paged pulls with a SINGLE paginated ``get_streams(m3u_account=...)`` loop —
    mirroring the proven pattern in ``channel_pipeline_engine._fetch_streams``.

    Dispatcharr returns ``channel_group`` as a numeric ID; we resolve it to a
    name via ``group_lookup`` (built from ``get_channel_groups()``).

    Args:
        api_client: Dispatcharr client.
        account_id: M3U account ID to pull streams for.
        group_lookup: {channel_group_id: group_name} for ALL channel groups.
        enabled_group_names: Set of group names that are enabled for this
            account. Stream NAMES are only captured for these groups (parity
            with the prior behavior); COUNTS are captured for every group.

    Returns:
        (stream_count_lookup, stream_names_by_group)
          - stream_count_lookup: {group_name: count} for every group with >=1
            stream (enabled or not).
          - stream_names_by_group: {group_name: [names]} for ENABLED groups
            only, capped at MAX_STREAM_NAMES per group.
    """
    stream_count_lookup: Dict[str, int] = {}
    stream_names_by_group: Dict[str, list] = {}

    page = 1
    fetched = 0
    page_count = 0
    while True:
        response = await api_client.get_streams(
            page=page,
            page_size=STREAM_PULL_PAGE_SIZE,
            m3u_account=account_id,
        )
        page_count += 1
        results = response.get("results", [])
        for stream in results:
            group_id = stream.get("channel_group")
            group_name = group_lookup.get(group_id)
            if not group_name:
                # Stream belongs to a group we don't have a name for; skip it
                # (parity with prior code, which only counted known groups).
                continue
            stream_count_lookup[group_name] = stream_count_lookup.get(group_name, 0) + 1
            # Capture names only for enabled groups, capped per group.
            if group_name in enabled_group_names:
                names = stream_names_by_group.setdefault(group_name, [])
                if len(names) < MAX_STREAM_NAMES:
                    names.append(stream.get("name", ""))

        fetched += len(results)
        total = response.get("count", 0)
        if fetched >= total or not results:
            break
        page += 1

    logger.debug(
        "[M3U-CHANGE] Bulk stream pull for account %s: %s streams over %s page(s), "
        "%s groups with streams, %s enabled groups with names",
        account_id, fetched, page_count, len(stream_count_lookup), len(stream_names_by_group),
    )
    return stream_count_lookup, stream_names_by_group


async def channel_groups_covering(
    api_client,
    all_channel_groups: Optional[list],
    account_data: Dict,
) -> list:
    """A channel-group list that names every group ``account_data`` lists.

    Returns ``all_channel_groups`` unchanged when it already covers the
    account's ``channel_groups[]`` IDs, and fetches the list again otherwise
    (or when none was given). The scheduled refresh fetches the list once per
    run (bead iwfr7), before any account refreshes; a group a refresh creates
    is missing from that copy, and capture would drop the group and its
    streams (bead hjtln.15). A fetch failure propagates, like any other
    capture failure (bead hjtln.18).
    """
    if all_channel_groups is not None:
        known = {g.get("id") for g in all_channel_groups}
        listed = {
            acg.get("channel_group")
            for acg in account_data.get("channel_groups", [])
            if acg.get("channel_group")
        }
        if listed <= known:
            return all_channel_groups
    return await api_client.get_channel_groups()


async def capture_m3u_changes(
    account_id: int,
    account_name: str,
    dispatcharr_updated_at: Optional[str] = None,
    account_data: Optional[Dict] = None,
    all_channel_groups: Optional[list] = None,
) -> Optional[Dict]:
    """
    Capture M3U state changes after a refresh.

    Fetches current groups/streams for the account, compares with previous
    snapshot, and persists any detected changes.

    IMPORTANT: Gets ALL groups from the M3U source (not just enabled ones) by:
    1. Getting the M3U account which has channel_groups with group IDs
    2. Getting all channel groups to build ID -> name mapping
    3. Getting actual stream counts per group (only available for enabled groups)
    4. Merging: all groups get names, stream counts where available

    Args:
        account_id: The M3U account ID
        account_name: The account name (for logging)
        dispatcharr_updated_at: Dispatcharr's updated_at timestamp (for change monitoring).
            Keys the already-captured check; the snapshot itself is tagged
            with the timestamp of the account read the data was pulled
            against, which can be newer (review F-C on bead hjtln.18).
        account_data: Pre-fetched M3U account dict (from get_m3u_account). When
            None, it is fetched here. Lets a caller that already has the account
            (e.g. the refresh task) avoid a redundant fetch.
        all_channel_groups: Pre-fetched list of all channel groups (from
            get_channel_groups). When None, it is fetched here. Same rationale.
            It is also fetched again when it lacks a group the account lists
            (bead hjtln.15): see ``channel_groups_covering``.

    Returns the change set dict if changes were detected, None otherwise.
    None also covers a capture that did not run: this timestamp was already
    captured, or the account's inventory was not safe to diff (a refresh was
    running or in error, before or after the stream pull). A caller must not
    treat None as "this timestamp is captured"; a capture that ran wrote its
    own snapshot carrying the timestamp.

    A failure RAISES (bead hjtln.18), so the caller can count it and back off;
    it used to be logged here and returned as None, indistinguishable from "no
    changes". Nothing is written on failure: the snapshot and its change log
    commit together or not at all, so the next capture retries this refresh.
    """
    # One capture per account at a time (bead hjtln.13). The refresh task and
    # the change monitor can both reach here for the same finished refresh;
    # serialised, the second one sees the first one's snapshot below and stops.
    async with _capture_lock(account_id):
        return await _capture_m3u_changes_locked(
            account_id, account_name, dispatcharr_updated_at,
            account_data, all_channel_groups,
        )


#: Per-account capture locks. Every caller runs on the app's one event loop.
_CAPTURE_LOCKS: Dict[int, asyncio.Lock] = {}


def _capture_lock(account_id: int) -> asyncio.Lock:
    lock = _CAPTURE_LOCKS.get(account_id)
    if lock is None:
        lock = _CAPTURE_LOCKS[account_id] = asyncio.Lock()
    return lock


def _already_captured(account_id: int, dispatcharr_updated_at: Optional[str]) -> bool:
    """Whether the latest snapshot already records this refresh's timestamp."""
    if not dispatcharr_updated_at:
        return False
    from database import get_session
    from models import M3USnapshot

    db = get_session()
    try:
        latest = (
            db.query(M3USnapshot.dispatcharr_updated_at)
            .filter(M3USnapshot.m3u_account_id == account_id)
            .order_by(M3USnapshot.snapshot_time.desc(), M3USnapshot.id.desc())
            .first()
        )
    finally:
        db.close()
    return latest is not None and latest[0] == dispatcharr_updated_at


#: Consecutive captures per account that ran but recorded nothing because the
#: inventory was unsafe to diff: discarded after the pull, or deferred for an
#: ``error`` status (review F-B on bead hjtln.18). Reset by a capture that
#: records a snapshot. A running refresh is not counted here; the change
#: monitor warns about a status stuck at fetching/parsing separately.
_UNCAPTURED_STREAKS: Dict[int, int] = {}


def uncaptured_streak(account_id: int) -> int:
    """How many captures of this account in a row recorded nothing as unsafe."""
    return _UNCAPTURED_STREAKS.get(account_id, 0)


def _note_uncaptured(account_id: int) -> None:
    _UNCAPTURED_STREAKS[account_id] = _UNCAPTURED_STREAKS.get(account_id, 0) + 1


def _inventory_unsafe_to_diff(account: dict) -> Optional[str]:
    """The status that makes this account's inventory unsafe to diff, or None.

    A running refresh (``fetching``/``parsing``) is rewriting the inventory.
    ``error`` is treated as unsafe too (bead hjtln.18; a trade-off): in
    Dispatcharr 9914e65 (``apps/m3u/tasks.py``) the parse step commits stream
    batches as it goes, while marking unseen streams stale and cleaning them up
    only runs after every batch; the error handler saves just ``status`` and
    ``last_message``. An account in ``error`` can therefore hold a partly
    imported inventory. The next successful refresh moves ``updated_at`` and
    is captured then.
    """
    status = account.get("status")
    if refresh_is_running(account) or status == "error":
        return status
    return None


def _journal_baseline_reestablished(
    account_id: int, account_name: Optional[str], groups: list, total_streams: int,
    *, identity_unconfirmed: bool = False,
) -> None:
    """Tell the operator, once, that a lost change baseline was re-established
    instead of logging the whole listing as added (bead eq3sx), or that one
    was after a Dispatcharr URL change left the account unconfirmed (bead
    rcp3k).

    Best-effort: the snapshot is already committed, so a journal failure is
    logged and the capture still succeeds.
    """
    import journal

    label = f"'{account_name}'" if account_name else UNNAMED_M3U_ACCOUNT
    reason = (
        "the Dispatcharr URL changed and ECM could not confirm this is the "
        "account it captured before"
        if identity_unconfirmed
        else "ECM had no earlier listing to compare with"
    )
    try:
        journal.log_entry(
            category="m3u",
            action_type="update",
            entity_id=account_id,
            entity_name=account_name or UNNAMED_M3U_ACCOUNT,
            description=(
                f"Re-established the M3U change baseline for {label}: {reason}, "
                f"so this listing of {len(groups)} groups and {total_streams} "
                "streams was stored without logging it as added"
            ),
            user_initiated=False,
        )
    except Exception as exc:  # noqa: BLE001 - the capture itself succeeded
        logger.warning(
            "[M3U-CHANGE] %s: could not journal the re-established baseline: %s",
            account_name or UNNAMED_M3U_ACCOUNT, redact_exception(exc),
        )


async def _capture_m3u_changes_locked(
    account_id: int,
    account_name: str,
    dispatcharr_updated_at: Optional[str],
    account_data: Optional[Dict],
    all_channel_groups: Optional[list],
) -> Optional[Dict]:
    from database import get_session
    from m3u_change_detector import M3UChangeDetector

    api_client = get_client()

    # Idempotent per refresh (bead hjtln.13): a timestamp the latest
    # snapshot already carries was captured, and its digest sent, by
    # whichever path got here first.
    if _already_captured(account_id, dispatcharr_updated_at):
        logger.info(
            "[M3U-CHANGE] %s: refresh %s already captured, skipping",
            account_name, dispatcharr_updated_at,
        )
        return None

    # Get the M3U account - channel_groups contains ALL groups from this M3U source.
    # Prefer caller-supplied data to avoid redundant fetches within a refresh run;
    # fall back to fetching when called standalone (e.g. from the change monitor).
    if account_data is None:
        account_data = await api_client.get_m3u_account(account_id)

    # Never diff a half-imported inventory (beads hjtln.13, hjtln.18). The
    # refresh task only calls this once the refresh has finished; the change
    # monitor can see an account mid-import. Nothing is recorded, so the
    # next poll after the refresh finishes captures it in full.
    unsafe_status = _inventory_unsafe_to_diff(account_data)
    if unsafe_status is not None:
        logger.info(
            "[M3U-CHANGE] %s: account status is %s, deferring capture",
            account_name, unsafe_status,
        )
        if not refresh_is_running(account_data):
            _note_uncaptured(account_id)  # an ``error`` deferral (review F-B)
        return None
    pulled_from_timestamp = account_refresh_timestamp(account_data)
    account_channel_groups = account_data.get("channel_groups", [])

    # Get all channel groups to build ID -> name mapping. A caller's list
    # that predates a group this account now lists is fetched again (bead
    # hjtln.15); otherwise the new group and its streams are dropped.
    all_channel_groups = await channel_groups_covering(
        api_client, all_channel_groups, account_data,
    )
    group_lookup = {
        g["id"]: g["name"]
        for g in all_channel_groups
    }
    # A listed group still unnamed after the refetch is left out of this
    # capture, with its streams; say so once (review DI15-2 on hjtln.15).
    unnamed_group_ids = sorted({
        acg.get("channel_group")
        for acg in account_channel_groups
        if acg.get("channel_group") and acg.get("channel_group") not in group_lookup
    })
    if unnamed_group_ids:
        logger.warning(
            "[M3U-CHANGE] account %s lists channel group id(s) %s that the "
            "channel-group list does not name; they and their streams are "
            "left out of this capture",
            account_id, unnamed_group_ids,
        )

    # Build set of enabled group names (stream names are only captured for these).
    enabled_group_names = set()
    for acg in account_channel_groups:
        group_id = acg.get("channel_group")
        if group_id and group_id in group_lookup and acg.get("enabled", False):
            enabled_group_names.add(group_lookup[group_id])

    # Single bulk paginated pull replaces BOTH the per-group count probes
    # (get_stream_groups_with_counts) AND the per-group get_streams loop.
    # Counts come from every group; names only for enabled groups (capped).
    logger.info(
        "[M3U-CHANGE] Bulk-pulling streams for account %s (%s): %s enabled groups",
        account_id, account_name, len(enabled_group_names),
    )
    stream_count_lookup, stream_names_by_group = await get_streams_grouped(
        api_client, account_id, group_lookup, enabled_group_names
    )

    logger.info("[M3U-CHANGE] Captured stream names for %s groups", len(stream_names_by_group))

    # The pull is long, and a refresh can start (or start and finish) while
    # it runs (bead hjtln.18). Read the account again: if a refresh is now
    # running or in error, or the timestamp moved, the pulled pages may mix
    # two inventories. Discard them without recording anything; the next
    # capture of the new timestamp sees the whole of it.
    after_pull = await api_client.get_m3u_account(account_id)
    unsafe_status = _inventory_unsafe_to_diff(after_pull)
    moved_to = account_refresh_timestamp(after_pull)
    if unsafe_status is not None or moved_to != pulled_from_timestamp:
        logger.info(
            "[M3U-CHANGE] %s: the account changed during the stream pull "
            "(status %s, timestamp %s -> %s), discarding this capture",
            account_name, after_pull.get("status"), pulled_from_timestamp, moved_to,
        )
        _note_uncaptured(account_id)
        return None

    # Match up: for each group in this M3U account, get name and stream count
    current_groups = []
    total_streams = 0

    for acg in account_channel_groups:
        group_id = acg.get("channel_group")
        if group_id and group_id in group_lookup:
            group_name = group_lookup[group_id]
            # Get stream count if available (only for enabled groups), otherwise 0.
            # NOTE (enhancedchannelmanager-05h8w): stream_count MUST stay
            # sourced from the post-refresh bulk pull (stream_count_lookup
            # from get_streams_grouped). The start-of-run accounts list is
            # PRE-refresh (stale counts) and detail-endpoint count seeding
            # is unconfirmed — only ``enabled``/``is_stale`` are taken from
            # channel_groups[], which are authoritative.
            stream_count = stream_count_lookup.get(group_name, 0)
            enabled = acg.get("enabled", False)
            is_stale = acg.get("is_stale", False)
            current_groups.append({
                "name": group_name,
                "stream_count": stream_count,
                "enabled": enabled,
                "is_stale": is_stale,
            })
            total_streams += stream_count

    logger.info(
        "[M3U-CHANGE] Capturing state for account %s (%s): %s groups, %s streams (all groups from M3U)",
        account_id, account_name, len(current_groups), total_streams
    )

    # Snapshot and change log commit in ONE transaction (bead hjtln.18). The
    # snapshot carries the refresh's timestamp, which is what marks the
    # refresh captured; committing it ahead of a change log that then failed
    # to write lost that refresh's changes for good.
    db = get_session()
    try:
        detector = M3UChangeDetector(db)
        change_set = detector.detect_changes(
            m3u_account_id=account_id,
            current_groups=current_groups,
            current_total_streams=total_streams,
            stream_names_by_group=stream_names_by_group,
            # The timestamp the data was pulled against (review F-C). The
            # change monitor passes the account LIST's timestamp, which is
            # older when a refresh finished between the list and the read
            # above; tagging the newer data with it would make the monitor
            # capture the same inventory again.
            dispatcharr_updated_at=pulled_from_timestamp,
            commit=False,
            # Dispatcharr's own name, not the display text, which can be a
            # placeholder phrase for an unnamed account.
            account_name=usable_name(after_pull.get("name")),
        )
        if change_set.has_changes:
            detector.persist_changes(change_set, commit=False)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    _UNCAPTURED_STREAKS.pop(account_id, None)

    if change_set.baseline_reestablished:
        _journal_baseline_reestablished(
            account_id, usable_name(after_pull.get("name")), current_groups, total_streams,
            identity_unconfirmed=change_set.identity_unconfirmed,
        )

    if not change_set.has_changes:
        logger.debug("[M3U-CHANGE] No changes detected for %s", account_name)
        return None
    logger.info(
        "[M3U-CHANGE] Detected and persisted changes for %s: +%s groups, -%s groups, +%s streams, -%s streams",
        account_name, len(change_set.groups_added), len(change_set.groups_removed),
        sum(s.count for s in change_set.streams_added),
        sum(s.count for s in change_set.streams_removed)
    )
    return change_set.to_dict()


def _advance_refresh_watermark() -> None:
    """ADR-011 (bd-ka7j9): mark that an M3U refresh just completed successfully.

    Replaces the old hard chain that invoked auto-creation as a side-effect of
    the refresh task. The interval-scheduled ``ChannelPipelineTask`` reads this
    watermark FRESH on each tick and auto-fires when it is newer than the
    consumed watermark — so the two subsystems are decoupled and a single
    failed M3U account no longer suppresses auto-creation for the whole batch.

    Per Q1 the watermark advances on EVERY successful refresh (NOT change-gated)
    to preserve today's "runs after every refresh" behavior. We do NOT reuse
    ``M3USnapshot.snapshot_time`` (only written on detected changes — unsuitable
    as a "refresh happened" marker). Best-effort: a settings write failure is
    logged but never fails the refresh task.
    """
    try:
        settings = get_settings()
        settings.last_m3u_refresh_completed_at = datetime.utcnow().isoformat()
        save_settings(settings)
        # Don't claim auto-creation "will pick it up" when the task is gated OFF
        # — the parent scheduled_tasks.enabled gate must be on for the interval
        # tick to ever consume this watermark (epic vkktd). Annotate so the log
        # doesn't mislead when matching is silently unable to run (vkktd.1).
        from task_registry import auto_creation_parent_enabled
        parent_enabled = auto_creation_parent_enabled()
        if parent_enabled is False:
            logger.info(
                "[M3U] Advanced refresh watermark to %s (auto_creation task is "
                "currently DISABLED — it will NOT pick this up; enable the task to "
                "run matching on refresh)",
                settings.last_m3u_refresh_completed_at,
            )
        elif parent_enabled is True:
            logger.info(
                "[M3U] Advanced refresh watermark to %s (auto-creation will pick it up on its next tick)",
                settings.last_m3u_refresh_completed_at,
            )
        else:
            # Unknown gate state — stay neutral rather than claim it will be
            # picked up (review Minor 3).
            logger.info(
                "[M3U] Advanced refresh watermark to %s",
                settings.last_m3u_refresh_completed_at,
            )
    except Exception as e:  # pragma: no cover — watermark write is best-effort
        logger.warning("[M3U] Failed to advance refresh watermark: %s", e)


@register_task
class M3URefreshTask(TaskScheduler):
    """
    Task to refresh M3U accounts from providers.

    Configuration options (stored in task config JSON):
    - account_ids: List of M3U account IDs to refresh (empty = all active accounts)
    - skip_inactive: Skip inactive accounts (default: True)
    """

    task_id = "m3u_refresh"
    task_name = "M3U Refresh"
    task_description = "Refresh M3U playlists from providers"

    def __init__(self, schedule_config: Optional[ScheduleConfig] = None):
        # Default to daily at 5 AM
        if schedule_config is None:
            schedule_config = ScheduleConfig(
                schedule_type=ScheduleType.MANUAL,
                schedule_time="05:00",
            )
        super().__init__(schedule_config)

        # Task-specific config
        self.account_ids: list[int] = []  # Empty = all accounts
        self.skip_inactive: bool = True

    def get_config(self) -> dict:
        """Get M3U refresh configuration."""
        return {
            "account_ids": self.account_ids,
            "skip_inactive": self.skip_inactive,
        }

    def update_config(self, config: dict) -> None:
        """Update M3U refresh configuration."""
        if "account_ids" in config:
            self.account_ids = config["account_ids"] or []
        if "skip_inactive" in config:
            self.skip_inactive = config["skip_inactive"]

    async def _rebind_restore_placeholders(self, client) -> None:
        """Rebind leftover DBAS-restore placeholders onto the refreshed streams.

        Bead ``enhancedchannelmanager-2o0cz`` residual. Restoring a STANDARD
        (redacted) backup leaves every channel bound to a URL-less placeholder,
        because the M3U account had no credential when the restore's own rebind
        ran. This is the SCHEDULED half of the recovery: whatever route the
        operator took to get real streams onto the instance, the next refresh
        cycle heals it. The interactive half is the per-account refresh hook in
        ``routers.m3u``.

        Costs one ``get_m3u_accounts`` call and logs nothing on any instance
        with no synthetic custom-stream account (see ``dbas.placeholder_rebind``
        for both no-op gates). Imported lazily so the task keeps no import-time
        dependency on the DBAS subsystem. Best-effort — it never fails the task.
        """
        try:
            from dbas.placeholder_rebind import rebind_placeholders_after_refresh

            await rebind_placeholders_after_refresh(
                client=client, trigger=f"the {self.task_id} task",
            )
        except Exception as e:
            logger.warning(
                "[%s] Placeholder rebind after the refresh sweep failed: %s",
                self.task_id, e,
            )

    async def execute(self) -> TaskResult:
        """Execute the M3U refresh."""
        client = get_client()
        started_at = datetime.utcnow()

        self._set_progress(status="fetching_accounts")

        try:
            # Get all M3U accounts
            all_accounts = await client.get_m3u_accounts()
            logger.info("[%s] Found %s M3U accounts", self.task_id, len(all_accounts))

            # Filter accounts to refresh
            accounts_to_refresh = []
            for account in all_accounts:
                # Skip the "Custom" account - it has no URL to refresh
                # ``or ""``: Dispatcharr can return a null name, which must
                # not crash the whole run.
                if (account.get("name") or "").lower() == "custom":
                    continue

                # Skip inactive accounts if configured
                if self.skip_inactive and not account.get("is_active", True):
                    continue

                # Filter by account IDs if specified
                if self.account_ids and account["id"] not in self.account_ids:
                    continue

                accounts_to_refresh.append(account)

            if not accounts_to_refresh:
                return TaskResult(
                    success=True,
                    message="No M3U accounts to refresh",
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=0,
                )

            self._set_progress(
                total=len(accounts_to_refresh),
                current=0,
                status="refreshing",
            )

            # Fetch the channel-group list ONCE for the whole run instead of
            # re-fetching it inside capture_m3u_changes per account (bead
            # iwfr7). A refresh can CREATE a group, though, which this copy
            # predates (bead hjtln.15): before each capture the list is
            # fetched again only if the refreshed account lists a group it
            # lacks, and the run keeps the newer copy for later accounts.
            try:
                all_channel_groups = await client.get_channel_groups()
            except Exception as e:
                logger.warning(
                    "[%s] Could not pre-fetch channel groups, will fetch them before capture: %s",
                    self.task_id, e,
                )
                all_channel_groups = None

            # Refresh each account
            success_count = 0
            failed_count = 0
            refreshed = []
            errors = []
            timed_out: list[str] = []

            for i, account in enumerate(accounts_to_refresh):
                if self._cancel_requested:
                    break

                account_id = account["id"]
                account_name = account_display_name(account)
                self._set_progress(
                    current=i + 1,
                    current_item=f"Refreshing {account_name}...",
                )

                try:
                    # Get initial state to detect when refresh completes
                    initial_account = await client.get_m3u_account(account_id)
                    initial_updated = account_refresh_timestamp(initial_account)

                    logger.info("[%s] Triggering M3U refresh for: %s", self.task_id, account_name)
                    await client.refresh_m3u_account(account_id)

                    # Wait for the refresh to FINISH, by the rule the manual
                    # poller uses (bead hjtln.12). This used to stop at the
                    # first moved ``updated_at``, which Dispatcharr writes when
                    # the refresh starts: capture then diffed the pre-refresh
                    # inventory, and the run ended and advanced the watermark
                    # while the import was still running.
                    self._set_progress(current_item=f"Waiting for {account_name} to complete...")
                    wait = await wait_for_refresh_completion(
                        client, account_id, initial_updated,
                        max_wait=MAX_WAIT_SECONDS,
                        poll_interval=POLL_INTERVAL_SECONDS,
                        should_stop=lambda: self._cancel_requested,
                        initial_status=initial_account.get("status"),
                        initial_last_message=initial_account.get("last_message"),
                    )
                    if wait.outcome == REFRESH_CANCELLED:
                        break

                    # Every exit other than a cancel leaves the cached
                    # pre-refresh stream data untrustworthy.
                    invalidate_refreshed_stream_caches()

                    if wait.outcome == REFRESH_TIMED_OUT:
                        # Change capture and the watermark are skipped: the data
                        # may be mid-refresh (review S1 on bead 3p7jg). The
                        # whole run's watermark is held too, but ONLY when this
                        # refresh was seen running: a timeout that never saw it
                        # run (an account stuck in a stale ``error``) is just a
                        # failure of this account, and holding the run for it
                        # would let one dead provider suppress the pipeline for
                        # every account, the GH #473 coupling ADR-011 removed.
                        if wait.seen_running:
                            timed_out.append(account_name)
                        logger.warning(
                            "[%s] Timeout waiting for %s refresh after %.0fs",
                            self.task_id, account_name, wait.elapsed,
                        )
                        raise RefreshOutcomeError(
                            f"refresh timed out after {int(wait.elapsed)}s; it may still be in progress"
                            if wait.seen_running
                            # Never seen running, so nothing is known to be in
                            # progress; say what the account was doing instead.
                            else (
                                f"refresh timed out: no refresh was observed within "
                                f"{int(wait.elapsed)}s; "
                                + (
                                    f"the account is still in {refresh_status_label(wait.last_status)}"
                                    if wait.last_status
                                    else "the account reported no status"
                                )
                            )
                        )
                    if wait.outcome == REFRESH_FAILED:
                        # The refresh ended, but failed: not a completed refresh
                        # (review S2 on bead 3p7jg).
                        raise RefreshOutcomeError("Dispatcharr reported the refresh status as error")

                    if wait.outcome == REFRESH_ASSUMED_COMPLETE:
                        logger.info(
                            "[%s] %s - assuming complete after %.0fs (no timestamp field)",
                            self.task_id, account_name, wait.elapsed,
                        )
                    else:
                        logger.info(
                            "[%s] %s refresh complete in %.1fs",
                            self.task_id, account_name, wait.elapsed,
                        )

                    # Capture M3U changes after refresh. Pass the finished
                    # account + the run-level channel-group list to avoid
                    # redundant fetches inside capture_m3u_changes.
                    self._set_progress(current_item=f"Capturing changes for {account_name}...")
                    try:
                        # Inside the capture's try: a failed refetch is a
                        # failed capture, recorded nowhere (bead hjtln.15).
                        all_channel_groups = await channel_groups_covering(
                            client, all_channel_groups, wait.account,
                        )
                        change_set = await capture_m3u_changes(
                            account_id,
                            account_name,
                            dispatcharr_updated_at=account_refresh_timestamp(wait.account),
                            account_data=wait.account,
                            all_channel_groups=all_channel_groups,
                        )
                    except Exception as e:  # noqa: BLE001 - the refresh itself succeeded
                        # Nothing was recorded for this timestamp, so the
                        # change monitor retries the capture (bead hjtln.18).
                        logger.warning(
                            "[%s] Change capture failed for %s; the change monitor will retry it: %s",
                            self.task_id, account_name, redact_exception_text(e),
                        )
                        change_set = None
                    if change_set:
                        # Capture now records the FINISHED account's timestamp,
                        # which is what the change monitor compares against, so
                        # the monitor no longer recaptures these changes and
                        # sends their immediate digest. Send it here, as the
                        # monitor does: only when changes were found.
                        try:
                            await send_immediate_digest(account_id)
                        except Exception as e:
                            logger.warning(
                                "[%s] Failed to send immediate digest for %s: %s",
                                self.task_id, account_name, e,
                            )

                    success_count += 1
                    refreshed.append(account_name)
                    self._increment_progress(success_count=1)
                except Exception as e:
                    logger.error(
                        "[%s] Failed to refresh %s: %s",
                        self.task_id, account_name, redact_exception(e),
                    )
                    failed_count += 1
                    detail = (
                        str(e) if isinstance(e, RefreshOutcomeError)  # stored-exception-text: RefreshOutcomeError is ECM's own fixed refresh-outcome text
                        else stored_exception_text(e)
                    )
                    errors.append(f"{account_name}: {detail}")
                    self._increment_progress(failed_count=1)

            # Bead …-2o0cz residual: ONCE per run, after every account has been
            # refreshed, rebind any channel still bound to a URL-less DBAS
            # restore placeholder onto the streams these refreshes materialized.
            # Deliberately outside the per-account loop — the pass is
            # instance-wide, so running it per account would repeat identical
            # work. Skipped on a cancel, and a complete silent no-op on any
            # instance with no synthetic custom-stream account.
            if success_count and not self._cancel_requested:
                await self._rebind_restore_placeholders(client)

            self._set_progress(
                success_count=success_count,
                failed_count=failed_count,
                status="completed" if not self._cancel_requested else "cancelled",
            )

            # Build result
            if self._cancel_requested:
                return TaskResult(
                    success=False,
                    message="M3U refresh cancelled",
                    error="CANCELLED",
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=len(accounts_to_refresh),
                    success_count=success_count,
                    failed_count=failed_count,
                    details={"refreshed": refreshed, "errors": errors},
                )

            if failed_count > 0:
                # ADR-011 (bd-ka7j9): a partial success still completed >=1
                # refresh — advance the watermark so auto-creation picks it up.
                # Decoupling means a single failed account no longer suppresses
                # auto-creation for the rest of the batch (the GH #473 coupling).
                #
                # EXCEPT a timeout (bead hjtln.12; a trade-off). A
                # timed-out account may still be importing, and advancing would
                # let the run-on-refresh pipeline fire against its half-imported
                # streams. An ERROR is a finished refresh and keeps ADR-011's
                # partial-success rule. The next run that completes advances it.
                if success_count > 0 and not timed_out:
                    _advance_refresh_watermark()
                elif success_count > 0:
                    logger.warning(
                        "[%s] Holding the refresh watermark: %s timed out and may "
                        "still be importing (ADR-011 partial success does not "
                        "apply to a timeout)",
                        self.task_id, ", ".join(timed_out),
                    )
                return TaskResult(
                    success=success_count > 0,
                    message=f"Refreshed {success_count} M3U accounts, {failed_count} failed",
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=len(accounts_to_refresh),
                    success_count=success_count,
                    failed_count=failed_count,
                    details={"refreshed": refreshed, "errors": errors},
                )

            # ADR-011 (bd-ka7j9): the hard chain to auto-creation is gone. A
            # successful refresh advances the refresh watermark; the
            # interval-scheduled ChannelPipelineTask reads it FRESH on its next
            # tick and decides for itself whether to auto-fire.
            _advance_refresh_watermark()

            return TaskResult(
                success=True,
                message=f"Successfully refreshed {success_count} M3U accounts",
                started_at=started_at,
                completed_at=datetime.utcnow(),
                total_items=len(accounts_to_refresh),
                success_count=success_count,
                failed_count=0,
                details={"refreshed": refreshed},
            )

        except Exception as e:
            logger.error("[%s] M3U refresh failed: %s", self.task_id, redact_exception(e))
            return TaskResult(
                success=False,
                message=f"M3U refresh failed: {stored_exception_text(e)}",
                error=stored_exception_text(e),
                started_at=started_at,
                completed_at=datetime.utcnow(),
            )

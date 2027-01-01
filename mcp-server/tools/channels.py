"""Channel management tools."""
import asyncio
import logging
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from _endpoint_contracts import ENDPOINTS
from ecm_client import LONG_TIMEOUT, get_ecm_client
from tools import _guardrails

logger = logging.getLogger(__name__)


async def _enumerate_auto_created(
    client, group_ids: list[int] | None
) -> dict[int, dict]:
    """Resolve the channels whose auto-created flags would be cleared.

    Pages ``GET /api/channels`` and keeps only ``auto_created`` channels,
    returning ``{channel_id: {"group_id", "name", "number"}}``. When
    ``group_ids`` is given, filters each page to those groups; otherwise
    enumerates every group (all_groups). Used to compute the W2 confirm token
    over the *server-resolved* target set so a drift since the preview is
    detected. The name and number ride along from the same pages so the
    preview can name channels without any extra call; ids stay internal.
    """
    targets = set(group_ids) if group_ids else None

    def _is_target(ch: dict) -> bool:
        if not ch.get("auto_created"):
            return False
        if targets is None:
            return True
        return ch.get("channel_group_id") in targets

    found: dict[int, dict] = {}
    page = 1
    while True:
        result = await client.call_endpoint(
            ENDPOINTS["channels_list"],
            query={"page": page, "page_size": 500},
        )
        if isinstance(result, dict):
            batch = result.get("results", result.get("channels", []))
            has_next = bool(result.get("next"))
        else:
            batch = result or []
            has_next = False
        if not batch:
            break
        for c in batch:
            if _is_target(c) and c.get("id") is not None:
                found[c["id"]] = {
                    "group_id": c.get("channel_group_id"),
                    "name": c.get("name"),
                    "number": c.get("channel_number"),
                }
        if not has_next:
            break
        page += 1
    return found


async def _enumerate_auto_created_ids(client, group_ids: list[int] | None) -> list[int]:
    """Sorted channel IDs from :func:`_enumerate_auto_created`."""
    return sorted(await _enumerate_auto_created(client, group_ids))


def _channel_names_preview(channels: list[dict], limit: int) -> str:
    """``#101 ESPN, #201 CNN (+N more)``: channels by number and name, no ids.

    ``channels`` holds dicts with ``name`` and ``number`` keys. They are
    ordered by channel number (unnumbered last), then name. A channel with no
    usable name is counted, not shown, in a trailing
    ``N channel(s) whose name couldn't be looked up`` item. ``limit`` bounds
    the named entries.
    """
    named, unnamed = [], 0
    for ch in channels:
        name = ch.get("name")
        if not isinstance(name, str) or not name:
            unnamed += 1
            continue
        num = ch.get("number")
        if isinstance(num, bool) or not isinstance(num, (int, float)):
            num = None
        elif float(num).is_integer():
            num = int(num)
        label = name if num is None else f"#{num} {name}"
        named.append((num is None, num if num is not None else 0, name, label))
    named.sort(key=lambda t: t[:3])
    labels = [t[3] for t in named]
    extra = len(labels) - limit
    parts = [", ".join(labels[:limit]) + (f" (+{extra} more)" if extra > 0 else "")] if labels else []
    if unnamed:
        word = "channel whose name" if unnamed == 1 else "channels whose names"
        parts.append(f"{unnamed} {word} couldn't be looked up")
    return ", ".join(parts)


async def _group_names_preview(client, group_ids: list[int], limit: int = 50) -> str:
    """``Sports, News`` for a clear_auto_created preview; never prints an id.

    Names come from ONE ``GET /api/channel-groups`` call (a bare list of group
    objects), never a per-group lookup. That list excludes hidden groups, and
    any entry without an int ``id`` and str ``name`` is ignored, so a group can
    go unnamed. Unnamed groups, and every group when the lookup itself fails,
    are counted in a trailing ``N group(s) whose name(s) couldn't be looked up``
    item rather than shown by id. A failed lookup never fails the preview
    (0m06f.8.4).
    """
    names: dict[int, str] = {}
    try:
        groups = await client.call_endpoint(ENDPOINTS["groups_list"])
        if isinstance(groups, list):
            for g in groups:
                if (
                    isinstance(g, dict)
                    and isinstance(g.get("id"), int)
                    and isinstance(g.get("name"), str)
                    and g["name"]
                ):
                    names[g["id"]] = g["name"]
    except Exception as e:  # name lookup is advisory; the preview must render
        logger.warning("[MCP] clear_auto_created group name lookup failed: %s", e)

    labels = [names[gid] for gid in group_ids if gid in names]
    unnamed = len(group_ids) - len(labels)
    extra = len(labels) - limit
    parts = [", ".join(labels[:limit]) + (f" (+{extra} more)" if extra > 0 else "")] if labels else []
    if unnamed:
        word = "group whose name" if unnamed == 1 else "groups whose names"
        parts.append(f"{unnamed} {word} couldn't be looked up")
    return ", ".join(parts)


def _clear_result_summary(result, scope: str) -> str:
    """Summarize the clear-auto-created route's response, failures included.

    The route (backend/routers/channels.py ``clear_auto_created_flag``)
    returns ``updated_count`` and ``failed_channels``: one object per channel
    whose update failed, carrying ``id``, ``name``, ``channel_number``,
    ``channel_group_id`` and a sanitized ``error``. Those channels keep their
    auto-created flag, so any failure makes the summary a partial result.
    Failed channels are listed by number and name; ids are not printed.
    """
    if not isinstance(result, dict):
        return (
            "The clear request was sent, but the backend response was not "
            f"recognized ({type(result).__name__}), so the outcome is unknown. "
            "Check the channels' auto_created flags. No channels were deleted."
        )
    updated = result.get("deleted", result.get("updated_count", result.get("count", 0)))
    cleared = f"Cleared auto-created flags from {updated} channel(s) {scope}."
    failed = result.get("failed_channels")
    failed = [f for f in failed if isinstance(f, dict)] if isinstance(failed, list) else []
    if not failed:
        return f"{cleared} No channels were deleted."
    listing = _channel_names_preview(
        [{"name": f.get("name"), "number": f.get("channel_number")} for f in failed], 20
    )
    first_error = next((f["error"] for f in failed if isinstance(f.get("error"), str)), None)
    error_note = f" First error: {first_error}" if first_error else ""
    if error_note and not error_note.endswith("."):
        error_note += "."
    return (
        f"Partially cleared: not every flag was cleared. {cleared} "
        f"{len(failed)} channel(s) failed and still carry auto-created flags: "
        f"{listing}.{error_note} "
        "No channels were deleted."
    )


def _ungrouped_note(ungrouped: list[dict]) -> str:
    """Names the auto-created channels a group-scoped route cannot reach."""
    if not ungrouped:
        return ""
    return (
        f" {len(ungrouped)} auto-created channel(s) with no group "
        f"({_channel_names_preview(ungrouped, 10)}) cannot be cleared by group "
        "and will be left unchanged."
    )


async def _clear_auto_created_all_groups(client, confirm_token: str | None) -> str:
    """``clear_auto_created(all_groups=True)``: resolve explicit groups, then clear.

    The backend route requires a non-empty ``group_ids`` list (omitted is 422,
    empty is 400), and that explicit-scope contract is kept on purpose: the
    backend is never given an "everything" form (0m06f.8.4). Instead the tool
    resolves every auto-created channel, derives the groups holding them, and
    sends exactly those group ids.

    The confirm token is bound to the resolved channel ids, the set whose
    flags change. The group ids sent on confirm are derived from the same
    enumeration that verified the token, so they are exactly the groups of
    the confirmed channels. Clearing those groups touches only auto-created
    channels in them, and every such channel is in the confirmed set.

    Auto-created channels with no group cannot be addressed through a
    group-scoped route; they are excluded from the target set and reported
    by name. Ids stay internal: the preview text names groups and channels.
    """
    resolved = await _enumerate_auto_created(client, None)
    target_ids = sorted(cid for cid, info in resolved.items() if info["group_id"] is not None)
    ungrouped = [info for info in resolved.values() if info["group_id"] is None]
    target_groups = sorted({resolved[cid]["group_id"] for cid in target_ids})
    ungrouped_note = _ungrouped_note(ungrouped)

    if not target_ids:
        return (
            "No auto-created channels found in any channel group; nothing to clear. "
            f"No changes were made.{ungrouped_note}"
        )

    if not _guardrails.token_matches(confirm_token, target_ids):
        token = _guardrails.derive_token(target_ids)
        stale = (
            " (the token you supplied did not match: it is invalid, expired, "
            "already used, or the target set changed)"
        ) if confirm_token else ""
        group_names = await _group_names_preview(client, target_groups)
        channel_names = _channel_names_preview([resolved[cid] for cid in target_ids], 10) or "none"
        return (
            f"Preview: clear auto-created flags from {len(target_ids)} channel(s) "
            f"across all groups, resolved to {len(target_groups)} group(s) "
            f"({group_names}). Channels: {channel_names}. "
            f"No channels will be deleted.{ungrouped_note} "
            f"Re-invoke with all_groups=True and confirm_token='{token}' "
            f"to clear flags{stale}."
        )

    result = await client.call_endpoint(
        ENDPOINTS["channels_clear_auto_created"],
        body={"group_ids": target_groups},
    )
    n = len(target_groups)
    group_word = "group" if n == 1 else "groups"
    return _clear_result_summary(result, f"across all groups ({n} {group_word})")

# bd-ggxks: bulk-commit moved to a 202+poll contract. validateOnly stays
# synchronous (200 with the BulkCommitResponse body); every other call now
# returns 202 + {job_id, status: "running"} and the client must poll
# GET /api/channels/bulk-commit/{job_id} until terminal.
_BULK_COMMIT_POLL_INTERVAL_S = 1.0
_BULK_COMMIT_POLL_MAX_WAIT_S = 1800.0  # 30 min — matches backend job TTL


async def _bulk_commit_with_wait(client, payload: dict) -> dict:
    """POST /api/channels/bulk-commit and unwrap the 202+poll envelope (bd-ggxks).

    Returns a BulkCommitResponse-shaped dict for both the sync (validateOnly)
    and async paths so callers can stay agnostic. Raises on poll timeout or
    backend-reported failure.
    """
    # Bead ppx8o: a commit touching 50 or more channels first waits (up to
    # 240 s) for a Dispatcharr backup, so the POST gets the long timeout; the
    # default 30 s would give up on a request whose commit then runs anyway.
    response = await client.call_endpoint(
        ENDPOINTS["channels_bulk_commit"], body=payload, timeout=LONG_TIMEOUT,
    )
    if not isinstance(response, dict) or response.get("status") != "running":
        return response if isinstance(response, dict) else {}

    job_id = response.get("job_id")
    if not job_id:
        raise RuntimeError("Bulk commit returned 202 without a job_id")

    deadline = asyncio.get_event_loop().time() + _BULK_COMMIT_POLL_MAX_WAIT_S
    while asyncio.get_event_loop().time() < deadline:
        status = await client.get(f"/api/channels/bulk-commit/{job_id}")  # contract-exempt: status-poll for bd-ggxks
        if not isinstance(status, dict):
            raise RuntimeError(f"Bulk commit poll returned non-dict: {type(status).__name__}")
        if status.get("status") == "completed":
            return status.get("result") or {}
        if status.get("status") == "failed":
            raise RuntimeError(
                f"Bulk commit failed: {status.get('error', 'unknown error')}"
            )
        await asyncio.sleep(_BULK_COMMIT_POLL_INTERVAL_S)
    raise TimeoutError(
        f"Bulk commit {job_id} did not terminate within {_BULK_COMMIT_POLL_MAX_WAIT_S}s"
    )


def _fmt_channel_number(value) -> str:
    """Render a channel number without a spurious ``.0`` float suffix.

    Dispatcharr stores channel numbers as floats, so the proxied API returns
    e.g. ``10440.0``. Whole numbers should display as integers (``10440``);
    genuine fractional numbers (``10440.5``) are preserved. Non-numeric or
    missing values fall through to their string form (e.g. ``"?"`` / ``"N/A"``).
    """
    if isinstance(value, bool):  # bool is an int subclass — never a channel number
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    return str(value)


class ExpectedChannelNumber(BaseModel):
    """The number the agent last read for a channel, ``null`` for none.

    A wrapper rather than a bare number so that ``null`` can mean "I read it
    and it had no number" while omitting the argument still means "no claim".
    It is sent as the backend's ``expectedNumber`` in this exact shape.
    """

    model_config = ConfigDict(extra="forbid")
    number: Annotated[float, Field(strict=True, allow_inf_nan=False)] | None


def missing_number_baseline(arguments: dict) -> str | None:
    """The refusal for an update_channel call that renumbers without a valid baseline.

    Shared with the safety wrapper, which must refuse before it issues a
    confirmation token for a call that could never be confirmed, and which sees
    the raw arguments, so a malformed ``expected_number`` is validated here too.
    """
    if arguments.get("channel_number") is None:
        return None
    expected = arguments.get("expected_number")
    if isinstance(expected, ExpectedChannelNumber):
        return None
    if expected is not None:
        try:
            ExpectedChannelNumber.model_validate(expected)
            return None
        except ValidationError:
            pass
    return (
        f"Channel {arguments.get('channel_id')} was not updated: changing channel_number "
        "needs expected_number, the number you last read for this channel "
        '(get_channel or list_channels), as {"number": n} or {"number": null} '
        "for no number, with no other keys. Nothing was sent."
    )


def register(mcp: FastMCP):
    @mcp.tool()
    async def list_channels(
        group_id: int | None = None,
        search: str | None = None,
        max_streams: int | None = None,
        min_streams: int | None = None,
        limit: int = 50,
        compact: bool = False,
    ) -> str:
        """List all channels, optionally filtered by group, search, or stream count.

        Args:
            group_id: Filter by channel group ID
            search: Search channels by name
            max_streams: Only show channels with at most this many streams (e.g., 0 for empty channels)
            min_streams: Only show channels with at least this many streams
            limit: Maximum results to return (default 50)
            compact: If True, output pipe-delimited format optimized for agent consumption (ignores limit, shows all)

        Channels hidden in Dispatcharr (left out of its M3U, EPG, HDHR and XC
        output) are listed too and marked "[hidden in Dispatcharr]"; in compact
        output the hidden column reads "yes".
        """
        try:
            client = get_ecm_client()
            filtering_by_streams = max_streams is not None or min_streams is not None

            # When filtering by stream count or compact mode, fetch all pages
            if filtering_by_streams or compact:
                all_channels = []
                page = 1
                while True:
                    result = await client.call_endpoint(
                        ENDPOINTS["channels_list"],
                        query={"channel_group": group_id, "search": search,
                               "page": page, "page_size": 500},
                    )
                    if isinstance(result, dict):
                        batch = result.get("results", result.get("channels", []))
                    else:
                        batch = result
                    if not batch:
                        break
                    all_channels.extend(batch)
                    # Stop if no next page
                    if isinstance(result, dict) and not result.get("next"):
                        break
                    page += 1

                # Apply stream count filters
                filtered = all_channels
                if min_streams is not None:
                    filtered = [c for c in filtered if len(c.get("streams", [])) >= min_streams]
                if max_streams is not None:
                    filtered = [c for c in filtered if len(c.get("streams", [])) <= max_streams]

                channels = filtered
                total = len(channels)
            else:
                result = await client.call_endpoint(
                    ENDPOINTS["channels_list"],
                    query={"channel_group": group_id, "search": search, "page_size": limit},
                )
                if isinstance(result, dict):
                    channels = result.get("results", result.get("channels", []))
                    total = result.get("count", len(channels))
                else:
                    channels = result
                    total = len(channels)

            if not channels:
                filter_desc = ""
                if max_streams is not None:
                    filter_desc += f" with at most {max_streams} streams"
                if min_streams is not None:
                    filter_desc += f" with at least {min_streams} streams"
                return f"No channels found{filter_desc}."

            if compact:
                # bead 7kawe: "hidden" is "yes" for a channel hidden in
                # Dispatcharr (left out of its M3U/EPG/HDHR/XC output).
                lines = ["number|id|name|streams|hidden"]
                for c in channels:
                    num = _fmt_channel_number(c.get("channel_number", "?"))
                    cid = c.get("id", "?")
                    name = c.get("name", "Unknown")
                    stream_count = len(c.get("streams", []))
                    hidden = "yes" if c.get("hidden_from_output") is True else ""
                    lines.append(f"{num}|{cid}|{name}|{stream_count}|{hidden}")
                return "\n".join(lines)

            shown = channels[:limit]
            lines = [f"Found {total} channels (showing {len(shown)}):"]
            for c in shown:
                num = _fmt_channel_number(c.get("channel_number", "?"))
                name = c.get("name", "Unknown")
                cid = c.get("id", "?")
                stream_count = len(c.get("streams", []))
                # bd-0emgo.6: lead with both identifiers, explicitly labelled,
                # so callers don't mistake the channel #number for the API id
                # (mutate/lookup tools need id=<cid>, not the channel number).
                hidden = (
                    " [hidden in Dispatcharr]"
                    if c.get("hidden_from_output") is True else ""
                )
                lines.append(f"  #{num} (id={cid}): {name} — {stream_count} streams{hidden}")

            if total > len(shown):
                lines.append(f"  ... and {total - len(shown)} more")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] list_channels failed: %s", e)
            return f"Error listing channels: {e}"

    @mcp.tool()
    async def get_channel(channel_id: int) -> str:
        """Get detailed information about a specific channel.

        Args:
            channel_id: The channel ID to look up
        """
        try:
            client = get_ecm_client()
            c = await client.call_endpoint(ENDPOINTS["channels_get"], path_args={"channel_id": channel_id})

            stream_ids = c.get("streams", [])
            lines = [
                f"Channel: {c.get('name', 'Unknown')}",
                f"  ID: {c.get('id')}",
                f"  Number: {_fmt_channel_number(c.get('channel_number', 'N/A'))}",
                f"  Group ID: {c.get('channel_group_id', 'None')}",
                f"  EPG TVG ID: {c.get('tvg_id', 'None')}",
                f"  Logo: {'Yes' if c.get('logo_id') else 'No'}",
                f"  Streams: {len(stream_ids)} (IDs: {stream_ids[:10]}{'...' if len(stream_ids) > 10 else ''})",
                f"  Auto-created: {c.get('auto_created', False)}",
            ]
            # bead 7kawe: absent on a Dispatcharr older than 0.25.
            if "hidden_from_output" in c:
                lines.append(
                    "  Hidden in Dispatcharr: "
                    f"{'Yes (left out of M3U, EPG, HDHR and XC output)' if c.get('hidden_from_output') is True else 'No'}"
                )

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] get_channel failed: %s", e)
            return f"Error getting channel {channel_id}: {e}"

    @mcp.tool()
    async def create_channel(
        name: str,
        channel_number: int | None = None,
        group_id: int | None = None,
        logo_id: int | None = None,
        tvg_id: str | None = None,
        normalize: bool = False,
    ) -> str:
        """Create a new channel.

        Args:
            name: Channel name
            channel_number: Optional channel number
            group_id: Optional channel group ID to assign the channel to
            logo_id: Optional logo ID (see list_logos / create_logo) to assign
            tvg_id: Optional EPG tvg_id to assign directly (see also link_channel_epg)
            normalize: If True, apply enabled normalization rules to ``name``
                before creating the channel (backend default False — the
                channel is created with the name AS GIVEN, no normalization).
        """
        try:
            client = get_ecm_client()
            payload = {"name": name, "normalize": normalize}
            if channel_number is not None:
                payload["channel_number"] = channel_number
            if group_id is not None:
                # Backend POST /api/channels expects ``channel_group_id``;
                # a bare ``group_id`` is silently dropped (bd-7q9l3 / GH #221).
                payload["channel_group_id"] = group_id
            if logo_id is not None:
                payload["logo_id"] = logo_id
            if tvg_id is not None:
                payload["tvg_id"] = tvg_id

            result = await client.call_endpoint(ENDPOINTS["channels_create"], body=payload)
            # Report the resulting object (not the request) so the caller can
            # see what actually got created.
            cid = result.get("id", "?")
            rname = result.get("name", name)
            rnum = _fmt_channel_number(result.get("channel_number", "?"))
            rgrp = result.get("channel_group_id")
            grp_info = f", group_id={rgrp}" if rgrp is not None else ""
            lines = [f"Channel created: #{rnum}: {rname} (id={cid}{grp_info})"]
            # The backend reports whether the normalization we asked for
            # actually ran (bead enhancedchannelmanager-e9e5o). Without this
            # line a failed run is indistinguishable from ``normalize=False``:
            # the channel exists, the call returned 200, and the name is raw.
            norm = result.get("normalization") or {}
            if norm.get("requested") and not norm.get("applied"):
                lines.append(
                    "WARNING: normalization was requested but did NOT run "
                    f"({norm.get('error', 'unknown error')}). The channel was "
                    f"created with the name as given: '{norm.get('nameApplied', rname)}'."
                )
            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] create_channel failed: %s", e)
            return f"Error creating channel: {e}"

    @mcp.tool()
    async def update_channel(
        channel_id: int,
        name: str | None = None,
        channel_number: int | None = None,
        group_id: int | None = None,
        tvg_id: str | None = None,
        logo_id: int | None = None,
        streams: list[int] | None = None,
        expected_number: ExpectedChannelNumber | None = None,
        confirm: bool = False,
        plan_current_channel: dict | None = None,
        is_radio: bool | None = None,
    ) -> str:
        """Update an existing channel.

        A NUMBER CHANGE NEEDS ITS BASELINE. Before setting ``channel_number``,
        call get_channel or list_channels and pass the number you saw as
        ``expected_number={"number": <that number>}`` (``{"number": null}`` for
        a channel you saw with no number). ECM refuses the update, writing
        nothing, if the channel is no longer on that number: somebody else
        changed it after your read. Read it again and decide before retrying.
        Do not fetch the number only to fill ``expected_number``; it protects
        the number you based your change on. Edits that leave
        ``channel_number`` alone need no baseline.

        CONFIRM GATING (bd-onazy): renaming or moving the GROUP of a MANUAL
        channel (``auto_created=False``) is a two-call operation — the first call
        (``confirm=False``, the default) returns a preview naming the channel and
        the change, and mutates nothing; re-invoke with ``confirm=True`` to apply.
        Cheap edits (changing ``channel_number``, or any edit to an auto-created
        channel) apply immediately with no confirmation. This protects manual
        channels from accidental AI-driven renames/regroupings.

        Args:
            channel_id: The channel ID to update
            name: New channel name
            channel_number: New channel number
            group_id: New channel group ID
            tvg_id: New EPG tvg_id (pass "" to clear)
            logo_id: New logo ID (see list_logos / create_logo; pass a falsy
                     value's absence — omit the arg — to leave unchanged)
            streams: REPLACE (not append/merge) the channel's full stream list
                     with this exact set of stream IDs, in this order. This is
                     NOT a safe way to add/remove a few streams — any current
                     stream you omit is DETACHED. Prefer
                     bulk_add_streams_to_channel / remove_stream_from_channel
                     for incremental changes, or reorder_streams (which
                     validates the list is a permutation of the current
                     streams) for pure reordering. Use this only when you
                     intend to set the complete stream membership at once.
            expected_number: Required with ``channel_number``: the number you
                     last read for this channel, as ``{"number": n}`` or
                     ``{"number": null}``. Ignored without ``channel_number``.
            confirm: Set True to apply a gated rename/group-change on a manual
                     channel (see CONFIRM GATING above).
            is_radio: True marks the channel as radio (Dispatcharr writes
                     radio="true" for it in its M3U output), False as not radio.
                     Needs Dispatcharr 0.32+; ECM refuses it with the reason on
                     an older one. On a channel Dispatcharr auto-created, ECM
                     sets the channel override so an M3U refresh keeps it.
                     Read the result from effective_is_radio (get_channel).
        """
        refusal = missing_number_baseline({
            "channel_id": channel_id,
            "channel_number": channel_number,
            "expected_number": expected_number,
        })
        if refusal:
            return refusal
        try:
            client = get_ecm_client()
            payload = {}
            if name is not None:
                payload["name"] = name
            if channel_number is not None:
                payload["channel_number"] = channel_number
                payload["expectedNumber"] = {"number": expected_number.number}
            if group_id is not None:
                # Backend PATCH /api/channels/{id} forwards keys straight to
                # Dispatcharr, whose channel field is ``channel_group_id``;
                # a bare ``group_id`` is silently dropped (bd-7q9l3 / GH #221).
                payload["channel_group_id"] = group_id
            if tvg_id is not None:
                payload["tvg_id"] = tvg_id
            if logo_id is not None:
                payload["logo_id"] = logo_id
            if streams is not None:
                payload["streams"] = streams
            if is_radio is not None:
                payload["is_radio"] = is_radio

            if not payload:
                return "No changes specified."

            if plan_current_channel is not None:
                fresh = await client.call_endpoint(
                    ENDPOINTS["channels_get"], path_args={"channel_id": channel_id}
                )
                if fresh != plan_current_channel:
                    return (
                        f"Backend target drift detected for channel {channel_id}; "
                        "request a new mutation-free preview."
                    )

            # --- bd-onazy confirm gate ---------------------------------------
            # Only a rename or group-change is "high blast radius"; a bare
            # channel_number edit is cheap and never gated.
            wants_rename_or_regroup = name is not None or group_id is not None
            if wants_rename_or_regroup and not confirm:
                current = await client.call_endpoint(
                    ENDPOINTS["channels_get"], path_args={"channel_id": channel_id}
                )
                if isinstance(current, dict) and current.get("auto_created") is False:
                    cur_name = current.get("name", "?")
                    cur_grp = current.get("channel_group_id")
                    changes = []
                    if name is not None:
                        changes.append(f"name '{cur_name}' → '{name}'")
                    if group_id is not None:
                        changes.append(f"group {cur_grp} → {group_id}")
                    return (
                        f"Channel {channel_id} '{cur_name}' is a MANUAL "
                        f"(non-auto-created) channel. This would change: "
                        f"{'; '.join(changes)}. "
                        f"Re-invoke with confirm=True to apply."
                    )
                # Auto-created channel (or state unavailable): not gated.

            result = await client.call_endpoint(
                ENDPOINTS["channels_update"], path_args={"channel_id": channel_id}, body=payload,
            )
            # Report the *resulting* state from the response, not the request —
            # so a 200-with-no-effect can't fool the caller (the #221 failure mode).
            if isinstance(result, dict):
                rname = result.get("name", "?")
                rnum = _fmt_channel_number(result.get("channel_number", "?"))
                rgrp = result.get("channel_group_id")
                text = f"Channel {channel_id} updated: name='{rname}', channel_number={rnum}, group_id={rgrp}"
                if is_radio is not None:
                    radio = result.get("effective_is_radio", result.get("is_radio"))
                    text += f", radio={radio}"
                return text
            return f"Channel {channel_id} updated."
        except Exception as e:
            logger.error("[MCP] update_channel failed: %s", e)
            message = str(e)
            if "HTTP 409" in message and is_radio is not None and channel_number is None:
                return (
                    f"Channel {channel_id} was not updated: ECM refused the radio flag. "
                    f"Nothing was changed. Detail: {message}"
                )
            if "HTTP 409" in message:
                return (
                    f"Channel {channel_id} was not updated: it is no longer on the number "
                    "in expected_number, so somebody else changed it after your read. "
                    f"Re-read the channel and decide before retrying. Detail: {message}"
                )
            return f"Error updating channel {channel_id}: {e}"

    @mcp.tool()
    async def delete_channel(channel_id: int, confirm: bool = False) -> str:
        """Delete a channel.

        CONFIRM GATING (bd-onazy): this is a two-call operation. The first call
        (``confirm=False``, the default) fetches the channel and returns a
        preview naming it (number, name, group, stream count) WITHOUT deleting
        anything. Re-invoke with ``confirm=True`` to actually delete.

        Args:
            channel_id: The channel ID to delete
            confirm: Set True on the second call to perform the deletion.
        """
        try:
            client = get_ecm_client()
            if not confirm:
                c = await client.call_endpoint(
                    ENDPOINTS["channels_get"], path_args={"channel_id": channel_id}
                )
                name = c.get("name", "?") if isinstance(c, dict) else "?"
                num = _fmt_channel_number(c.get("channel_number", "?")) if isinstance(c, dict) else "?"
                grp = c.get("channel_group_id") if isinstance(c, dict) else None
                nstreams = len(c.get("streams", []) or []) if isinstance(c, dict) else 0
                return (
                    f"Channel {channel_id} #{num} '{name}', group {grp}, "
                    f"{nstreams} streams — re-invoke with confirm=True to delete."
                )
            await client.call_endpoint(ENDPOINTS["channels_delete"], path_args={"channel_id": channel_id})
            return f"Channel {channel_id} deleted."
        except Exception as e:
            logger.error("[MCP] delete_channel failed: %s", e)
            return f"Error deleting channel {channel_id}: {e}"

    @mcp.tool()
    async def bulk_delete_channels(
        channel_ids: list[int], confirm_token: str | None = None
    ) -> str:
        """Delete multiple channels at once.

        CONFIRM-TOKEN GATING (bd-onazy / bd-p8fx9): this is a two-call operation.
        The first call (no ``confirm_token``) returns a preview — the count, the
        first ~10 ids, and a ``confirm_token`` derived from the exact id set —
        and deletes NOTHING. To execute, re-invoke with that token echoed back as
        ``confirm_token``. The token is recomputed from the supplied ids; if the
        set changed (a stale or wrong token) the call is REFUSED and a fresh
        token is returned, closing the time-of-check/time-of-use gap.

        BATCH CAPS (bd-p8fx9): the token is forced once the batch reaches the
        soft cap (default 25), and the call is REFUSED outright once it reaches
        the hard cap (default 500) — split the batch instead. Both caps are
        settings-overridable.

        Args:
            channel_ids: List of channel IDs to delete
            confirm_token: Echo back the token from the preview to execute.
        """
        try:
            client = get_ecm_client()
            target_ids = sorted(set(channel_ids))
            count = len(target_ids)

            # --- W4 caps (settings-driven) -----------------------------------
            settings = await _guardrails.get_caps_settings(client)
            soft_cap, hard_cap = _guardrails.bulk_delete_caps(settings)
            decision = _guardrails.evaluate_batch(
                count, soft_cap=soft_cap, hard_cap=hard_cap, unit="channels"
            )
            if decision.action == "refuse":
                return decision.message

            # --- W2 token gate -----------------------------------------------
            # Force the token when above the soft cap, OR always (Tier B) — the
            # preview names the set and is required before any deletion.
            if not _guardrails.token_matches(confirm_token, target_ids):
                token = _guardrails.derive_token(target_ids)
                preview = target_ids[:10]
                more = f" (+{count - 10} more)" if count > 10 else ""
                cap_note = ""
                if decision.action == "confirm" and count >= soft_cap > 0:
                    cap_note = (
                        f" This batch ({count}) is at/over the soft cap "
                        f"({soft_cap}), so confirmation is required."
                    )
                stale = (
                    " (the token you supplied did not match — the target set may "
                    "have changed since the preview)"
                ) if confirm_token else ""
                return (
                    f"About to delete {count} channels: {preview}{more}.{cap_note}"
                    f" Re-invoke with confirm_token='{token}' to delete{stale}."
                )

            # One correlation id for the whole bulk loop (W3, vp1rx): every
            # looped single-channel DELETE carries the same X-ECM-Batch-Id, so
            # the backend tags all N journal rows with one batch_id and an
            # operator can list/recover the whole bulk op via
            # get_journal(batch_id=...).
            import uuid

            batch_id = uuid.uuid4().hex[:16]
            batch_headers = {"X-ECM-Batch-Id": batch_id}

            deleted = 0
            errors = 0
            error_details = []
            for cid in channel_ids:
                try:
                    await client.call_endpoint(
                        ENDPOINTS["channels_delete"],
                        path_args={"channel_id": cid},
                        headers=batch_headers,
                    )
                    deleted += 1
                except Exception as e:
                    errors += 1
                    if errors <= 3:
                        error_details.append(f"  Channel {cid}: {e}")

            lines = [f"Bulk delete complete: {deleted} deleted, {errors} errors out of {len(channel_ids)} requested."]
            if error_details:
                lines.append("First errors:")
                lines.extend(error_details)
            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] bulk_delete_channels failed: %s", e)
            return f"Error in bulk delete: {e}"

    @mcp.tool()
    async def add_stream_to_channel(channel_id: int, stream_id: int) -> str:
        """Add a stream to a channel.

        Args:
            channel_id: The channel to add the stream to
            stream_id: The stream ID to add
        """
        try:
            client = get_ecm_client()
            await client.call_endpoint(
                ENDPOINTS["channels_add_stream"],
                path_args={"channel_id": channel_id},
                body={"stream_id": stream_id},
            )
            return f"Stream {stream_id} added to channel {channel_id}."
        except Exception as e:
            logger.error("[MCP] add_stream_to_channel failed: %s", e)
            return f"Error adding stream {stream_id} to channel {channel_id}: {e}"

    @mcp.tool()
    async def add_stream(
        stream_name: str,
        group_id: int,
        dedup_action: str = "prompt",
    ) -> str:
        """Create a channel from a stream name and assign it to a group, with deduplication control.

        The ``dedup_action`` parameter governs how a potential duplicate channel
        (identified by the BD-A matcher) is handled before the new channel is
        created.  Three modes are supported (ADR-008 §D7):

        * ``prompt`` (default) — async-queue the merge candidate via
          ``POST /api/channel-merges`` and return its ``merge_id`` so you (the
          AI agent) can call ``accept_channel_merge(merge_id)`` to confirm the
          merge or ``dismiss_channel_merge(merge_id)`` to reject it.  This is
          the operator modal's "prompt" at MCP scale: the decision is deferred
          to you via a real pending-merges row, fully audited
          (``trigger_context='mcp_tool'``).  If no candidate is found, proceed
          with normal channel creation.
        * ``force_new`` — skip dedup entirely; always create a new channel
          regardless of any existing match.
        * ``merge_if_found`` — async-queue the candidate, then auto-accept it
          **only on an exact normalized-name match** (the enqueue response's
          ``confidence`` is ``1.0``).  An exact match is the only signal strong
          enough to merge without confirmation; any fuzzy candidate
          (``confidence < 1.0``), even one above the operator's auto-merge
          threshold, falls back to ``prompt`` semantics — the row stays queued
          and the ``merge_id`` is returned for you to ``accept_channel_merge`` /
          ``dismiss_channel_merge`` so the merge target is confirmed before the
          stream is attached (lq38l.7: a 90% token-set over-match auto-merged
          'US: ESPN 2' into 'US: ESPN U').  If no candidate is found, proceed
          with normal channel creation.

        In all cases where channel creation proceeds, the tool creates a new
        channel with the stream name as the channel name, assigns it to
        ``group_id``, finds the stream by name, and attaches it to the new
        channel.

        Args:
            stream_name: The stream name to use as the channel name and to
                search for in the stream list.
            group_id: Channel group ID to assign the new channel to.
            dedup_action: One of ``'prompt'``, ``'force_new'``, or
                ``'merge_if_found'`` (default ``'prompt'``).
        """
        _VALID_DEDUP_ACTIONS = {"prompt", "force_new", "merge_if_found"}
        if dedup_action not in _VALID_DEDUP_ACTIONS:
            return (
                f"Invalid dedup_action '{dedup_action}'. "
                f"Must be one of: {', '.join(sorted(_VALID_DEDUP_ACTIONS))}"
            )

        try:
            client = get_ecm_client()

            # ------------------------------------------------------------------
            # Dedup branch: skip enqueue when force_new requested. For prompt /
            # merge_if_found, POST /api/channel-merges async-queues the merge
            # candidate (creating a pending_merges row with
            # trigger_context='mcp_tool') and returns the merge_id so the agent
            # can call back via accept_channel_merge / dismiss_channel_merge
            # (ADR-008 §D7).
            # ------------------------------------------------------------------
            if dedup_action != "force_new":
                enqueue_resp = None
                try:
                    enqueue_resp = await client.call_endpoint(
                        ENDPOINTS["channel_merges_enqueue"],
                        body={"stream_name": stream_name, "group_id": group_id},
                    )
                except Exception as enq_err:
                    # An enqueue failure must not silently drop the request —
                    # surface a structured error so the agent can decide
                    # (retry, or force_new). Per §D7 the dedup tools return a
                    # {error:{code,message}} envelope; mirror that here.
                    logger.warning("[MCP] add_stream enqueue failed: %s", enq_err)
                    return (
                        "action=error — could not queue a dedup decision for "
                        f"'{stream_name}': {enq_err}. "
                        f"Retry, or call add_stream(stream_name='{stream_name}', "
                        f"group_id={group_id}, dedup_action='force_new') to "
                        "create a new channel without dedup."
                    )

                merge_id = enqueue_resp.get("merge_id") if isinstance(enqueue_resp, dict) else None

                if merge_id is not None:
                    candidate_channel_id = enqueue_resp.get("candidate_channel_id", "?")
                    candidate_channel_name = enqueue_resp.get("candidate_channel_name", "?")
                    confidence = enqueue_resp.get("confidence", 0.0)
                    # Auto-accept ONLY on an exact normalized-name match
                    # (confidence == 1.0). The matcher emits 1.0 exclusively
                    # for an exact match (dedup_matcher._normalize equality);
                    # any fuzzy candidate — even above the operator's
                    # meets_threshold — must be confirmed via accept/dismiss
                    # rather than auto-merged (lq38l.7).
                    is_exact_match = (confidence or 0.0) >= 1.0

                    if dedup_action == "merge_if_found" and is_exact_match:
                        # Auto-accept the queued merge — accept_channel_merge
                        # applies the Dispatcharr-side merge and resolves the
                        # row, with the full §D6 audit trail.
                        try:
                            accept_resp = await client.call_endpoint(
                                ENDPOINTS["channel_merges_accept"],
                                path_args={"merge_id": merge_id},
                            )
                        except Exception as acc_err:
                            logger.warning("[MCP] add_stream merge_if_found accept failed: %s", acc_err)
                            return (
                                f"merge_if_found: candidate '{candidate_channel_name}' "
                                f"(id={candidate_channel_id}, confidence={confidence:.0%}) "
                                f"was queued as merge_id={merge_id} but auto-accept "
                                f"failed: {acc_err}. Call accept_channel_merge({merge_id}) "
                                f"to retry, or dismiss_channel_merge({merge_id}) to reject."
                            )
                        merged_into = (
                            accept_resp.get("merged_into_channel_id", candidate_channel_id)
                            if isinstance(accept_resp, dict) else candidate_channel_id
                        )
                        return (
                            f"merge_if_found: stream '{stream_name}' merged into "
                            f"existing channel '{candidate_channel_name}' "
                            f"(id={merged_into}, confidence={confidence:.0%}) "
                            f"via merge_id={merge_id}."
                        )

                    # prompt, OR merge_if_found non-exact fallback: the row is
                    # queued; hand the merge_id to the agent to accept/dismiss.
                    fallback_note = (
                        " (not an exact name match — falling back to prompt "
                        "semantics for operator confirmation)"
                        if dedup_action == "merge_if_found"
                        else ""
                    )
                    return (
                        f"action=pending_merge{fallback_note} — candidate channel "
                        f"queued for '{stream_name}':\n"
                        f"  merge_id: {merge_id}\n"
                        f"  candidate_channel_id: {candidate_channel_id}\n"
                        f"  candidate_channel_name: {candidate_channel_name}\n"
                        f"  confidence: {confidence:.0%}\n"
                        f"Call accept_channel_merge({merge_id}) to confirm the merge "
                        f"(adds the stream to the existing channel), or "
                        f"dismiss_channel_merge({merge_id}) to reject the candidate. "
                        f"To create a new channel anyway, dismiss then call "
                        f"add_stream(stream_name='{stream_name}', group_id={group_id}, "
                        f"dedup_action='force_new')."
                    )

            # ------------------------------------------------------------------
            # No candidate (or force_new): create a new channel and add stream.
            # ------------------------------------------------------------------
            created = await client.call_endpoint(
                ENDPOINTS["channels_create"],
                body={"name": stream_name, "channel_group_id": group_id},
            )
            channel_id = created.get("id")
            channel_name = created.get("name", stream_name)
            if channel_id is None:
                return f"Channel creation returned no id for '{stream_name}'."

            stream_id = await _resolve_stream_id(client, stream_name)
            if stream_id is None:
                return (
                    f"Channel '{channel_name}' created (id={channel_id}) but stream "
                    f"'{stream_name}' could not be found — assign a stream manually."
                )

            await client.call_endpoint(
                ENDPOINTS["channels_add_stream"],
                path_args={"channel_id": channel_id},
                body={"stream_id": stream_id},
            )
            action_word = "force_new: " if dedup_action == "force_new" else ""
            return (
                f"{action_word}Channel '{channel_name}' (id={channel_id}) created in "
                f"group {group_id} with stream '{stream_name}' (id={stream_id}) assigned."
            )

        except Exception as e:
            logger.error("[MCP] add_stream failed: %s", e)
            return f"Error in add_stream: {e}"

    async def _resolve_stream_id(client, stream_name: str) -> int | None:
        """Find the stream id for a given name via a name-search lookup.

        Prefers an exact (normalised, case-insensitive) name match among the
        search results before falling back to the first result.  This prevents
        the common footgun where a substring search returns a more popular
        near-duplicate first (e.g. search "US : ESPN" hits "US: ESPN FHD"
        before the exact "US : ESPN" entry — bd-1wq7z.6).

        Returns the id of the best-matching result or ``None`` when no results
        are found.  The caller decides how to handle ``None``.
        """
        try:
            result = await client.call_endpoint(
                ENDPOINTS["streams_list"],
                query={"search": stream_name, "page_size": 10},
            )
            streams = (
                result.get("results", result.get("streams", []))
                if isinstance(result, dict)
                else result
            )
            if not streams:
                return None

            # Prefer an exact (case-insensitive, whitespace-normalised) match.
            needle = " ".join(stream_name.casefold().split())
            for s in streams:
                candidate = " ".join(s.get("name", "").casefold().split())
                if candidate == needle:
                    return s.get("id")

            # No exact match — fall back to the first result (best-effort).
            return streams[0].get("id")
        except Exception as e:
            logger.warning("[MCP] _resolve_stream_id(%r) failed: %s", stream_name, e)
            return None

    @mcp.tool()
    async def bulk_add_streams_to_channel(channel_id: int, stream_ids: list[int]) -> str:
        """Add multiple streams to a channel in a single backend call.

        Uses POST /api/channels/{id}/add-streams, which fetches the channel
        once and PUTs once (one Dispatcharr roundtrip total) — not one HTTP
        request per stream — so batches of ~10 streams stay well under the
        tool-call budget even on slow hardware (bd-02xjj / GH #223).
        Streams already on the channel are skipped; order is preserved.

        Args:
            channel_id: The channel to add streams to
            stream_ids: List of stream IDs to add
        """
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(
                ENDPOINTS["channels_add_streams"],
                path_args={"channel_id": channel_id},
                body={"stream_ids": stream_ids},
                timeout=120.0,
            )
            added = result.get("added", []) if isinstance(result, dict) else []
            skipped = result.get("skipped", []) if isinstance(result, dict) else []
            total = result.get("total_streams") if isinstance(result, dict) else None
            lines = [f"Added {len(added)} stream(s) to channel {channel_id}"
                     + (f" ({len(skipped)} already present)" if skipped else "")
                     + (f"; channel now has {total} streams." if total is not None else ".")]
            if added:
                lines.append(f"  Added: {added[:20]}{'...' if len(added) > 20 else ''}")
            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] bulk_add_streams_to_channel failed: %s", e)
            return f"Error adding streams to channel {channel_id}: {e}"

    @mcp.tool()
    async def bulk_assign_epg(mappings: list[dict]) -> str:
        """Assign EPG IDs (tvg_id) to multiple channels at once.

        Args:
            mappings: List of dicts, each with 'channel_id' (int) and 'tvg_id' (str).
                Example: [{"channel_id": 1, "tvg_id": "ESPN.us"}, {"channel_id": 2, "tvg_id": "CNN.us"}]
                Set tvg_id to "" to clear the EPG assignment.
        """
        try:
            client = get_ecm_client()
            updated = 0
            errors = []
            for m in mappings:
                cid = m.get("channel_id")
                tvg = m.get("tvg_id", "")
                if cid is None:
                    errors.append("missing channel_id in mapping")
                    continue
                try:
                    await client.call_endpoint(
                        ENDPOINTS["channels_update"], path_args={"channel_id": cid}, body={"tvg_id": tvg},
                    )
                    updated += 1
                except Exception as e:
                    errors.append(f"channel {cid}: {e}")

            lines = [f"Updated EPG assignments for {updated}/{len(mappings)} channels."]
            if errors:
                lines.append(f"Errors ({len(errors)}):")
                for err in errors[:10]:
                    lines.append(f"  - {err}")
            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] bulk_assign_epg failed: %s", e)
            return f"Error assigning EPG IDs: {e}"

    @mcp.tool()
    async def remove_stream_from_channel(channel_id: int, stream_id: int) -> str:
        """Remove a stream from a channel.

        Args:
            channel_id: The channel to remove the stream from
            stream_id: The stream ID to remove
        """
        try:
            client = get_ecm_client()
            await client.call_endpoint(
                ENDPOINTS["channels_remove_stream"],
                path_args={"channel_id": channel_id},
                body={"stream_id": stream_id},
            )
            return f"Stream {stream_id} removed from channel {channel_id}."
        except Exception as e:
            logger.error("[MCP] remove_stream_from_channel failed: %s", e)
            return f"Error removing stream {stream_id} from channel {channel_id}: {e}"

    @mcp.tool()
    async def reorder_streams(
        channel_id: int,
        stream_ids: list[int],
        plan_current_channel: dict | None = None,
    ) -> str:
        """Reorder streams within a channel. The order of stream_ids defines the new priority.

        Args:
            channel_id: The channel whose streams to reorder
            stream_ids: Ordered list of stream IDs (first = highest priority)
        """
        try:
            client = get_ecm_client()
            # Guard against silent detachment: the backend treats the supplied
            # list as the AUTHORITATIVE full stream set, so any omitted current
            # stream is dropped and an empty list clears the channel. Reorder is
            # a *pure* reorder — only proceed when stream_ids is a permutation of
            # the channel's current streams (bd-lq38l.3).
            channel = await client.call_endpoint(
                ENDPOINTS["channels_get"], path_args={"channel_id": channel_id}
            )
            if plan_current_channel is not None and channel != plan_current_channel:
                return (
                    f"Backend target drift detected for channel {channel_id}; "
                    "request a new mutation-free preview."
                )
            current_ids = list(channel.get("streams", []) or []) if isinstance(channel, dict) else []
            current_set = set(current_ids)

            if not stream_ids:
                return (
                    f"Refused to reorder channel {channel_id}: an empty stream_ids list "
                    f"would clear all {len(current_ids)} streams. reorder_streams only "
                    f"changes priority — use remove_stream_from_channel to detach streams."
                )

            supplied_set = set(stream_ids)
            dropped = [sid for sid in current_ids if sid not in supplied_set]
            foreign = [sid for sid in stream_ids if sid not in current_set]
            if dropped or foreign:
                parts = []
                if dropped:
                    parts.append(f"omits current stream(s) {dropped} (they would be detached)")
                if foreign:
                    parts.append(f"includes stream(s) {foreign} not on this channel")
                return (
                    f"Refused to reorder channel {channel_id}: stream_ids is not a "
                    f"permutation of the channel's current streams {current_ids} — it "
                    f"{' and '.join(parts)}. reorder_streams only changes priority. "
                    f"Use bulk_add_streams_to_channel to add streams or "
                    f"remove_stream_from_channel to detach them."
                )

            result = await client.call_endpoint(
                ENDPOINTS["channels_reorder_streams"],
                path_args={"channel_id": channel_id},
                body={"stream_ids": stream_ids},
            )
            # Report the order the backend confirmed rather than blindly echoing
            # the input.
            new_order = result.get("streams", stream_ids) if isinstance(result, dict) else stream_ids
            return f"Streams reordered for channel {channel_id}. New order: {new_order}"
        except Exception as e:
            logger.error("[MCP] reorder_streams failed: %s", e)
            return f"Error reordering streams for channel {channel_id}: {e}"

    @mcp.tool()
    async def assign_channel_numbers(
        channel_ids: list[int],
        expected_numbers: dict[int, float | None],
        starting_number: int | None = None,
    ) -> str:
        """Bulk-assign sequential channel numbers to a list of channels.

        READ FIRST. Call list_channels or get_channel for these channels, then
        pass the number you saw for each one in ``expected_numbers``. ECM
        refuses the whole assignment, writing nothing, if any channel is no
        longer on the number you saw: somebody else changed it after your read.
        When that happens, read the channels again and decide before retrying.
        Do not fill ``expected_numbers`` from a read made only to satisfy this
        check; it protects the numbers you based your plan on.

        Args:
            channel_ids: List of channel IDs to number
            expected_numbers: Map of channel ID to the channel number you last
                read for it (null for a channel you saw with no number). Every
                ID in ``channel_ids`` needs an entry, and no other ID may have
                one.
            starting_number: Starting number (auto-assigned if omitted)
        """
        try:
            client = get_ecm_client()
            payload = {"channel_ids": channel_ids, "expected_numbers": expected_numbers}
            if starting_number is not None:
                payload["starting_number"] = starting_number
            await client.call_endpoint(ENDPOINTS["channels_assign_numbers"], body=payload)
            return f"Assigned numbers to {len(channel_ids)} channels starting from {starting_number or 'auto'}."
        except Exception as e:
            logger.error("[MCP] assign_channel_numbers failed: %s", e)
            message = str(e)
            if "HTTP 409" in message:
                return (
                    "Nothing was renumbered: a channel is no longer on the number in "
                    "expected_numbers, so somebody else changed it after your read. "
                    f"Re-read the channels and decide before retrying. Detail: {message}"
                )
            return f"Error assigning channel numbers: {e}"

    @mcp.tool()
    async def merge_channels(
        target_channel_id: int,
        source_channel_ids: list[int],
    ) -> str:
        """Merge multiple channels into one, combining all their streams.

        Args:
            target_channel_id: The channel to merge INTO (keeps this channel)
            source_channel_ids: Channels to merge FROM (these get deleted after merge)
        """
        try:
            client = get_ecm_client()
            # Self-merge guard: merging a channel into itself absorbs+deletes the
            # target, destroying it while the backend still reports success. Reject
            # before any backend call (bd-lq38l.5a).
            if target_channel_id in source_channel_ids:
                return (
                    f"Refused to merge: target channel {target_channel_id} appears in "
                    f"source_channel_ids — merging a channel into itself would delete it. "
                    f"Remove {target_channel_id} from the sources."
                )

            # Routes through POST /api/channels/bulk-merge with a single merge
            # item — the backend's POST /api/channels/merge endpoint creates a
            # *new* channel from a `target_name` and never accepted
            # `target_channel_id` (the old payload here was silently 422'd —
            # contract drift fixed in bd-vtghg Phase 1). bulk-merge has the
            # "keep target channel, absorb sources" semantics this tool wants.
            result = await client.call_endpoint(
                ENDPOINTS["channels_bulk_merge"],
                body={"merges": [{
                    "target_channel_id": target_channel_id,
                    "source_channel_ids": source_channel_ids,
                }]},
                timeout=300.0,
            )

            # Validate the per-result outcome rather than reporting the requested
            # count as merged: a nonexistent target reports success at the wrapper
            # level but fails per-result (bd-lq38l.5b). Mirror the per-result
            # checking in bulk_merge_duplicate_channels.
            results = result.get("results", []) if isinstance(result, dict) else []
            outcome = next(
                (r for r in results if r.get("target_channel_id") == target_channel_id),
                results[0] if results else None,
            )
            if outcome is not None and not outcome.get("success", False):
                return (
                    f"Merge failed for channel {target_channel_id}: "
                    f"{outcome.get('error', 'unknown error')}. No channels were merged."
                )
            if outcome is None:
                return (
                    f"Merge into channel {target_channel_id} returned no result — "
                    f"nothing was merged."
                )

            merged = outcome.get("sources_deleted", len(source_channel_ids))
            return f"Merged {merged} channels into channel {target_channel_id}."
        except Exception as e:
            logger.error("[MCP] merge_channels failed: %s", e)
            return f"Error merging channels: {e}"

    @mcp.tool()
    async def clear_auto_created(
        group_ids: list[int] | None = None,
        all_groups: bool = False,
        confirm_token: str | None = None,
    ) -> str:
        """Clear auto-created flags, converting matching channels to manual channels.

        Sets auto_created=False and auto_created_by=None. This operation
        does not delete channels or remove their stream assignments.

        Requires explicit intent to avoid accidental system-wide clears:

        * To clear flags in specific groups: pass a non-empty ``group_ids`` list (and
          leave ``all_groups`` at its default of ``False``).
        * To clear flags in every group: pass ``all_groups=True``. The tool
          works out which groups currently hold auto-created channels and
          clears exactly those; the preview names them. Auto-created
          channels with no group cannot be cleared by group, so the preview
          names them and they are left unchanged. If no group holds an
          auto-created channel, the tool says so and changes nothing.

        Passing an empty ``group_ids=[]`` without ``all_groups=True`` is
        rejected — an empty list is ambiguous and the backend returns HTTP 400
        for it anyway.  Passing both a non-empty ``group_ids`` and
        ``all_groups=True`` is also rejected as contradictory.

        CONFIRM-TOKEN GATING (bd-onazy / bd-p8fx9): this is ALWAYS a two-call
        operation. The first call (no ``confirm_token``) lists what would
        change and changes nothing: the number of channels, the target groups
        by name (up to 50), the first 10 channels by number and name, and a
        ``confirm_token``. A group whose name cannot be looked up (a hidden
        group, say) is counted as "a group whose name couldn't be looked
        up", never failing the preview. Re-invoke with the same arguments and
        that token echoed back to execute. The token is recomputed from the
        channels as they are NOW; if channels were added or removed since the
        preview, the supplied token is stale and the call is REFUSED with a
        fresh token. Tokens expire after five minutes and are single-use. The
        ``all_groups=True`` path is gated regardless of count, as is the
        per-group path.

        RESULT: on confirm, the summary reports how many flags were cleared.
        If the backend could not update some channels, the summary starts
        with "Partially cleared", gives the failed count, names those
        channels by number and name (first 20, then "+N more") and the first
        error; those channels still carry their auto-created flags.

        Args:
            group_ids: Non-empty list of group IDs (from list_channel_groups)
                       whose channel flags to clear.
                       Mutually exclusive with ``all_groups=True``.
            all_groups: Clear flags in every group that holds an auto-created
                        channel (the preview names those groups). Mutually
                        exclusive with ``group_ids``.
            confirm_token: Echo back the token from the preview to execute.
        """
        # --- Input validation (local, before any backend call) ---------------
        has_group_ids = bool(group_ids)  # True only for non-empty lists

        if all_groups and has_group_ids:
            return (
                "Error: cannot pass both all_groups=True and a non-empty group_ids — "
                "these are contradictory. Use group_ids=[...] to clear auto-created "
                "flags in specific groups."
            )

        if not all_groups and not has_group_ids:
            # Covers: group_ids=None, group_ids=[], or neither argument supplied.
            return (
                "Error: no target specified. Provide either:\n"
                "  - group_ids=[<id>, ...] to clear auto-created flags in specific groups, or\n"
                "  - all_groups=True to clear flags in every group that has auto-created channels.\n"
                "An empty group_ids=[] is not accepted."
            )

        # --- Backend call -----------------------------------------------------
        try:
            client = get_ecm_client()

            if all_groups:
                return await _clear_auto_created_all_groups(client, confirm_token)

            # --- W2/W4 confirm-token gate ------------------------------------
            # Enumerate the resolved target ids so the token is over the exact
            # set whose flags would be cleared. Keep every path token-gated:
            # clearing provenance remains in the existing destructive tier.
            resolved = await _enumerate_auto_created(client, list(group_ids or []))
            target_ids = sorted(resolved)
            if not _guardrails.token_matches(confirm_token, target_ids):
                token = _guardrails.derive_token(target_ids)
                stale = (
                    " (the token you supplied did not match: it is invalid, expired, "
                    "already used, or the target set changed)"
                ) if confirm_token else ""
                group_names = await _group_names_preview(client, sorted(set(group_ids or [])))
                channel_names = _channel_names_preview([resolved[cid] for cid in target_ids], 10) or "none"
                return (
                    f"Preview: clear auto-created flags from {len(target_ids)} channel(s) "
                    f"across {len(group_ids or [])} group(s) ({group_names}). "
                    f"Channels: {channel_names}. "
                    "No channels will be deleted. "
                    f"Re-invoke with confirm_token='{token}' to clear flags{stale}."
                )

            result = await client.call_endpoint(
                ENDPOINTS["channels_clear_auto_created"],
                body={"group_ids": group_ids},
            )
            n = len(group_ids)
            group_word = "group" if n == 1 else "groups"
            return _clear_result_summary(result, f"in {n} {group_word}")
        except Exception as e:
            logger.error("[MCP] clear_auto_created failed: %s", e)
            return f"Error clearing auto-created flags: {e}"

    @mcp.tool()
    async def find_duplicate_channels(channel_ids: list[int] | None = None) -> str:
        """Scan channels for duplicates by applying normalization rules to names.

        Returns groups of channels that resolve to the same normalized name.
        Useful for finding channels like "ESPN" and "◉ ESPN" that should be merged.

        Args:
            channel_ids: Optional — restrict the scan to these channel ids
                (enhancedchannelmanager-uahp6). Omitted (None) scans all
                channels (global, the historical default). An explicit
                empty list scopes the scan to nothing and returns no
                duplicates rather than falling back to a global scan.
        """
        try:
            client = get_ecm_client()
            body = {"channel_ids": channel_ids} if channel_ids is not None else None
            result = await client.call_endpoint(
                ENDPOINTS["channels_find_duplicates"], body=body, timeout=120.0
            )
            groups = result.get("groups", [])

            if not groups:
                return (
                    "No duplicate channels found within the given channel_ids."
                    if channel_ids is not None
                    else "No duplicate channels found."
                )

            total = result.get("total_duplicate_channels", 0)
            lines = [f"Found {len(groups)} duplicate groups ({total} channels total):\n"]
            for g in groups[:30]:
                norm = g.get("normalized_name", "?")
                channels = g.get("channels", [])
                lines.append(f"  '{norm}' ({len(channels)} channels):")
                for ch in channels:
                    num = ch.get("channel_number", "?")
                    name = ch.get("name", "?")
                    streams = ch.get("stream_count", 0)
                    cid = ch.get("id", "?")
                    group_name = ch.get("channel_group_name", "")
                    group_info = f" [{group_name}]" if group_name else ""
                    lines.append(f"    #{num}: {name} (id={cid}, {streams} streams){group_info}")

            if len(groups) > 30:
                lines.append(f"\n  ... and {len(groups) - 30} more groups")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] find_duplicate_channels failed: %s", e)
            return f"Error finding duplicates: {e}"

    @mcp.tool()
    async def bulk_merge_duplicate_channels(
        merges: list[dict],
        confirm_token: str | None = None,
    ) -> str:
        """Merge groups of duplicate channels.

        CONFIRM-TOKEN GATING (bd-onazy / bd-p8fx9): this is a two-call operation.
        The first call (no ``confirm_token``) returns a preview — the merge-op
        count, the SOURCE channel ids that will be deleted, a ``confirm_token``
        derived from those source ids, and a LOUD warning if any target or source
        channel is a MANUAL channel (``auto_created=False``) — and merges
        NOTHING. Merging duplicates over a manual channel is the same data-bleed
        that auto-creation isolation fixed, so the operator must see it. Re-invoke
        with the token echoed back to execute. The token is recomputed from the
        current source-id set; a stale/wrong token is REFUSED with a fresh token.

        BATCH CAPS (bd-p8fx9): the token is forced at the soft cap (default 20
        merge ops) and the call is REFUSED outright at the hard cap (default 200
        merge ops). Both caps are settings-overridable.

        Args:
            merges: List of merge operations. Each dict has:
                target_channel_id (int): Channel to keep
                source_channel_ids (list[int]): Channels to absorb and delete
            Example: [{"target_channel_id": 100, "source_channel_ids": [101, 102]}]
            confirm_token: Echo back the token from the preview to execute.
        """
        try:
            client = get_ecm_client()

            # Resolved target set for the token = the SOURCE ids that get deleted.
            source_ids: list[int] = []
            for m in merges:
                source_ids.extend(m.get("source_channel_ids", []) or [])
            source_ids = sorted(set(int(s) for s in source_ids))
            op_count = len(merges)

            # --- W4 caps (counted in merge OPS) ------------------------------
            settings = await _guardrails.get_caps_settings(client)
            soft_cap, hard_cap = _guardrails.bulk_merge_caps(settings)
            decision = _guardrails.evaluate_batch(
                op_count, soft_cap=soft_cap, hard_cap=hard_cap, unit="merge operations"
            )
            if decision.action == "refuse":
                return decision.message

            # --- W2 token gate + manual-channel flag -------------------------
            if not _guardrails.token_matches(confirm_token, source_ids):
                token = _guardrails.derive_token(source_ids)
                # Flag manual (auto_created=False) targets/sources — the W1 bleed.
                manual_ids: list[int] = []
                check_ids = set(source_ids)
                for m in merges:
                    tid = m.get("target_channel_id")
                    if tid is not None:
                        check_ids.add(int(tid))
                for cid in sorted(check_ids):
                    try:
                        ch = await client.call_endpoint(
                            ENDPOINTS["channels_get"], path_args={"channel_id": cid}
                        )
                        if isinstance(ch, dict) and ch.get("auto_created") is False:
                            manual_ids.append(cid)
                    except Exception:  # noqa: BLE001 — best-effort flagging
                        continue
                warn = ""
                if manual_ids:
                    warn = (
                        f" WARNING: these channels are MANUAL (auto_created=False) "
                        f"and merging duplicates over them risks the same data-bleed "
                        f"W1 fixed: {manual_ids}."
                    )
                cap_note = ""
                if decision.action == "confirm" and op_count >= soft_cap > 0:
                    cap_note = (
                        f" This batch ({op_count} merge ops) is at/over the soft "
                        f"cap ({soft_cap}), so confirmation is required."
                    )
                stale = (
                    " (the token you supplied did not match — the source set "
                    "changed since the preview)"
                ) if confirm_token else ""
                return (
                    f"About to perform {op_count} merge operation(s), deleting "
                    f"source channels {source_ids[:10]}"
                    f"{f' (+{len(source_ids) - 10} more)' if len(source_ids) > 10 else ''}."
                    f"{warn}{cap_note} Re-invoke with confirm_token='{token}' to "
                    f"merge{stale}."
                )

            result = await client.call_endpoint(
                ENDPOINTS["channels_bulk_merge"],
                body={"merges": merges},
                timeout=300.0,
            )
            merged = result.get("merged", 0)
            failed = result.get("failed", 0)

            lines = [f"Bulk merge complete: {merged} merged, {failed} failed."]
            for r in result.get("results", []):
                if r.get("success"):
                    lines.append(f"  ✓ '{r.get('target_name')}': absorbed {r.get('sources_deleted', 0)} channels, {r.get('total_streams', 0)} streams")
                else:
                    lines.append(f"  ✗ Channel {r.get('target_channel_id')}: {r.get('error', 'unknown')}")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] bulk_merge_duplicate_channels failed: %s", e)
            return f"Error in bulk merge: {e}"

    @mcp.tool()
    async def bulk_commit_channels(
        operations: list[dict],
        groups_to_create: list[dict] | None = None,
        validate_only: bool = False,
        continue_on_error: bool = False,
        consolidate: bool = False,
        proceed_without_dispatcharr_backup: bool = False,
    ) -> str:
        """Commit a batch of channel operations atomically.

        Supported operation types: createChannel, updateChannel, deleteChannel,
        addStreamToChannel, removeStreamFromChannel, reorderChannelStreams,
        bulkAssignChannelNumbers, createGroup, deleteChannelGroup,
        renameChannelGroup.

        ECM refuses this tool a batch containing any other operation type
        (setProfileMembership, restoreChannelGroup, clearStreamStats): those
        are changes MCP may not make directly, so a
        human operator makes them in the ECM UI. Nothing in such a batch is
        applied.

        NUMBERING AN EXISTING CHANNEL NEEDS ITS BASELINE. Read the channels
        first (list_channels / get_channel). An ``updateChannel`` whose
        ``data`` sets ``channel_number`` on an existing channel must carry
        ``"expectedNumber": {"number": <the number you saw>}``, and a
        ``bulkAssignChannelNumbers`` must carry ``"expectedNumbers": {"<id>":
        <number you saw>, ...}`` for every existing channel in
        ``channelIds``. A missing baseline is rejected outright; a channel that
        moved since your read fails its operation without writing. Channels
        created earlier in the same batch (negative temp ids) take no baseline.

        Args:
            operations: List of operation dicts, each with a "type" key and type-specific fields.
            groups_to_create: Optional list of {"name": <str>, "tempId": <negative int>}
                dicts. Groups here are created in a first pass, BEFORE
                ``operations`` are processed, so a ``createChannel`` op can
                reference one of these via its own ``newGroupName``/``groupId``
                (temp-id) fields. Use this when a batch creates channels into
                groups that don't exist yet.
            validate_only: If True, validate without applying changes.
            continue_on_error: If True, keep processing after individual operation failures.
            consolidate: If True, the backend de-duplicates/merges redundant
                operations before executing (e.g. multiple updateChannel ops on
                the same channel are folded into one). Backend default False —
                operations are executed as given.
            proceed_without_dispatcharr_backup: A batch touching 50 or more
                channels first makes Dispatcharr take a backup of its whole
                database, and nothing is applied until that backup completes.
                If the backup fails, NOTHING is applied and this tool reports
                the reason. Only then, and only if the operator agrees to go
                ahead with no backup, call again with this set to True. That
                choice is journaled as made by MCP. Never set it pre-emptively.
        """
        try:
            client = get_ecm_client()
            payload = {
                "operations": operations,
                "validateOnly": validate_only,
                "continueOnError": continue_on_error,
                "consolidate": consolidate,
            }
            if proceed_without_dispatcharr_backup:
                payload["proceedWithoutDispatcharrBackup"] = True
            if groups_to_create is not None:
                payload["groupsToCreate"] = groups_to_create
            # bd-ggxks: helper handles both the validateOnly sync path and
            # the default 202+poll path so this site keeps a single shape.
            result = await _bulk_commit_with_wait(client, payload)
            success = result.get("success", False)
            # (Backend BulkCommitResponse exposes `tempIdMap`/`groupIdMap`, not
            # `idMappings` — the old key here always read empty: contract drift
            # fixed in bd-vtghg Phase 1.)
            id_mappings = {**(result.get("tempIdMap") or {}), **(result.get("groupIdMap") or {})}
            issues = result.get("validationIssues") or []
            # `errors` used to be fetched, commented about, and dropped, and the
            # applied/failed counts were never rendered at all: an agent read
            # "Bulk commit FAILED: 1 operations submitted" about a batch whose
            # channel HAD been created, retried it, and created it twice
            # (bead enhancedchannelmanager-e9e5o, fix round 4).
            errors = result.get("errors") or []
            applied = result.get("operationsApplied")
            failed = result.get("operationsFailed")
            partially_applied = result.get("operationsPartiallyApplied") or 0

            lines = []
            status = "SUCCESS" if success else "FAILED"
            lines.append(f"Bulk commit {status}: {len(operations)} operations submitted.")
            if applied is not None or failed is not None:
                counts = f"{applied or 0} applied, {failed or 0} failed"
                # A subset of the failures, not an extra category of operation
                # — said in the same sentence so the numbers cannot be read as
                # adding up to more than were submitted (bead …-1e4at).
                if partially_applied:
                    counts += (
                        f" (of which {partially_applied} partially applied)"
                    )
                lines.append(counts + ".")
            if result.get("partial"):
                lines.append(
                    "PARTIAL: some operations landed and some did not. Reconcile "
                    "against the ID mappings below rather than resubmitting the batch."
                )
            if validate_only:
                lines.append("(validate-only mode — no changes applied)")
            if id_mappings:
                mapped = ", ".join(f"{k} -> {v}" for k, v in id_mappings.items())
                lines.append(f"ID mappings: {mapped}")
            if issues:
                lines.append(f"Validation issues ({len(issues)}):")
                for issue in issues[:10]:
                    lines.append(f"  - {issue}")

            # An error entry carrying `applied: true` names an operation whose
            # upstream write LANDED and which ECM then could not finish
            # recording — most often a create Dispatcharr accepted and answered
            # without a usable id. It must never be presented as work still to
            # do: retrying it is what produces the duplicate channel. Kept
            # separate from the failures below for exactly that reason.
            applied_incomplete = [e for e in errors if e.get("applied") is True]
            # An entry carrying `sideEffectsLanded: true` names an operation
            # that genuinely FAILED — the group it was asked to delete is still
            # there — but which landed upstream writes of its own first. The
            # channels a group delete reparents stay reparented. Presenting it
            # beside a create that never happened reads as "retry me", and the
            # retry acts on a precondition that has already changed (bead
            # …-1e4at). Third bucket, because it is neither done nor unstarted.
            side_effects_landed = [
                e for e in errors
                if e.get("applied") is not True and e.get("sideEffectsLanded") is True
            ]
            genuine_failures = [
                e for e in errors
                if e.get("applied") is not True and e.get("sideEffectsLanded") is not True
            ]

            if applied_incomplete:
                lines.append(
                    f"APPLIED BUT NOT FULLY RECORDED ({len(applied_incomplete)}) — "
                    "these changes are live in Dispatcharr. DO NOT RETRY them; "
                    "reconcile against Dispatcharr instead:"
                )
                for entry in applied_incomplete[:10]:
                    lines.append(
                        f"  ! {entry.get('operationId')} "
                        f"({entry.get('entityName') or entry.get('channelName') or 'unnamed'}): "
                        f"{entry.get('error')}"
                    )
            if side_effects_landed:
                lines.append(
                    f"PARTIALLY APPLIED ({len(side_effects_landed)}) — these "
                    "operations did NOT achieve their outcome, but upstream "
                    "writes they made first DID land and are still in place "
                    "(e.g. a group delete that reparented the group's channels "
                    "and then failed to delete the group). Reconcile the "
                    "current Dispatcharr state before retrying:"
                )
                for entry in side_effects_landed[:10]:
                    lines.append(
                        f"  ~ {entry.get('operationId')} "
                        f"({entry.get('entityName') or entry.get('channelName') or 'unnamed'}): "
                        f"{entry.get('error')}"
                    )
            if genuine_failures:
                lines.append(f"Failed operations ({len(genuine_failures)}):")
                for entry in genuine_failures[:10]:
                    lines.append(
                        f"  x {entry.get('operationId')} "
                        f"({entry.get('entityName') or entry.get('channelName') or 'unnamed'}): "
                        f"{entry.get('error')}"
                    )

            # createChannel ops that asked for normalization and did not get it
            # (bead enhancedchannelmanager-e9e5o). These ops APPLIED, so they
            # appear nowhere in `errors` and nothing else here would mention
            # them — the channel simply carries the raw name.
            #
            # "which were created" below is a claim about a channel EXISTING,
            # and the backend is what makes it true: `routers/channels.py` only
            # appends to `normalizationFailures` after `create_channel` has
            # returned. Enforced by
            # backend/tests/routers/test_e9e5o_normalize_failure_disclosure.py
            # ::test_a_create_that_never_persisted_is_not_listed_as_normalized_raw.
            # Before that ordering, a create Dispatcharr rejected was reported
            # here as a created channel.
            norm_failures = result.get("normalizationFailures") or []
            if norm_failures:
                lines.append(
                    f"Normalization did NOT run for {len(norm_failures)} "
                    "channel(s), which were created with the name as given:"
                )
                for failure in norm_failures[:10]:
                    lines.append(
                        f"  - '{failure.get('name')}' "
                        f"(tempId={failure.get('tempId')}): {failure.get('error')}"
                    )
            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] bulk_commit_channels failed: %s", e)
            if "dispatcharr_backup_failed" in str(e):
                return (
                    "Bulk commit NOT applied: ECM could not take the Dispatcharr backup "
                    f"it takes before a bulk edit of 50 or more channels. {e}\n"
                    "Nothing was changed. Tell the operator why; only if they agree to "
                    "go ahead without a backup, call bulk_commit_channels again with "
                    "proceed_without_dispatcharr_backup=True."
                )
            return f"Error in bulk commit: {e}"

    @mcp.tool()
    async def set_logo_from_epg(
        channel_ids: list[int],
        plan_logo_actions: list[dict] | None = None,
    ) -> str:
        """Set channel logos from their linked EPG entry's icon_url.

        For each channel: reads its epg_data_id, fetches the linked EPG entry from
        Dispatcharr (/api/epg/data/{id}), creates-or-finds a Logo from the entry's
        icon_url, then PATCHes the channel with the resulting logo_id. Mirrors the
        UI's "Set Logo from EPG" bulk action and uses Dispatcharr's APIs end to end.

        Args:
            channel_ids: List of channel IDs to assign EPG-sourced logos to.
                         Pass a single-element list for the single-channel case.
        """
        try:
            client = get_ecm_client()
            assigned = 0
            skipped_no_epg = 0
            skipped_no_icon = 0
            errors: list[str] = []
            logo_cache: dict[str, int] = {}

            actions = plan_logo_actions
            if actions is not None:
                if sorted(action.get("channel_id") for action in actions) != sorted(set(channel_ids)):
                    return "Backend target drift detected; request a new mutation-free preview."
                # Validate the complete read set before the first logo create or
                # channel patch. This prevents a partially applied stale plan.
                for action in actions:
                    cid = action["channel_id"]
                    fresh_channel = await client.get(f"/api/channels/{cid}")  # contract-exempt: pre-write validation of the signed cross-domain logo plan
                    if fresh_channel != action.get("channel"):
                        return "Backend target drift detected; request a new mutation-free preview."
                    epg_data_id = fresh_channel.get("epg_data_id")
                    fresh_epg = await client.get(f"/api/epg/data/{epg_data_id}") if epg_data_id else None  # contract-exempt: pre-write validation of the signed EPG entry
                    if fresh_epg != action.get("epg_entry"):
                        return "Backend target drift detected; request a new mutation-free preview."

            # contract-exempt: composes per-channel reads + an epg-domain read
            # (/api/epg/data/{id}) + a logo create + a channel PATCH — a
            # multi-call/cross-domain flow that doesn't reduce to one Endpoint.
            for action in actions or ({"channel_id": cid} for cid in channel_ids):
                try:
                    cid = action["channel_id"]
                    channel = action.get("channel") or await client.get(f"/api/channels/{cid}")  # contract-exempt: see above
                    epg_data_id = channel.get("epg_data_id")
                    if not epg_data_id:
                        skipped_no_epg += 1
                        continue

                    epg_entry = action.get("epg_entry") or await client.get(f"/api/epg/data/{epg_data_id}")  # contract-exempt: part of set_logo_from_epg cross-domain flow (no MCP tool hits /api/epg/data directly)
                    icon_url = action.get("icon_url") or epg_entry.get("icon_url") or epg_entry.get("icon")
                    if not icon_url:
                        skipped_no_icon += 1
                        continue

                    if icon_url in logo_cache:
                        logo_id = logo_cache[icon_url]
                    else:
                        logo = await client.post(  # contract-exempt: see above
                            "/api/channels/logos",
                            json_data={"name": channel.get("name") or f"channel-{cid}", "url": icon_url},
                        )
                        logo_id = logo.get("id")
                        if logo_id is None:
                            errors.append(f"channel {cid}: logo create returned no id")
                            continue
                        logo_cache[icon_url] = logo_id

                    await client.patch(f"/api/channels/{cid}", json_data={"logo_id": logo_id})  # contract-exempt: see above
                    assigned += 1
                except Exception as e:
                    errors.append(f"channel {cid}: {e}")

            lines = [
                f"Set logos from EPG: {assigned} assigned, "
                f"{skipped_no_epg} skipped (no EPG link), "
                f"{skipped_no_icon} skipped (no icon_url), "
                f"{len(errors)} errors out of {len(channel_ids)} requested.",
            ]
            if errors:
                lines.append("First errors:")
                for err in errors[:5]:
                    lines.append(f"  - {err}")
            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] set_logo_from_epg failed: %s", e)
            return f"Error setting logos from EPG: {e}"

    @mcp.tool()
    async def build_channel_lineup(
        channels: list[dict],
        group_id: int,
    ) -> str:
        """Build a channel lineup: bulk-create channels, then fuzzy-match and assign streams.

        Stream matching runs through the backend unified scoring core
        (GET /api/auto-creation/fuzzy-preview), scoped to ``group_id``. The
        former ``provider_id`` and ``market`` params were removed (jnzst FIX 5):
        the repoint to the backend core made them dead — provider/market
        selection is not part of the scored-fuzzy contract.

        Args:
            channels: List of dicts with 'name' (str) and 'number' (int/float) for each channel.
            group_id: Channel group ID to create channels in.
        """
        try:
            client = get_ecm_client()

            # contract-exempt: orchestrates bulk-commit + paginated channel
            # reads + streams-domain search + per-channel add-stream — a
            # multi-step/cross-domain flow that doesn't reduce to one Endpoint.
            # Step 1: Bulk-create all channels
            operations = []
            for i, ch in enumerate(channels):
                operations.append({
                    "type": "createChannel",
                    "tempId": -(i + 1),
                    "name": ch["name"],
                    "channelNumber": ch["number"],
                    "groupId": group_id,
                })
            # bd-ggxks: route through the 202+poll helper so a slow batch
            # (the lineup builder commits everything in one go) never
            # surfaces the bare 202 envelope as "missing success".
            bulk_result = await _bulk_commit_with_wait(client, {
                "operations": operations,
                "continueOnError": True,
            })
            if not bulk_result.get("success"):
                issues = bulk_result.get("validationIssues", [])
                return f"Bulk create failed: {issues[:5]}"

            # Identify ONLY the channels created by THIS call via the bulk-commit
            # tempId -> realId map. Counting/matching all channels in the group
            # would (mis)report pre-existing channels as created and run the
            # fuzzy-match pass over them (bd-lq38l.6). Fall back to name+number
            # identification if tempIdMap is absent.
            temp_id_map = bulk_result.get("tempIdMap") or {}
            created_real_ids = {int(v) for v in temp_id_map.values()}
            requested_keys = {(ch["name"], ch["number"]) for ch in channels}

            # Step 2: Fetch channels from the group, then filter to only the ones
            # created by this call.
            group_channels = []
            page = 1
            while True:
                result = await client.get(  # contract-exempt: see above
                    "/api/channels", channel_group=group_id, page=page, page_size=500,
                )
                if isinstance(result, dict):
                    batch = result.get("results", result.get("channels", []))
                else:
                    batch = result
                if not batch:
                    break
                group_channels.extend(batch)
                if isinstance(result, dict) and not result.get("next"):
                    break
                page += 1

            if created_real_ids:
                created_channels = [
                    ch for ch in group_channels if ch.get("id") in created_real_ids
                ]
            else:
                # Fallback: match on (name, channel_number) requested by this call.
                created_channels = [
                    ch for ch in group_channels
                    if (ch.get("name"), ch.get("channel_number")) in requested_keys
                ]

            # Step 3: Score streams against the created channels via the backend
            # unified scoring core (jnzst). The MCP-local scorer is gone; we call
            # GET /api/auto-creation/fuzzy-preview (group-scoped, write-free) and
            # pick the best stream per created channel above the floor.
            from tools.streams import _preview_triples

            created_ids = {str(ch.get("id")) for ch in created_channels}
            triples = await _preview_triples(client, [group_id], min_score=0.6)
            best_by_channel: dict[str, dict] = {}
            for t in triples:
                cid = t["channel_id"]
                if cid not in created_ids:
                    continue
                cur = best_by_channel.get(cid)
                if cur is None or t["score"] > cur["score"]:
                    best_by_channel[cid] = t

            matches = []
            unmatched = []
            for ch in created_channels:
                if len(ch.get("streams", [])) > 0:
                    continue
                cid = str(ch.get("id"))
                t = best_by_channel.get(cid)
                if t:
                    matches.append((ch, t))
                else:
                    unmatched.append(ch)

            # Step 4: Assign matched streams
            assign_errors = 0
            for ch, t in matches:
                try:
                    await client.post(  # contract-exempt: see above
                        f"/api/channels/{ch['id']}/add-stream",
                        json_data={"stream_id": t["stream_id"]},
                    )
                except Exception:
                    assign_errors += 1

            # Step 5: Build summary
            lines = [
                f"Lineup built: {len(created_channels)} channels created, "
                f"{len(matches)} streams matched, {len(unmatched)} unmatched.",
            ]
            if assign_errors:
                lines.append(f"  ({assign_errors} stream assignments failed)")

            if matches:
                lines.append("Matches:")
                for ch, t in matches[:30]:
                    lines.append(
                        f"  #{ch.get('channel_number', '?')} {ch.get('name')} -> "
                        f"{t['stream_name']} (score={t['score']})"
                    )
                if len(matches) > 30:
                    lines.append(f"  ... and {len(matches) - 30} more")

            if unmatched:
                lines.append("Unmatched:")
                for ch in unmatched[:30]:
                    lines.append(f"  #{ch.get('channel_number', '?')} {ch.get('name')}")
                if len(unmatched) > 30:
                    lines.append(f"  ... and {len(unmatched) - 30} more")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] build_channel_lineup failed: %s", e)
            return f"Error building channel lineup: {e}"

"""Live stream control: switch a playing channel's stream (bead hg8sd).

Drives Dispatcharr's ``POST /proxy/ts/next_stream/{uuid}`` and
``POST /proxy/ts/change_stream/{uuid}`` (0.35.1, apps/proxy/live_proxy/views.py)
for the routes ``POST /api/stats/channels/{channel_id}/next-stream`` and
``/switch-stream``. Both upstream routes predate the 0.28 series ECM supports
(they are in the Dispatcharr API capture committed as ``swagger.json`` in
2025-12), so there is no version gate; an upstream that ignored the request
would still be caught, because every outcome is read back from the channel.

Three rules hold here, pinned by ``tests/routers/test_hg8sd_live_stream_control.py``:

* ECM switches only to a stream assigned to the channel, named by
  ``stream_id``. Upstream ``change_stream`` also plays any ``url`` it is given,
  which would let a caller point viewers (and Dispatcharr's outbound fetch) at
  an address of their choosing, so ``url`` and every other field are refused
  by name before Dispatcharr is called.
* Results carry a status and stream ids only. Dispatcharr's bodies carry the
  stream URL, which can embed provider credentials; it is never passed on, and
  unrecognised upstream error text is not echoed.
* The outcome comes from reading the channel's active stream back:
  ``confirmed`` when it is the target, ``failed`` when Dispatcharr refused or
  its owning worker reported failure, ``unconfirmed`` otherwise. The switch is
  sent once; nothing here retries it.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Optional

import httpx

import journal
from log_utils import redact_exception_text

logger = logging.getLogger(__name__)

# Read-back window after a switch. Dispatcharr updates the channel's metadata
# before answering when the worker that took the request owns the channel, and
# waits up to 15s for the owner otherwise, so the first reading usually settles
# it; the window covers an answer that arrived before the metadata did.
READBACK_ATTEMPTS = 6
READBACK_INTERVAL_SECONDS = 0.5

STREAM_SWITCH_REQUEST_FIELDS: frozenset[str] = frozenset({"stream_id"})

MODE_NEXT = "next"
MODE_SWITCH = "switch"

STATUS_CONFIRMED = "confirmed"
STATUS_FAILED = "failed"
STATUS_UNCONFIRMED = "unconfirmed"

# Upstream error strings that carry no URL or other provider data, read from
# 0.35.1 (views.py next_stream/change_stream, url_utils.get_stream_info_for_switch,
# channel_service.change_stream_url). Anything else is replaced, not echoed.
_SAFE_UPSTREAM_ERRORS = frozenset({
    "No current stream found for channel",
    "No alternate streams available for this channel",
    "Could not find current stream in channel list",
    "Channel not found",
    "Stream has no M3U account",
    "Requested M3U profile is unavailable",
    "M3U account has no default profile",
    "No profiles available with connection capacity",
    "No stream assigned to channel",
    "Owner worker failed to switch stream",
    "Stream switch failed",
})


class StreamControlRefusal(Exception):
    """A request refused before any switch was sent to Dispatcharr."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class SwitchOutcome:
    status: str
    http_status: int
    channel_id: int
    stream_id: Optional[int]
    previous_stream_id: Optional[int]
    active_stream_id: Optional[int]
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "channel_id": self.channel_id,
            "stream_id": self.stream_id,
            "previous_stream_id": self.previous_stream_id,
            "active_stream_id": self.active_stream_id,
            "message": self.message,
        }


def refused_request_fields(body: dict, mode: str) -> list[str]:
    """The request fields refused for ``mode``, sorted."""
    allowed = STREAM_SWITCH_REQUEST_FIELDS if mode == MODE_SWITCH else frozenset()
    return sorted(set(body) - allowed)


def request_fields_refusal_detail(refused: list[str], mode: str) -> str:
    named = ", ".join(refused)
    if mode == MODE_SWITCH:
        rule = (
            "ECM switches a channel only to a stream assigned to it, named by "
            "stream_id"
        )
    else:
        rule = "Next stream takes no request fields"
    return f"{rule}. Refused field(s): {named}. Nothing was changed."


def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def parse_requested_stream_id(body: dict) -> int:
    stream_id = _positive_int(body.get("stream_id"))
    if stream_id is None:
        raise StreamControlRefusal(422, "stream_id must be a positive integer.")
    return stream_id


async def _load_channel(client, channel_id: int) -> dict:
    try:
        channel = await client.get_channel(channel_id)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            raise StreamControlRefusal(404, f"Channel {channel_id} not found.") from None
        raise StreamControlRefusal(502, "Dispatcharr did not return the channel.") from None
    except httpx.HTTPError:
        raise StreamControlRefusal(502, "Dispatcharr did not return the channel.") from None
    if not isinstance(channel, dict) or not isinstance(channel.get("uuid"), str):
        raise StreamControlRefusal(502, "Dispatcharr did not return the channel.")
    return channel


def _assigned_stream_ids(channel: dict) -> list[int]:
    ids = []
    for entry in channel.get("streams") or []:
        if isinstance(entry, dict):
            entry = entry.get("id")
        stream_id = _positive_int(entry)
        if stream_id is not None:
            ids.append(stream_id)
    return ids


async def _read_active_stream_id(client, channel_uuid: str) -> Optional[int]:
    """The channel's active stream id; None when it is not playing.

    Raises ``httpx.HTTPError`` for anything but a 404 (not playing).
    """
    try:
        status = await client.get_channel_stats_detail(channel_uuid)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return None
        raise
    if not isinstance(status, dict):
        return None
    return _positive_int(status.get("stream_id"))


async def _preflight_active_stream(client, channel_uuid: str) -> int:
    try:
        active = await _read_active_stream_id(client, channel_uuid)
    except httpx.HTTPError:
        raise StreamControlRefusal(502, "Dispatcharr did not report the channel's status.") from None
    if active is None:
        raise StreamControlRefusal(409, "The channel is not playing, so there is no stream to switch.")
    return active


async def _read_back(
    client,
    channel_uuid: str,
    *,
    target: Optional[int],
    previous: int,
    assigned: list[int],
    attempts: int,
) -> Optional[int]:
    """Read the active stream until it is the target, or the window closes.

    With no known target (a next-stream whose answer named none), any other
    assigned stream counts as reached.
    """
    reading: Optional[int] = None
    for attempt in range(attempts):
        if attempt:
            await asyncio.sleep(READBACK_INTERVAL_SECONDS)
        try:
            reading = await _read_active_stream_id(client, channel_uuid)
        except httpx.HTTPError as e:
            logger.debug("[STREAM_CONTROL] read-back failed: %s", redact_exception_text(e))
            reading = None
        if _reached(reading, target=target, previous=previous, assigned=assigned):
            return reading
    return reading


def _reached(reading: Optional[int], *, target: Optional[int], previous: int, assigned: list[int]) -> bool:
    if reading is None:
        return False
    if target is not None:
        return reading == target
    return reading != previous and reading in assigned


def _safe_upstream_error(body: dict) -> Optional[str]:
    error = body.get("error")
    return error if isinstance(error, str) and error in _SAFE_UPSTREAM_ERRORS else None


def _upstream_target(body: dict, mode: str, requested: Optional[int]) -> Optional[int]:
    if mode == MODE_SWITCH:
        return requested
    return _positive_int(body.get("new_stream_id")) or _positive_int(body.get("next_stream_id"))


def _playing(active: Optional[int]) -> str:
    if active is None:
        return "ECM could not read which stream the channel is playing"
    return f"the channel is playing stream {active}"


async def switch_stream(
    client,
    channel_id: int,
    *,
    mode: str,
    requested_stream_id: Optional[int] = None,
) -> SwitchOutcome:
    """Switch channel ``channel_id`` and return the read-back outcome.

    Raises :class:`StreamControlRefusal` when the request is refused before
    anything is sent to Dispatcharr's switch route.
    """
    channel = await _load_channel(client, channel_id)
    channel_uuid = channel["uuid"]
    assigned = _assigned_stream_ids(channel)

    if mode == MODE_SWITCH:
        if requested_stream_id not in assigned:
            raise StreamControlRefusal(
                422,
                f"Stream {requested_stream_id} is not assigned to channel {channel_id}. "
                "ECM switches a channel only to one of its own streams.",
            )
    elif len(assigned) <= 1:
        raise StreamControlRefusal(409, "The channel has only one stream, so there is no next stream.")

    previous = await _preflight_active_stream(client, channel_uuid)
    if mode == MODE_SWITCH and requested_stream_id == previous:
        raise StreamControlRefusal(409, f"Stream {previous} is already the channel's active stream.")

    upstream_status: Optional[int] = None
    body: dict = {}
    try:
        if mode == MODE_SWITCH:
            upstream_status, body = await client.change_stream(channel_uuid, requested_stream_id)
        else:
            upstream_status, body = await client.next_stream(channel_uuid)
    except httpx.HTTPStatusError as e:
        # Only a rate-limit exhaustion raises here: upstream refused the
        # request before applying it.
        upstream_status = e.response.status_code
    except httpx.HTTPError as e:
        logger.warning(
            "[STREAM_CONTROL] %s switch for channel %s got no answer: %s",
            mode, channel_id, type(e).__name__,
        )

    target = _upstream_target(body, mode, requested_stream_id)
    outcome = await _classify(
        client,
        channel_id=channel_id,
        channel_uuid=channel_uuid,
        mode=mode,
        upstream_status=upstream_status,
        body=body,
        target=target,
        previous=previous,
        assigned=assigned,
    )
    _journal(channel, outcome, mode)
    logger.info(
        "[STREAM_CONTROL] %s switch channel=%s upstream_status=%s result=%s stream=%s active=%s",
        mode, channel_id, upstream_status, outcome.status, outcome.stream_id, outcome.active_stream_id,
    )
    return outcome


async def _classify(
    client,
    *,
    channel_id: int,
    channel_uuid: str,
    mode: str,
    upstream_status: Optional[int],
    body: dict,
    target: Optional[int],
    previous: int,
    assigned: list[int],
) -> SwitchOutcome:
    def outcome(status: str, http_status: int, active: Optional[int], message: str, stream_id=target):
        return SwitchOutcome(
            status=status,
            http_status=http_status,
            channel_id=channel_id,
            stream_id=stream_id,
            previous_stream_id=previous,
            active_stream_id=active,
            message=message,
        )

    # Refused before anything was applied: nothing to read back for.
    if upstream_status in (400, 404):
        reason = _safe_upstream_error(body) or f"Dispatcharr refused the switch (HTTP {upstream_status})"
        return outcome(STATUS_FAILED, 409, previous, f"{reason}. Nothing was changed.")
    if upstream_status in (401, 403):
        return outcome(
            STATUS_FAILED, 502, previous,
            "Dispatcharr refused ECM's account: switching streams needs a Dispatcharr "
            "administrator account in ECM's connection settings. Nothing was changed.",
        )
    if upstream_status == 429:
        return outcome(
            STATUS_FAILED, 502, previous,
            "Dispatcharr rate-limited the request, so the switch was not sent. Nothing was changed.",
        )

    owner_failed = upstream_status is not None and upstream_status >= 500 and upstream_status != 504
    active = await _read_back(
        client, channel_uuid,
        target=target, previous=previous, assigned=assigned,
        attempts=1 if owner_failed else READBACK_ATTEMPTS,
    )
    if _reached(active, target=target, previous=previous, assigned=assigned):
        return outcome(STATUS_CONFIRMED, 200, active, f"Switched to stream {active}.", stream_id=active)

    wanted = f"stream {target}" if target is not None else "the next stream"
    if owner_failed:
        return outcome(
            STATUS_FAILED, 502, active,
            f"Dispatcharr could not switch the channel to {wanted}; {_playing(active)}.",
        )
    return outcome(
        STATUS_UNCONFIRMED, 504, active,
        f"Dispatcharr did not confirm the switch to {wanted}; {_playing(active)}.",
    )


def _journal(channel: dict, outcome: SwitchOutcome, mode: str) -> None:
    name = channel.get("name") if isinstance(channel.get("name"), str) else f"Channel {outcome.channel_id}"
    wanted = f"stream {outcome.stream_id}" if outcome.stream_id is not None else "the next stream"
    verb = "Next stream" if mode == MODE_NEXT else "Switch stream"
    journal.log_entry(
        category="channel",
        action_type="stream_switch",
        entity_id=outcome.channel_id,
        entity_name=name,
        description=(
            f"{verb} on '{name}': stream {outcome.previous_stream_id} to {wanted}, "
            f"{outcome.status}"
        ),
        before_value={"stream_id": outcome.previous_stream_id},
        after_value={
            "stream_id": outcome.stream_id,
            "active_stream_id": outcome.active_stream_id,
            "result": outcome.status,
            "mode": mode,
        },
        user_initiated=True,
    )

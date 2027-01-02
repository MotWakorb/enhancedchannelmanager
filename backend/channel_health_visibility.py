"""Hide channels whose streams all fail probes; show them again when one recovers.

Bead enhancedchannelmanager-vw2e3 (GH #1269). Opt-in: with
``auto_hide_broken_channels_enabled`` off (the default) nothing here runs and a
probe run changes nothing it did not change before.

After a complete probe run (every stream in the run's channel groups, not a
re-probe of chosen streams, not cancelled) :func:`run_after_probe` looks at
each channel in the run's groups:

* **Broken**: every one of its streams was probed in this run and is broken,
  meaning its probe failed or timed out, or it answered with one of the
  operator's chosen flags (black screen, low FPS, low bitrate). ECM hides it
  with Dispatcharr's global ``hidden_from_output`` (0.25+), which leaves it
  out of every client's M3U, EPG, HDHR and XC output, and records the hide in
  ``auto_hidden_channels`` FIRST (a write-ahead ``hiding`` row), so a hide
  whose response was lost is still known to be ECM's.
* **Healthy**: at least one stream's latest probe succeeded without a chosen
  flag. A channel ECM hid is shown again. A channel ECM never hid is left
  alone, hidden or not: ECM never shows a channel the operator hid by hand.
* **Unknown**: anything else (no streams, a stream not probed in this run, an
  ECM-side probe error, a skipped probe). Nothing changes.

When the operator shows a channel ECM hid while it is still broken, ECM
records the override (``operator_shown``) and does not hide it again while it
stays broken. Once one of its streams probes healthy the override clears and
normal auto-hide applies again.

Outage guard: when a run would hide more than ``auto_hide_outage_guard_percent``
of the channels it checked (channels in the run's groups that have streams),
it hides none, raises a warning notification and journals why. Shows still
happen. The percentage is 1-100, default 25.

Hidden channels keep being probed: ECM reads channels with
``visibility_filter=all`` (bead 7kawe), so the prober includes them.

Every hide, show, override, override clear and release is journaled (category
``channel``) with the per-stream verdicts and the channel number the channel
had, so a group that numbers its channels without gaps can be put back.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional

import journal
from database import get_session
from operator_names import UNNAMED_CHANNEL, display_name
from dispatcharr_feature_gates import CHANNEL_HIDE_FROM_OUTPUT, dispatcharr_feature_support
from log_utils import redact_exception_text
from models import AutoHiddenChannel, StreamStats

logger = logging.getLogger(__name__)

LOG_TAG = "[AUTO-HIDE]"

# Probe flags an operator may count as broken. A failed or timed-out probe is
# always broken: a stream that does not answer cannot play.
BROKEN_FLAGS: tuple[str, ...] = ("black_screen", "low_fps", "low_bitrate")
DEFAULT_BROKEN_FLAGS: list[str] = ["black_screen", "low_fps"]
DEFAULT_OUTAGE_GUARD_PERCENT = 25
OUTAGE_GUARD_MIN = 1
OUTAGE_GUARD_MAX = 100

_FLAG_COLUMNS = {
    "black_screen": "is_black_screen",
    "low_fps": "is_low_fps",
    "low_bitrate": "is_low_bitrate",
}
_FLAG_WORDS = {
    "black_screen": "black screen",
    "low_fps": "low FPS",
    "low_bitrate": "low bitrate",
}
_DEAD_STATUSES = {"failed", "timeout"}

STATE_HIDING = "hiding"
STATE_HIDDEN = "hidden"
STATE_OPERATOR_SHOWN = "operator_shown"

VERDICT_BROKEN = "broken"
VERDICT_HEALTHY = "healthy"
VERDICT_UNKNOWN = "unknown"

JOURNAL_CATEGORY = "channel"
ACTION_HIDE = "auto_hide"
ACTION_SHOW = "auto_show"
ACTION_OVERRIDE = "auto_hide_override"
ACTION_OVERRIDE_CLEARED = "auto_hide_override_clear"
ACTION_RELEASED = "auto_hide_released"
ACTION_GUARD = "auto_hide_guard"

# At most this many per-stream verdicts go into one journal row.
_MAX_EVIDENCE_STREAMS = 50
_CHANNEL_PAGE_SIZE = 500
_CHANNEL_PAGE_LIMIT = 50

# One pass at a time: a probe run's hook, a show-now and a settings change all
# read and write the same rows.
_lock = asyncio.Lock()


class AutoHideUnavailable(RuntimeError):
    """Dispatcharr cannot hide channels (too old, or its version is unreadable)."""


class AutoHideNotFound(LookupError):
    """ECM did not hide the channel asked about."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def normalize_flags(flags: Iterable[str]) -> list[str]:
    """The known flags in ``flags``, in :data:`BROKEN_FLAGS` order, once each."""
    wanted = set(flags or [])
    return [flag for flag in BROKEN_FLAGS if flag in wanted]


def settings_view(settings) -> dict:
    """The feature's settings as the API returns them."""
    guard = getattr(settings, "auto_hide_outage_guard_percent", DEFAULT_OUTAGE_GUARD_PERCENT)
    try:
        guard = int(guard)
    except (TypeError, ValueError):
        guard = DEFAULT_OUTAGE_GUARD_PERCENT
    guard = min(max(guard, OUTAGE_GUARD_MIN), OUTAGE_GUARD_MAX)
    return {
        "enabled": bool(getattr(settings, "auto_hide_broken_channels_enabled", False)),
        "broken_flags": normalize_flags(getattr(settings, "auto_hide_broken_flags", DEFAULT_BROKEN_FLAGS)),
        "outage_guard_percent": guard,
        "available_flags": list(BROKEN_FLAGS),
    }


def save_feature_settings(*, enabled=None, broken_flags=None, outage_guard_percent=None) -> tuple[dict, dict]:
    """Persist the changed settings; return ``(before, after)`` views."""
    from config import get_settings, save_settings

    current = get_settings()
    before = settings_view(current)
    update: dict[str, Any] = {}
    if enabled is not None:
        update["auto_hide_broken_channels_enabled"] = bool(enabled)
    if broken_flags is not None:
        update["auto_hide_broken_flags"] = normalize_flags(broken_flags)
    if outage_guard_percent is not None:
        update["auto_hide_outage_guard_percent"] = int(outage_guard_percent)
    if update:
        save_settings(current.model_copy(update=update))
    from config import get_settings as _reload

    return before, settings_view(_reload())


async def feature_support(client) -> dict:
    """Whether the connected Dispatcharr can hide channels, with the reason if not."""
    try:
        support = await dispatcharr_feature_support(client, CHANNEL_HIDE_FROM_OUTPUT)
    except Exception as exc:  # noqa: BLE001 - an unreachable client is "unknown"
        logger.info("%s Feature check failed (%s)", LOG_TAG, type(exc).__name__)
        from dispatcharr_feature_gates import feature_support_for_version

        support = feature_support_for_version(None, CHANNEL_HIDE_FROM_OUTPUT)
    return support.as_dict()


# ---------------------------------------------------------------------------
# Verdicts (pure)
# ---------------------------------------------------------------------------

@dataclass
class StreamVerdict:
    stream_id: int
    verdict: str
    reason: str
    name: Optional[str] = None
    probed_this_run: bool = False

    def as_dict(self) -> dict:
        out = {"stream_id": self.stream_id, "verdict": self.verdict, "reason": self.reason}
        if self.name:
            out["name"] = self.name
        return out


def stream_verdict(
    stream_id: int,
    stats: Optional[Any],
    flags: Iterable[str],
    run_started_at: Optional[datetime],
) -> StreamVerdict:
    """Decide one stream from its latest probe result.

    ``run_started_at`` None means "treat the latest result as this run's"
    (the preview). Broken needs a probe in this run; healthy does not, since a
    stream the run skipped as recently probed had a recent success.
    """
    if stats is None:
        return StreamVerdict(stream_id, VERDICT_UNKNOWN, "never probed")
    name = getattr(stats, "stream_name", None)
    last = getattr(stats, "last_probed", None)
    probed_this_run = run_started_at is None or (last is not None and last >= run_started_at)
    status = (getattr(stats, "probe_status", None) or "").lower()
    if status == "success":
        hit = [flag for flag in flags if getattr(stats, _FLAG_COLUMNS[flag], False)]
        if not hit:
            return StreamVerdict(stream_id, VERDICT_HEALTHY, "probe succeeded", name, probed_this_run)
        reason = ", ".join(_FLAG_WORDS[flag] for flag in hit)
        if not probed_this_run:
            return StreamVerdict(stream_id, VERDICT_UNKNOWN, f"{reason} (not probed in this run)", name)
        return StreamVerdict(stream_id, VERDICT_BROKEN, reason, name, True)
    if status in _DEAD_STATUSES:
        word = "timed out" if status == "timeout" else "probe failed"
        if not probed_this_run:
            return StreamVerdict(stream_id, VERDICT_UNKNOWN, f"{word} (not probed in this run)", name)
        return StreamVerdict(stream_id, VERDICT_BROKEN, word, name, True)
    # "error" (ECM-side, no strike), "pending", "skipped" or anything new.
    return StreamVerdict(stream_id, VERDICT_UNKNOWN, f"probe status {status or 'unknown'}", name, probed_this_run)


def channel_verdict(verdicts: list[StreamVerdict]) -> str:
    """Broken only when every stream is broken; healthy when any one is."""
    if not verdicts:
        return VERDICT_UNKNOWN
    if any(v.verdict == VERDICT_HEALTHY for v in verdicts):
        return VERDICT_HEALTHY
    if all(v.verdict == VERDICT_BROKEN for v in verdicts):
        return VERDICT_BROKEN
    return VERDICT_UNKNOWN


def broken_reason(verdicts: list[StreamVerdict]) -> str:
    count = len(verdicts)
    noun = "stream" if count == 1 else "streams"
    parts = [f"{v.stream_id}: {v.reason}" for v in verdicts[:10]]
    more = f", and {count - 10} more" if count > 10 else ""
    return f"All {count} {noun} broken ({'; '.join(parts)}{more})"


def healthy_reason(verdicts: list[StreamVerdict]) -> str:
    healthy = [v.stream_id for v in verdicts if v.verdict == VERDICT_HEALTHY]
    shown = ", ".join(str(sid) for sid in healthy[:10])
    return f"Stream {shown} probed healthy" if len(healthy) == 1 else f"Streams {shown} probed healthy"


# ---------------------------------------------------------------------------
# Planning (pure)
# ---------------------------------------------------------------------------

@dataclass
class ChannelAction:
    channel: dict
    verdicts: list[StreamVerdict]
    reason: str
    row: Optional[Any] = None

    @property
    def channel_id(self) -> int:
        return self.channel["id"]

    def summary(self) -> dict:
        return {
            "channel_id": self.channel_id,
            "channel_name": display_name(self.channel, UNNAMED_CHANNEL),
            "channel_number": self.channel.get("channel_number"),
            "channel_group_id": self.channel.get("channel_group_id"),
            "reason": self.reason,
            "streams": [v.as_dict() for v in self.verdicts[:_MAX_EVIDENCE_STREAMS]],
        }


@dataclass
class RowChange:
    """A row that no longer matches Dispatcharr (reconcile step)."""

    row: Any
    kind: str  # "promote", "abandon", "override", "release"
    reason: str
    channel: Optional[dict] = None

    def summary(self) -> dict:
        return {
            "channel_id": self.row.channel_id,
            "channel_name": self.row.channel_name,
            "kind": self.kind,
            "reason": self.reason,
        }


@dataclass
class Plan:
    hides: list[ChannelAction] = field(default_factory=list)
    shows: list[ChannelAction] = field(default_factory=list)
    overrides_cleared: list[ChannelAction] = field(default_factory=list)
    overrides_kept: list[ChannelAction] = field(default_factory=list)
    operator_hidden_broken: list[ChannelAction] = field(default_factory=list)
    row_changes: list[RowChange] = field(default_factory=list)
    checked: int = 0
    guard_percent: int = DEFAULT_OUTAGE_GUARD_PERCENT
    guard_blocked: bool = False
    blocked_hides: list[ChannelAction] = field(default_factory=list)

    def guard_summary(self) -> dict:
        would = len(self.hides) + len(self.blocked_hides)
        share = round(would * 100 / self.checked, 1) if self.checked else 0.0
        return {
            "checked": self.checked,
            "would_hide": would,
            "share_percent": share,
            "threshold_percent": self.guard_percent,
            "blocked": self.guard_blocked,
        }


def _reconcile_rows(rows: dict[int, Any], channels_by_id: dict[int, dict]) -> tuple[list[RowChange], dict[int, str]]:
    """Compare ECM's rows with Dispatcharr; return the changes and each row's effective state."""
    changes: list[RowChange] = []
    effective: dict[int, str] = {}
    for channel_id, row in rows.items():
        channel = channels_by_id.get(channel_id)
        if channel is None:
            changes.append(RowChange(row, "release", "The channel no longer exists in Dispatcharr."))
            continue
        uuid = channel.get("uuid")
        if row.channel_uuid and uuid and row.channel_uuid != uuid:
            changes.append(RowChange(
                row, "release",
                "The channel id now names a different Dispatcharr channel (uuid changed), "
                "so ECM forgets it hid this id and leaves the channel alone.",
                channel,
            ))
            continue
        hidden = channel.get("hidden_from_output") is True
        if row.state == STATE_HIDING:
            if hidden:
                changes.append(RowChange(row, "promote", "Dispatcharr confirms the hide.", channel))
                effective[channel_id] = STATE_HIDDEN
            else:
                changes.append(RowChange(row, "abandon", "The hide did not reach Dispatcharr.", channel))
        elif row.state == STATE_HIDDEN:
            if hidden:
                effective[channel_id] = STATE_HIDDEN
            else:
                changes.append(RowChange(
                    row, "override",
                    "Shown again outside ECM while still broken. ECM will not hide it "
                    "again until one of its streams probes healthy.",
                    channel,
                ))
                effective[channel_id] = STATE_OPERATOR_SHOWN
        elif row.state == STATE_OPERATOR_SHOWN:
            if hidden:
                changes.append(RowChange(
                    row, "release",
                    "Hidden again by hand after it was shown, so ECM leaves it to you and "
                    "will never show it automatically.",
                    channel,
                ))
            else:
                effective[channel_id] = STATE_OPERATOR_SHOWN
        else:
            changes.append(RowChange(row, "release", f"Unknown state {row.state!r}.", channel))
    return changes, effective


def plan_actions(
    channels: list[dict],
    *,
    in_scope,
    stats_by_stream: dict[int, Any],
    rows: dict[int, Any],
    flags: Iterable[str],
    run_started_at: Optional[datetime],
    guard_percent: int,
) -> Plan:
    """Decide what a pass does. Pure: reads nothing, writes nothing.

    ``channels`` is every Dispatcharr channel (hidden ones included);
    ``in_scope(channel)`` says whether the probe run covered it.
    """
    flags = normalize_flags(flags)
    plan = Plan(guard_percent=guard_percent)
    channels_by_id = {c["id"]: c for c in channels if isinstance(c, dict) and "id" in c}
    plan.row_changes, effective = _reconcile_rows(rows, channels_by_id)

    for channel in channels_by_id.values():
        if not in_scope(channel):
            continue
        stream_ids = [sid for sid in (channel.get("streams") or []) if isinstance(sid, int)]
        if not stream_ids:
            continue
        plan.checked += 1
        verdicts = [
            stream_verdict(sid, stats_by_stream.get(sid), flags, run_started_at) for sid in stream_ids
        ]
        verdict = channel_verdict(verdicts)
        state = effective.get(channel["id"])
        hidden = channel.get("hidden_from_output") is True
        row = rows.get(channel["id"])
        if verdict == VERDICT_BROKEN:
            action = ChannelAction(channel, verdicts, broken_reason(verdicts), row)
            if state == STATE_OPERATOR_SHOWN:
                plan.overrides_kept.append(action)
            elif state is None and not hidden:
                plan.hides.append(action)
            elif state is None and hidden:
                plan.operator_hidden_broken.append(action)
        elif verdict == VERDICT_HEALTHY:
            action = ChannelAction(channel, verdicts, healthy_reason(verdicts), row)
            if state == STATE_HIDDEN:
                plan.shows.append(action)
            elif state == STATE_OPERATOR_SHOWN:
                plan.overrides_cleared.append(action)

    if plan.hides and len(plan.hides) * 100 > plan.checked * guard_percent:
        plan.guard_blocked = True
        plan.blocked_hides, plan.hides = plan.hides, []
    return plan


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

async def fetch_all_channels(client) -> list[dict]:
    """Every channel, hidden ones included (``get_channels`` asks for them)."""
    channels: list[dict] = []
    page = 1
    while True:
        result = await client.get_channels(page=page, page_size=_CHANNEL_PAGE_SIZE)
        channels.extend(result.get("results", []) or [])
        if not result.get("next"):
            return channels
        page += 1
        if page > _CHANNEL_PAGE_LIMIT:
            raise RuntimeError("Channel pagination exceeded the 50-page safety limit")


def _load_stats(stream_ids: set[int]) -> dict[int, Any]:
    if not stream_ids:
        return {}
    session = get_session()
    try:
        out: dict[int, Any] = {}
        ids = sorted(stream_ids)
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            for stats in session.query(StreamStats).filter(StreamStats.stream_id.in_(chunk)).all():
                session.expunge(stats)
                out[stats.stream_id] = stats
        return out
    finally:
        session.close()


def _load_rows() -> dict[int, AutoHiddenChannel]:
    session = get_session()
    try:
        rows = session.query(AutoHiddenChannel).all()
        for row in rows:
            session.expunge(row)
        return {row.channel_id: row for row in rows}
    finally:
        session.close()


def list_rows() -> list[dict]:
    """ECM's auto-hide rows, newest first."""
    rows = sorted(_load_rows().values(), key=lambda r: r.hidden_at or datetime.min, reverse=True)
    return [row.to_dict() for row in rows]


async def _plan(client, *, group_ids, run_started_at, settings) -> tuple[Plan, list[dict]]:
    view = settings_view(settings)
    channels = await fetch_all_channels(client)
    stream_ids = {
        sid for c in channels for sid in (c.get("streams") or []) if isinstance(sid, int)
    }
    stats = _load_stats(stream_ids)
    rows = _load_rows()

    def in_scope(channel):
        return group_ids is None or channel.get("channel_group_id") in group_ids

    plan = plan_actions(
        channels,
        in_scope=in_scope,
        stats_by_stream=stats,
        rows=rows,
        flags=view["broken_flags"],
        run_started_at=run_started_at,
        guard_percent=view["outage_guard_percent"],
    )
    return plan, channels


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

def _channel_label(channel: dict) -> str:
    name = display_name(channel, UNNAMED_CHANNEL)
    number = channel.get("channel_number")
    return f"{_number_text(number)} {name}" if number is not None else name


def _number_text(number) -> str:
    if isinstance(number, float) and number.is_integer():
        return str(int(number))
    return str(number)


def _journal(action_type: str, channel_id: int, name: str, description: str,
             before: Optional[dict], after: Optional[dict], *, user_initiated: bool) -> bool:
    entry = journal.log_entry(
        category=JOURNAL_CATEGORY,
        action_type=action_type,
        entity_id=channel_id,
        entity_name=name or UNNAMED_CHANNEL,
        description=description,
        before_value=before,
        after_value=after,
        user_initiated=user_initiated,
    )
    if entry is None:
        logger.warning("%s Journal row not written: %s channel_id=%s", LOG_TAG, action_type, channel_id)
        return False
    return True


def _write_row(channel: dict, *, state: str, reason: str, evidence: list[dict]) -> None:
    now = datetime.utcnow()
    session = get_session()
    try:
        row = session.query(AutoHiddenChannel).filter(AutoHiddenChannel.channel_id == channel["id"]).first()
        if row is None:
            row = AutoHiddenChannel(channel_id=channel["id"], hidden_at=now)
            session.add(row)
        row.channel_uuid = channel.get("uuid")
        row.channel_name = display_name(channel, UNNAMED_CHANNEL)[:255]
        row.channel_number = channel.get("channel_number")
        row.channel_group_id = channel.get("channel_group_id")
        row.state = state
        row.reason = reason
        row.evidence = json.dumps(evidence)
        row.updated_at = now
        if state == STATE_OPERATOR_SHOWN:
            row.operator_shown_at = now
        session.commit()
    finally:
        session.close()


def _set_row_state(channel_id: int, state: str) -> None:
    now = datetime.utcnow()
    session = get_session()
    try:
        row = session.query(AutoHiddenChannel).filter(AutoHiddenChannel.channel_id == channel_id).first()
        if row is not None:
            row.state = state
            row.updated_at = now
            if state == STATE_OPERATOR_SHOWN:
                row.operator_shown_at = now
            session.commit()
    finally:
        session.close()


def _delete_row(channel_id: int) -> None:
    session = get_session()
    try:
        session.query(AutoHiddenChannel).filter(AutoHiddenChannel.channel_id == channel_id).delete()
        session.commit()
    finally:
        session.close()


def _apply_row_changes(changes: list[RowChange], counts: dict) -> None:
    for change in changes:
        row = change.row
        if change.kind == "promote":
            _set_row_state(row.channel_id, STATE_HIDDEN)
        elif change.kind == "abandon":
            _delete_row(row.channel_id)
            logger.info("%s Dropped write-ahead row for channel %s: the hide did not land", LOG_TAG, row.channel_id)
        elif change.kind == "override":
            _set_row_state(row.channel_id, STATE_OPERATOR_SHOWN)
            counts["overrides"] += 1
            _journal(
                ACTION_OVERRIDE, row.channel_id, row.channel_name,
                f"Auto-hide override: '{row.channel_name}' was shown again while still broken. "
                "ECM will not hide it again until one of its streams probes healthy.",
                {"hidden_from_output": True, "auto_hide_state": STATE_HIDDEN},
                {"hidden_from_output": False, "auto_hide_state": STATE_OPERATOR_SHOWN},
                user_initiated=False,
            )
        elif change.kind == "release":
            _delete_row(row.channel_id)
            counts["released"] += 1
            _journal(
                ACTION_RELEASED, row.channel_id, row.channel_name,
                f"Auto-hide released '{row.channel_name}': {change.reason}",
                {"auto_hide_state": row.state, "channel_uuid": row.channel_uuid},
                None,
                user_initiated=False,
            )


async def _hide(client, action: ChannelAction) -> bool:
    channel = action.channel
    evidence = [v.as_dict() for v in action.verdicts[:_MAX_EVIDENCE_STREAMS]]
    # Write-ahead: the row exists before Dispatcharr is asked.
    _write_row(channel, state=STATE_HIDING, reason=action.reason, evidence=evidence)
    try:
        await client.update_channel(channel["id"], {"hidden_from_output": True})
    except Exception as exc:  # noqa: BLE001 - one channel's failure does not stop the pass
        # The row stays "hiding": the next pass promotes it if the hide landed
        # after all, and drops it if not.
        logger.warning(
            "%s Could not hide channel %s: %s", LOG_TAG, channel["id"], redact_exception_text(exc),
        )
        return False
    _set_row_state(channel["id"], STATE_HIDDEN)
    number = channel.get("channel_number")
    number_note = f" It had channel number {_number_text(number)}." if number is not None else ""
    _journal(
        ACTION_HIDE, channel["id"], display_name(channel, UNNAMED_CHANNEL),
        f"Auto-hid '{_channel_label(channel)}' in Dispatcharr (hidden from every client): "
        f"{action.reason}.{number_note}",
        {"hidden_from_output": False, "channel_number": number},
        {"hidden_from_output": True, "channel_number": number, "streams": evidence},
        user_initiated=False,
    )
    return True


async def _show(client, action: ChannelAction) -> bool:
    channel = action.channel
    try:
        await client.update_channel(channel["id"], {"hidden_from_output": False})
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "%s Could not show channel %s: %s", LOG_TAG, channel["id"], redact_exception_text(exc),
        )
        return False
    _delete_row(channel["id"])
    _journal(
        ACTION_SHOW, channel["id"], display_name(channel, UNNAMED_CHANNEL),
        f"Auto-showed '{_channel_label(channel)}' again in Dispatcharr: {action.reason}.",
        {"hidden_from_output": True},
        {"hidden_from_output": False, "streams": [v.as_dict() for v in action.verdicts[:_MAX_EVIDENCE_STREAMS]]},
        user_initiated=False,
    )
    return True


def _clear_override(action: ChannelAction) -> None:
    channel = action.channel
    _delete_row(channel["id"])
    _journal(
        ACTION_OVERRIDE_CLEARED, channel["id"], display_name(channel, UNNAMED_CHANNEL),
        f"Auto-hide override cleared for '{_channel_label(channel)}': {action.reason}. "
        "Normal auto-hide applies to it again.",
        {"auto_hide_state": STATE_OPERATOR_SHOWN},
        {"auto_hide_state": None, "streams": [v.as_dict() for v in action.verdicts[:_MAX_EVIDENCE_STREAMS]]},
        user_initiated=False,
    )


async def _warn_guard(plan: Plan) -> None:
    guard = plan.guard_summary()
    names = ", ".join(display_name(a.channel, UNNAMED_CHANNEL) for a in plan.blocked_hides[:10])
    more = f" and {len(plan.blocked_hides) - 10} more" if len(plan.blocked_hides) > 10 else ""
    message = (
        f"This probe run found {guard['would_hide']} of the {guard['checked']} channels it checked "
        f"broken ({guard['share_percent']}%), more than the auto-hide outage guard allows "
        f"({guard['threshold_percent']}%). ECM hid none of them: a provider or network outage is "
        f"more likely than that many channels breaking at once. Channels: {names}{more}."
    )
    _journal(
        ACTION_GUARD, None, "Auto-hide outage guard", message, None,
        {**guard, "channels": [a.channel_id for a in plan.blocked_hides[:200]]},
        user_initiated=False,
    )
    try:
        from services.notification_service import create_notification_internal

        await create_notification_internal(
            notification_type="warning",
            title="Auto-hide held back by the outage guard",
            message=message,
            source="stream_probe",
            source_id="auto_hide",
            alert_category="probe_failures",
            metadata=guard,
        )
    except Exception as exc:  # noqa: BLE001 - the journal row already says it
        logger.warning("%s Outage guard notification failed: %s", LOG_TAG, redact_exception_text(exc))


def _empty_counts() -> dict:
    return {
        "hidden": 0, "shown": 0, "overrides": 0, "overrides_cleared": 0,
        "released": 0, "failed": 0,
    }


async def run_after_probe(client, *, run_started_at: datetime, channel_group_ids) -> dict:
    """The post-probe step. Returns a summary; never raises for one channel."""
    from config import get_settings

    settings = get_settings()
    if not getattr(settings, "auto_hide_broken_channels_enabled", False):
        return {"status": "disabled"}
    support = await feature_support(client)
    if not support["supported"]:
        logger.warning("%s Skipped: %s", LOG_TAG, support["reason"])
        return {"status": "unsupported", "reason": support["reason"]}

    async with _lock:
        plan, _channels = await _plan(
            client, group_ids=channel_group_ids, run_started_at=run_started_at, settings=settings,
        )
        counts = _empty_counts()
        _apply_row_changes(plan.row_changes, counts)
        for action in plan.hides:
            if await _hide(client, action):
                counts["hidden"] += 1
            else:
                counts["failed"] += 1
        for action in plan.shows:
            if await _show(client, action):
                counts["shown"] += 1
            else:
                counts["failed"] += 1
        for action in plan.overrides_cleared:
            _clear_override(action)
            counts["overrides_cleared"] += 1
        if plan.guard_blocked:
            await _warn_guard(plan)

    logger.info(
        "%s Pass done: checked=%s hidden=%s shown=%s overrides=%s cleared=%s released=%s failed=%s guard_blocked=%s",
        LOG_TAG, plan.checked, counts["hidden"], counts["shown"], counts["overrides"],
        counts["overrides_cleared"], counts["released"], counts["failed"], plan.guard_blocked,
    )
    return {"status": "completed", **counts, "guard": plan.guard_summary()}


async def preview(client) -> dict:
    """What a complete probe run over every group would do if each stream
    probed the way its latest result says. Changes nothing."""
    from config import get_settings

    settings = get_settings()
    plan, _channels = await _plan(client, group_ids=None, run_started_at=None, settings=settings)
    return {
        "settings": settings_view(settings),
        "would_hide": [a.summary() for a in plan.hides],
        "blocked_by_guard": [a.summary() for a in plan.blocked_hides],
        "would_show": [a.summary() for a in plan.shows],
        "overrides_kept": [a.summary() for a in plan.overrides_kept],
        "overrides_cleared": [a.summary() for a in plan.overrides_cleared],
        "hidden_by_hand": [a.summary() for a in plan.operator_hidden_broken],
        "pending_reconcile": [c.summary() for c in plan.row_changes if c.kind != "promote"],
        "guard": plan.guard_summary(),
    }


async def show_now(client, channel_id: int) -> dict:
    """Show a channel ECM hid, and record the operator override."""
    support = await feature_support(client)
    if not support["supported"]:
        raise AutoHideUnavailable(support["reason"])
    async with _lock:
        rows = _load_rows()
        row = rows.get(channel_id)
        if row is None:
            raise AutoHideNotFound(
                f"ECM did not hide channel {channel_id}, so it has no auto-hide to undo. "
                "A channel hidden by hand is shown in Dispatcharr."
            )
        channel = await client.get_channel(channel_id)
        if row.channel_uuid and channel.get("uuid") and row.channel_uuid != channel.get("uuid"):
            _delete_row(channel_id)
            raise AutoHideNotFound(
                f"Channel {channel_id} is not the channel ECM hid (its uuid changed). "
                "ECM forgot the old hide and changed nothing."
            )
        if channel.get("hidden_from_output") is True:
            await client.update_channel(channel_id, {"hidden_from_output": False})
        _set_row_state(channel_id, STATE_OPERATOR_SHOWN)
        name = display_name(channel, UNNAMED_CHANNEL)
        _journal(
            ACTION_OVERRIDE, channel_id, name,
            f"Showed '{_channel_label(channel)}' again (auto-hide override). ECM will not hide it "
            "again until one of its streams probes healthy.",
            {"hidden_from_output": channel.get("hidden_from_output") is True, "auto_hide_state": row.state},
            {"hidden_from_output": False, "auto_hide_state": STATE_OPERATOR_SHOWN},
            user_initiated=True,
        )
        return _load_rows()[channel_id].to_dict()

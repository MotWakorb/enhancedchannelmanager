"""Guide time window for ``GET /api/epg/grid`` (bead enhancedchannelmanager-g5leo).

Dispatcharr 0.31.0 added ``start``/``end`` (and ``channel_profile_id``) to
``GET /api/epg/grid/``. Before that the window was fixed at now-1h..now+24h, and
an older Dispatcharr ignores the parameters and answers 200 with that default
window, so a request for another day would silently show the wrong programmes.
ECM therefore sends a window only to a Dispatcharr it knows accepts one, and
says why otherwise.

ECM also bounds the window it asks for. The Guide offers the local day two days
back through five days ahead and asks for one day plus the six hours the grid
can show past midnight, so the bounds below cover that range in every time
zone and nothing wider: a wider window is a bigger streamed body for
Dispatcharr to build and for ECM to hold, decode and re-encode.

With no window at all, nothing here runs: the default request is unchanged for
the Stats tab and the EPG event probe.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from dispatcharr_client import clamp_dispatcharr_version, dispatcharr_version_series

# First Dispatcharr release whose grid accepts start/end/channel_profile_id.
GRID_WINDOW_MIN_VERSION = (0, 31)
GRID_WINDOW_MIN_VERSION_TEXT = "0.31.0"

# The picker's range: the local day two days back starts at most three days
# before now, and the local day five days ahead, plus the six-hour overflow,
# ends at most seven days after now.
GRID_WINDOW_MAX_PAST = timedelta(days=3)
GRID_WINDOW_MAX_FUTURE = timedelta(days=7)
# One local day plus six hours, with an hour for a daylight-saving change.
GRID_WINDOW_MAX_SPAN = timedelta(hours=31)

# Dispatcharr's own defaults when only one end is given.
_DEFAULT_LOOKBACK = timedelta(hours=1)
_DEFAULT_FORWARD = timedelta(hours=24)

# A version read is cached for this long; a failed read is not cached.
_VERSION_CACHE_SECONDS = 300.0
_version_cache: dict[str, tuple[float, Optional[str]]] = {}


class GridWindowError(ValueError):
    """The requested window is malformed or outside the Guide's range."""


@dataclass(frozen=True)
class GridWindowSupport:
    supported: bool
    reason: Optional[str]
    dispatcharr_version: Optional[str]

    def as_dict(self) -> dict:
        return {
            "supported": self.supported,
            "reason": self.reason,
            "dispatcharr_version": self.dispatcharr_version,
            "min_dispatcharr_version": GRID_WINDOW_MIN_VERSION_TEXT,
            "max_past_hours": int(GRID_WINDOW_MAX_PAST.total_seconds() // 3600),
            "max_future_hours": int(GRID_WINDOW_MAX_FUTURE.total_seconds() // 3600),
            "max_span_hours": int(GRID_WINDOW_MAX_SPAN.total_seconds() // 3600),
        }


def parse_grid_datetime(raw: str, name: str) -> datetime:
    """Parse an ISO 8601 datetime or bare date; a naive value is UTC."""
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        try:
            value = datetime.combine(date.fromisoformat(text), datetime.min.time())
        except ValueError:
            raise GridWindowError(
                f"Invalid {name}: use an ISO 8601 datetime such as 2026-02-14T18:00:00Z."
            ) from None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_grid_datetime(value: datetime) -> str:
    """The UTC ``...Z`` form ECM sends to Dispatcharr."""
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_grid_window(
    start: Optional[str], end: Optional[str], now: Optional[datetime] = None,
) -> Optional[tuple[datetime, datetime]]:
    """Return the validated ``(start, end)`` in UTC, or None for no window.

    An omitted end takes Dispatcharr's defaults (start now-1h, end start+24h)
    so the bounds check sees the window Dispatcharr would serve.
    """
    if not start and not end:
        return None
    now = now or datetime.now(timezone.utc)
    lookback = parse_grid_datetime(start, "start") if start else now - _DEFAULT_LOOKBACK
    cutoff = parse_grid_datetime(end, "end") if end else lookback + _DEFAULT_FORWARD
    if cutoff <= lookback:
        raise GridWindowError("end must be after start.")
    if cutoff - lookback > GRID_WINDOW_MAX_SPAN:
        raise GridWindowError(
            f"The guide window may span at most {int(GRID_WINDOW_MAX_SPAN.total_seconds() // 3600)} hours."
        )
    if lookback < now - GRID_WINDOW_MAX_PAST:
        raise GridWindowError(
            f"The guide window may start at most {GRID_WINDOW_MAX_PAST.days} days before now."
        )
    if cutoff > now + GRID_WINDOW_MAX_FUTURE:
        raise GridWindowError(
            f"The guide window may end at most {GRID_WINDOW_MAX_FUTURE.days} days after now."
        )
    return lookback, cutoff


def grid_window_support_for_version(version) -> GridWindowSupport:
    """Whether a Dispatcharr reporting ``version`` accepts a grid window."""
    shown = clamp_dispatcharr_version(version)
    series = dispatcharr_version_series(version)
    if series is None:
        return GridWindowSupport(
            False,
            "ECM could not read the Dispatcharr version, so it cannot tell whether "
            f"Dispatcharr accepts a guide time window (Dispatcharr {GRID_WINDOW_MIN_VERSION_TEXT} "
            "or later does). The guide shows the default window: the last hour and the next 24 hours.",
            shown,
        )
    major, minor = (int(part) for part in series.split("."))
    if (major, minor) < GRID_WINDOW_MIN_VERSION:
        return GridWindowSupport(
            False,
            f"Dispatcharr {shown} serves only the default guide window, the last hour and the "
            f"next 24 hours. Choosing another day or a channel profile needs Dispatcharr "
            f"{GRID_WINDOW_MIN_VERSION_TEXT} or later.",
            shown,
        )
    return GridWindowSupport(True, None, shown)


async def grid_window_support(client) -> GridWindowSupport:
    """Read Dispatcharr's version (cached briefly) and judge window support."""
    key = str(getattr(getattr(client, "settings", None), "url", "") or id(client))
    cached = _version_cache.get(key)
    if cached is not None and time.monotonic() - cached[0] < _VERSION_CACHE_SECONDS:
        return grid_window_support_for_version(cached[1])
    try:
        payload = await client.get_version(timeout=5.0, retry_on_401=False)
        version = payload.get("version") if isinstance(payload, dict) else None
    except Exception:  # noqa: BLE001 - an unread version is reported, not raised
        version = None
    if dispatcharr_version_series(version) is not None:
        _version_cache[key] = (time.monotonic(), version)
    return grid_window_support_for_version(version)


def clear_version_cache() -> None:
    """Forget cached Dispatcharr versions (tests, and after a reconnect)."""
    _version_cache.clear()

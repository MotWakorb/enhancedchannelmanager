"""Which Dispatcharr features the connected Dispatcharr has, by its version.

Beads 2qhk4, h7xxj.1, p85z2, h7xxj.2 and ppx8o. A Dispatcharr too old for a feature ignores a field
it does not know (0.28 drops unknown create fields without an error) or has no
such route. Sending the request anyway either fails or silently does
something else, so ECM checks the version first and, when the feature is
missing, says so and why. The UI shows the control disabled with that reason.

A version that cannot be read counts as unsupported: ECM cannot promise the
feature, and the reason says that the version was unreadable. Callers for
which a failed attempt is harmless (a read-only count) may still try.

The version is read from ``GET /api/core/version/`` without a 401 retry, so a
check never spends one of Dispatcharr's rate-limited logins, and a successful
read is reused for the same client for a short while.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

from dispatcharr_client import clamp_dispatcharr_version, dispatcharr_version_series

logger = logging.getLogger(__name__)

CHANNEL_PROFILE_START_EMPTY = "channel_profile_start_empty"
M3U_AUTO_CREATED_CHANNELS_COUNT = "m3u_auto_created_channels_count"
CHANNEL_GROUP_CUSTOM = "channel_group_custom"
CHANNEL_GROUP_ORDER = "channel_group_order"
RADIO_FLAG = "radio_flag"
M3U_ACCOUNT_HASH_KEY = "m3u_account_hash_key"
M3U_REFRESH_ACCOUNT_INFO = "m3u_refresh_account_info"
DISPATCHARR_NATIVE_BACKUP = "dispatcharr_native_backup"
CHANNEL_HIDE_FROM_OUTPUT = "channel_hide_from_output"


@dataclass(frozen=True)
class FeatureGate:
    """The first Dispatcharr ``(major, minor)`` with the feature, and what it is."""

    since: tuple[int, int]
    what: str


FEATURE_GATES: dict[str, FeatureGate] = {
    CHANNEL_PROFILE_START_EMPTY: FeatureGate(
        since=(0, 30), what="Creating a channel profile with no channels",
    ),
    M3U_AUTO_CREATED_CHANNELS_COUNT: FeatureGate(
        since=(0, 35), what="Counting the channels Dispatcharr auto-created from an M3U account",
    ),
    # bead 7bn6e: claim-custom / unclaim-custom on channel groups.
    CHANNEL_GROUP_CUSTOM: FeatureGate(
        since=(0, 33), what="Keeping a channel group on M3U refresh (custom groups)",
    ),
    # bead cajrr: POST /api/channels/groups/reorder/ and the sort_order field.
    CHANNEL_GROUP_ORDER: FeatureGate(
        since=(0, 35), what="Saving the channel group order",
    ),
    # Bead svpj0: Stream.is_radio, Channel.is_radio, ChannelOverride.is_radio and
    # the read-only effective_is_radio arrived in Dispatcharr 0.32.0 (channels
    # migration 0039_add_radio_fields). 0.28 drops the unknown field silently.
    RADIO_FLAG: FeatureGate(
        since=(0, 32), what="Marking channels and streams as radio",
    ),
    M3U_ACCOUNT_HASH_KEY: FeatureGate(
        since=(0, 33), what="Choosing which fields identify an M3U account's streams",
    ),
    M3U_REFRESH_ACCOUNT_INFO: FeatureGate(
        since=(0, 35), what="Refreshing a provider's account info (expiry and connections)",
    ),
    # Bead ppx8o: /api/backups/ (create, status, list, download) first shipped
    # in Dispatcharr v0.15.0 (absent from v0.14.0's source tree). Before it,
    # the routes fall through to the SPA and answer HTML, not an error.
    DISPATCHARR_NATIVE_BACKUP: FeatureGate(
        since=(0, 15), what="Taking and downloading Dispatcharr's own backups",
    ),
    # Bead vw2e3: Channel.hidden_from_output (left out of M3U, EPG, HDHR and XC
    # output) and the channel list's visibility_filter arrived in Dispatcharr
    # 0.25. An older Dispatcharr drops the unknown PATCH field without an
    # error, so ECM's auto-hide would report hides that never happened.
    CHANNEL_HIDE_FROM_OUTPUT: FeatureGate(
        since=(0, 25), what="Hiding channels from Dispatcharr's output",
    ),
}

# How long a version read is reused for the same client.
_VERSION_TTL_SECONDS = 60.0
_version_cache: dict[str, Any] = {}


@dataclass(frozen=True)
class FeatureSupport:
    supported: bool
    reason: Optional[str]
    dispatcharr_version: Optional[str]
    min_dispatcharr_version: str
    version_known: bool

    def as_dict(self) -> dict:
        return {
            "supported": self.supported,
            "reason": self.reason,
            "dispatcharr_version": self.dispatcharr_version,
            "min_dispatcharr_version": self.min_dispatcharr_version,
        }


def feature_support_for_version(version: Any, feature: str) -> FeatureSupport:
    """Decide ``feature`` for a reported ``version`` string (or ``None``)."""
    gate = FEATURE_GATES[feature]
    minimum = f"{gate.since[0]}.{gate.since[1]}"
    series = dispatcharr_version_series(version)
    if series is None:
        return FeatureSupport(
            supported=False,
            reason=(
                f"ECM could not read the Dispatcharr version, so it cannot tell whether "
                f"{gate.what[0].lower()}{gate.what[1:]} is available. It needs Dispatcharr "
                f"{minimum} or later."
            ),
            dispatcharr_version=None,
            min_dispatcharr_version=minimum,
            version_known=False,
        )
    shown = clamp_dispatcharr_version(version)
    major, minor = (int(part) for part in series.split("."))
    if (major, minor) >= gate.since:
        return FeatureSupport(True, None, shown, minimum, True)
    return FeatureSupport(
        supported=False,
        reason=f"{gate.what} needs Dispatcharr {minimum} or later; this Dispatcharr is {shown}.",
        dispatcharr_version=shown,
        min_dispatcharr_version=minimum,
        version_known=True,
    )


async def _read_version(client) -> Optional[str]:
    cached = _version_cache.get("entry")
    now = time.monotonic()
    if cached and cached[0] is client and now - cached[2] < _VERSION_TTL_SECONDS:
        return cached[1]
    try:
        payload = await client.get_version(timeout=5.0, retry_on_401=False)
    except Exception as exc:  # noqa: BLE001 - an unreadable version is "unknown"
        logger.info("[DISPATCHARR-FEATURES] Version unavailable (%s)", type(exc).__name__)
        return None
    version = payload.get("version") if isinstance(payload, dict) else None
    if dispatcharr_version_series(version) is None:
        return None
    # Holds the client itself, so the identity check cannot match a new
    # client that reused a freed object's id.
    _version_cache["entry"] = (client, version, now)
    return version


async def dispatcharr_feature_support(client, feature: str) -> FeatureSupport:
    """Read the connected Dispatcharr's version and decide ``feature``."""
    return feature_support_for_version(await _read_version(client), feature)

"""Custom channel groups: what ECM says when Dispatcharr refuses a release.

Bead ``enhancedchannelmanager-7bn6e``. Dispatcharr 0.33+ marks a channel group
custom through a row on its locked ``custom`` M3U account; provider cleanup
never removes a custom group, so an M3U refresh keeps it even when it is empty
(``docs/dispatcharr_api.md``, "The locked custom M3U account"). Releasing the
mark is refused while the group still has channels, with a generic error that
names none (``{"error": "Cannot unclaim group with associated channels"}``,
recorded live on 0.35.1). ECM therefore finds the blocking channels itself and
names them, capped, with the total.
"""

from __future__ import annotations

import logging
from typing import Optional

import httpx

from channel_group_reparent import scan_group_members
from log_utils import redact_exception_text

logger = logging.getLogger(__name__)

# How many blocking channels a refused release names before "and N more".
NAMED_CHANNELS_CAP = 10

# What the badge, the journal and the docs call the custom mark: by its effect.
CUSTOM_EFFECT_LABEL = "Kept on M3U refresh"


def is_upstream_release_refusal(exc: Exception) -> bool:
    """Is this Dispatcharr's 400 for a release while channels remain?

    Any upstream 400 on unclaim-custom is that refusal: the view has no other
    400 (``apps/channels/api_views.py`` on 0.35.1, ``unclaim_custom``).
    """
    return (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response is not None
        and exc.response.status_code == 400
    )


async def blocking_channels(client, group_id: int) -> Optional[list[dict]]:
    """The channels ECM can see in the group, or ``None`` if it could not read them."""
    try:
        return await scan_group_members(client, group_id)
    except Exception as exc:  # noqa: BLE001 - the refusal is still reported
        logger.warning(
            "[GROUPS] Could not list the channels blocking the release of group %s: %s",
            group_id, redact_exception_text(exc),
        )
        return None


def release_refusal_detail(group_name: str, members: Optional[list[dict]]) -> dict:
    """The 409 body for a refused release: a message plus the named channels.

    ``channel_count`` is ``None`` when ECM could not find the channels
    Dispatcharr counted (a read failure, or channels ECM does not see).
    """
    if not members:
        return {
            "message": (
                f"Dispatcharr kept '{group_name}' custom because it still has channels, "
                "and ECM could not list them. Move or delete the group's channels, "
                "then release it."
            ),
            "channels": [],
            "channel_count": None,
        }
    shown = members[:NAMED_CHANNELS_CAP]
    names = ", ".join(f"'{m['name']}'" for m in shown)
    more = len(members) - len(shown)
    tail = f" and {more} more" if more > 0 else ""
    noun = "channel" if len(members) == 1 else "channels"
    return {
        "message": (
            f"'{group_name}' still has {len(members)} {noun}: {names}{tail}. "
            "A group can be released only when it is empty; move or delete these first."
        ),
        "channels": [
            {"id": m["id"], "name": m["name"], "channel_number": m.get("channel_number")}
            for m in shown
        ],
        "channel_count": len(members),
    }

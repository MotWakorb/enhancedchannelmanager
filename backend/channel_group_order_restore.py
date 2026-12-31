"""Re-apply an archived channel group order on restore (bead cajrr).

Both restore paths carry Dispatcharr's group rows as Dispatcharr served them,
so a backup taken from 0.35+ holds each group's ``sort_order``. Groups restore
by name, so their destination ids differ; after the id remap this sends the
complete order :func:`channel_group_order.archived_group_order` builds, with
groups only the destination has placed last. A backup with no order data
leaves the destination's order alone.
"""

from __future__ import annotations

import logging
from typing import Callable, Iterable, Optional

from channel_group_order import archived_group_order
from dispatcharr_feature_gates import CHANNEL_GROUP_ORDER, dispatcharr_feature_support
from log_utils import redact_exception_text

logger = logging.getLogger(__name__)


def destination_id_by_name(row: dict, destination_groups: list[dict]) -> Optional[int]:
    """The destination group with the archived row's name (groups restore by name)."""
    name = row.get("name")
    for group in destination_groups:
        if isinstance(group, dict) and name and group.get("name") == name:
            gid = group.get("id")
            return gid if isinstance(gid, int) and not isinstance(gid, bool) else None
    return None


async def apply_archived_group_order(
    client,
    archived_groups: Iterable[dict],
    destination_id_for: Callable[[dict, list[dict]], Optional[int]],
) -> Optional[str]:
    """Send the archived order; return a warning when it could not be applied.

    ``destination_id_for(archived_row, destination_groups)`` names the
    destination group an archived row was restored as: the id remap (DBAS) or
    :func:`destination_id_by_name` (the YAML restore). ``None`` when the order
    was applied or there was none to apply. Never raises: a restore keeps
    going without the order.
    """
    archived = [g for g in archived_groups if isinstance(g, dict)]
    if not any(isinstance(g.get("sort_order"), int) and not isinstance(g.get("sort_order"), bool) for g in archived):
        return None
    support = await dispatcharr_feature_support(client, CHANNEL_GROUP_ORDER)
    if not support.supported:
        logger.info("[GROUP-ORDER] Backup group order not applied: %s", support.reason)
        return f"The channel group order in this backup was not applied: {support.reason}"
    try:
        destination = list(await client.get_channel_groups() or [])
        order = archived_group_order(
            archived, lambda row: destination_id_for(row, destination), destination,
        )
        if not order:
            return None
        await client.reorder_channel_groups(order)
    except Exception as exc:  # noqa: BLE001 - the rest of the restore stands
        logger.warning("[GROUP-ORDER] Could not apply the backup's group order: %s", redact_exception_text(exc))
        return (
            "The channel group order in this backup could not be applied; "
            "the groups keep their current order. Check the ECM log for the reason."
        )
    logger.info("[GROUP-ORDER] Applied the backup's channel group order (%s groups)", len(order))
    return None

"""Re-create channel profiles from a YAML backup with their saved channels (bead gdjeu).

A YAML export carries each channel profile as Dispatcharr serves it: its name
and ``channels``, the ids of the channels it ENABLES. Dispatcharr's profile
create ignores ``channels`` and enables every channel, so a restore that sent
the saved row back as the create body re-created every profile with every
channel enabled. Measured on Dispatcharr 0.35.1: ``Kids Safe`` saved with two
of four channels came back with all four, and the restore reported success.

Dispatcharr 0.30.0 added ``start_empty`` to the create (bead 2qhk4). On such a
Dispatcharr each profile is created empty and exactly its saved channels are
enabled afterwards. A saved id names a channel on the install the export came
from. When the YAML also carries the channels section, the id is mapped to this
install's channel with the same name and number; otherwise it is used as it is,
which is right for the common case of restoring onto the same install. A saved
channel this install does not have is left out and named in a warning.

On an older Dispatcharr, or one whose version or channel list cannot be read,
a profile is created as before, with every channel enabled, and a warning says
so: there is no way to create it otherwise without changing which channels the
operator's other profiles carry.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from dispatcharr_feature_gates import CHANNEL_PROFILE_START_EMPTY, dispatcharr_feature_support
from log_utils import redact_exception_text

logger = logging.getLogger(__name__)

# Fields a saved profile row carries that are not part of a create body.
_NOT_CREATE_FIELDS = frozenset({"id", "channels"})
_CHANNEL_PAGE_SIZE = 1000
_CHANNEL_MAX_PAGES = 100


def _as_id(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _channel_key(channel: dict) -> Optional[tuple[str, Optional[float]]]:
    """A channel's identity across installs: its name and its number."""
    name = channel.get("name")
    if not isinstance(name, str) or not name:
        return None
    number = channel.get("channel_number")
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        return (name, None)
    return (name, float(number))


async def _destination_channels(client) -> list[dict]:
    """Every channel on this Dispatcharr. Raises when the list cannot be read."""
    channels: list[dict] = []
    for page in range(1, _CHANNEL_MAX_PAGES + 1):
        response = await client.get_channels(page=page, page_size=_CHANNEL_PAGE_SIZE)
        if isinstance(response, list):
            channels.extend(c for c in response if isinstance(c, dict))
            break
        if not isinstance(response, dict):
            raise ValueError("unexpected channel list shape")
        channels.extend(c for c in response.get("results") or [] if isinstance(c, dict))
        if not response.get("next"):
            break
    return channels


def _channel_resolver(
    destination: list[dict], archived_channels: Optional[list]
) -> Callable[[Any], Optional[int]]:
    """``saved channel id -> this install's channel id``, or ``None``."""
    destination_ids = {cid for c in destination if (cid := _as_id(c.get("id"))) is not None}
    archived = [c for c in archived_channels or [] if isinstance(c, dict)]
    if not archived:
        return lambda saved: saved if _as_id(saved) in destination_ids else None

    by_key: dict[tuple, Optional[int]] = {}
    for channel in destination:
        key = _channel_key(channel)
        cid = _as_id(channel.get("id"))
        if key is None or cid is None:
            continue
        # Two channels with one name and number cannot be told apart: neither is used.
        by_key[key] = None if key in by_key else cid
    key_by_source = {
        sid: key
        for channel in archived
        if (sid := _as_id(channel.get("id"))) is not None
        and (key := _channel_key(channel)) is not None
    }
    return lambda saved: by_key.get(key_by_source.get(_as_id(saved)))


def _plural(count: int, word: str) -> str:
    return "%d %s%s" % (count, word, "" if count == 1 else "s")


async def recreate_channel_profiles(
    client,
    items: list,
    archived_channels: Optional[list],
    reason_for: Callable[[str, Exception], str],
) -> list[str]:
    """Delete this install's channel profiles and re-create the saved ones.

    Args:
        client: The Dispatcharr client.
        items: The saved profile rows from the YAML.
        archived_channels: The YAML's channels section, when it has one, used to
            map saved channel ids onto this install's channels.
        reason_for: ``(action, exc) -> operator-safe reason`` for a failed call.

    Returns:
        The operator-facing warnings. Never raises for one profile's failure.
    """
    warnings: list[str] = []
    rows = [item for item in items or [] if isinstance(item, dict)]
    wants_selection = any(isinstance(row.get("channels"), list) for row in rows)

    resolve: Optional[Callable[[Any], Optional[int]]] = None
    limitation: Optional[str] = None
    if wants_selection:
        support = await dispatcharr_feature_support(client, CHANNEL_PROFILE_START_EMPTY)
        if not support.supported:
            limitation = support.reason
        else:
            try:
                destination = await _destination_channels(client)
                resolve = _channel_resolver(destination, archived_channels)
            except Exception as exc:  # noqa: BLE001 - fall back to the old create
                logger.warning(
                    "[BACKUP] Could not list channels to restore profile selections: %s",
                    redact_exception_text(exc),
                )
                limitation = "ECM could not read this Dispatcharr's channels"

    existing = await client.get_channel_profiles() or []
    for profile in existing:
        try:
            await client.delete_channel_profile(profile["id"])
        except Exception as exc:  # noqa: BLE001 - one profile's failure is a warning
            warnings.append("Failed to delete channel profile %s: %s" % (
                profile.get("name"), reason_for("delete channel profile", exc)))

    for row in rows:
        name = row.get("name")
        saved = row.get("channels")
        has_selection = isinstance(saved, list)
        create_data = {k: v for k, v in row.items() if k != "id"}
        if has_selection and resolve is not None:
            create_data = {k: v for k, v in row.items() if k not in _NOT_CREATE_FIELDS}
            create_data["start_empty"] = True
        try:
            created = await client.create_channel_profile(create_data)
        except Exception as exc:  # noqa: BLE001 - one profile's failure is a warning
            warnings.append("Failed to create channel profile %s: %s" % (
                name, reason_for("create channel profile", exc)))
            continue
        if not has_selection:
            continue
        if resolve is None:
            warnings.append(
                "Channel profile %s was restored with every channel enabled, not its "
                "%s: %s." % (name, _plural(len(saved), "saved channel"), limitation)
            )
            continue

        channel_ids: list[int] = []
        for saved_id in saved:
            dest_id = resolve(saved_id)
            if dest_id is not None and dest_id not in channel_ids:
                channel_ids.append(dest_id)
        missing = len(saved) - len(channel_ids)
        if channel_ids:
            profile_id = created.get("id") if isinstance(created, dict) else None
            try:
                await client.bulk_update_profile_channels(
                    profile_id, {"channel_ids": channel_ids, "enabled": True}
                )
            except Exception as exc:  # noqa: BLE001 - one profile's failure is a warning
                warnings.append(
                    "Channel profile %s was created with no channels: enabling its %s "
                    "failed: %s" % (
                        name, _plural(len(channel_ids), "saved channel"),
                        reason_for("enable channel profile channels", exc),
                    )
                )
                continue
        if missing:
            warnings.append(
                "Channel profile %s: %d of its %s %s not on this Dispatcharr and %s "
                "left out." % (
                    name, missing, _plural(len(saved), "saved channel"),
                    "is" if missing == 1 else "are", "was" if missing == 1 else "were",
                )
            )
    return warnings

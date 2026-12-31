"""Channel groups left out of the "channels without streams" warning (bead r8wd3).

Some channels sit with no streams on purpose: event channels between events,
made by Event Sync or by Teamarr. They inflated the Channels pane's "N channels
without streams" warning and each carried an amber "0 streams" badge. An admin
can now list groups whose channels the warning skips. Their rows keep the
"0 streams" text in a neutral style. Nothing else reads the list: the stream
prober and the other diagnostics count every channel as before.

Storage is two settings (no table, so backups carry them with settings.json):

* ``stream_warning_excluded_groups``: ``[{"id": int, "name": str}]``.
* ``stream_warning_exclusions_dropped``: entries ECM had to drop, each with a
  ``reason``, kept until an admin dismisses them, so the drop is visible.

Dispatcharr group ids are not stable across instances: after a restore onto
another Dispatcharr, or a new install, an id can name a different group. So an
entry applies only while the id and the name still agree. When they disagree
the entry is re-bound by name (the group got a new id), and when the name is
gone too it is dropped with a notice, never applied to whatever group now holds
the id. A rename made in ECM updates the stored name; a rename made directly in
Dispatcharr cannot be told apart from a reused id, so it is dropped with a
notice naming both. Same precedent as the hidden-groups list
(``routers/channel_groups.py``, ``get_channel_groups``).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

SETTING = "stream_warning_excluded_groups"
DROPPED_SETTING = "stream_warning_exclusions_dropped"

MAX_EXCLUDED_GROUPS = 500
MAX_DROPPED_NOTICES = 50
_MAX_NAME_LENGTH = 255

# One writer at a time: reconcile-on-read, edits and rename updates all
# read-modify-write the same two settings.
_lock = asyncio.Lock()


def _entry(group_id, name) -> Optional[dict]:
    if isinstance(group_id, bool) or not isinstance(group_id, int) or group_id < 1:
        return None
    if not isinstance(name, str) or not name.strip():
        return None
    return {"id": group_id, "name": name[:_MAX_NAME_LENGTH]}


def stored_entries(settings) -> list[dict]:
    """The stored list, with malformed entries skipped."""
    raw = getattr(settings, SETTING, None) or []
    entries = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            entry = _entry(item.get("id"), item.get("name"))
            if entry is not None:
                entries.append(entry)
    return entries


def stored_dropped(settings) -> list[dict]:
    raw = getattr(settings, DROPPED_SETTING, None) or []
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def _live_index(live_groups: Iterable) -> tuple[dict[int, str], dict[str, list[int]]]:
    by_id: dict[int, str] = {}
    by_name: dict[str, list[int]] = {}
    for group in live_groups or []:
        if not isinstance(group, dict):
            continue
        entry = _entry(group.get("id"), group.get("name"))
        if entry is None:
            continue
        by_id[entry["id"]] = entry["name"]
        by_name.setdefault(entry["name"], []).append(entry["id"])
    return by_id, by_name


def reconcile(stored: list[dict], live_groups: Iterable) -> tuple[list[dict], list[dict]]:
    """Return ``(kept, dropped)`` for ``stored`` against Dispatcharr's groups.

    Kept entries carry the live id. Dropped entries carry a ``reason``.
    """
    by_id, by_name = _live_index(live_groups)
    kept: list[dict] = []
    dropped: list[dict] = []
    seen: set[int] = set()
    for entry in stored:
        group_id, name = entry["id"], entry["name"]
        if by_id.get(group_id) == name:
            resolved = group_id
        else:
            candidates = by_name.get(name, [])
            if len(candidates) == 1:
                resolved = candidates[0]
                logger.info(
                    "[STREAM-WARNING] Excluded group %r moved from id %s to id %s",
                    name, group_id, resolved,
                )
            else:
                if len(candidates) > 1:
                    reason = (
                        f'More than one channel group is named "{name}", so ECM cannot tell '
                        "which one was excluded."
                    )
                elif group_id in by_id:
                    reason = (
                        f'No channel group is named "{name}" any more. Its old id now belongs '
                        f'to "{by_id[group_id]}", which may be the same group renamed in '
                        "Dispatcharr or a different group; ECM does not guess. Add it again "
                        "if it should be excluded."
                    )
                else:
                    reason = f'No channel group named "{name}" exists in Dispatcharr.'
                dropped.append({"id": group_id, "name": name, "reason": reason})
                continue
        if resolved in seen:
            continue
        seen.add(resolved)
        kept.append({"id": resolved, "name": name})
    return kept, dropped


def _save(current, kept: list[dict], dropped: list[dict]) -> None:
    from config import save_settings

    updated = current.model_copy(update={SETTING: kept, DROPPED_SETTING: dropped[:MAX_DROPPED_NOTICES]})
    save_settings(updated)


def view(kept: list[dict], dropped: list[dict]) -> dict:
    return {"groups": kept, "dropped": dropped}


async def read_reconciled(client) -> dict:
    """Reconcile the stored list against Dispatcharr, persist, and return it.

    Raises whatever reading the groups raises: an unverified list is never
    returned, so a stale id cannot be applied.
    """
    from config import get_settings

    live = await client.get_channel_groups()
    async with _lock:
        current = get_settings()
        stored = stored_entries(current)
        previous_dropped = stored_dropped(current)
        kept, newly_dropped = reconcile(stored, live)
        if kept != stored or newly_dropped:
            if newly_dropped:
                logger.warning(
                    "[STREAM-WARNING] Dropped %d excluded group(s) that no longer resolve: %s",
                    len(newly_dropped), [(d["id"], d["name"]) for d in newly_dropped],
                )
            dropped = newly_dropped + previous_dropped
            _save(current, kept, dropped)
            return view(kept, dropped[:MAX_DROPPED_NOTICES])
        return view(kept, previous_dropped)


class ExclusionUpdateError(ValueError):
    """An edit names a group that cannot be excluded."""


async def update(
    client,
    *,
    group_ids: Optional[list[int]] = None,
    add: Optional[list[int]] = None,
    remove: Optional[list[int]] = None,
    dismiss_dropped: bool = False,
) -> tuple[dict, list[dict], list[dict]]:
    """Apply an edit; return ``(view, before, after)``.

    ``group_ids`` replaces the list; ``add``/``remove`` change it. Every id
    added must be a live Dispatcharr group; its current name is stored.
    """
    from config import get_settings

    live = await client.get_channel_groups()
    by_id, _ = _live_index(live)
    async with _lock:
        current = get_settings()
        before = stored_entries(current)
        kept, newly_dropped = reconcile(before, live)
        dropped = newly_dropped + stored_dropped(current)
        if dismiss_dropped:
            dropped = []
        if group_ids is not None:
            wanted = list(dict.fromkeys(group_ids))
        else:
            removing = set(remove or [])
            wanted = [entry["id"] for entry in kept if entry["id"] not in removing]
            wanted += [gid for gid in dict.fromkeys(add or []) if gid not in wanted]
        unknown = [gid for gid in wanted if gid not in by_id]
        if unknown:
            raise ExclusionUpdateError(
                "No channel group with id "
                + ", ".join(str(gid) for gid in unknown)
                + " exists in Dispatcharr. Nothing was changed."
            )
        if len(wanted) > MAX_EXCLUDED_GROUPS:
            raise ExclusionUpdateError(
                f"At most {MAX_EXCLUDED_GROUPS} groups can be excluded. Nothing was changed."
            )
        after = [{"id": gid, "name": by_id[gid]} for gid in wanted]
        _save(current, after, dropped)
        return view(after, dropped[:MAX_DROPPED_NOTICES]), before, after


def is_excluded(settings, group_id: int) -> bool:
    return any(entry["id"] == group_id for entry in stored_entries(settings))


async def record_rename(group_id: int, old_name: Optional[str], new_name) -> bool:
    """Keep an excluded group excluded across a rename made in ECM.

    Only when the stored name is the group's name just before the rename,
    so a stale id is never re-bound to a different group.
    """
    from config import get_settings

    entry = _entry(group_id, new_name)
    if entry is None or not old_name:
        return False
    async with _lock:
        current = get_settings()
        stored = stored_entries(current)
        changed = False
        for item in stored:
            if item["id"] == group_id and item["name"] == old_name and old_name != entry["name"]:
                item["name"] = entry["name"]
                changed = True
        if changed:
            _save(current, stored, stored_dropped(current))
            logger.info(
                "[STREAM-WARNING] Excluded group %s renamed %r -> %r", group_id, old_name, entry["name"],
            )
        return changed

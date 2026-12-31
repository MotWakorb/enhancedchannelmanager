"""Channel group order: the rules ECM keeps when it sends Dispatcharr an order.

Bead ``enhancedchannelmanager-cajrr``. Dispatcharr 0.35 ranks channel groups
with ``sort_order``; that rank is the category order IPTV apps show (the Xtream
Codes ``get_live_categories`` list). ``POST /api/channels/groups/reorder/`` is a
FULL replace: every group it is not given loses its rank, and an empty list
un-ranks every group (recorded live, ``dispatcharr_v019_shapes_recorded.json``
-> ``channel_group_custom_and_order``). So:

* ECM always sends the complete list of groups, hidden and empty ones included.
  A request to move some groups places them into the slots those groups hold in
  the complete current order, and every other group keeps its slot
  (:func:`merge_group_order`).
* An empty list is never sent except by an explicit Reset.
* A restore re-applies the archived order after the id remap, with groups only
  the destination has placed last (:func:`archived_group_order`). A backup with
  no order data leaves the order alone.

The current order is the one Dispatcharr's own category list uses
(``apps/output/views.py`` ``xc_get_live_categories`` on 0.35.1): ``sort_order``
ascending with unranked groups last, then the lowest channel number, then id.
"""

from __future__ import annotations

from typing import Callable, Iterable, Optional


class GroupOrderError(ValueError):
    """A requested order ECM refuses to send; the message says why, by id."""


def _int_id(row: dict) -> Optional[int]:
    value = row.get("id") if isinstance(row, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _rank(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _number(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _order_key(row: dict) -> tuple:
    rank = _rank(row.get("sort_order"))
    number = _number(row.get("min_channel_number"))
    return (
        rank is None, rank if rank is not None else 0,
        number is None, number if number is not None else 0.0,
        _int_id(row),
    )


def effective_group_order(groups: Iterable[dict]) -> list[int]:
    """Every group id in the order Dispatcharr's category list shows them."""
    rows = [g for g in groups if _int_id(g) is not None]
    return [_int_id(g) for g in sorted(rows, key=_order_key)]


def merge_group_order(current: list[int], requested: list[int]) -> list[int]:
    """The complete order with ``requested`` placed in the slots its members hold.

    Raises :class:`GroupOrderError` for an empty request (use Reset), a
    duplicate, or an id that is not a current group.
    """
    if not requested:
        raise GroupOrderError(
            "An empty group list would reset the order of every group; use Reset to do that."
        )
    seen: set[int] = set()
    duplicates = sorted({gid for gid in requested if gid in seen or seen.add(gid)})
    if duplicates:
        raise GroupOrderError(
            f"Each group may appear once; repeated: {', '.join(str(g) for g in duplicates)}."
        )
    known = set(current)
    unknown = [gid for gid in requested if gid not in known]
    if unknown:
        raise GroupOrderError(
            f"No such channel group: {', '.join(str(g) for g in unknown)}."
        )
    moving = set(requested)
    placed = iter(requested)
    return [next(placed) if gid in moving else gid for gid in current]


def archived_group_order(
    archived_groups: Iterable[dict],
    destination_id_for: Callable[[dict], Optional[int]],
    destination_groups: Iterable[dict],
) -> Optional[list[int]]:
    """The complete destination order a restore sends, or ``None`` to leave it alone.

    ``destination_id_for`` maps an archived row to the destination group id it
    was restored as (the id remap, or a match by name); ``None`` when it has no
    destination group. Archived groups with a rank come first, in rank order;
    then archived groups without one, in the archive's own effective order; then
    groups only the destination has, in the destination's current order.
    ``None`` when no archived group carries a rank (a backup from before 0.35,
    or one whose order was reset).
    """
    archived = [g for g in archived_groups if isinstance(g, dict)]
    if not any(_rank(g.get("sort_order")) is not None for g in archived):
        return None
    destination_order = effective_group_order(destination_groups)
    destination_ids = set(destination_order)
    order: list[int] = []
    taken: set[int] = set()
    for row in sorted(archived, key=_order_key):
        dest_id = destination_id_for(row)
        if dest_id is None or dest_id not in destination_ids or dest_id in taken:
            continue
        order.append(dest_id)
        taken.add(dest_id)
    order.extend(gid for gid in destination_order if gid not in taken)
    return order

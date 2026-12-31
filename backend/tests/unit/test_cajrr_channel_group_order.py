"""bead enhancedchannelmanager-cajrr: the pure group-order rules.

Dispatcharr 0.35's ``POST /api/channels/groups/reorder/`` is a FULL replace:
every group it is not given loses its rank, and an empty list un-ranks every
group (recorded live, ``dispatcharr_v019_shapes_recorded.json`` ->
``channel_group_custom_and_order``). So ECM never sends a partial list: it
places the groups it was asked to move into the slots those groups hold in
the complete current order, and every other group (hidden, empty, unlisted)
keeps its slot.

The current order is the one Dispatcharr's Xtream Codes category list uses
(``apps/output/views.py`` ``xc_get_live_categories`` on 0.35.1):
``sort_order`` ascending with unranked groups last, then the lowest channel
number, then id.
"""

import json
from pathlib import Path

import pytest

from channel_group_order import (
    GroupOrderError,
    archived_group_order,
    effective_group_order,
    merge_group_order,
)

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "dispatcharr_v019_shapes_recorded.json"


def _recorded(exchange: str):
    data = json.loads(FIXTURE.read_text())
    return data["shapes"]["channel_group_custom_and_order"]["exchanges"][exchange]["body"]


def _g(gid, sort_order=None, min_number=None, name=None):
    return {
        "id": gid,
        "name": name or f"Group {gid}",
        "sort_order": sort_order,
        "min_channel_number": min_number,
    }


class TestEffectiveOrder:

    def test_ranked_groups_first_by_rank(self):
        groups = [_g(1, 2), _g(2, None, 1.0), _g(3, 0), _g(4, 1)]
        assert effective_group_order(groups) == [3, 4, 1, 2]

    def test_unranked_groups_by_lowest_channel_number_then_id(self):
        groups = [_g(5), _g(4, None, 300.0), _g(3, None, 100.0), _g(2)]
        assert effective_group_order(groups) == [3, 4, 2, 5]

    def test_the_recorded_list_after_reorder_reads_back_in_the_sent_order(self):
        sent = [3, 4, 2, 5, 6, 1]
        assert effective_group_order(_recorded("groups_list_after_reorder")) == sent

    def test_rows_without_an_integer_id_are_ignored(self):
        groups = [_g(1), {"name": "no id"}, {"id": "7", "name": "string id"}]
        assert effective_group_order(groups) == [1]


class TestMerge:

    def test_a_moved_subset_takes_the_slots_its_members_held(self):
        # Complete order 1..6; ECM shows only 2, 4, 6 (the rest hidden/empty).
        current = [1, 2, 3, 4, 5, 6]
        assert merge_group_order(current, [6, 2, 4]) == [1, 6, 3, 2, 5, 4]

    def test_the_complete_list_is_always_sent(self):
        current = [10, 20, 30, 40]
        merged = merge_group_order(current, [30, 20])
        assert sorted(merged) == sorted(current)
        assert merged == [10, 30, 20, 40]

    def test_a_full_list_is_taken_as_given(self):
        assert merge_group_order([1, 2, 3], [3, 1, 2]) == [3, 1, 2]

    def test_an_empty_request_is_refused_never_sent_as_a_reset(self):
        with pytest.raises(GroupOrderError) as excinfo:
            merge_group_order([1, 2, 3], [])
        assert "Reset" in str(excinfo.value)

    def test_a_duplicate_is_refused_by_id(self):
        with pytest.raises(GroupOrderError) as excinfo:
            merge_group_order([1, 2, 3], [2, 2])
        assert "2" in str(excinfo.value)

    def test_an_unknown_group_is_refused_by_id(self):
        with pytest.raises(GroupOrderError) as excinfo:
            merge_group_order([1, 2, 3], [2, 99])
        assert "99" in str(excinfo.value)


class TestArchivedOrder:
    """Restore: re-apply the archived order after the id remap."""

    def test_a_backup_without_order_data_leaves_the_order_alone(self):
        archived = [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}]
        assert archived_group_order(archived, lambda row: row["id"], [_g(1), _g(2)]) is None

    def test_a_backup_whose_groups_are_all_unranked_leaves_the_order_alone(self):
        archived = [_g(1), _g(2)]
        assert archived_group_order(archived, lambda row: row["id"], [_g(1), _g(2)]) is None

    def test_ranked_then_unranked_archived_then_destination_only_last(self):
        archived = [
            _g(101, 1, name="News"),
            _g(102, 0, name="Sports"),
            _g(103, None, 500.0, name="Movies"),
            _g(104, None, 100.0, name="Kids"),
        ]
        dest_ids = {101: 11, 102: 12, 103: 13, 104: 14}
        destination = [
            _g(11), _g(12), _g(13), _g(14),
            _g(20, None, 900.0, name="Dest only B"),
            _g(19, None, 50.0, name="Dest only A"),
        ]
        order = archived_group_order(archived, lambda row: dest_ids.get(row["id"]), destination)
        assert order == [12, 11, 14, 13, 19, 20]

    def test_archived_groups_that_did_not_resolve_are_skipped(self):
        archived = [_g(1, 0), _g(2, 1)]
        destination = [_g(50), _g(51)]
        order = archived_group_order(archived, lambda row: {1: 50}.get(row["id"]), destination)
        assert order == [50, 51]

    def test_two_archived_rows_resolving_to_one_destination_group_appear_once(self):
        archived = [_g(1, 0), _g(2, 1)]
        destination = [_g(50)]
        assert archived_group_order(archived, lambda row: 50, destination) == [50]

    def test_a_resolved_id_the_destination_does_not_have_is_skipped(self):
        archived = [_g(1, 0)]
        destination = [_g(50)]
        assert archived_group_order(archived, lambda row: 77, destination) == [50]

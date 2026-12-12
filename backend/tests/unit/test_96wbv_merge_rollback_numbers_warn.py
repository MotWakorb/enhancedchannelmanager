"""Rolling back a run that merged streams restores its channel numbers the
way it restores its other fields (bead enhancedchannelmanager-96wbv).

Bead hjtln.8 put a merged run's channel numbers back only when Dispatcharr
still had the channel on the number the run left; a number somebody changed
after the run was left as found. Policy decision of 2026-12-05: rollback rolls back.
A number goes back to its pre-run value like the logo, tvg_id, EPG and stream
profile fields do (bead hjtln.30): a later change it replaces is listed in
``overwritten_field_changes``, and a number is skipped, in
``skipped_field_restores``, only when restoring it is impossible.

Dispatcharr allows two channels on one number (``channel_number`` is a
non-unique float; see ``backend/channel_number.py``), so a restored number
that another channel currently uses is restored anyway and listed in
``number_collisions``, in the preview and in the result.

These tests go through the real ``rollback_execution`` and
``preview_rollback`` with the run's journal rows written to the test
database the way ``/run/commit`` writes them. Only Dispatcharr is faked.
"""
from unittest.mock import AsyncMock

import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, _http_error, _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import BAD_GATEWAY
from tests.unit.test_hjtln30_merge_rollback_restores_fields import (
    FieldDispatcharr, _merged_run, _overwrite, _record, _stored,
)

OTHER = 4
NEIGHBOUR = 77


def _number(cid, previous, written=None):
    return _record(
        cid, {"channel_number": previous},
        None if written is None else {"channel_number": written},
    )


class ListingDispatcharr(FieldDispatcharr):
    """The field fake, plus the paged channel listing and channels the run
    never touched (``others``: ``{id: number}``)."""

    def __init__(self, numbers, others=None, fields=None, channels=None):
        super().__init__(fields or {}, channels)
        self.numbers.update(numbers)
        for cid, number in (others or {}).items():
            self.channels[cid] = []
            self.numbers[cid] = number
        self.get_channels = AsyncMock(side_effect=self._list)

    async def _list(self, page=1, page_size=100, **_):
        rows = [
            {"id": cid, "name": f"ch-{cid}", "channel_number": self.numbers.get(cid)}
            for cid in sorted(self.channels)
        ]
        start = (page - 1) * page_size
        return {"count": len(rows), "results": rows[start:start + page_size]}


def _collision(cid, number, other):
    return {
        "channelId": cid, "channelName": f"ch-{cid}", "number": number,
        "otherChannelId": other, "otherChannelName": f"ch-{other}",
    }


class TestANumberChangedSinceTheRunIsRestored:

    @pytest.mark.asyncio
    async def test_it_is_restored_and_the_later_number_reported(self, db):
        execution_id = _merged_run(db, [_number(OTHER, 9, 130)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 555})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.numbers[OTHER] == 9
        assert result["overwritten_field_changes"] == [
            _overwrite(OTHER, "channel_number", 555, 9, run=130),
        ]
        assert result["skipped_field_restores"] == []
        assert result["skipped_number_restores"] == []
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_the_runs_own_number_is_not_a_later_change(self, db):
        """Read back as a float (130.0) it is still the number the run left."""
        execution_id = _merged_run(db, [_number(OTHER, 9, 130)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 130.0})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.numbers[OTHER] == 9
        assert result["overwritten_field_changes"] == []

    @pytest.mark.asyncio
    async def test_numbers_are_compared_on_the_tenths_grid(self, db):
        """The comparison every numbering baseline check makes
        (``numbers_match_baseline``): float dust is the same number."""
        execution_id = _merged_run(db, [_number(OTHER, 9, 12.8)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 0.1 + 12.7})
        assert client.numbers[OTHER] != 12.8

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.numbers[OTHER] == 9
        assert result["overwritten_field_changes"] == []

    @pytest.mark.asyncio
    async def test_a_move_onto_an_intermediate_number_is_restored_and_reported(self, db):
        """7 -> 120 -> 130, then an operator chose 120. The chain goes back to
        7 and the later 120 is reported once, against the run's final 130."""
        execution_id = _merged_run(db, [_number(OTHER, 7, 120), _number(OTHER, 120, 130)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 120})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.numbers[OTHER] == 7
        assert result["overwritten_field_changes"] == [
            _overwrite(OTHER, "channel_number", 120, 7, run=130),
        ]

    @pytest.mark.asyncio
    async def test_a_number_recorded_before_the_baseline_is_restored(self, db):
        """A record saved before build 0121 has no ``written`` number. It is
        restored, and a value different from the pre-run one is reported as
        possibly the run's own."""
        execution_id = _merged_run(db, [_number(OTHER, 9)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 555})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.numbers[OTHER] == 9
        assert result["overwritten_field_changes"] == [
            _overwrite(OTHER, "channel_number", 555, 9, reason="no_baseline"),
        ]

    @pytest.mark.asyncio
    async def test_the_landed_number_is_marked_for_a_retry(self, db):
        execution_id = _merged_run(db, [_number(OTHER, 9, 130)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 555})

        await ChannelPipelineEngine(client).rollback_execution(execution_id)

        stored = _stored(db, execution_id)[1]
        assert stored["number_restored"] is True
        assert stored["restored_fields"] == ["channel_number"]


class TestMarksFromBeforeThisBead:

    @pytest.mark.asyncio
    async def test_a_number_an_earlier_attempt_marked_is_not_written_again(self, db):
        """An attempt made before bead 96wbv marked a landed number
        ``number_restored`` only. A retry must not write it again (here it
        would put 120 back over the 7 that attempt restored)."""
        done = {**_number(OTHER, 120, 130), "number_restored": True}
        execution_id = _merged_run(db, [_number(OTHER, 7, 120), done])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 120})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert [c.args for c in client.update_channel.await_args_list if c.args[0] == OTHER] == [
            (OTHER, {"channel_number": 7}),
        ]
        assert client.numbers[OTHER] == 7
        assert result["overwritten_field_changes"] == []


class TestOnlyTheImpossibleIsSkipped:

    @pytest.mark.asyncio
    async def test_a_channel_deleted_since_the_run(self, db):
        execution_id = _merged_run(db, [_number(OTHER, 9, 130)])
        client = ListingDispatcharr({}, channels={CHANNEL: [10, 40]})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert result["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "channel_number",
            "previousValue": 9, "reason": "channel_deleted",
        }]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_refused_number(self, db):
        execution_id = _merged_run(db, [_number(OTHER, 9, 130)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 130})
        writes = client.update_channel.side_effect

        async def refuse_numbers(cid, payload):
            if "channel_number" in payload:
                raise _http_error(400, "PATCH", f"/api/channels/channels/{cid}/")
            return await writes(cid, payload)

        client.update_channel.side_effect = refuse_numbers

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.numbers[OTHER] == 130
        assert result["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "channel_number",
            "previousValue": 9, "reason": "rejected", "statusCode": 400,
        }]
        assert result["number_collisions"] == []

    @pytest.mark.asyncio
    async def test_a_failed_write_is_retryable(self, db):
        execution_id = _merged_run(db, [_number(OTHER, 9, 130)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 130})
        writes = client.update_channel.side_effect

        async def fail_numbers(cid, payload):
            if "channel_number" in payload:
                raise BAD_GATEWAY
            return await writes(cid, payload)

        client.update_channel.side_effect = fail_numbers

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is False
        assert result["retryable"] is True
        assert result["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "channel_number",
            "previousValue": 9, "reason": "restore_failed",
        }]
        assert _status(db, execution_id) == "completed"


class TestNumberCollisions:

    @pytest.mark.asyncio
    async def test_a_restored_number_another_channel_uses_is_restored_and_listed(self, db):
        execution_id = _merged_run(db, [_number(OTHER, 9, 130)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 130}, others={NEIGHBOUR: 9.0})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["number_collisions_checked"] is True
        assert preview["number_collisions"] == [_collision(OTHER, 9, NEIGHBOUR)]
        client.update_channel.assert_not_awaited()

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.numbers[OTHER] == 9
        assert result["number_collisions_checked"] is True
        assert result["number_collisions"] == [_collision(OTHER, 9, NEIGHBOUR)]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_every_page_of_channels_is_checked(self, db):
        execution_id = _merged_run(db, [_number(OTHER, 9, 130)])
        others = {1000 + i: 500 + i for i in range(150)}
        others[1149] = 9
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 130}, others=others)

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["number_collisions"] == [_collision(OTHER, 9, 1149)]

    @pytest.mark.asyncio
    async def test_a_channel_this_rollback_moves_off_the_number_is_no_collision(self, db):
        """A swap: the run moved 3 from 9 to 20 and 4 from 20 to 9. Each goes
        back to the number the other is leaving."""
        execution_id = _merged_run(db, [_number(CHANNEL, 9, 20), _number(OTHER, 20, 9)])
        client = ListingDispatcharr({CHANNEL: 20, OTHER: 9})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)
        assert preview["number_collisions"] == []

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert client.numbers == {CHANNEL: 9, OTHER: 20}
        assert result["number_collisions"] == []

    @pytest.mark.asyncio
    async def test_a_channel_the_rollback_deletes_is_no_collision(self, db):
        execution_id = _merged_run(
            db, [_number(OTHER, 9, 130)],
            created=[{"type": "channel", "id": 900, "name": "New"}],
        )
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 130}, others={900: 9})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["number_collisions"] == []

    @pytest.mark.asyncio
    async def test_an_unnumbered_restore_collides_with_nothing(self, db):
        """Channel 4 goes back to no number, as channel 77 has; two channels
        with no number do not share one. (Channel 3's numbered restore makes
        the check read the channel list.)"""
        execution_id = _merged_run(db, [_number(OTHER, None, 130), _number(CHANNEL, 9, 20)])
        client = ListingDispatcharr({CHANNEL: 20, OTHER: 130}, others={NEIGHBOUR: None})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        client.get_channels.assert_awaited()
        assert preview["number_collisions_checked"] is True
        assert preview["number_collisions"] == []

    @pytest.mark.asyncio
    async def test_a_listing_that_fails_is_reported_unchecked_and_does_not_stop_the_rollback(self, db):
        execution_id = _merged_run(db, [_number(OTHER, 9, 130)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 130})
        client.get_channels.side_effect = BAD_GATEWAY

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)
        assert preview["number_collisions_checked"] is False
        assert preview["number_collisions"] == []

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert result["success"] is True
        assert client.numbers[OTHER] == 9
        assert result["number_collisions_checked"] is False

    @pytest.mark.asyncio
    async def test_no_listing_when_no_number_is_restored(self, db):
        execution_id = _merged_run(db, [_record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"})])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 1}, fields={OTHER: {"tvg_id": "b"}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        client.get_channels.assert_not_awaited()
        assert result["number_collisions_checked"] is True
        assert result["number_collisions"] == []


class TestThePreviewListsNumbers:

    @pytest.mark.asyncio
    async def test_the_preview_lists_number_overwrites_and_writes_nothing(self, db):
        execution_id = _merged_run(db, [_number(OTHER, 9, 130), _number(5, 11, 140)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 555})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["field_restores_checked"] is True
        assert preview["overwritten_field_changes"] == [
            _overwrite(OTHER, "channel_number", 555, 9, run=130),
        ]
        assert preview["skipped_field_restores"] == [{
            "channelId": 5, "channelName": "ch-5", "field": "channel_number",
            "previousValue": 11, "reason": "channel_deleted",
        }]
        client.update_channel.assert_not_awaited()
        assert client.numbers[OTHER] == 555
        assert [r.get("number_restored") for r in _stored(db, execution_id)] == [None] * 3


class TestMergedRunStreamsAreNotListed:

    @pytest.mark.asyncio
    async def test_the_journal_unmerge_keeps_later_streams_so_nothing_is_listed(self, db):
        """Review M1 is about runs that merged nothing. The journal unmerge
        removes only the streams the run added, so nothing later is lost and
        ``stream_list_changes`` stays empty (the key is there)."""
        execution_id = _merged_run(db, [_number(OTHER, 9, 130)])
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 130})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)
        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert preview["stream_list_changes"] == []
        assert result["stream_list_changes"] == []


def _naive_collisions(channels, restored, deleted):
    """The round-0 quadratic rule, kept here as the reference the indexed
    lookup must match."""
    from channel_number_apply import same_channel_number

    final = {c["id"]: c["channel_number"] for c in channels if c["id"] not in deleted}
    names = {c["id"]: c["name"] for c in channels}
    for cid, (_, number) in restored.items():
        final[cid] = number
    out = []
    for cid in sorted(restored):
        name, number = restored[cid]
        for other in sorted(o for o, n in final.items() if o != cid and same_channel_number(number, n)):
            out.append({"channelId": cid, "channelName": name, "number": number,
                        "otherChannelId": other, "otherChannelName": names.get(other)})
    return out


class _Listing:
    def __init__(self, channels, count=True):
        self.rows = channels
        self.count = count

    async def get_channels(self, page=1, page_size=100, **_):
        start = (page - 1) * page_size
        body = {"results": self.rows[start:start + page_size]}
        if self.count:
            body["count"] = len(self.rows)
        return body


class TestCollisionLookupIsLinear:
    """Review M2 (round 1): the collision check compared every restored
    number with every channel. It now indexes the channels by number once."""

    @pytest.mark.asyncio
    async def test_the_indexed_lookup_matches_the_pairwise_rule(self):
        import random

        rng = random.Random(96)
        values = [None, 5, 5.0, 7.3, 7.30000001, 0.1 + 0.7, 0.8, 12, 12.05, "x"]
        channels = [
            {"id": i, "name": f"c{i}", "channel_number": rng.choice(values)} for i in range(300)
        ]
        deleted = set(rng.sample(range(300), 20))
        # A channel the rollback deletes is never also renumbered by it.
        restored = {
            i: (f"c{i}", rng.choice(values))
            for i in rng.sample([i for i in range(320) if i not in deleted], 60)
        }
        engine = ChannelPipelineEngine(_Listing(channels))

        checked, collisions = await engine._number_collisions(restored, deleted)

        assert checked is True
        assert collisions == _naive_collisions(channels, restored, deleted)

    @staticmethod
    async def _traced_collisions(channel_count, restore_count):
        """Run the check and count the Python work it did.

        The count is every function call and executed line in the two modules
        that hold the check (the engine and ``channel_number_apply``), so it
        is the same on a fast laptop and a loaded CI runner. A wall-clock
        bound here failed on a shared runner (0.899s against 0.5s) while the
        code was unchanged; the work done does not vary with the machine.
        """
        import sys

        import channel_number_apply
        import channel_pipeline_engine

        counted = {channel_pipeline_engine.__file__, channel_number_apply.__file__}
        events = 0

        def local(frame, event, arg):
            nonlocal events
            events += 1
            return local

        def glob(frame, event, arg):
            nonlocal events
            if frame.f_code.co_filename in counted:
                events += 1
                return local
            return None

        channels = [
            {"id": i, "name": f"c{i}", "channel_number": i} for i in range(channel_count)
        ]
        restored = {
            i: (f"c{i}", channel_count - i) for i in range(1, restore_count + 1)
        }
        engine = ChannelPipelineEngine(_Listing(channels))

        previous = sys.gettrace()
        sys.settrace(glob)
        try:
            checked, collisions = await engine._number_collisions(restored, set())
        finally:
            sys.settrace(previous)
        return events, checked, collisions

    @pytest.mark.asyncio
    async def test_ten_thousand_channels_and_a_thousand_restores_is_linear(self):
        """The work for 10x the channels and 10x the restores is about 10x,
        not 100x. A pairwise scan of restores against channels does the
        latter, so this fails on it; a stopwatch bound could not tell a
        slow runner from a slow algorithm."""
        small_events, small_checked, small_collisions = await self._traced_collisions(1_000, 100)
        big_events, checked, collisions = await self._traced_collisions(10_000, 1_000)

        assert small_checked is True
        assert len(small_collisions) == 100
        assert checked is True
        assert len(collisions) == 1_000
        # Both inputs grew 10x. Linear work grows about 10x (a little less,
        # since per-call overhead is fixed); a quadratic scan grows about 100x.
        growth = big_events / small_events
        assert growth < 15, (small_events, big_events, growth)
        # And the work is a small constant per channel or restore, not a
        # scan of one against the other (a pairwise scan is 10 million steps).
        assert big_events < 100 * (10_000 + 1_000), big_events


class TestCollisionEdgeCases:

    @pytest.mark.asyncio
    async def test_a_created_channel_whose_delete_failed_still_holds_its_number(self, db):
        """Review L2a: only channels the rollback actually deleted are left
        out; one whose delete failed is still on its number."""
        execution_id = _merged_run(
            db, [_number(OTHER, 9, 130)],
            created=[{"type": "channel", "id": 900, "name": "New"}],
        )
        client = ListingDispatcharr({CHANNEL: 0, OTHER: 130}, others={900: 9})
        client.delete_channel.side_effect = BAD_GATEWAY

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is False
        assert client.numbers[OTHER] == 9
        assert result["number_collisions"] == [_collision(OTHER, 9, 900)]

    @pytest.mark.asyncio
    async def test_a_listing_without_a_count_is_unchecked(self):
        """Review L2b: without ``count`` the first page cannot be known to be
        the last, so the check is reported as not made."""
        channels = [{"id": i, "name": f"c{i}", "channel_number": i} for i in range(150)]
        engine = ChannelPipelineEngine(_Listing(channels, count=False))

        checked, collisions = await engine._number_collisions({1: ("c1", 120)}, set())

        assert checked is False
        assert collisions == []

"""Rolling back a run that merged nothing restores, warns and reports like a
run that merged streams (bead enhancedchannelmanager-rmjpm).

A no-snapshot run that merged no stream rolled back by writing each recorded
channel state back blind: fields were overwritten with no check and no
report, and a channel number changed after the run was left as found (bead
wbqlf). Policy decision of 2026-12-05: a rollback rolls back, warns first, and
reports. That path now uses the same code as the merged path (beads hjtln.30
and 96wbv): stream lists recorded on the run are written back as before, and
every other recorded field, channel number included, goes through the field
restore, so later changes are restored over and listed, impossible restores
are listed, and restored numbers another channel uses are listed. The
read-only preview covers it too.

These tests go through the real ``rollback_execution`` and
``preview_rollback`` against the test database. Only Dispatcharr is faked.
"""
from datetime import datetime

import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution, ChannelPipelineSnapshot
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import BAD_GATEWAY
from tests.unit.test_hjtln30_merge_rollback_restores_fields import _overwrite, _record, _stored
from tests.unit.test_96wbv_merge_rollback_numbers_warn import (
    ListingDispatcharr, _collision, _number,
)

CH = 3
OTHER = 4
NEIGHBOUR = 77


def _unmerged_run(db, records, created=(), snapshot=False):
    """A finished run with no snapshot (unless asked) and no journal rows:
    it merged nothing."""
    session = db()
    try:
        execution = ChannelPipelineExecution(
            mode="execute", triggered_by="api", status="completed",
            started_at=datetime.utcnow(), completed_at=datetime.utcnow(),
        )
        execution.set_created_entities(list(created))
        execution.set_modified_entities(list(records))
        session.add(execution)
        session.commit()
        execution_id = execution.id
        if snapshot:
            session.add(ChannelPipelineSnapshot(execution_id=execution_id))
            session.commit()
        return execution_id
    finally:
        session.close()


def _client(numbers, fields=None, others=None, channels=None):
    return ListingDispatcharr(
        numbers, others=others, fields=fields,
        channels=channels if channels is not None else {CH: [10], OTHER: []},
    )


class TestLaterChangesAreRestoredAndReported:

    @pytest.mark.asyncio
    async def test_a_number_changed_since_the_run_is_restored_and_reported(self, db):
        execution_id = _unmerged_run(db, [_number(OTHER, 9, 130)])
        client = _client({CH: 1, OTHER: 555})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.numbers[OTHER] == 9
        assert result["overwritten_field_changes"] == [
            _overwrite(OTHER, "channel_number", 555, 9, run=130),
        ]
        assert result["skipped_number_restores"] == []
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_field_changed_since_the_run_is_restored_and_reported(self, db):
        execution_id = _unmerged_run(db, [_record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"})])
        client = _client({CH: 1, OTHER: 2}, fields={OTHER: {"tvg_id": "mine"}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.fields[OTHER] == {"tvg_id": "a"}
        assert result["overwritten_field_changes"] == [
            _overwrite(OTHER, "tvg_id", "mine", "a", run="b"),
        ]

    @pytest.mark.asyncio
    async def test_the_runs_own_values_are_not_later_changes(self, db):
        execution_id = _unmerged_run(db, [
            _number(OTHER, 9, 130), _record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"}),
        ])
        client = _client({CH: 1, OTHER: 130}, fields={OTHER: {"tvg_id": "b"}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.numbers[OTHER] == 9
        assert client.fields[OTHER] == {"tvg_id": "a"}
        assert result["overwritten_field_changes"] == []
        assert result["skipped_field_restores"] == []

    @pytest.mark.asyncio
    async def test_a_number_recorded_before_the_baseline_is_restored_and_reported(self, db):
        """It was written blind before; it is still restored, and a different
        current number is now reported as possibly the run's own."""
        execution_id = _unmerged_run(db, [_number(OTHER, 9)])
        client = _client({CH: 1, OTHER: 555})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.numbers[OTHER] == 9
        assert result["overwritten_field_changes"] == [
            _overwrite(OTHER, "channel_number", 555, 9, reason="no_baseline"),
        ]


class TestStreamListsAreStillWrittenBack:

    @pytest.mark.asyncio
    async def test_a_recorded_stream_list_is_written_on_its_own(self, db):
        """A stream list is written back as before (bd-a7okb: newest first,
        so the oldest list wins); the fields of the same record go through
        the field restore, in their own write."""
        execution_id = _unmerged_run(db, [
            _record(CH, {"streams": [10]}),
            _record(CH, {"streams": [10, 11], "tvg_id": "a"}, {"tvg_id": "b"}),
        ])
        client = _client({CH: 1, OTHER: 2}, fields={CH: {"tvg_id": "b"}},
                         channels={CH: [10, 11, 12], OTHER: []})
        client.existing_streams |= {11, 12}

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.channels[CH] == [10]
        assert client.fields[CH] == {"tvg_id": "a"}
        assert [c.args for c in client.update_channel.await_args_list] == [
            (CH, {"streams": [10, 11]}), (CH, {"streams": [10]}), (CH, {"tvg_id": "a"}),
        ]

    @pytest.mark.asyncio
    async def test_a_channel_the_run_created_has_its_list_deleted_not_written(self, db):
        """The rollback deletes a channel the run created, so a stream list
        recorded on it is not written back (a write could only 404)."""
        execution_id = _unmerged_run(
            db, [_record(900, {"streams": [10]})],
            created=[{"type": "channel", "id": 900, "name": "New"}],
        )
        client = _client({CH: 1, OTHER: 2, 900: 3}, channels={CH: [10], OTHER: [], 900: [10, 11]})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert 900 not in client.channels
        client.update_channel.assert_not_awaited()
        assert result["entities_not_reverted"] == []

    @pytest.mark.asyncio
    async def test_logo_url_is_neither_written_nor_reported(self, db):
        execution_id = _unmerged_run(db, [_record(OTHER, {"logo_url": "old.png"})])
        client = _client({CH: 1, OTHER: 2})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        client.update_channel.assert_not_awaited()
        assert result["overwritten_field_changes"] == []
        assert result["skipped_field_restores"] == []


class TestOnlyTheImpossibleIsSkipped:

    @pytest.mark.asyncio
    async def test_a_channel_deleted_since_the_run(self, db):
        execution_id = _unmerged_run(db, [_number(OTHER, 9, 130)])
        client = _client({CH: 1}, channels={CH: [10]})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert result["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "channel_number",
            "previousValue": 9, "reason": "channel_deleted",
        }]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_failed_write_is_retryable_and_the_retry_writes_only_what_is_left(self, db):
        execution_id = _unmerged_run(db, [
            _record(CH, {"tvg_id": "a"}, {"tvg_id": "b"}), _number(OTHER, 9, 130),
        ])
        client = _client({CH: 1, OTHER: 130}, fields={CH: {"tvg_id": "b"}})
        writes = client.update_channel.side_effect
        failed = {"n": 0}

        async def fail_number_once(cid, payload):
            if "channel_number" in payload and failed["n"] == 0:
                failed["n"] += 1
                raise BAD_GATEWAY
            return await writes(cid, payload)

        client.update_channel.side_effect = fail_number_once

        first = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert first["success"] is False
        assert first["retryable"] is True
        assert first["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "channel_number",
            "previousValue": 9, "reason": "restore_failed",
        }]
        assert _status(db, execution_id) == "completed"
        assert [r.get("restored_fields") for r in _stored(db, execution_id)] == [["tvg_id"], None]

        client.update_channel.reset_mock()
        second = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert second["success"] is True
        assert [c.args for c in client.update_channel.await_args_list] == [
            (OTHER, {"channel_number": 9}),
        ]
        assert _status(db, execution_id) == "rolled_back"


class TestCollisionsAndPreview:

    @pytest.mark.asyncio
    async def test_the_preview_lists_overwrites_skips_and_shared_numbers_and_writes_nothing(self, db):
        execution_id = _unmerged_run(db, [
            _number(OTHER, 9, 130),
            _record(CH, {"tvg_id": "a"}, {"tvg_id": "b"}),
            _number(5, 11, 140),
        ])
        client = _client({CH: 1, OTHER: 555}, fields={CH: {"tvg_id": "mine"}},
                         others={NEIGHBOUR: 9})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["field_restores_checked"] is True
        assert preview["overwritten_field_changes"] == [
            _overwrite(CH, "tvg_id", "mine", "a", run="b"),
            _overwrite(OTHER, "channel_number", 555, 9, run=130),
        ]
        assert preview["skipped_field_restores"] == [{
            "channelId": 5, "channelName": "ch-5", "field": "channel_number",
            "previousValue": 11, "reason": "channel_deleted",
        }]
        assert preview["number_collisions_checked"] is True
        assert preview["number_collisions"] == [_collision(OTHER, 9, NEIGHBOUR)]
        client.update_channel.assert_not_awaited()
        assert _status(db, execution_id) == "completed"

    @pytest.mark.asyncio
    async def test_the_result_lists_a_shared_number(self, db):
        execution_id = _unmerged_run(db, [_number(OTHER, 9, 130)])
        client = _client({CH: 1, OTHER: 130}, others={NEIGHBOUR: 9})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.numbers[OTHER] == 9
        assert result["number_collisions_checked"] is True
        assert result["number_collisions"] == [_collision(OTHER, 9, NEIGHBOUR)]

    @pytest.mark.asyncio
    async def test_a_run_the_rollback_would_refuse_is_not_checked(self, db):
        """Nothing recorded: the rollback refuses, so there is nothing to
        preview."""
        execution_id = _unmerged_run(db, [])
        client = _client({CH: 1, OTHER: 2})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["field_restores_checked"] is False
        client.get_channel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_snapshot_run_is_not_checked(self, db):
        """Out of scope: a snapshot run is reverted by the snapshot restore."""
        execution_id = _unmerged_run(db, [_number(OTHER, 9, 130)], snapshot=True)
        client = _client({CH: 1, OTHER: 555})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["field_restores_checked"] is False
        assert preview["overwritten_field_changes"] == []
        client.get_channel.assert_not_awaited()


def _change(cid, removed=(), restored=(), order_only=False):
    return {
        "channelId": cid, "channelName": f"ch-{cid}",
        "removedStreams": [dict(s) if isinstance(s, dict) else {"id": s} for s in removed],
        "restoredStreams": [dict(s) if isinstance(s, dict) else {"id": s} for s in restored],
        "orderOnly": order_only,
    }


class TestStreamListChangesAreWarnedAndReported:
    """Review M1 (round 1): the stream list a run that merged nothing
    recorded is written back whole, so a stream added or removed after the
    run is undone. The preview and the result say which, per channel, in
    ``stream_list_changes``: the streams the rollback takes off and the
    streams it puts back. A list that differs only in order is reported as
    ``orderOnly`` (the order is restored)."""

    def _run(self, db, records, current, extra=()):
        execution_id = _unmerged_run(db, records)
        client = _client({CH: 1, OTHER: 2}, channels={CH: list(current), OTHER: []})
        client.existing_streams |= {11, 12, 13, *extra}
        return execution_id, client

    @pytest.mark.asyncio
    async def test_a_stream_added_after_the_run_is_listed_for_removal(self, db):
        execution_id, client = self._run(db, [_record(CH, {"streams": [10, 11]})], [11, 10, 12])

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["stream_list_changes"] == [_change(CH, removed=[12])]
        client.update_channel.assert_not_awaited()

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.channels[CH] == [10, 11]
        assert result["stream_list_changes"] == [_change(CH, removed=[12])]

    @pytest.mark.asyncio
    async def test_a_stream_removed_after_the_run_is_listed_as_put_back(self, db):
        execution_id, client = self._run(db, [_record(CH, {"streams": [10, 11, 13]})], [10, 11])

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["stream_list_changes"] == [_change(CH, restored=[13])]

    @pytest.mark.asyncio
    async def test_a_list_that_differs_only_in_order_says_the_order_is_restored(self, db):
        execution_id, client = self._run(db, [_record(CH, {"streams": [11, 10]})], [10, 11])

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["stream_list_changes"] == [_change(CH, order_only=True)]

    @pytest.mark.asyncio
    async def test_an_unchanged_list_is_not_listed(self, db):
        execution_id, client = self._run(db, [_record(CH, {"streams": [10, 11]})], [10, 11])

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["stream_list_changes"] == []

    @pytest.mark.asyncio
    async def test_the_list_compared_is_the_one_the_rollback_ends_on(self, db):
        """Records are written newest first, so the oldest record's list is
        the one the channel ends on."""
        execution_id, client = self._run(db, [
            _record(CH, {"streams": [10]}), _record(CH, {"streams": [10, 11]}),
        ], [10, 11, 12])

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["stream_list_changes"] == [_change(CH, removed=[11, 12])]

    @pytest.mark.asyncio
    async def test_stream_names_are_used_when_the_read_gives_them(self, db):
        execution_id, client = self._run(db, [_record(CH, {"streams": [10]})], [10, 12])
        read = client.get_channel.side_effect

        async def named(cid):
            channel = await read(cid)
            channel["streams"] = [{"id": s, "name": f"s{s}"} for s in channel["streams"]]
            return channel

        client.get_channel.side_effect = named

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["stream_list_changes"] == [
            _change(CH, removed=[{"id": 12, "name": "s12"}]),
        ]

    @pytest.mark.asyncio
    async def test_each_channel_is_read_once_for_streams_and_fields(self, db):
        execution_id, client = self._run(db, [
            _record(CH, {"streams": [10]}),
            _record(CH, {"tvg_id": "a"}, {"tvg_id": "b"}),
        ], [10, 12])
        client.fields[CH] = {"tvg_id": "b"}

        await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert [c.args[0] for c in client.get_channel.await_args_list] == [CH]
        assert client.fields[CH] == {"tvg_id": "a"}

    @pytest.mark.asyncio
    async def test_an_unreadable_channel_is_listed_as_replaced_unchecked(self, db):
        execution_id, client = self._run(db, [_record(CH, {"streams": [10]})], [10, 12])
        client.get_channel.side_effect = BAD_GATEWAY

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.channels[CH] == [10]
        assert result["stream_list_changes"] == [{
            "channelId": CH, "channelName": f"ch-{CH}", "unread": True,
        }]

    @pytest.mark.asyncio
    async def test_a_list_whose_write_failed_is_not_reported_as_replaced(self, db):
        execution_id, client = self._run(db, [_record(CH, {"streams": [10]})], [10, 12])
        client.update_channel.side_effect = BAD_GATEWAY

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is False
        assert result["stream_list_changes"] == []
        assert [e["reason"] for e in result["entities_not_reverted"]] == ["restore_failed"]

    @pytest.mark.asyncio
    async def test_a_channel_the_run_created_is_not_listed(self, db):
        execution_id = _unmerged_run(
            db, [_record(900, {"streams": [10]})],
            created=[{"type": "channel", "id": 900, "name": "New"}],
        )
        client = _client({CH: 1}, channels={CH: [10], 900: [10, 11]})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["stream_list_changes"] == []


class TestAPartlyLandedStreamRestoreIsReported:

    @pytest.mark.asyncio
    async def test_the_landed_write_is_reported_when_another_write_on_the_channel_failed(self, db):
        """Confirmation round L1: records [10] then [10, 11]; stream 12 was
        added after the run. The newer write (back to [10, 11]) fails, the
        older one lands and ends on [10], so 12 and 11 were taken off. The
        channel is reported against the list that landed, and the failed
        write stays in entities_not_reverted."""
        execution_id = _unmerged_run(db, [
            _record(CH, {"streams": [10]}), _record(CH, {"streams": [10, 11]}),
        ])
        client = _client({CH: 1, OTHER: 2}, channels={CH: [10, 11, 12], OTHER: []})
        client.existing_streams |= {11, 12}
        writes = client.update_channel.side_effect

        async def newer_write_fails(cid, payload):
            if payload == {"streams": [10, 11]}:
                raise BAD_GATEWAY
            return await writes(cid, payload)

        client.update_channel.side_effect = newer_write_fails

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.channels[CH] == [10]
        assert result["stream_list_changes"] == [_change(CH, removed=[11, 12])]
        assert [e["reason"] for e in result["entities_not_reverted"]] == ["restore_failed"]
        assert result["success"] is False

"""Rolling back a run that merged streams restores its channel numbers too
(bead enhancedchannelmanager-hjtln.8).

A no-snapshot run that merged any stream rolls back through the
journal-driven unmerge, which restored stream lists only: every channel
number the run wrote was listed in ``skipped_number_restores`` with reason
``not_restored_merge_rollback``. PO decision 2026-12-02: restore them.

Bead 96wbv (PO decision 2026-12-05) dropped hjtln.8's baseline skip: a number
somebody changed after the run is restored too and listed in
``overwritten_field_changes``, and a number that cannot be restored is listed
in ``skipped_field_restores``, as the other channel fields are (bead
hjtln.30). The tests below that asserted the old skip were changed to the new
behaviour; ``test_96wbv_merge_rollback_numbers_warn.py`` covers it in full.

These tests go through the real ``rollback_execution`` with the run's
journal rows written to the test database the way ``/run/commit`` writes
them. Only Dispatcharr is faked.
"""
import asyncio

import pytest

import channel_pipeline_engine
from channel_pipeline_engine import (
    ChannelPipelineEngine, claim_pipeline_run, release_pipeline_run,
)
from models import ChannelPipelineExecution
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, _commit_planned_run, _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import (
    BAD_GATEWAY, NumberedDispatcharr, _fail_first,
)
from tests.unit.test_hjtln20_rollback_lock import Gate, _gated, _number_record, _writes

WAIT = 5
OTHER = 4


def _merged_run(db, numbers, created=(), status=None):
    """A planned run with no snapshot that attached stream 40 to channel 3
    (streams [10] -> [10, 40]) and wrote the given number records."""
    modified = [
        {"type": "channel", "id": CHANNEL, "name": f"ch-{CHANNEL}",
         "previous": {"streams": [10]}},
        *numbers,
    ]
    execution_id = _commit_planned_run(
        db, writes=[[10, 40]], before_streams=[10],
        modified_entities=modified, created_entities=created,
    )
    if status is not None:
        session = db()
        try:
            session.get(ChannelPipelineExecution, execution_id).status = status
            session.commit()
        finally:
            session.close()
    return execution_id


def _client(numbers, channels=None):
    return NumberedDispatcharr(
        channels if channels is not None else {CHANNEL: [10, 40], OTHER: []},
        existing_streams={10, 40}, numbers=numbers,
    )


def _stored_marks(db, execution_id):
    session = db()
    try:
        modified = session.get(ChannelPipelineExecution, execution_id).get_modified_entities()
        return [bool(entity.get("number_restored")) for entity in modified]
    finally:
        session.close()


class TestMergedRunRollbackRestoresNumbers:

    @pytest.mark.asyncio
    async def test_numbers_come_back_alongside_the_unmerge(self, db):
        execution_id = _merged_run(db, [
            _number_record(CHANNEL, 7, 120),
            _number_record(OTHER, 9, 130),
        ])
        client = _client({CHANNEL: 120, OTHER: 130})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.channels[CHANNEL] == [10]
        assert client.numbers == {CHANNEL: 7, OTHER: 9}
        assert result["skipped_number_restores"] == []
        # One stream-list write and two number writes landed.
        assert result["entities_restored"] == 3
        assert result["streams_not_restored"] == []
        assert result["entities_not_reverted"] == []
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_the_unmerge_writes_before_the_numbers(self, db):
        """DEFAULTED order: stream lists first, then numbers. The two writes
        touch different fields, so either order lands the same state; the
        unmerge goes first so the number restore reads the channel after it."""
        execution_id = _merged_run(db, [_number_record(CHANNEL, 7, 120)])
        client = _client({CHANNEL: 120, OTHER: 0})

        await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert [c.args for c in client.update_channel.await_args_list] == [
            (CHANNEL, {"streams": [10]}), (CHANNEL, {"channel_number": 7}),
        ]

    @pytest.mark.asyncio
    async def test_a_number_changed_since_the_run_is_restored_and_reported(self, db):
        """Changed by bead 96wbv: this number was left as found (555)."""
        execution_id = _merged_run(db, [
            _number_record(CHANNEL, 7, 120),
            _number_record(OTHER, 9, 130),
        ])
        client = _client({CHANNEL: 120, OTHER: 555})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.numbers == {CHANNEL: 7, OTHER: 9}
        assert result["skipped_number_restores"] == []
        assert result["overwritten_field_changes"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "channel_number",
            "runValue": 130, "replacedValue": 555, "restoredValue": 9,
            "reason": "changed_since_run",
        }]
        assert result["entities_restored"] == 3
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_number_chain_resolves_like_the_unmerged_path(self, db):
        """7 -> 120 -> 130 on one channel goes back through 120 to 7. Changed
        by bead 96wbv: an operator move onto the intermediate 120 was left as
        found; it is now restored to 7 and reported."""
        chain = [_number_record(OTHER, 7, 120), _number_record(OTHER, 120, 130)]
        execution_id = _merged_run(db, [dict(r) for r in chain])
        client = _client({CHANNEL: 0, OTHER: 130})
        await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert client.numbers[OTHER] == 7

        execution_id = _merged_run(db, [dict(r) for r in chain])
        client = _client({CHANNEL: 0, OTHER: 120})
        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert client.numbers[OTHER] == 7
        assert result["skipped_number_restores"] == []
        assert result["overwritten_field_changes"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "channel_number",
            "runValue": 130, "replacedValue": 120, "restoredValue": 7,
            "reason": "changed_since_run",
        }]

    @pytest.mark.asyncio
    async def test_only_the_number_is_written_from_a_record(self, db):
        """The unmerge owns the stream lists. A number record that also
        carries a stream list must not have it written back over the
        unmerge's surgical result."""
        execution_id = _merged_run(db, [{
            "type": "channel", "id": CHANNEL, "name": f"ch-{CHANNEL}",
            "previous": {"channel_number": 7, "streams": [10, 99]},
            "written": {"channel_number": 120},
        }])
        client = _client({CHANNEL: 120, OTHER: 0})

        await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.channels[CHANNEL] == [10]
        assert client.numbers[CHANNEL] == 7
        assert (CHANNEL, {"channel_number": 7}) in [
            c.args for c in client.update_channel.await_args_list
        ]


class TestRecordsFromBeforeTheBaseline:
    """A number record saved before build 0121 has no ``written`` baseline.
    hjtln.8 (data-integrity review, DEFAULTED) neither read nor wrote it on
    the merged path. Changed by bead 96wbv: rollback rolls back, so it is
    restored, and the value it replaces is reported as possibly the run's
    own (``no_baseline``)."""

    @pytest.mark.asyncio
    async def test_an_old_record_on_a_merged_run_is_restored_and_reported(self, db):
        execution_id = _merged_run(db, [
            _number_record(CHANNEL, 7, 120),
            {"type": "channel", "id": OTHER, "name": f"ch-{OTHER}",
             "previous": {"channel_number": 9}},
        ])
        # The operator moved channel 4 to 555 after the run.
        client = _client({CHANNEL: 120, OTHER: 555})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.numbers == {CHANNEL: 7, OTHER: 9}
        assert result["skipped_number_restores"] == []
        assert result["overwritten_field_changes"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "channel_number",
            "replacedValue": 555, "restoredValue": 9, "reason": "no_baseline",
        }]
        # The unmerge write and both number writes.
        assert result["entities_restored"] == 3
        assert _status(db, execution_id) == "rolled_back"
        assert _stored_marks(db, execution_id) == [False, True, True]


class TestChannelsTheRunCreatedOrThatAreGone:

    @pytest.mark.asyncio
    async def test_a_channel_the_run_created_is_deleted_not_numbered(self, db):
        execution_id = _merged_run(
            db, [_number_record(900, None, 702), _number_record(OTHER, 9, 130)],
            created=[{"type": "channel", "id": 900, "name": "New"}],
        )
        client = _client({CHANNEL: 0, OTHER: 130, 900: 702},
                         channels={CHANNEL: [10, 40], OTHER: [], 900: []})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert 900 not in client.channels
        assert 900 not in [c.args[0] for c in client.get_channel.await_args_list]
        assert 900 not in [c.args[0] for c in client.update_channel.await_args_list]
        assert client.numbers[OTHER] == 9
        assert result["skipped_number_restores"] == []
        assert result["entities_removed"] == 1

    @pytest.mark.asyncio
    async def test_a_channel_deleted_since_the_run_is_reported_not_retried(self, db):
        """Changed by bead 96wbv: reported in skipped_field_restores as
        ``channel_deleted`` (it was skipped_number_restores, ``unreadable``)."""
        execution_id = _merged_run(db, [
            _number_record(CHANNEL, 7, 120),
            _number_record(OTHER, 9, 130),
        ])
        client = _client({CHANNEL: 120}, channels={CHANNEL: [10, 40]})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.numbers[CHANNEL] == 7
        assert result["skipped_number_restores"] == []
        assert result["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "channel_number",
            "previousValue": 9, "reason": "channel_deleted",
        }]
        assert _status(db, execution_id) == "rolled_back"


class TestRetryAndReRollback:

    @pytest.mark.asyncio
    async def test_a_second_rollback_is_refused_and_writes_nothing(self, db):
        execution_id = _merged_run(db, [_number_record(CHANNEL, 7, 120)])
        client = _client({CHANNEL: 120, OTHER: 0})
        engine = ChannelPipelineEngine(client)
        assert (await engine.rollback_execution(execution_id))["success"] is True
        writes = _writes(client)

        second = await engine.rollback_execution(execution_id)

        assert second["success"] is False
        assert "already rolled back" in second["error"].lower()
        assert _writes(client) == writes
        assert client.numbers[CHANNEL] == 7

    @pytest.mark.asyncio
    async def test_a_failed_number_write_holds_the_run_open_and_the_retry_resumes(self, db):
        execution_id = _merged_run(db, [
            _number_record(CHANNEL, 7, 120),
            _number_record(OTHER, 9, 130),
        ])
        client = _client({CHANNEL: 120, OTHER: 130})
        update = client.update_channel.side_effect

        _calls = {"n": 0}

        async def fail_other_once(cid, payload):
            if cid == OTHER and "channel_number" in payload and _calls["n"] == 0:
                _calls["n"] += 1
                raise BAD_GATEWAY
            return await update(cid, payload)

        client.update_channel.side_effect = fail_other_once
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id)

        assert first["success"] is False
        assert first["retryable"] is True
        assert client.numbers == {CHANNEL: 7, OTHER: 130}
        # Changed by bead 96wbv: reported in skipped_field_restores (it was
        # skipped_number_restores, with the run's number as baselineNumber).
        assert first["skipped_number_restores"] == []
        assert first["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "channel_number",
            "previousValue": 9, "reason": "restore_failed",
        }]
        assert [e["entityId"] for e in first["entities_not_reverted"]] == [OTHER]
        assert _status(db, execution_id) == "completed"
        # The landed number is marked on the stored record.
        assert _stored_marks(db, execution_id) == [False, True, False]

        client.update_channel.reset_mock()
        second = await engine.rollback_execution(execution_id)

        assert second["success"] is True
        assert client.numbers == {CHANNEL: 7, OTHER: 9}
        assert client.channels[CHANNEL] == [10]
        assert second["skipped_number_restores"] == []
        # Only the number the first attempt missed is written; the unmerge
        # finds nothing left to remove.
        assert [c.args for c in client.update_channel.await_args_list] == [
            (OTHER, {"channel_number": 9}),
        ]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_number_chain_left_halfway_resumes_on_the_retry(self, db):
        """7 -> 120 -> 130 on channel 4. The first attempt puts 120 back and
        the write of 7 fails. The landed step is marked, so the retry skips
        it, finds the channel on 120 (the number the earlier step wrote) and
        finishes the chain without writing 120 again."""
        execution_id = _merged_run(db, [
            _number_record(OTHER, 7, 120), _number_record(OTHER, 120, 130),
        ])
        client = _client({CHANNEL: 0, OTHER: 130})
        update = client.update_channel.side_effect

        _calls = {"n": 0}

        async def fail_seven_once(cid, payload):
            if payload == {"channel_number": 7} and _calls["n"] == 0:
                _calls["n"] += 1
                raise BAD_GATEWAY
            return await update(cid, payload)

        client.update_channel.side_effect = fail_seven_once
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id)

        assert first["success"] is False
        assert client.numbers[OTHER] == 120
        assert _stored_marks(db, execution_id) == [False, False, True]
        assert _status(db, execution_id) == "completed"

        client.update_channel.reset_mock()
        second = await engine.rollback_execution(execution_id)

        assert second["success"] is True
        assert client.numbers[OTHER] == 7
        assert second["skipped_number_restores"] == []
        assert [c.args for c in client.update_channel.await_args_list] == [
            (OTHER, {"channel_number": 7}),
        ]
        assert _stored_marks(db, execution_id) == [False, True, True]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_retry_after_a_failed_unmerge_does_not_rewrite_restored_numbers(self, db):
        execution_id = _merged_run(db, [_number_record(OTHER, 9, 130)])
        client = _client({CHANNEL: 0, OTHER: 130})
        client.update_channel.side_effect = _fail_first(
            client.update_channel.side_effect, 1, BAD_GATEWAY,
        )
        engine = ChannelPipelineEngine(client)

        first = await engine.rollback_execution(execution_id)
        assert first["success"] is False
        assert client.numbers[OTHER] == 9

        client.update_channel.reset_mock()
        second = await engine.rollback_execution(execution_id)

        assert second["success"] is True
        assert second["skipped_number_restores"] == []
        assert [c.args for c in client.update_channel.await_args_list] == [
            (CHANNEL, {"streams": [10]}),
        ]


class TestConcurrencyUnchanged:

    @pytest.mark.asyncio
    async def test_the_number_writes_run_inside_the_claim(self, db):
        """While the merged-run rollback is parked at its number read, a
        second rollback of it and a new pipeline run are both refused, and
        the refused attempt writes nothing."""
        execution_id = _merged_run(db, [_number_record(OTHER, 9, 130)])
        client = _client({CHANNEL: 0, OTHER: 130})
        gate = Gate()
        client.get_channel.side_effect = _gated(
            client._get, gate, when=lambda cid: cid == OTHER,
        )
        engine = ChannelPipelineEngine(client)
        task = asyncio.create_task(engine.rollback_execution(execution_id))
        try:
            await asyncio.wait_for(gate.reached[0].wait(), WAIT)
            writes = _writes(client)

            second = await ChannelPipelineEngine(client).rollback_execution(execution_id)
            assert second["success"] is False
            assert second["rollback_in_progress"] is True
            assert claim_pipeline_run("test") is None
            assert _writes(client) == writes
            assert execution_id in channel_pipeline_engine._REVERTS_IN_PROGRESS
        finally:
            gate.release[0].set()
            result = await asyncio.wait_for(task, WAIT)

        assert result["success"] is True
        assert client.numbers[OTHER] == 9
        assert channel_pipeline_engine._REVERTS_IN_PROGRESS == set()

    @pytest.mark.asyncio
    async def test_a_running_execution_is_refused_before_any_number_read(self, db):
        execution_id = _merged_run(db, [_number_record(OTHER, 9, 130)], status="running")
        client = _client({CHANNEL: 0, OTHER: 130})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is False
        assert result["run_in_progress"] is True
        client.get_channel.assert_not_awaited()
        assert _writes(client) == 0
        assert client.numbers[OTHER] == 130

    @pytest.mark.asyncio
    async def test_a_rollback_during_a_pipeline_run_writes_nothing(self, db):
        execution_id = _merged_run(db, [_number_record(OTHER, 9, 130)])
        client = _client({CHANNEL: 0, OTHER: 130})
        claim = claim_pipeline_run("test")
        assert claim is not None
        try:
            result = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        finally:
            release_pipeline_run(claim)

        assert result["success"] is False
        assert result["pipeline_run_in_progress"] is True
        client.get_channel.assert_not_awaited()
        assert _writes(client) == 0

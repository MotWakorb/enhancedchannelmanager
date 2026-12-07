"""Rolling back a run that merged streams restores the channel fields it
wrote (bead enhancedchannelmanager-hjtln.30).

A no-snapshot run that merged any stream rolls back through the
journal-driven unmerge, which puts the stream lists back, and since bead
hjtln.8 the channel numbers too. The logo, tvg_id, EPG and stream profile
values the run wrote were neither restored nor reported, so the rollback
said it succeeded while those fields kept the run's values.

Policy decision of 2026-12-05: rollback rolls back. Each of those fields goes back
to its recorded pre-run value even if somebody changed it after the run; a
later value it replaces is listed in ``overwritten_field_changes``. A field
is skipped, and listed in ``skipped_field_restores``, only when restoring it
is impossible: no pre-run value recorded, the channel no longer exists, or
Dispatcharr refuses or fails the write. ``preview_rollback`` lists the same
things before anything is written, for the confirmation.

These tests go through the real ``rollback_execution`` with the run's journal
rows written to the test database the way ``/run/commit`` writes them. Only
Dispatcharr is faked.
"""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from channel_pipeline_executor import ActionExecutor, ExecutionContext, StreamContext
from models import ChannelPipelineExecution
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, _commit_planned_run, _http_error, _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import (
    BAD_GATEWAY, NumberedDispatcharr,
)

OTHER = 4


class FieldDispatcharr(NumberedDispatcharr):
    """The numbered fake Dispatcharr, plus the channel fields a run assigns."""

    def __init__(self, fields, channels=None):
        super().__init__(
            channels if channels is not None else {CHANNEL: [10, 40], OTHER: []},
            existing_streams={10, 40}, numbers={},
        )
        self.fields = {cid: dict(values) for cid, values in fields.items()}

    async def _get(self, cid):
        channel = await super()._get(cid)
        channel.update(self.fields.get(cid, {}))
        return channel

    async def _update(self, cid, payload):
        await super()._update(cid, payload)
        rest = {k: v for k, v in payload.items() if k not in ("streams", "channel_number")}
        if rest:
            self.fields.setdefault(cid, {}).update(rest)


def _record(cid, previous, written=None):
    record = {"type": "channel", "id": cid, "name": f"ch-{cid}", "previous": previous}
    if written is not None:
        record["written"] = written
    return record


def _merged_run(db, records, created=()):
    """A planned run with no snapshot that attached stream 40 to channel 3
    (streams [10] -> [10, 40]) and wrote the given field records."""
    modified = [
        {"type": "channel", "id": CHANNEL, "name": f"ch-{CHANNEL}",
         "previous": {"streams": [10]}},
        *records,
    ]
    return _commit_planned_run(
        db, writes=[[10, 40]], before_streams=[10],
        modified_entities=modified, created_entities=created,
    )


def _field_writes(client):
    return [
        c.args for c in client.update_channel.await_args_list
        if set(c.args[1]) - {"streams", "channel_number"}
    ]


def _stored(db, execution_id):
    session = db()
    try:
        return session.get(ChannelPipelineExecution, execution_id).get_modified_entities()
    finally:
        session.close()


def _overwrite(cid, field, replaced, restored, run=None, reason="changed_since_run"):
    entry = {"channelId": cid, "channelName": f"ch-{cid}", "field": field,
             "replacedValue": replaced, "restoredValue": restored, "reason": reason}
    if run is not None:
        entry["runValue"] = run
    return entry


class TestMergedRunRollbackRestoresFields:

    @pytest.mark.asyncio
    async def test_each_field_the_run_wrote_comes_back(self, db):
        execution_id = _merged_run(db, [
            _record(CHANNEL, {"logo_id": 5, "logo_url": None}, {"logo_id": 42}),
            _record(CHANNEL, {"tvg_id": "old.tvg"}, {"tvg_id": "new.tvg"}),
            _record(OTHER, {"epg_data_id": 1, "tvg_id": None},
                    {"epg_data_id": 77, "tvg_id": "epg.tvg"}),
            _record(OTHER, {"stream_profile_id": None}, {"stream_profile_id": 3}),
        ])
        client = FieldDispatcharr({
            CHANNEL: {"logo_id": 42, "tvg_id": "new.tvg"},
            OTHER: {"epg_data_id": 77, "tvg_id": "epg.tvg", "stream_profile_id": 3},
        })

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.channels[CHANNEL] == [10]
        assert client.fields == {
            CHANNEL: {"logo_id": 5, "tvg_id": "old.tvg"},
            OTHER: {"epg_data_id": 1, "tvg_id": None, "stream_profile_id": None},
        }
        assert result["skipped_field_restores"] == []
        assert result["overwritten_field_changes"] == []
        assert result["skipped_number_restores"] == []
        # The unmerge write plus four field writes landed.
        assert result["entities_restored"] == 5
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_field_the_run_recorded_but_did_not_write_is_left_alone(self, db):
        """create_channel's update back-fill records tvg_id beside what it
        wrote. When it wrote nothing restorable, the run never changed
        tvg_id, so there is nothing to put back and nothing to report."""
        execution_id = _merged_run(db, [
            _record(CHANNEL, {"logo_url": None, "tvg_id": "old"}, {}),
        ])
        client = FieldDispatcharr({CHANNEL: {"tvg_id": "operator"}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert _field_writes(client) == []
        assert client.fields[CHANNEL] == {"tvg_id": "operator"}
        assert result["skipped_field_restores"] == []
        assert result["overwritten_field_changes"] == []

    @pytest.mark.asyncio
    async def test_a_field_changed_since_the_run_is_restored_and_reported(self, db):
        """Policy decision: rollback rolls back. A field somebody changed after
        the run still goes back to its pre-run value, and the result names
        the later value it replaced."""
        execution_id = _merged_run(db, [
            _record(CHANNEL, {"tvg_id": "old.tvg"}, {"tvg_id": "new.tvg"}),
            _record(OTHER, {"stream_profile_id": None}, {"stream_profile_id": 3}),
        ])
        # The operator picked profile 9 for channel 4 after the run.
        client = FieldDispatcharr({
            CHANNEL: {"tvg_id": "new.tvg"}, OTHER: {"stream_profile_id": 9},
        })

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.fields == {
            CHANNEL: {"tvg_id": "old.tvg"}, OTHER: {"stream_profile_id": None},
        }
        assert result["overwritten_field_changes"] == [
            _overwrite(OTHER, "stream_profile_id", 9, None, run=3),
        ]
        assert result["skipped_field_restores"] == []
        assert result["entities_restored"] == 3
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_each_field_of_a_record_is_judged_on_its_own(self, db):
        """assign_epg with set_tvg_id writes epg_data_id and tvg_id together.
        Both come back; only the one somebody changed is reported."""
        execution_id = _merged_run(db, [
            _record(OTHER, {"epg_data_id": 1, "tvg_id": "a"},
                    {"epg_data_id": 77, "tvg_id": "b"}),
        ])
        client = FieldDispatcharr({OTHER: {"epg_data_id": 77, "tvg_id": "mine"}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.fields[OTHER] == {"epg_data_id": 1, "tvg_id": "a"}
        assert result["overwritten_field_changes"] == [
            _overwrite(OTHER, "tvg_id", "mine", "a", run="b"),
        ]

    @pytest.mark.asyncio
    async def test_a_field_chain_goes_back_to_the_pre_run_value(self, db):
        """tvg_id a -> b -> c. With no later change it goes back to a and
        nothing is reported. After an operator change to x it still goes
        back to a, reported once: x replaced by a."""
        chain = [
            _record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"}),
            _record(OTHER, {"tvg_id": "b"}, {"tvg_id": "c"}),
        ]
        execution_id = _merged_run(db, [dict(r) for r in chain])
        client = FieldDispatcharr({OTHER: {"tvg_id": "c"}})
        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert client.fields[OTHER] == {"tvg_id": "a"}
        assert result["overwritten_field_changes"] == []

        execution_id = _merged_run(db, [dict(r) for r in chain])
        client = FieldDispatcharr({OTHER: {"tvg_id": "x"}})
        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert client.fields[OTHER] == {"tvg_id": "a"}
        assert result["overwritten_field_changes"] == [
            _overwrite(OTHER, "tvg_id", "x", "a", run="c"),
        ]
        assert result["skipped_field_restores"] == []

    @pytest.mark.asyncio
    async def test_a_field_already_on_its_pre_run_value_is_not_reported(self, db):
        execution_id = _merged_run(db, [
            _record(OTHER, {"logo_id": 5}, {"logo_id": 42}),
        ])
        client = FieldDispatcharr({OTHER: {"logo_id": 5}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.fields[OTHER] == {"logo_id": 5}
        assert result["overwritten_field_changes"] == []
        assert result["skipped_field_restores"] == []

    @pytest.mark.asyncio
    async def test_an_unreadable_channel_is_still_restored_and_reported_unverified(self, db):
        execution_id = _merged_run(db, [
            _record(OTHER, {"logo_id": 5}, {"logo_id": 42}),
        ])
        client = FieldDispatcharr({OTHER: {"logo_id": 99}})
        reads = client.get_channel.side_effect

        async def fail_other(cid):
            if cid == OTHER:
                raise BAD_GATEWAY
            return await reads(cid)

        client.get_channel.side_effect = fail_other

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.fields[OTHER] == {"logo_id": 5}
        assert result["overwritten_field_changes"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "logo_id",
            "restoredValue": 5, "runValue": 42, "reason": "unread",
        }]
        assert result["skipped_field_restores"] == []

    @pytest.mark.asyncio
    async def test_a_deleted_channel_is_reported_not_restored(self, db):
        execution_id = _merged_run(db, [
            _record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"}),
        ])
        client = FieldDispatcharr({OTHER: {}}, channels={CHANNEL: [10, 40]})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert _field_writes(client) == []
        assert result["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "tvg_id",
            "previousValue": "a", "reason": "channel_deleted",
        }]
        assert result["overwritten_field_changes"] == []
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_a_channel_the_run_created_is_not_read_or_written(self, db):
        execution_id = _merged_run(
            db, [_record(OTHER, {"logo_id": None}, {"logo_id": 42})],
            created=[{"type": "channel", "id": OTHER, "name": f"ch-{OTHER}"}],
        )
        client = FieldDispatcharr({OTHER: {"logo_id": 42}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert OTHER not in [c.args[0] for c in client.get_channel.await_args_list]
        assert _field_writes(client) == []
        assert result["skipped_field_restores"] == []
        assert result["overwritten_field_changes"] == []

    @pytest.mark.asyncio
    async def test_a_field_with_no_recorded_pre_run_value_is_reported(self, db):
        execution_id = _merged_run(db, [
            _record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b", "logo_id": 42}),
        ])
        client = FieldDispatcharr({OTHER: {"tvg_id": "b", "logo_id": 42}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.fields[OTHER] == {"tvg_id": "a", "logo_id": 42}
        assert result["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "logo_id",
            "reason": "no_previous_value",
        }]


class TestLogoUrlIsNotAChannelField:
    """Review M2: Dispatcharr channels have no ``logo_url`` (the channel
    serializer has none), so a read never carries it and a write ignores it.
    The fake channels here have NO logo_url key, as Dispatcharr's do."""

    @pytest.mark.asyncio
    async def test_a_recorded_logo_url_is_neither_written_nor_reported(self, db):
        execution_id = _merged_run(db, [
            _record(OTHER, {"logo_url": None, "tvg_id": None},
                    {"logo_url": "http://stream/logo.png", "tvg_id": "T"}),
        ])
        client = FieldDispatcharr({OTHER: {"tvg_id": "T"}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert _field_writes(client) == [(OTHER, {"tvg_id": None})]
        assert result["overwritten_field_changes"] == []
        assert result["skipped_field_restores"] == []

    @pytest.mark.asyncio
    async def test_an_old_record_carrying_logo_url_is_ignored_for_it(self, db):
        execution_id = _merged_run(db, [
            _record(OTHER, {"logo_url": "http://old", "tvg_id": "old.tvg"}),
        ])
        client = FieldDispatcharr({OTHER: {"tvg_id": "old.tvg"}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert _field_writes(client) == [(OTHER, {"tvg_id": "old.tvg"})]
        assert result["overwritten_field_changes"] == []
        assert result["skipped_field_restores"] == []

    @pytest.mark.asyncio
    async def test_the_preview_does_not_list_logo_url(self, db):
        execution_id = _merged_run(db, [
            _record(OTHER, {"logo_url": None, "tvg_id": None},
                    {"logo_url": "http://stream/logo.png", "tvg_id": "T"}),
        ])
        client = FieldDispatcharr({OTHER: {"tvg_id": "T"}})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["overwritten_field_changes"] == []
        assert preview["skipped_field_restores"] == []


class TestRecordsFromBeforeTheBaseline:
    """A field record saved before this change has its pre-run value but not
    the value the run wrote. The pre-run value is restored; a value that
    differs from it is reported, since the rollback cannot tell the run's
    value from somebody else's."""

    @pytest.mark.asyncio
    async def test_an_old_record_is_restored_and_the_replaced_value_reported(self, db):
        execution_id = _merged_run(db, [
            _record(OTHER, {"tvg_id": "old.tvg"}),
        ])
        client = FieldDispatcharr({OTHER: {"tvg_id": "operator.tvg"}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.fields[OTHER] == {"tvg_id": "old.tvg"}
        assert result["overwritten_field_changes"] == [
            _overwrite(OTHER, "tvg_id", "operator.tvg", "old.tvg", reason="no_baseline"),
        ]
        assert result["skipped_field_restores"] == []
        assert _status(db, execution_id) == "rolled_back"


class TestFailedFieldWriteStaysRetryable:

    @pytest.mark.asyncio
    async def test_a_failed_write_holds_the_run_open_and_the_retry_resumes_the_chain(self, db):
        execution_id = _merged_run(db, [
            _record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"}),
            _record(OTHER, {"tvg_id": "b"}, {"tvg_id": "c"}),
        ])
        client = FieldDispatcharr({OTHER: {"tvg_id": "c"}})
        # Write 1 is the unmerge, write 2 puts c back to b, write 3 (b to a)
        # fails.
        writes = client.update_channel.side_effect
        calls = {"n": 0}

        async def third_fails(cid, payload):
            calls["n"] += 1
            if calls["n"] == 3:
                raise BAD_GATEWAY
            return await writes(cid, payload)

        client.update_channel.side_effect = third_fails

        first = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert first["success"] is False
        assert first["retryable"] is True
        assert client.fields[OTHER] == {"tvg_id": "b"}
        assert first["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "tvg_id",
            "previousValue": "a", "reason": "restore_failed",
        }]
        assert [e["reason"] for e in first["entities_not_reverted"]] == ["restore_failed"]
        assert _status(db, execution_id) == "completed"
        # The landed step is marked on the stored record.
        assert [r.get("restored_fields") for r in _stored(db, execution_id)] == [
            None, None, ["tvg_id"],
        ]

        client.update_channel.side_effect = writes
        second = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert second["success"] is True
        assert client.fields[OTHER] == {"tvg_id": "a"}
        assert second["skipped_field_restores"] == []
        assert second["overwritten_field_changes"] == []
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_permanent_refusal_is_reported_and_does_not_hold_the_run(self, db):
        execution_id = _merged_run(db, [
            _record(CHANNEL, {"logo_id": 5}, {"logo_id": 42}),
        ])
        client = FieldDispatcharr({CHANNEL: {"logo_id": 42}})
        writes = client.update_channel.side_effect

        async def refuse_fields(cid, payload):
            if "logo_id" in payload:
                raise _http_error(400, "PATCH", f"/api/channels/channels/{cid}/")
            return await writes(cid, payload)

        client.update_channel.side_effect = refuse_fields

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.fields[CHANNEL] == {"logo_id": 42}
        assert result["skipped_field_restores"] == [{
            "channelId": CHANNEL, "channelName": f"ch-{CHANNEL}", "field": "logo_id",
            "previousValue": 5, "reason": "rejected", "statusCode": 400,
        }]
        assert result["overwritten_field_changes"] == []
        assert _status(db, execution_id) == "rolled_back"


class TestRefusedIntermediateValue:
    """Review M1: a value Dispatcharr refuses for good (here an EPG entry
    that no longer exists) must not stop the field reaching its pre-run
    value, and the report names the value that was refused."""

    @staticmethod
    def _refusing(client, field_name, value):
        writes = client.update_channel.side_effect

        async def refuse(cid, payload):
            if payload.get(field_name, object()) == value:
                raise _http_error(400, "PATCH", f"/api/channels/channels/{cid}/")
            return await writes(cid, payload)

        client.update_channel.side_effect = refuse

    @pytest.mark.asyncio
    async def test_a_refused_intermediate_value_does_not_stop_the_pre_run_restore(self, db):
        # EPG 1 -> 77 -> 88; entry 77 has since disappeared.
        execution_id = _merged_run(db, [
            _record(OTHER, {"epg_data_id": 1}, {"epg_data_id": 77}),
            _record(OTHER, {"epg_data_id": 77}, {"epg_data_id": 88}),
        ])
        client = FieldDispatcharr({OTHER: {"epg_data_id": 88}})
        self._refusing(client, "epg_data_id", 77)

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.fields[OTHER] == {"epg_data_id": 1}
        assert result["skipped_field_restores"] == []
        # Review N1: the channel was fully reverted, so it is not listed
        # as not reverted either.
        assert result["entities_not_reverted"] == []
        # 88 was the run's own value, not a later change.
        assert result["overwritten_field_changes"] == []
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_refused_pre_run_value_is_reported_as_the_refused_value(self, db):
        execution_id = _merged_run(db, [
            _record(OTHER, {"epg_data_id": 1}, {"epg_data_id": 77}),
            _record(OTHER, {"epg_data_id": 77}, {"epg_data_id": 88}),
        ])
        client = FieldDispatcharr({OTHER: {"epg_data_id": 88}})
        self._refusing(client, "epg_data_id", 1)

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.fields[OTHER] == {"epg_data_id": 77}
        assert result["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "epg_data_id",
            "previousValue": 1, "reason": "rejected", "statusCode": 400,
        }]

    @pytest.mark.asyncio
    async def test_a_refused_field_does_not_cost_the_other_field_of_the_same_write(self, db):
        """assign_epg with set_tvg_id wrote epg_data_id and tvg_id in one
        PATCH. A refused epg_data_id must not leave tvg_id behind."""
        execution_id = _merged_run(db, [
            _record(OTHER, {"epg_data_id": 1, "tvg_id": "a"},
                    {"epg_data_id": 77, "tvg_id": "b"}),
        ])
        client = FieldDispatcharr({OTHER: {"epg_data_id": 77, "tvg_id": "b"}})
        self._refusing(client, "epg_data_id", 1)

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert client.fields[OTHER] == {"epg_data_id": 77, "tvg_id": "a"}
        assert result["skipped_field_restores"] == [{
            "channelId": OTHER, "channelName": f"ch-{OTHER}", "field": "epg_data_id",
            "previousValue": 1, "reason": "rejected", "statusCode": 400,
        }]
        assert result["success"] is True


class TestLaterChangeOntoARunValue:
    """Review N2: "the run's own value" is the value the run finally left
    (the newest record's), not any value it passed through. An operator who
    later picks one of the run's intermediate values is still overwritten,
    and that is reported, by the preview and the rollback alike."""

    CHAIN_ABC = [
        ({"tvg_id": "a"}, {"tvg_id": "b"}),
        ({"tvg_id": "b"}, {"tvg_id": "c"}),
    ]
    CHAIN_EPG = [
        ({"epg_data_id": 1}, {"epg_data_id": 77}),
        ({"epg_data_id": 77}, {"epg_data_id": 88}),
        ({"epg_data_id": 88}, {"epg_data_id": 99}),
    ]

    def _run(self, db, chain):
        return _merged_run(db, [_record(OTHER, prev, wrote) for prev, wrote in chain])

    @pytest.mark.asyncio
    async def test_p2_an_operator_value_equal_to_an_intermediate_is_reported(self, db):
        execution_id = self._run(db, self.CHAIN_ABC)
        client = FieldDispatcharr({OTHER: {"tvg_id": "b"}})  # operator chose b

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)
        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        expected = [_overwrite(OTHER, "tvg_id", "b", "a", run="c")]
        assert preview["overwritten_field_changes"] == expected
        assert result["overwritten_field_changes"] == expected
        assert client.fields[OTHER] == {"tvg_id": "a"}

    @pytest.mark.asyncio
    async def test_p3_preview_and_result_agree_when_an_intermediate_is_refused(self, db):
        execution_id = self._run(db, self.CHAIN_EPG)
        client = FieldDispatcharr({OTHER: {"epg_data_id": 77}})  # operator chose 77
        TestRefusedIntermediateValue._refusing(client, "epg_data_id", 88)

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)
        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        expected = [_overwrite(OTHER, "epg_data_id", 77, 1, run=99)]
        assert preview["overwritten_field_changes"] == expected
        assert result["overwritten_field_changes"] == expected
        assert client.fields[OTHER] == {"epg_data_id": 1}
        assert result["skipped_field_restores"] == []
        assert result["entities_not_reverted"] == []

    @pytest.mark.asyncio
    async def test_the_runs_final_value_is_not_a_later_change(self, db):
        execution_id = self._run(db, self.CHAIN_EPG)
        client = FieldDispatcharr({OTHER: {"epg_data_id": 99}})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)
        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert preview["overwritten_field_changes"] == []
        assert result["overwritten_field_changes"] == []
        assert client.fields[OTHER] == {"epg_data_id": 1}


class TestRetryKeepsTheChainIntact:

    @pytest.mark.asyncio
    async def test_a_failed_later_write_blocks_the_earlier_one_until_the_retry(self, db):
        """Review L1. tvg_id a -> b -> c; putting c back to b fails. The
        earlier record must not write a now: the retry would then put the
        later record's b over it. After the retry the field is a."""
        execution_id = _merged_run(db, [
            _record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"}),
            _record(OTHER, {"tvg_id": "b"}, {"tvg_id": "c"}),
        ])
        client = FieldDispatcharr({OTHER: {"tvg_id": "c"}})
        writes = client.update_channel.side_effect
        calls = {"n": 0}

        async def second_fails(cid, payload):
            calls["n"] += 1
            if calls["n"] == 2:  # 1 is the unmerge; 2 puts c back to b
                raise BAD_GATEWAY
            return await writes(cid, payload)

        client.update_channel.side_effect = second_fails
        first = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert first["retryable"] is True
        assert client.fields[OTHER] == {"tvg_id": "c"}

        client.update_channel.side_effect = writes
        second = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert second["success"] is True
        assert client.fields[OTHER] == {"tvg_id": "a"}

    @pytest.mark.asyncio
    async def test_a_retry_does_not_rewrite_a_field_that_already_landed(self, db):
        """Review L2. The logo restore lands, the tvg_id restore fails. The
        operator then sets the logo again; the retry must leave it."""
        execution_id = _merged_run(db, [
            _record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"}),
            _record(OTHER, {"logo_id": 5}, {"logo_id": 42}),
        ])
        client = FieldDispatcharr({OTHER: {"tvg_id": "b", "logo_id": 42}})
        writes = client.update_channel.side_effect

        async def tvg_fails(cid, payload):
            if "tvg_id" in payload:
                raise BAD_GATEWAY
            return await writes(cid, payload)

        client.update_channel.side_effect = tvg_fails
        first = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert first["retryable"] is True
        assert client.fields[OTHER] == {"tvg_id": "b", "logo_id": 5}

        client.fields[OTHER]["logo_id"] = 99  # the operator's edit
        client.update_channel.side_effect = writes
        second = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert second["success"] is True
        assert client.fields[OTHER] == {"tvg_id": "a", "logo_id": 99}


class TestRetryWritesOnlyWhatIsLeft:

    @pytest.mark.asyncio
    async def test_n3_a_retry_writes_only_the_field_that_failed(self, db):
        """Review N3: assign_epg wrote epg_data_id and tvg_id together. On
        the rollback the tvg_id lands and the epg_data_id write fails (a
        retryable 502). The retry writes only epg_data_id."""
        execution_id = _merged_run(db, [
            _record(OTHER, {"epg_data_id": 1, "tvg_id": "a"},
                    {"epg_data_id": 77, "tvg_id": "b"}),
        ])
        client = FieldDispatcharr({OTHER: {"epg_data_id": 77, "tvg_id": "b"}})
        writes = client.update_channel.side_effect

        async def epg_fails(cid, payload):
            if "epg_data_id" in payload:
                raise BAD_GATEWAY
            return await writes(cid, payload)

        client.update_channel.side_effect = epg_fails
        first = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert first["retryable"] is True
        assert client.fields[OTHER] == {"epg_data_id": 77, "tvg_id": "a"}

        client.update_channel.reset_mock()
        client.update_channel.side_effect = writes
        second = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert second["success"] is True
        assert _field_writes(client) == [(OTHER, {"epg_data_id": 1})]
        assert client.fields[OTHER] == {"epg_data_id": 1, "tvg_id": "a"}

    @pytest.mark.asyncio
    async def test_i1_a_superseded_refused_value_is_not_written_on_a_retry(self, db):
        """Review I1: 88 was refused, then the field reached its pre-run 1.
        A retry (held open by another channel's failure) must not write 88
        over 1 now that Dispatcharr would accept it."""
        execution_id = _merged_run(db, [
            _record(OTHER, {"epg_data_id": 1}, {"epg_data_id": 77}),
            _record(OTHER, {"epg_data_id": 77}, {"epg_data_id": 88}),
            _record(CHANNEL, {"tvg_id": "x"}, {"tvg_id": "y"}),
        ])
        client = FieldDispatcharr({
            OTHER: {"epg_data_id": 88}, CHANNEL: {"tvg_id": "y"},
        })
        writes = client.update_channel.side_effect

        async def refuse_77_and_fail_tvg(cid, payload):
            if payload.get("epg_data_id") == 77:
                raise _http_error(400, "PATCH", f"/api/channels/channels/{cid}/")
            if "tvg_id" in payload:
                raise BAD_GATEWAY
            return await writes(cid, payload)

        client.update_channel.side_effect = refuse_77_and_fail_tvg
        first = await ChannelPipelineEngine(client).rollback_execution(execution_id)
        assert first["retryable"] is True
        assert client.fields[OTHER] == {"epg_data_id": 1}

        client.update_channel.reset_mock()
        client.update_channel.side_effect = writes
        second = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert second["success"] is True
        assert client.fields[OTHER] == {"epg_data_id": 1}
        assert (OTHER, {"epg_data_id": 77}) not in _field_writes(client)
        assert second["overwritten_field_changes"] == []


class TestUnmergedRunRollbackShape:

    @pytest.mark.asyncio
    async def test_the_legacy_result_always_carries_the_field_lists(self, db):
        """A run that merged nothing carries the same keys. Since bead rmjpm
        it restores its fields through the same code (here the current value
        is the run's own, so nothing is listed)."""
        session = db()
        try:
            execution = ChannelPipelineExecution(
                mode="execute", triggered_by="api", status="completed",
                started_at=datetime.utcnow(), completed_at=datetime.utcnow(),
            )
            execution.set_modified_entities([
                _record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"}),
            ])
            session.add(execution)
            session.commit()
            execution_id = execution.id
        finally:
            session.close()
        client = FieldDispatcharr({OTHER: {"tvg_id": "b"}})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id)

        assert result["success"] is True
        assert client.fields[OTHER] == {"tvg_id": "a"}
        assert result["skipped_field_restores"] == []
        assert result["overwritten_field_changes"] == []


class TestRollbackPreview:
    """The read-only preview the confirmation shows before a rollback."""

    @pytest.mark.asyncio
    async def test_the_preview_lists_overwrites_and_impossible_restores_and_writes_nothing(self, db):
        execution_id = _merged_run(db, [
            _record(CHANNEL, {"tvg_id": "old.tvg"}, {"tvg_id": "new.tvg"}),
            _record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"}),
            _record(OTHER, {"tvg_id": "b"}, {"tvg_id": "c"}),
            _record(OTHER, {"stream_profile_id": None}, {"stream_profile_id": 3}),
            _record(5, {"logo_id": 1}, {"logo_id": 2}),
        ])
        client = FieldDispatcharr(
            {CHANNEL: {"tvg_id": "new.tvg"}, OTHER: {"tvg_id": "x", "stream_profile_id": 3}},
        )

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["success"] is True
        assert preview["field_restores_checked"] is True
        assert preview["overwritten_field_changes"] == [
            _overwrite(OTHER, "tvg_id", "x", "a", run="c"),
        ]
        assert preview["skipped_field_restores"] == [{
            "channelId": 5, "channelName": "ch-5", "field": "logo_id",
            "previousValue": 1, "reason": "channel_deleted",
        }]
        client.update_channel.assert_not_awaited()
        client.delete_channel.assert_not_awaited()
        assert _status(db, execution_id) == "completed"
        assert [r.get("restored_fields") for r in _stored(db, execution_id)] == [None] * 6

    @pytest.mark.asyncio
    async def test_the_preview_reads_each_channel_once(self, db):
        execution_id = _merged_run(db, [
            _record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"}),
            _record(OTHER, {"logo_id": 1}, {"logo_id": 2}),
        ])
        client = FieldDispatcharr({OTHER: {"tvg_id": "b", "logo_id": 2}})

        await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert [c.args[0] for c in client.get_channel.await_args_list] == [OTHER]

    @pytest.mark.asyncio
    async def test_the_preview_says_when_fields_are_not_checked(self, db):
        """A run with a snapshot does not go through the field restore, so
        the preview has nothing to list and says so; the confirmation stays
        as it was. Changed by bead rmjpm: this used a run that merged nothing,
        which is now checked (``test_rmjpm_unmerged_rollback_warns.py``)."""
        from models import ChannelPipelineSnapshot

        session = db()
        try:
            execution = ChannelPipelineExecution(
                mode="execute", triggered_by="api", status="completed",
                started_at=datetime.utcnow(), completed_at=datetime.utcnow(),
            )
            execution.set_modified_entities([_record(OTHER, {"tvg_id": "a"}, {"tvg_id": "b"})])
            session.add(execution)
            session.commit()
            execution_id = execution.id
            session.add(ChannelPipelineSnapshot(execution_id=execution_id))
            session.commit()
        finally:
            session.close()
        client = FieldDispatcharr({OTHER: {"tvg_id": "x"}})

        preview = await ChannelPipelineEngine(client).preview_rollback(execution_id)

        assert preview["success"] is True
        assert preview["field_restores_checked"] is False
        assert preview["overwritten_field_changes"] == []
        assert preview["skipped_field_restores"] == []
        client.get_channel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_preview_of_an_unknown_execution_fails(self, db):
        preview = await ChannelPipelineEngine(FieldDispatcharr({})).preview_rollback(999999)
        assert preview["success"] is False


class TestActionsRecordTheValueTheyWrote:
    """The baseline: each field action's rollback entity carries the value it
    wrote, beside the pre-run value it always recorded."""

    def setup_method(self):
        self.client = MagicMock()
        self.client.update_channel = AsyncMock()
        self.client.create_logo = AsyncMock(return_value={"id": 42})
        self.client.find_logo_by_url = AsyncMock(return_value=None)
        self.client.get_all_m3u_group_settings = AsyncMock(return_value={})
        self.channels = [{
            "id": 1, "name": "ESPN", "logo_id": 5, "logo_url": None, "tvg_id": None,
            "epg_data_id": 2, "stream_profile_id": 3, "auto_created": True,
        }]
        self.client.get_channel = AsyncMock(side_effect=lambda channel_id: dict(
            next(channel for channel in self.channels if channel["id"] == channel_id)
        ))
        self.stream_ctx = StreamContext(
            stream_id=201, stream_name="ESPN HD", m3u_account_id=1,
            logo_url="http://example.com/espn.png", tvg_id="ESPN.US",
        )

    def _entity(self, action, epg_data=None):
        executor = ActionExecutor(
            self.client, existing_channels=self.channels, epg_data=epg_data,
        )
        exec_ctx = ExecutionContext()
        exec_ctx.current_channel_id = 1
        result = asyncio.get_event_loop().run_until_complete(
            executor.execute(action, self.stream_ctx, exec_ctx)
        )
        assert result.success is True
        exec_ctx.add_result(result)
        entity = exec_ctx.modified_entities[-1]
        return entity["previous"], entity.get("written")

    def test_assign_logo(self):
        assert self._entity({"type": "assign_logo", "value": "from_stream"}) == (
            {"logo_id": 5, "logo_url": None}, {"logo_id": 42},
        )

    def test_assign_tvg_id(self):
        assert self._entity({"type": "assign_tvg_id", "value": "from_stream"}) == (
            {"tvg_id": None}, {"tvg_id": "ESPN.US"},
        )

    def test_assign_epg(self):
        epg_data = [{"id": 42, "tvg_id": "dummy", "epg_source": 5}]
        assert self._entity({"type": "assign_epg", "epg_id": 5}, epg_data) == (
            {"epg_data_id": 2}, {"epg_data_id": 42},
        )

    def test_assign_epg_with_set_tvg_id(self):
        epg_data = [{"id": 42, "tvg_id": "ESPN.US", "epg_source": 5}]
        assert self._entity(
            {"type": "assign_epg", "epg_id": 5, "set_tvg_id": True}, epg_data,
        ) == (
            {"epg_data_id": 2, "tvg_id": None},
            {"epg_data_id": 42, "tvg_id": "ESPN.US"},
        )

    def test_assign_profile(self):
        assert self._entity({"type": "assign_profile", "profile_id": 7}) == (
            {"stream_profile_id": 3}, {"stream_profile_id": 7},
        )

    def test_unassign_profile(self):
        assert self._entity(
            {"type": "unassign_profile", "target": "selected", "profile_id": 3},
        ) == ({"stream_profile_id": 3}, {"stream_profile_id": None})

    def test_create_channel_update_backfill_does_not_record_a_logo_url(self):
        """Review L3: Dispatcharr channels have no logo_url, and the stream's
        logo URL must not end up in the run record."""
        self.channels[0]["logo_url"] = None
        self.stream_ctx.stream_name = "ESPN"
        previous, written = self._entity({
            "type": "create_channel", "name_template": "{stream_name}",
            "if_exists": "update",
        })
        assert written == {"tvg_id": "ESPN.US"}
        assert "http://example.com/espn.png" not in str(written)

    def test_create_channel_update_backfill(self):
        """create_channel with if_exists=update back-fills an empty tvg_id and
        records only the fields it wrote."""
        self.stream_ctx.stream_name = "ESPN"
        self.stream_ctx.logo_url = None
        assert self._entity({
            "type": "create_channel", "name_template": "{stream_name}",
            "if_exists": "update",
        }) == ({"logo_url": None, "tvg_id": None}, {"tvg_id": "ESPN.US"})

"""bead enhancedchannelmanager-svpj0: the radio flag on channels and streams.

Dispatcharr 0.32+ has ``is_radio`` on streams and channels, a nullable
``override.is_radio`` and a read-only ``effective_is_radio``. An M3U refresh
resets a provider stream's flag and an auto-created channel's own flag; only
the override survives on an auto-created channel. These tests pin where ECM
writes the flag, that ``effective_is_radio`` is never sent back, the channel
pipeline ``set_radio`` action, its rollback (snapshot and field restore), and
the DBAS backup / restore carrying the flag.

Channel and stream shapes come from the recorded 0.35.1 exchanges
(``fixtures/dispatcharr_v019_shapes_recorded.json``).
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import dispatcharr_feature_gates
from channel_pipeline_engine import ChannelPipelineEngine, non_reversible_radio_warnings
from channel_pipeline_executor import ActionExecutor, ExecutionContext
from channel_pipeline_schema import Action, ActionType
from channel_radio import (
    PROVIDER_STREAM_RADIO_REASON,
    RadioFlagError,
    channel_is_radio,
    payload_sets_radio,
    radio_write_payload,
    refused_read_only_radio_fields,
    stream_radio_refusal,
)
from dbas.custom_stream_fallback import _build_stream_payload
from dbas.importers.channels import _build_create_payload
from dbas.restore_contracts import IdRemapTable
from dispatcharr_feature_gates import RADIO_FLAG, feature_support_for_version
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import _record_run
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import db  # noqa: F401 - fixture

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
SHAPES = json.loads(FIXTURE.read_text())["shapes"]
CHANNEL_X = SHAPES["channel_is_radio"]["exchanges"]
STREAM_X = SHAPES["stream_is_radio"]["exchanges"]

# A manual channel created with is_radio true, and an auto-created channel
# whose override set it false, as Dispatcharr 0.35.1 answered.
MANUAL_RADIO = CHANNEL_X["channel_create_is_radio"]["body"]
AUTO_OVERRIDE_FALSE = CHANNEL_X["auto_created_channel_get_after_override"]["body"]
AUTO_AFTER_REFRESH = CHANNEL_X["auto_created_channel_get_after_m3u_refresh"]["body"]
CUSTOM_STREAM = STREAM_X["custom_stream_create_is_radio"]["body"]
PROVIDER_STREAM = STREAM_X["provider_stream_get_after_patch"]["body"]


@pytest.fixture(autouse=True)
def _fresh_version_cache():
    dispatcharr_feature_gates._version_cache.clear()
    yield
    dispatcharr_feature_gates._version_cache.clear()


class TestRecordedShapes:
    """The premises the code rests on, read from the recorded responses."""

    def test_manual_channel_carries_is_radio_and_effective(self):
        assert MANUAL_RADIO["auto_created"] is False
        assert MANUAL_RADIO["is_radio"] is True
        assert MANUAL_RADIO["effective_is_radio"] is True

    def test_override_wins_on_an_auto_created_channel(self):
        assert AUTO_OVERRIDE_FALSE["auto_created"] is True
        assert AUTO_OVERRIDE_FALSE["override"]["is_radio"] is False
        assert AUTO_OVERRIDE_FALSE["effective_is_radio"] is False
        assert channel_is_radio(AUTO_OVERRIDE_FALSE) is False

    def test_refresh_resets_base_but_the_override_survives(self):
        assert AUTO_AFTER_REFRESH["auto_created"] is True
        assert AUTO_AFTER_REFRESH["override"]["is_radio"] is True
        assert AUTO_AFTER_REFRESH["effective_is_radio"] is True
        assert channel_is_radio(AUTO_AFTER_REFRESH) is True

    def test_streams_have_no_override(self):
        assert CUSTOM_STREAM["is_custom"] is True and CUSTOM_STREAM["is_radio"] is True
        assert PROVIDER_STREAM["is_custom"] is False
        assert "override" not in PROVIDER_STREAM and "effective_is_radio" not in PROVIDER_STREAM


class TestFeatureGate:

    @pytest.mark.parametrize("version", ["0.28.2", "0.31.9"])
    def test_older_dispatcharr_is_refused_with_the_reason(self, version):
        support = feature_support_for_version(version, RADIO_FLAG)
        assert support.supported is False
        assert "0.32" in support.reason and version in support.reason

    @pytest.mark.parametrize("version", ["0.32.0", "0.35.1"])
    def test_032_and_later_are_supported(self, version):
        assert feature_support_for_version(version, RADIO_FLAG).supported is True

    def test_unreadable_version_is_unsupported(self):
        support = feature_support_for_version(None, RADIO_FLAG)
        assert support.supported is False
        assert "could not read" in support.reason


class TestWherTheFlagIsWritten:

    def test_manual_channel_gets_is_radio(self):
        assert radio_write_payload(MANUAL_RADIO, {"is_radio": False}) == {"is_radio": False}

    def test_auto_created_channel_gets_the_override(self):
        out = radio_write_payload(AUTO_OVERRIDE_FALSE, {"is_radio": True, "name": "X"})
        assert out == {"name": "X", "override": {"is_radio": True}}

    def test_auto_created_null_clears_the_override_field(self):
        out = radio_write_payload(AUTO_OVERRIDE_FALSE, {"is_radio": None})
        assert out == {"override": {"is_radio": None}}

    def test_other_override_fields_are_kept(self):
        out = radio_write_payload(AUTO_OVERRIDE_FALSE, {"is_radio": True, "override": {"name": "Y"}})
        assert out == {"override": {"name": "Y", "is_radio": True}}

    def test_unknown_channel_is_treated_as_manual(self):
        assert radio_write_payload({}, {"is_radio": True}) == {"is_radio": True}
        assert radio_write_payload(None, {"is_radio": True}) == {"is_radio": True}

    @pytest.mark.parametrize("value", ["true", 1, "yes"])
    def test_non_boolean_is_refused(self, value):
        with pytest.raises(RadioFlagError):
            radio_write_payload(MANUAL_RADIO, {"is_radio": value})

    def test_null_on_a_manual_channel_is_refused(self):
        with pytest.raises(RadioFlagError):
            radio_write_payload(MANUAL_RADIO, {"is_radio": None})

    def test_conflicting_override_is_refused(self):
        with pytest.raises(RadioFlagError):
            radio_write_payload(AUTO_OVERRIDE_FALSE, {"is_radio": True, "override": {"is_radio": False}})

    def test_deleting_the_override_with_a_flag_is_refused(self):
        with pytest.raises(RadioFlagError):
            radio_write_payload(AUTO_OVERRIDE_FALSE, {"is_radio": True, "override": None})

    def test_a_payload_without_the_flag_is_returned_unchanged(self):
        data = {"name": "Renamed"}
        assert radio_write_payload(AUTO_OVERRIDE_FALSE, data) is data
        assert payload_sets_radio(data) is False

    def test_effective_is_radio_is_refused_by_name(self):
        assert refused_read_only_radio_fields({"effective_is_radio": True}) == ["effective_is_radio"]
        assert refused_read_only_radio_fields({"override": {"effective_is_radio": True}}) == [
            "override.effective_is_radio"
        ]
        assert refused_read_only_radio_fields({"is_radio": True}) == []


class TestStreams:

    def test_custom_stream_may_change(self):
        assert stream_radio_refusal(CUSTOM_STREAM) is None

    def test_provider_stream_is_refused_with_the_reason(self):
        assert stream_radio_refusal(PROVIDER_STREAM) == PROVIDER_STREAM_RADIO_REASON
        assert "M3U refresh" in PROVIDER_STREAM_RADIO_REASON


# ---------------------------------------------------------------------------
# Channel pipeline set_radio action
# ---------------------------------------------------------------------------


def _executor(channels, version="0.35.1", upstream=None):
    """``upstream`` is what Dispatcharr returns for GET channel; default: the same dicts."""
    client = MagicMock()
    client.update_channel = AsyncMock()
    client.get_version = AsyncMock(return_value={"version": version, "timestamp": None})
    by_id = {c["id"]: dict(c) for c in (upstream if upstream is not None else channels)}
    client.get_channel = AsyncMock(side_effect=lambda cid: dict(by_id[cid]))
    return ActionExecutor(client, existing_channels=[dict(c) for c in channels]), client


def _stream():
    from channel_pipeline_evaluator import StreamContext

    return StreamContext(stream_id=5, stream_name="Synthetic Jazz FM")


class TestSetRadioSchema:

    def test_action_type_exists(self):
        assert ActionType("set_radio") is ActionType.SET_RADIO

    def test_default_value_is_valid(self):
        assert Action(type="set_radio", params={}).validate() == []

    @pytest.mark.parametrize("value", [True, False])
    def test_boolean_values_are_valid(self, value):
        assert Action(type="set_radio", params={"is_radio": value}).validate() == []

    @pytest.mark.parametrize("value", ["true", 1, None])
    def test_non_boolean_is_invalid(self, value):
        assert Action(type="set_radio", params={"is_radio": value}).validate() != []


@pytest.mark.asyncio
class TestSetRadioAction:

    async def test_manual_channel_is_written_and_reversible(self):
        channel = {**MANUAL_RADIO, "is_radio": False, "effective_is_radio": False}
        executor, client = _executor([channel])
        ctx = ExecutionContext(dry_run=False)
        ctx.current_channel_id = channel["id"]
        result = await executor.execute({"type": "set_radio", "is_radio": True}, _stream(), ctx)
        assert result.success is True and result.modified is True
        client.update_channel.assert_awaited_once_with(channel["id"], {"is_radio": True})
        assert result.previous_state == {"is_radio": False}
        assert result.written_state == {"is_radio": True}
        assert result.rollbackable is True
        ctx.add_result(result)
        assert ctx.modified_entities[-1]["previous"] == {"is_radio": False}
        assert ctx.non_reversible_radio_channel_ids == set()

    async def test_auto_created_channel_gets_the_override_and_is_disclosed(self):
        executor, client = _executor([AUTO_OVERRIDE_FALSE])
        ctx = ExecutionContext(dry_run=False)
        ctx.current_channel_id = AUTO_OVERRIDE_FALSE["id"]
        result = await executor.execute({"type": "set_radio", "is_radio": True}, _stream(), ctx)
        assert result.success is True and result.modified is True
        client.update_channel.assert_awaited_once_with(
            AUTO_OVERRIDE_FALSE["id"], {"override": {"is_radio": True}}
        )
        assert result.rollbackable is False
        ctx.add_result(result)
        assert ctx.modified_entities == []
        assert ctx.non_reversible_radio_channel_ids == {AUTO_OVERRIDE_FALSE["id"]}
        assert ctx.non_reversible_channel_ids == set()
        warning = non_reversible_radio_warnings(ctx.non_reversible_radio_channel_ids)[0]
        assert warning["type"] == "non_reversible_radio_changes"
        assert "will NOT restore" in warning["message"]

    async def test_channel_this_pipeline_created_is_a_manual_channel_upstream(self):
        # Found on the throwaway stack: the pipeline marks a channel it creates
        # ``auto_created`` IN MEMORY (its own provenance marker), but in
        # Dispatcharr it is a manual channel, and Dispatcharr refuses an
        # override on a manual channel (HTTP 400). The action must decide from
        # Dispatcharr's own record, not ECM's marker.
        in_memory = {"id": 9, "name": "Pipe Synthetic Jazz FM", "auto_created": True}
        upstream = {**MANUAL_RADIO, "id": 9, "is_radio": False, "effective_is_radio": False}
        executor, client = _executor([in_memory], upstream=[upstream])
        ctx = ExecutionContext(dry_run=False)
        ctx.current_channel_id = 9
        result = await executor.execute({"type": "set_radio", "is_radio": True}, _stream(), ctx)
        assert result.success is True and result.modified is True
        client.update_channel.assert_awaited_once_with(9, {"is_radio": True})
        assert result.rollbackable is True
        assert result.previous_state == {"is_radio": False}

    async def test_unreadable_channel_fails_without_writing(self):
        channel = {**MANUAL_RADIO, "is_radio": False, "effective_is_radio": False}
        executor, client = _executor([channel])
        client.get_channel = AsyncMock(side_effect=RuntimeError("connection refused"))
        ctx = ExecutionContext(dry_run=False)
        ctx.current_channel_id = channel["id"]
        result = await executor.execute({"type": "set_radio", "is_radio": True}, _stream(), ctx)
        assert result.success is False
        client.update_channel.assert_not_awaited()

    async def test_already_radio_writes_nothing(self):
        executor, client = _executor([MANUAL_RADIO])
        ctx = ExecutionContext(dry_run=False)
        ctx.current_channel_id = MANUAL_RADIO["id"]
        result = await executor.execute({"type": "set_radio", "is_radio": True}, _stream(), ctx)
        assert result.success is True and result.modified is False
        client.update_channel.assert_not_awaited()

    async def test_dry_run_writes_nothing(self):
        channel = {**MANUAL_RADIO, "is_radio": False, "effective_is_radio": False}
        executor, client = _executor([channel])
        ctx = ExecutionContext(dry_run=True)
        ctx.current_channel_id = channel["id"]
        result = await executor.execute({"type": "set_radio"}, _stream(), ctx)
        assert result.success is True and result.modified is True
        assert result.description == "Would mark the channel as radio"
        client.update_channel.assert_not_awaited()

    @pytest.mark.parametrize("version", ["0.28.2", "0.31.0"])
    async def test_older_dispatcharr_fails_the_action_with_the_reason(self, version):
        channel = {"id": 1, "name": "Old", "auto_created": False}
        executor, client = _executor([channel], version=version)
        ctx = ExecutionContext(dry_run=False)
        ctx.current_channel_id = 1
        result = await executor.execute({"type": "set_radio", "is_radio": True}, _stream(), ctx)
        assert result.success is False
        assert "0.32" in result.error and version in result.error
        client.update_channel.assert_not_awaited()

    async def test_no_channel_context_fails(self):
        executor, client = _executor([])
        result = await executor.execute({"type": "set_radio"}, _stream(), ExecutionContext(dry_run=False))
        assert result.success is False
        client.update_channel.assert_not_awaited()


# ---------------------------------------------------------------------------
# Rollback: the pre-run snapshot and the field restore put the flag back
# ---------------------------------------------------------------------------


class RadioDispatcharr:
    """A fake Dispatcharr holding each channel's streams and radio flag."""

    def __init__(self, channels):
        self.channels = {cid: dict(ch) for cid, ch in channels.items()}
        self.writes: list = []
        self.update_channel = AsyncMock(side_effect=self._update)
        self.get_channel = AsyncMock(side_effect=self._get)
        self.get_channels = AsyncMock(side_effect=self._list)
        self.get_streams_by_ids = AsyncMock(return_value=[])
        self.get_channel_groups = AsyncMock(return_value=[])
        self.delete_channel = AsyncMock()

    async def _list(self, page=1, page_size=100, **_):
        return {"count": len(self.channels), "next": None, "previous": None,
                "results": [{"id": cid} for cid in sorted(self.channels)][:page_size]}

    async def _get(self, cid):
        ch = self.channels[cid]
        return {**ch, "effective_is_radio": ch.get("is_radio", False)}

    async def _update(self, cid, payload):
        assert "effective_is_radio" not in payload
        self.writes.append((cid, dict(payload)))
        self.channels[cid].update(payload)


CH = 3


@pytest.mark.asyncio
class TestRollback:

    async def test_snapshot_capture_records_the_flag_when_dispatcharr_has_it(self, db):
        from unittest.mock import patch
        from models import ChannelPipelineSnapshot
        from tests.unit.test_hjtln17_rollback_failure_stays_retryable import _record_run as rec

        execution_id = rec(db)
        engine = ChannelPipelineEngine(MagicMock())
        engine._existing_channels = [
            {"id": 1, "name": "Radio", "channel_group_id": 2, "streams": [5], "is_radio": True,
             "effective_is_radio": True},
            {"id": 2, "name": "Old Dispatcharr", "channel_group_id": 2, "streams": [6]},
        ]
        with patch("channel_pipeline_engine.get_session", side_effect=db):
            await engine._capture_snapshot(execution_id)
        session = db()
        try:
            snap = session.query(ChannelPipelineSnapshot).filter_by(execution_id=execution_id).one()
            channels = {c["id"]: c for c in snap.get_channels_data()["channels"]}
        finally:
            session.close()
        assert channels[1]["is_radio"] is True
        assert "effective_is_radio" not in channels[1]
        assert "is_radio" not in channels[2]

    async def test_snapshot_restore_puts_the_flag_back(self, db):
        execution_id = _record_run(db, snapshot_channels=[{
            "id": CH, "name": "ch-3", "stream_ids": [10], "channel_group_id": 5,
            "epg_data_id": None, "tvg_id": None, "is_radio": False,
        }])
        client = RadioDispatcharr({CH: {"id": CH, "name": "ch-3", "streams": [10], "is_radio": True}})
        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)
        assert result["success"] is True, result
        assert client.channels[CH]["is_radio"] is False
        assert all("effective_is_radio" not in payload for _, payload in client.writes)

    async def test_snapshot_without_the_flag_does_not_send_it(self, db):
        execution_id = _record_run(db, snapshot_channels=[{
            "id": CH, "name": "ch-3", "stream_ids": [10], "channel_group_id": 5,
            "epg_data_id": None, "tvg_id": None,
        }])
        client = RadioDispatcharr({CH: {"id": CH, "name": "ch-3", "streams": [10]}})
        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)
        assert result["success"] is True, result
        assert all("is_radio" not in payload for _, payload in client.writes)

    async def test_field_rollback_puts_the_flag_back(self, db):
        execution_id = _record_run(db, modified=[{
            "type": "channel", "id": CH, "name": "ch-3",
            "previous": {"is_radio": False}, "written": {"is_radio": True},
        }])
        client = RadioDispatcharr({CH: {"id": CH, "name": "ch-3", "streams": [10], "is_radio": True}})
        result = await ChannelPipelineEngine(client).rollback_execution(execution_id, confirm=True)
        assert result.get("success") is True, result
        assert client.channels[CH]["is_radio"] is False
        assert (CH, {"is_radio": False}) in client.writes


# ---------------------------------------------------------------------------
# DBAS backup / restore
# ---------------------------------------------------------------------------


class TestBackup:

    def test_embedded_stream_carries_the_flag_and_never_the_url(self):
        from routers.backup import _safe_embedded_stream

        out = _safe_embedded_stream(CUSTOM_STREAM)
        assert out["is_radio"] is True
        assert "url" not in out and "stream_hash" not in out

    def test_embedded_stream_from_an_older_dispatcharr_has_no_flag(self):
        from routers.backup import _safe_embedded_stream

        assert "is_radio" not in _safe_embedded_stream({"id": 1, "name": "x", "m3u_account": 2})

    def test_restored_custom_stream_keeps_the_flag(self):
        archived = {"id": 9, "name": "Synth Custom Radio", "m3u_account": 1, "is_radio": True}
        payload = _build_stream_payload(archived, account_id=77, remap=IdRemapTable())
        assert payload["is_radio"] is True
        assert payload["m3u_account"] == 77


class TestRestoreChannel:

    def test_the_override_flag_is_folded_into_the_restored_channel(self):
        # The source channel was auto-created, provider said not radio, and the
        # operator set the override to radio.
        archived = {
            **{k: v for k, v in AUTO_OVERRIDE_FALSE.items() if k not in ("channel_group_id", "stream_profile_id")},
            "is_radio": False,
            "override": {**(AUTO_OVERRIDE_FALSE.get("override") or {}), "is_radio": True},
            "effective_is_radio": True,
        }
        payload, missing = _build_create_payload(archived, IdRemapTable())
        assert missing is None
        assert payload["is_radio"] is True
        assert "override" not in payload
        assert not any(key.startswith("effective_") for key in payload)
        assert "auto_created" not in payload

    def test_an_override_that_follows_the_provider_keeps_the_channel_value(self):
        archived = {"id": 4, "name": "X", "is_radio": True, "override": {"is_radio": None}}
        payload, _ = _build_create_payload(archived, IdRemapTable())
        assert payload["is_radio"] is True

    def test_manual_channel_flag_is_restored(self):
        archived = {k: v for k, v in MANUAL_RADIO.items() if k not in ("channel_group_id", "stream_profile_id")}
        payload, _ = _build_create_payload(archived, IdRemapTable())
        assert payload["is_radio"] is True
        assert "effective_is_radio" not in payload

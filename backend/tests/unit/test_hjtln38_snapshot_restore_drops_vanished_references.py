"""A snapshot channel whose stream, group or EPG entry no longer exists is
restored without it (bead enhancedchannelmanager-hjtln.38).

The snapshot restore writes each channel's pre-run streams, name, group, EPG
entry and tvg_id back in one PATCH. When one of the streams, the group or the
EPG entry has been deleted since the run, Dispatcharr refuses the whole PATCH
with 400 ("Invalid pk ... object does not exist"), so the channel landed in
``failed_channels`` on every retry and the run stayed flagged
``rollback_incomplete`` for good, its data retained forever.

Now, on a 400, the restore checks the connection (the one-row channel-list
read of beads hjtln.36 and hjtln.39), reads the channel's references back,
leaves out only those a read shows are gone, writes the rest, and lists what
it left out in ``dropped_references``. A reference that could not be read is
kept, so a transient error never drops anything and the channel stays a
failure; so does a 400 for which no reference is gone, and a write that still
fails after the drop.

These tests go through the real ``restore_snapshot`` and ``rollback_execution``
on a real SQLite database. Only Dispatcharr is faked, except where the real
``DispatcharrClient`` runs over a mock transport.
"""
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, _http_error, _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import BAD_GATEWAY, _record_run
from tests.unit.test_hjtln36_snapshot_restore_deleted_channel import (
    FakeDispatcharr, _flag, _real_client,
)

GROUP = 5
EPG = 9


class RefDispatcharr(FakeDispatcharr):
    """The fake Dispatcharr, plus channel groups and EPG entries.

    A PATCH naming a stream, group or EPG entry that does not exist is
    refused whole with 400, as Dispatcharr's serializer refuses an unknown
    primary key.
    """

    def __init__(self, channels, existing_streams, groups=(GROUP,), epg=(EPG,)):
        super().__init__(channels, existing_streams)
        self.groups = set(groups)
        self.epg = set(epg)
        self.meta: dict = {}
        self.get_channel_groups = AsyncMock(side_effect=self._groups)
        self.get_epg_data_by_id = AsyncMock(side_effect=self._epg)

    async def _groups(self):
        return [{"id": gid, "name": f"g{gid}"} for gid in sorted(self.groups)]

    async def _epg(self, eid):
        if eid not in self.epg:
            raise _http_error(404, "GET", f"/api/epg/epgdata/{eid}/")
        return {"id": eid, "tvg_id": f"epg{eid}"}

    async def _update(self, cid, payload):
        if cid in self.channels and "channel_group_id" in payload and payload["channel_group_id"] is None:
            # Dispatcharr's channel serializer does not allow a null group.
            raise _http_error(400, "PATCH", f"/api/channels/channels/{cid}/")
        if cid in self.channels:
            group = payload.get("channel_group_id")
            epg = payload.get("epg_data_id")
            if (group is not None and str(group) not in {str(g) for g in self.groups}) or (
                epg is not None and epg not in self.epg
            ):
                raise _http_error(400, "PATCH", f"/api/channels/channels/{cid}/")
        await super()._update(cid, payload)
        self.meta[cid] = {
            key: payload[key] for key in ("name", "channel_group_id", "epg_data_id", "tvg_id")
            if key in payload
        }


def _snapshot(stream_ids=(10, 30)):
    return [{
        "id": CHANNEL, "name": "ch-3", "stream_ids": list(stream_ids),
        "channel_group_id": GROUP, "epg_data_id": EPG, "tvg_id": "news.us",
    }]


#: What a restore does with each kind of vanished reference: the stream
#: leaves the list, the channel keeps its current group (Dispatcharr refuses
#: a null group), the EPG entry is set to none.
RESULTS = {"streams": "removed", "channel_group_id": "kept_current", "epg_data_id": "set_to_none"}


def _dropped(field, reference_id, reason):
    return {
        "id": CHANNEL, "name": "ch-3", "field": field,
        "referenceId": reference_id, "reason": reason, "result": RESULTS[field],
    }


def _assert_restored(db, execution_id, result):
    assert result["success"] is True
    assert result["restored_channels"] == 1
    assert result["failed_channels"] == []
    assert _status(db, execution_id) == "rolled_back"
    assert _flag(db, execution_id) == (False, None)


def _assert_held_open(db, execution_id, result):
    assert result["success"] is False
    assert result["restored_channels"] == 0
    assert result["dropped_references"] == []
    assert [f["id"] for f in result["failed_channels"]] == [CHANNEL]
    assert _flag(db, execution_id)[0] is True
    assert _status(db, execution_id) == "completed"


class TestAVanishedReferenceIsDroppedAndTheRestRestored:

    @pytest.mark.asyncio
    async def test_a_vanished_stream(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        # Stream 30 was deleted from Dispatcharr after the run.
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_restored(db, execution_id, result)
        assert result["dropped_references"] == [_dropped("streams", 30, "stream_deleted")]
        assert client.channels[CHANNEL] == [10]
        assert client.meta[CHANNEL] == {
            "name": "ch-3", "channel_group_id": GROUP, "epg_data_id": EPG, "tvg_id": "news.us",
        }

    @pytest.mark.asyncio
    async def test_a_vanished_group(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 30, 40}, groups=())

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_restored(db, execution_id, result)
        assert result["dropped_references"] == [_dropped("channel_group_id", GROUP, "group_deleted")]
        assert client.channels[CHANNEL] == [10, 30]
        # The group is left out of the write; everything else is restored.
        assert client.meta[CHANNEL] == {"name": "ch-3", "epg_data_id": EPG, "tvg_id": "news.us"}

    @pytest.mark.asyncio
    async def test_a_vanished_epg_entry(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 30, 40}, epg=())

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_restored(db, execution_id, result)
        assert result["dropped_references"] == [_dropped("epg_data_id", EPG, "epg_deleted")]
        # The entry is gone, so the channel ends up with no EPG entry, as it
        # would have had the run never happened.
        assert client.meta[CHANNEL] == {
            "name": "ch-3", "channel_group_id": GROUP, "epg_data_id": None, "tvg_id": "news.us",
        }
        second_write = client.update_channel.await_args_list[1].args[1]
        assert second_write["epg_data_id"] is None

    @pytest.mark.asyncio
    async def test_all_three_at_once_in_one_more_write(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40}, groups=(), epg=())

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_restored(db, execution_id, result)
        assert result["dropped_references"] == [
            _dropped("streams", 30, "stream_deleted"),
            _dropped("channel_group_id", GROUP, "group_deleted"),
            _dropped("epg_data_id", EPG, "epg_deleted"),
        ]
        assert client.update_channel.await_count == 2
        assert client.channels[CHANNEL] == [10]
        # The group is left out (kept as it is now); the EPG entry is cleared.
        assert client.meta[CHANNEL] == {"name": "ch-3", "epg_data_id": None, "tvg_id": "news.us"}
        assert "channel_group_id" not in client.update_channel.await_args_list[1].args[1]

    @pytest.mark.asyncio
    async def test_a_group_id_held_as_text_still_matches(self, db):
        snapshot = _snapshot()
        snapshot[0]["channel_group_id"] = str(GROUP)
        execution_id = _record_run(db, snapshot_channels=snapshot)
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_restored(db, execution_id, result)
        # Only the stream is gone; "5" is the group Dispatcharr lists as 5.
        assert result["dropped_references"] == [_dropped("streams", 30, "stream_deleted")]

    @pytest.mark.asyncio
    async def test_a_snapshot_channel_with_no_group_keeps_its_current_group(self, db):
        # The group was already gone (null) when the snapshot was taken.
        # Dispatcharr refuses a null group, so the write leaves it out.
        snapshot = _snapshot(stream_ids=(10,))
        snapshot[0]["channel_group_id"] = None
        execution_id = _record_run(db, snapshot_channels=snapshot)
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_restored(db, execution_id, result)
        assert result["dropped_references"] == []
        assert client.update_channel.await_count == 1
        assert client.channels[CHANNEL] == [10]
        assert client.meta[CHANNEL] == {"name": "ch-3", "epg_data_id": EPG, "tvg_id": "news.us"}

    @pytest.mark.asyncio
    async def test_through_the_rollback_route_too(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})

        result = await ChannelPipelineEngine(client).rollback_execution(execution_id, confirm=True)

        _assert_restored(db, execution_id, result)
        assert result["dropped_references"] == [_dropped("streams", 30, "stream_deleted")]

    @pytest.mark.asyncio
    async def test_a_flagged_run_whose_leftover_was_a_vanished_stream_clears(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})
        client.get_streams_by_ids.side_effect = BAD_GATEWAY
        engine = ChannelPipelineEngine(client)

        first = await engine.restore_snapshot(execution_id)
        _assert_held_open(db, execution_id, first)

        client.get_streams_by_ids.side_effect = client._by_ids
        second = await engine.restore_snapshot(execution_id)

        _assert_restored(db, execution_id, second)
        assert second["dropped_references"] == [_dropped("streams", 30, "stream_deleted")]

    @pytest.mark.asyncio
    async def test_a_restore_without_a_400_reads_nothing_back(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 30, 40})

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_restored(db, execution_id, result)
        assert result["dropped_references"] == []
        client.get_streams_by_ids.assert_not_awaited()
        client.get_channel_groups.assert_not_awaited()
        client.get_epg_data_by_id.assert_not_awaited()
        client.get_channels.assert_not_awaited()


class TestNothingIsDroppedWithoutAPositiveRead:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("vanished", ["stream", "group", "epg"])
    async def test_a_transient_error_on_the_confirming_read(self, db, vanished):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr(
            {CHANNEL: [10, 40]},
            existing_streams={10, 40} if vanished == "stream" else {10, 30, 40},
            groups=() if vanished == "group" else (GROUP,),
            epg=() if vanished == "epg" else (EPG,),
        )
        reader = {
            "stream": client.get_streams_by_ids,
            "group": client.get_channel_groups,
            "epg": client.get_epg_data_by_id,
        }[vanished]
        reader.side_effect = BAD_GATEWAY

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_held_open(db, execution_id, result)
        assert client.channels[CHANNEL] == [10, 40]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", [
        {"results": []},
        None,
        "ok",
        [{"name": "no id"}, 30],
    ], ids=["object", "null", "string", "malformed-rows"])
    async def test_a_stream_lookup_of_the_wrong_shape(self, db, answer):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})
        client.get_streams_by_ids.side_effect = None
        client.get_streams_by_ids.return_value = answer

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_held_open(db, execution_id, result)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", [{"results": []}, None, [5]], ids=["object", "null", "ids"])
    async def test_a_group_list_of_the_wrong_shape(self, db, answer):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 30, 40}, groups=())
        client.get_channel_groups.side_effect = None
        client.get_channel_groups.return_value = answer

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_held_open(db, execution_id, result)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", [
        "/api/accounts/token/", f"/api/epg/epgdata/{EPG + 1}/", "/api/epg/epgdata/",
    ])
    async def test_an_epg_404_that_is_not_the_entrys_own_url(self, db, path):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 30, 40}, epg=())
        client.get_epg_data_by_id.side_effect = _http_error(404, "GET", path)

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_held_open(db, execution_id, result)

    @pytest.mark.asyncio
    async def test_a_failed_connection_check(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40}, groups=(), epg=())
        client.get_channels.side_effect = BAD_GATEWAY

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_held_open(db, execution_id, result)

    @pytest.mark.asyncio
    async def test_a_400_for_another_reason_stays_a_failure(self, db):
        # Every reference exists; Dispatcharr refuses the write anyway.
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 30, 40})
        client.update_channel.side_effect = _http_error(400, "PATCH", f"/api/channels/channels/{CHANNEL}/")

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_held_open(db, execution_id, result)
        assert client.update_channel.await_count == 1

    @pytest.mark.asyncio
    async def test_a_write_that_still_fails_after_the_drop_stays_a_failure(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})
        writes = {"n": 0}

        async def second_write_fails(cid, payload):
            writes["n"] += 1
            if writes["n"] == 2:
                raise BAD_GATEWAY
            return await client._update(cid, payload)

        client.update_channel.side_effect = second_write_fails

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_held_open(db, execution_id, result)
        assert writes["n"] == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [409, 422, 500, 503])
    async def test_only_a_400_asks(self, db, status):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        client = RefDispatcharr({CHANNEL: [10, 40]}, existing_streams={10, 40})
        client.update_channel.side_effect = _http_error(status, "PATCH", f"/api/channels/channels/{CHANNEL}/")

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        _assert_held_open(db, execution_id, result)
        client.get_streams_by_ids.assert_not_awaited()


# ---------------------------------------------------------------------------
# The real client: Dispatcharr's 400 and reads over HTTP
# ---------------------------------------------------------------------------


class RealDispatcharr:
    """Dispatcharr over a mock transport: streams 10 and 40 exist, group 5
    does not, EPG entry 9 does. A PATCH naming anything else gets the 400
    Dispatcharr's serializer sends for an unknown primary key."""

    streams = {10, 40}
    groups: set = set()
    epg = {EPG}

    def __init__(self):
        self.patches: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/channels/channels/":
            return httpx.Response(200, json={"count": 1, "next": None, "results": [{"id": CHANNEL}]})
        if request.method == "POST" and path == "/api/channels/streams/by-ids/":
            ids = json.loads(request.content)["ids"]
            return httpx.Response(200, json=[{"id": s, "name": f"s{s}"} for s in ids if s in self.streams])
        if request.method == "GET" and path == "/api/channels/groups/":
            return httpx.Response(200, json=[{"id": g, "name": f"g{g}"} for g in sorted(self.groups)])
        if request.method == "GET" and path.startswith("/api/epg/epgdata/"):
            eid = int(path.rstrip("/").rsplit("/", 1)[1])
            if eid in self.epg:
                return httpx.Response(200, json={"id": eid})
            return httpx.Response(404, json={"detail": "No EPGData matches the given query."})
        if request.method == "PATCH" and path == f"/api/channels/channels/{CHANNEL}/":
            body = json.loads(request.content)
            errors = {}
            missing = [s for s in body.get("streams", []) if s not in self.streams]
            if missing:
                errors["streams"] = [f'Invalid pk "{missing[0]}" - object does not exist.']
            if "channel_group_id" in body and body["channel_group_id"] not in self.groups:
                errors["channel_group_id"] = [
                    f'Invalid pk "{body["channel_group_id"]}" - object does not exist.'
                ]
            if errors:
                return httpx.Response(400, json=errors)
            self.patches.append(body)
            return httpx.Response(200, json={"id": CHANNEL})
        return httpx.Response(404, json={"detail": "Not found."})


class TestTheRealClient:

    @pytest.mark.asyncio
    async def test_a_vanished_stream_and_group_are_dropped(self, db):
        execution_id = _record_run(db, snapshot_channels=_snapshot())
        dispatcharr = RealDispatcharr()
        client = _real_client(dispatcharr)
        try:
            result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)
        finally:
            await client._client.aclose()

        _assert_restored(db, execution_id, result)
        assert result["dropped_references"] == [
            _dropped("streams", 30, "stream_deleted"),
            _dropped("channel_group_id", GROUP, "group_deleted"),
        ]
        assert dispatcharr.patches == [
            {"streams": [10], "name": "ch-3", "epg_data_id": EPG, "tvg_id": "news.us"},
        ]


class TestAConnectionThatBreaksMidRestore:
    """Bead hjtln.39: a passed connection check is not kept, so a drop made
    after the connection broke is refused."""

    @pytest.mark.asyncio
    async def test_a_later_channel_drops_nothing(self, db):
        execution_id = _record_run(db, snapshot_channels=[
            {"id": CHANNEL, "name": "ch-3", "stream_ids": [10, 30]},
            {"id": 4, "name": "ch-4", "stream_ids": [10, 31]},
        ])
        client = RefDispatcharr({CHANNEL: [10], 4: [10]}, existing_streams={10})
        healthy = client.get_channels.side_effect
        calls = {"n": 0}

        async def list_then_fail(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] > 1:
                raise BAD_GATEWAY
            return await healthy(*args, **kwargs)

        client.get_channels.side_effect = list_then_fail

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is False
        assert result["dropped_references"] == [_dropped("streams", 30, "stream_deleted")]
        assert [f["id"] for f in result["failed_channels"]] == [4]
        assert client.channels[4] == [10]
        assert _flag(db, execution_id)[0] is True


class TestTheRealClientClearsAVanishedEpgEntry:

    @pytest.mark.asyncio
    async def test_the_second_write_sends_a_null_epg_entry(self, db):
        class NoEpgDispatcharr(RealDispatcharr):
            groups = {GROUP}
            epg: set = set()

            def __call__(self, request):
                if request.method == "PATCH":
                    body = json.loads(request.content)
                    if body.get("epg_data_id") not in (None, *self.epg):
                        return httpx.Response(400, json={
                            "epg_data_id": [f'Invalid pk "{body["epg_data_id"]}" - object does not exist.'],
                        })
                return super().__call__(request)

        execution_id = _record_run(db, snapshot_channels=_snapshot(stream_ids=(10,)))
        dispatcharr = NoEpgDispatcharr()
        client = _real_client(dispatcharr)
        try:
            result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)
        finally:
            await client._client.aclose()

        _assert_restored(db, execution_id, result)
        assert result["dropped_references"] == [_dropped("epg_data_id", EPG, "epg_deleted")]
        assert dispatcharr.patches == [{
            "streams": [10], "name": "ch-3", "channel_group_id": GROUP,
            "epg_data_id": None, "tvg_id": "news.us",
        }]

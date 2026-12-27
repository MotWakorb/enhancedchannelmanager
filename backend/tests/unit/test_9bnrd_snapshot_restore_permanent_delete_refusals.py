"""A snapshot restore treats every permanent refusal to delete a run-created
entity as final, as the no-snapshot rollback does (bead
enhancedchannelmanager-9bnrd, following ew4p6).

The rollback classifies a failed delete through ``_rollback_created_entity``
and holds the run open only for ``_RETRYABLE_ENTITY_REASONS``: a permanent
4xx (any 4xx but 401, 403, 408, 409, 425, 429 and a 404) is ``rejected`` with
its ``statusCode`` and is final. The restore now reuses that classification:
such an entity is left in place and listed in ``entities_not_reverted``; 5xx,
the transient 4xx and network errors stay in ``failed_channels`` and keep the
run open. A 404 on the entity's own URL, with the connection confirmed, means
it is already gone and counts as removed, on both paths.

Through the real ``restore_snapshot`` and ``rollback_execution``, with only
Dispatcharr faked.
"""
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from channel_pipeline_engine import ChannelPipelineEngine
from tests.unit.test_ew4p6_snapshot_restore_m3u_refusal_final import _rollback_record
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import (
    BAD_GATEWAY, _record_run,
)
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, FakeDispatcharr, _status, db,
)

CREATED_CHANNEL = {"type": "channel", "id": 900, "name": "New Sports"}
CREATED_GROUP = {"type": "group", "id": 77, "name": "Sports"}
SNAPSHOT = [{"id": CHANNEL, "name": "ch-3", "stream_ids": [10]}]
SECRET_BODY = {"detail": "Refused by http://user:hunter2@provider.invalid/list"}


def _delete_error(entity: dict, status: int, body=SECRET_BODY) -> httpx.HTTPStatusError:
    kind = "channels" if entity["type"] == "channel" else "groups"
    request = httpx.Request(
        "DELETE", f"http://dispatcharr.test/api/channels/{kind}/{entity['id']}/"
    )
    return httpx.HTTPStatusError(
        f"{status} error", request=request,
        response=httpx.Response(status, request=request, json=body),
    )


def _client(entity: dict, error) -> FakeDispatcharr:
    client = FakeDispatcharr({CHANNEL: [10], 900: []}, existing_streams={10})
    if entity["type"] == "channel":
        client.delete_channel.side_effect = error
    else:
        client.delete_channel_group.side_effect = error
    return client


def _left(entity: dict, status: int) -> dict:
    return {
        "entityType": entity["type"], "entityId": entity["id"],
        "entityName": entity["name"], "reason": "rejected", "statusCode": status,
    }


class TestPermanentRefusalsAreFinal:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("entity", [CREATED_CHANNEL, CREATED_GROUP], ids=["channel", "group"])
    @pytest.mark.parametrize("status", [400, 405, 410, 422])
    async def test_the_entity_is_left_in_place_and_the_run_completes(self, db, entity, status):
        execution_id = _record_run(db, created=[entity], snapshot_channels=SNAPSHOT)
        client = _client(entity, _delete_error(entity, status))

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is True
        assert result["failed_channels"] == []
        assert result["entities_not_reverted"] == [_left(entity, status)]
        assert _status(db, execution_id) == "rolled_back"
        assert _rollback_record(db, execution_id) == (False, None)
        assert "hunter2" not in json.dumps(result)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("entity", [CREATED_CHANNEL, CREATED_GROUP], ids=["channel", "group"])
    async def test_the_restore_and_the_rollback_agree(self, db, entity):
        """The same refusal gives the same entry on both paths."""
        error = _delete_error(entity, 422)
        restored_id = _record_run(db, created=[entity], snapshot_channels=SNAPSHOT)
        rolled_id = _record_run(db, created=[entity])

        restored = await ChannelPipelineEngine(_client(entity, error)).restore_snapshot(restored_id)
        rolled = await ChannelPipelineEngine(_client(entity, error)).rollback_execution(rolled_id)

        assert restored["entities_not_reverted"] == rolled["entities_not_reverted"]
        assert _status(db, restored_id) == _status(db, rolled_id) == "rolled_back"


class TestTheJournalNamesWhatWasLeft:

    @pytest.mark.asyncio
    async def test_a_channel_and_a_group_are_named_with_their_reasons(self, async_client):
        left = [
            _left(CREATED_CHANNEL, 400),
            {**_left(CREATED_GROUP, 400), "refusal": "m3u_account_linked"},
        ]
        engine = AsyncMock()
        engine.restore_snapshot.return_value = {
            "success": True, "execution_id": 1, "rule_name": "Sports Rule",
            "removed_channels": 0, "restored_channels": 1,
            "skipped_channels": [], "dropped_references": [],
            "failed_channels": [], "entities_not_reverted": left,
        }
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine), \
             patch("routers.channel_pipeline.journal") as journal:
            response = await async_client.post(
                "/api/auto-creation/executions/1/restore-snapshot?confirm=true"
            )

        assert response.status_code == 200
        assert journal.log_entry.call_args.kwargs["description"] == (
            "Restored snapshot for 'Sports Rule': removed 0 created channel(s), "
            "restored 1 channel(s), left 2 created item(s) in place that "
            "Dispatcharr refused to delete (channel 900: HTTP 400; group 77: "
            "linked to an M3U account)"
        )


class TestTransientFailuresStayRetryable:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("entity", [CREATED_CHANNEL, CREATED_GROUP], ids=["channel", "group"])
    @pytest.mark.parametrize("status", [401, 403, 408, 409, 425, 429, 500, 502, 503])
    async def test_a_transient_status_holds_the_run_open(self, db, entity, status):
        execution_id = _record_run(db, created=[entity], snapshot_channels=SNAPSHOT)
        client = _client(entity, _delete_error(entity, status))

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is False
        assert [f["id"] for f in result["failed_channels"]] == [entity["id"]]
        assert result["entities_not_reverted"] == []
        assert _status(db, execution_id) == "completed"
        assert _rollback_record(db, execution_id)[0] is True

    @pytest.mark.asyncio
    async def test_a_network_error_holds_the_run_open(self, db):
        execution_id = _record_run(db, created=[CREATED_CHANNEL], snapshot_channels=SNAPSHOT)
        client = _client(CREATED_CHANNEL, BAD_GATEWAY)

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert [f["id"] for f in result["failed_channels"]] == [900]
        assert _status(db, execution_id) == "completed"


class TestNotFound:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("entity", [CREATED_CHANNEL, CREATED_GROUP], ids=["channel", "group"])
    async def test_a_404_on_its_own_url_is_already_gone(self, db, entity):
        execution_id = _record_run(db, created=[entity], snapshot_channels=SNAPSHOT)
        client = _client(entity, _delete_error(entity, 404))

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert result["success"] is True
        assert result["failed_channels"] == []
        assert result["entities_not_reverted"] == []
        assert result["removed_channels"] == (1 if entity["type"] == "channel" else 0)
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_a_404_while_the_connection_check_fails_holds_the_run_open(self, db):
        """A wrong URL prefix 404s everything; such a 404 proves nothing."""
        execution_id = _record_run(db, created=[CREATED_CHANNEL], snapshot_channels=SNAPSHOT)
        client = _client(CREATED_CHANNEL, _delete_error(CREATED_CHANNEL, 404))
        client.get_channels.side_effect = _delete_error(CREATED_CHANNEL, 404)

        result = await ChannelPipelineEngine(client).restore_snapshot(execution_id)

        assert 900 in [f["id"] for f in result["failed_channels"]]
        assert result["entities_not_reverted"] == []
        assert _status(db, execution_id) == "completed"

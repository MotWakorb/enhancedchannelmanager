"""Channel-group Journal rows name the group, not its ID number (enhancedchannelmanager-ly1ns).

The Journal is how an operator traces what happened, by name. Deleting a
channel group through ``DELETE /api/channel-groups/{id}`` or the Edit Mode
bulk commit wrote rows reading "Deleted channel group 42", "Group 42" as the
Entity, and "before channel group 42 was deleted". They now name the group;
entity_id and before_value keep the ID. Renames name the old group.
"""
import asyncio as _asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

GROUP_ID = 5519


def _client(group_name="Sports"):
    client = AsyncMock()
    client.get_all_m3u_group_settings.return_value = {}
    groups = [{"id": 1, "name": "Default Group"}]
    if group_name is not ...:
        groups.append({"id": GROUP_ID, "name": group_name})
    client.get_channel_groups.return_value = groups
    client.get_channels.return_value = {
        "results": [{"id": 10, "name": "Ten", "channel_group_id": GROUP_ID}],
        "count": 1,
        "next": None,
    }

    async def _get_channel(channel_id):
        return {"id": channel_id, "channel_group_id": GROUP_ID}

    client.get_channel.side_effect = _get_channel
    client.update_channel.return_value = None
    client.delete_channel_group.return_value = None
    client.update_channel_group.return_value = None
    client.get_streams_by_ids.return_value = []
    client.get_channel_profiles.return_value = []
    client.get_logos.return_value = {"results": [], "next": None}
    return client


def _journal_double():
    double = MagicMock()
    double.log_entries.return_value = True
    double.log_entry.return_value = MagicMock()
    double.get_request_batch_id.return_value = "batch-ly1ns"
    return double


def _rows(journal_double):
    rows = []
    for call in journal_double.log_entries.call_args_list:
        rows.extend(call.args[0])
    for call in journal_double.log_entry.call_args_list:
        rows.append(call.kwargs)
    return rows


def _operator_text(row):
    return f"{row.get('entity_name')} | {row.get('description')}"


@pytest.fixture(autouse=True)
def _clear_jobs():
    from routers import channels as router_module

    router_module._BULK_COMMIT_JOBS.clear()
    yield
    router_module._BULK_COMMIT_JOBS.clear()


async def _commit_and_wait(async_client, body, *, max_polls=200):
    response = await async_client.post("/api/channels/bulk-commit", json=body)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    for _ in range(max_polls):
        await _asyncio.sleep(0)
        poll = await async_client.get(f"/api/channels/bulk-commit/{job_id}")
        payload = poll.json()
        if payload["status"] == "completed":
            return payload["result"]
        if payload["status"] == "failed":
            raise AssertionError(payload)
    raise AssertionError("bulk-commit job did not terminate")


@pytest.mark.asyncio
async def test_immediate_delete_rows_name_the_group(async_client):
    client = _client()
    journal_double = _journal_double()
    with patch("routers.channel_groups.get_client", return_value=client), \
         patch("routers.channels.journal", journal_double):
        response = await async_client.delete(f"/api/channel-groups/{GROUP_ID}")
    assert response.status_code == 200, response.text

    rows = _rows(journal_double)
    assert rows
    for row in rows:
        assert str(GROUP_ID) not in _operator_text(row), row
    delete_row = next(r for r in rows if r["action_type"] == "group_delete")
    assert delete_row["entity_name"] == "Sports"
    assert "channel group 'Sports'" in delete_row["description"]
    assert delete_row["entity_id"] == GROUP_ID
    move_row = next(r for r in rows if r["action_type"] == "update")
    assert "channel group 'Sports'" in move_row["description"]


@pytest.mark.asyncio
async def test_immediate_delete_of_an_unreadable_group_has_no_number(async_client):
    client = _client(group_name=...)
    journal_double = _journal_double()
    with patch("routers.channel_groups.get_client", return_value=client), \
         patch("routers.channels.journal", journal_double):
        response = await async_client.delete(f"/api/channel-groups/{GROUP_ID}")
    assert response.status_code == 200, response.text
    for row in _rows(journal_double):
        assert str(GROUP_ID) not in _operator_text(row), row


@pytest.mark.asyncio
async def test_bulk_delete_rows_name_the_group(async_client):
    client = _client()
    journal_double = _journal_double()
    with patch("routers.channels.get_client", return_value=client), \
         patch("routers.channels.journal", journal_double):
        data = await _commit_and_wait(async_client, {
            "operations": [{"type": "deleteChannelGroup", "groupId": GROUP_ID}],
        })
    assert data["operationsApplied"] == 1, data
    rows = _rows(journal_double)
    for row in rows:
        assert str(GROUP_ID) not in _operator_text(row), row
    delete_row = next(r for r in rows if r["action_type"] == "group_delete")
    assert delete_row["entity_name"] == "Sports"
    assert delete_row["entity_id"] == GROUP_ID


@pytest.mark.asyncio
async def test_bulk_delete_failure_detail_names_the_group(async_client):
    client = _client()
    client.delete_channel_group.side_effect = RuntimeError("boom")
    journal_double = _journal_double()
    with patch("routers.channels.get_client", return_value=client), \
         patch("routers.channels.journal", journal_double):
        data = await _commit_and_wait(async_client, {
            "operations": [{"type": "deleteChannelGroup", "groupId": GROUP_ID}],
            "continueOnError": True,
        })
    error = data["errors"][0]
    assert error["error"].startswith("Group 'Sports': ")
    assert error["groupId"] == GROUP_ID


@pytest.mark.asyncio
async def test_bulk_rename_row_names_the_old_group(async_client):
    client = _client()
    journal_double = _journal_double()
    with patch("routers.channels.get_client", return_value=client), \
         patch("routers.channels.journal", journal_double):
        data = await _commit_and_wait(async_client, {
            "operations": [{"type": "renameChannelGroup", "groupId": GROUP_ID, "newName": "Sport"}],
        })
    assert data["operationsApplied"] == 1, data
    row = next(r for r in _rows(journal_double) if r["action_type"] == "group_rename")
    assert row["description"] == "Renamed channel group 'Sports' to 'Sport'"
    assert row["entity_id"] == GROUP_ID


@pytest.mark.asyncio
async def test_bulk_profile_membership_row_names_the_profile(async_client):
    client = _client()
    client.get_channels.return_value = {
        "results": [{"id": 10, "name": "Ten", "channel_group_id": 1}], "count": 1, "next": None,
    }
    client.get_channel_profiles.return_value = [{"id": 7351, "name": "Kids"}]
    client.update_profile_channel.return_value = None
    journal_double = _journal_double()
    with patch("routers.channels.get_client", return_value=client), \
         patch("routers.channels.journal", journal_double):
        data = await _commit_and_wait(async_client, {
            "operations": [{"type": "setProfileMembership", "profileId": 7351,
                            "channelId": 10, "enabled": True}],
        })
    assert data["operationsApplied"] == 1, data
    row = next(r for r in _rows(journal_double) if r["action_type"] == "profile_membership")
    assert row["description"] == "Enabled channel 'Ten' in channel profile 'Kids'"
    assert row["after_value"]["profile_id"] == 7351

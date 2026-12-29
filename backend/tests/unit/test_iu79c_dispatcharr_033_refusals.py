"""Dispatcharr 0.31-0.33 refusals named for the operator (bead
enhancedchannelmanager-iu79c).

* 0.33 ``ChannelGroupViewSet.destroy`` (v0.35.1 ``apps/channels/api_views.py``
  1107-1124): ``DELETE /api/channels/groups/{id}/`` answers 400
  ``{"error": "Cannot delete group with M3U account associations"}`` while a
  provider M3U account links the group. On 0.28 the check never fired.
* 0.31/0.32 locked stream profiles (``core/models.py``
  ``_enforce_locked_profile``, ``core/api_views.py`` ``LockedProfileViewSet``):
  editing anything but ``user_agent`` or deleting one answers 400. A profile
  ECM creates with ``locked: true`` could never be removed again, so ECM never
  sends ``locked`` on a create.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from group_delete_refusals import is_m3u_association_refusal
from channel_pipeline_executor import ActionExecutor
from dbas.importers.groups_profiles import import_stream_profiles
from dbas.restore_contracts import EntityType, IdRemapTable, RestoreReport, RollbackLedger

GROUP_ID = 5519
UPSTREAM_ASSOCIATION_BODY = {"error": "Cannot delete group with M3U account associations"}
UPSTREAM_CHANNELS_BODY = {"error": "Cannot delete group with associated channels"}


def _status_error(status: int, body) -> httpx.HTTPStatusError:
    request = httpx.Request("DELETE", f"http://dispatcharr.invalid/api/channels/groups/{GROUP_ID}/")
    response = httpx.Response(status, request=request, json=body)
    return httpx.HTTPStatusError("refused", request=request, response=response)


# ---------------------------------------------------------------------------
# Recognising the refusal
# ---------------------------------------------------------------------------


def test_the_association_refusal_is_recognised():
    assert is_m3u_association_refusal(_status_error(400, UPSTREAM_ASSOCIATION_BODY)) is True


@pytest.mark.parametrize(
    "error",
    [
        _status_error(400, UPSTREAM_CHANNELS_BODY),
        _status_error(500, UPSTREAM_ASSOCIATION_BODY),
        _status_error(400, {"detail": "something else"}),
        RuntimeError("Cannot delete group with M3U account associations"),
    ],
)
def test_other_failures_are_not_the_association_refusal(error):
    assert is_m3u_association_refusal(error) is False


# ---------------------------------------------------------------------------
# Channel Pipeline: an empty group linked to an M3U account is kept, by name
# ---------------------------------------------------------------------------


def _executor(client):
    return ActionExecutor(
        client,
        existing_channels=[],
        existing_groups=[{"id": GROUP_ID, "name": "Sports"}],
    )


@pytest.mark.asyncio
async def test_pipeline_keeps_an_empty_group_dispatcharr_will_not_delete():
    client = MagicMock()
    client.get_channels = AsyncMock(return_value={"results": [], "count": 0})
    client.delete_channel_group = AsyncMock(
        side_effect=_status_error(400, UPSTREAM_ASSOCIATION_BODY)
    )
    result = await _executor(client).delete_group_if_empty(GROUP_ID)

    assert result.success is True
    assert result.skipped is True
    assert "'Sports'" in result.description
    assert "M3U account" in result.description
    assert str(GROUP_ID) not in result.description


@pytest.mark.asyncio
async def test_pipeline_other_group_delete_failures_still_fail():
    client = MagicMock()
    client.get_channels = AsyncMock(return_value={"results": [], "count": 0})
    client.delete_channel_group = AsyncMock(side_effect=_status_error(500, {"error": "boom"}))
    result = await _executor(client).delete_group_if_empty(GROUP_ID)
    assert result.success is False


# ---------------------------------------------------------------------------
# Orphaned-group cleanup: the refusal is reported with the group's name
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_orphan_cleanup_names_the_group_and_the_reason(async_client):
    client = AsyncMock()
    client.get_channel_groups.return_value = [{"id": GROUP_ID, "name": "Sports"}]
    client.get_all_m3u_group_settings.return_value = {}
    client.get_streams.return_value = {"results": [], "count": 0}
    client.get_channels.return_value = {"results": [], "count": 0}
    client.delete_channel_group.side_effect = _status_error(400, UPSTREAM_ASSOCIATION_BODY)

    with patch("routers.channel_groups.get_client", return_value=client), \
         patch("routers.channel_groups.journal"):
        response = await async_client.request(
            "DELETE", "/api/channel-groups/orphaned", json={"group_ids": [GROUP_ID]}
        )

    assert response.status_code == 200
    failed = response.json()["failed_groups"]
    assert len(failed) == 1
    assert failed[0]["name"] == "Sports"
    assert "'Sports'" in failed[0]["error"]
    assert "M3U account associations" in failed[0]["error"]
    assert "dispatcharr.invalid" not in failed[0]["error"]


# ---------------------------------------------------------------------------
# DBAS: a stream profile is never created locked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_locked_archived_profile_is_restored_unlocked_and_noted():
    client = AsyncMock()
    client.get_stream_profiles = AsyncMock(return_value=[{"id": 1, "name": "FFmpeg", "locked": True}])
    client.create_stream_profile = AsyncMock(return_value={"id": 40})
    report = RestoreReport(is_dry_run=False)
    archive = [
        {"id": 7, "name": "ffmpeg", "locked": True, "command": "ffmpeg", "parameters": "-i x"},
        {"id": 8, "name": "VLC", "locked": True, "command": "cvlc", "parameters": "-vv"},
        {"id": 9, "name": "Mine", "locked": False, "command": "ffmpeg", "parameters": "-y"},
    ]
    await import_stream_profiles(
        archive_rows=archive, client=client, selected=True, report=report,
        ledger=RollbackLedger(restore_id="t"), remap=IdRemapTable(),
    )

    # The destination's own locked FFmpeg is adopted by name, as before.
    cat = report.category(EntityType.STREAM_PROFILE)
    assert cat.skipped == 1 and cat.created == 2
    payloads = [call.args[0] for call in client.create_stream_profile.await_args_list]
    assert all("locked" not in payload for payload in payloads)
    assert [p["name"] for p in payloads] == ["VLC", "Mine"]
    assert any("'VLC'" in note and "protected" in note for note in report.notes)
    assert not any("'Mine'" in note for note in report.notes)


@pytest.mark.asyncio
async def test_the_dry_run_reports_the_same_note():
    client = AsyncMock()
    client.get_stream_profiles = AsyncMock(return_value=[])
    report = RestoreReport(is_dry_run=True)
    await import_stream_profiles(
        archive_rows=[{"id": 8, "name": "VLC", "locked": True}], client=client,
        selected=True, report=report, ledger=RollbackLedger(restore_id="t"),
        remap=IdRemapTable(), is_dry_run=True,
    )
    assert report.category(EntityType.STREAM_PROFILE).would_create == 1
    assert any("'VLC'" in note for note in report.notes)

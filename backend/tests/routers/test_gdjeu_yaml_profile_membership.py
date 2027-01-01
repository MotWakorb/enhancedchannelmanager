"""A YAML restore re-creates each channel profile with its saved channels.

Bead ``enhancedchannelmanager-gdjeu``. Reproduced on a throwaway Dispatcharr
0.35.1 with synthetic data: a profile ``Kids Safe`` enabling two of four
channels was exported to YAML and restored onto the same instance. The
restore reported success with no warning, and the profile came back enabling
all four channels. Dispatcharr's profile create ignores a ``channels`` list
and enables every channel unless ``start_empty`` is sent (0.30.0+).

Pinned here:

* on 0.30+ each profile is created with ``start_empty`` and exactly its saved
  channels are enabled afterwards;
* a saved channel id is mapped onto this install's channel by name and number
  when the YAML also carries the channels section, and used as it is otherwise
  (a restore onto the install it came from);
* a saved channel this install does not have is left out and named in a
  warning;
* on an older Dispatcharr, or when the version cannot be read, the profile is
  created as before (every channel enabled) and a warning says so;
* a profile row without a ``channels`` list is created as before.

Conventions: ``docs/pytest_conventions.md``. The Dispatcharr client is an
``AsyncMock``; the version gate runs real against the mocked version.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

import dispatcharr_feature_gates
import routers.backup as backup_mod


@pytest.fixture(autouse=True)
def _fresh_version_cache():
    dispatcharr_feature_gates._version_cache.clear()
    yield
    dispatcharr_feature_gates._version_cache.clear()


_DEST_CHANNELS = [
    {"id": 1, "name": "Kids", "channel_number": 104.0},
    {"id": 2, "name": "Sports", "channel_number": 103.0},
    {"id": 3, "name": "News", "channel_number": 102.0},
    {"id": 4, "name": "Local Weather", "channel_number": 101.0},
]


def _client(*, version="0.35.1", channels=_DEST_CHANNELS):
    client = AsyncMock()
    client.get_version = AsyncMock(return_value={"version": version})
    client.get_channel_profiles = AsyncMock(return_value=[{"id": 9, "name": "Old"}])
    client.delete_channel_profile = AsyncMock(return_value=None)
    counter = {"n": 20}

    async def _create(data):
        counter["n"] += 1
        return {"id": counter["n"], "name": data.get("name")}

    client.create_channel_profile = AsyncMock(side_effect=_create)
    client.bulk_update_profile_channels = AsyncMock(return_value={"status": "success"})
    client.get_channels = AsyncMock(
        return_value={"results": list(channels), "count": len(channels), "next": None}
    )
    return client


async def _restore(client, items, archived_channels=None):
    with patch("routers.backup.get_client", return_value=client):
        return await backup_mod._restore_channel_profiles(
            items, archived_channels=archived_channels
        )


@pytest.mark.asyncio
async def test_same_install_restore_enables_only_the_saved_channels():
    """The live reproduction: Kids Safe saved [2, 4] must not come back as all four."""
    client = _client()
    result = await _restore(client, [{"id": 1, "name": "Kids Safe", "channels": [2, 4]}])

    create_payload = client.create_channel_profile.await_args.args[0]
    assert create_payload["start_empty"] is True
    assert "channels" not in create_payload
    client.bulk_update_profile_channels.assert_awaited_once_with(
        21, {"channel_ids": [2, 4], "enabled": True}
    )
    assert result["warnings"] == []


@pytest.mark.asyncio
async def test_saved_ids_are_mapped_through_the_exported_channels():
    """Onto another install the ids differ; name and number find the channel."""
    client = _client()
    archived_channels = [
        {"id": 2, "name": "News", "channel_number": 102.0},
        {"id": 4, "name": "Kids", "channel_number": 104},
    ]
    await _restore(
        client, [{"id": 1, "name": "Kids Safe", "channels": [2, 4]}],
        archived_channels=archived_channels,
    )

    client.bulk_update_profile_channels.assert_awaited_once_with(
        21, {"channel_ids": [3, 1], "enabled": True}
    )


@pytest.mark.asyncio
async def test_a_saved_channel_this_install_lacks_is_left_out_and_named():
    client = _client()
    result = await _restore(client, [{"id": 1, "name": "Kids Safe", "channels": [2, 77]}])

    client.bulk_update_profile_channels.assert_awaited_once_with(
        21, {"channel_ids": [2], "enabled": True}
    )
    (warning,) = result["warnings"]
    assert "Kids Safe" in warning
    assert "1 of its 2" in warning


@pytest.mark.asyncio
async def test_an_empty_saved_selection_stays_empty():
    client = _client()
    result = await _restore(client, [{"id": 1, "name": "Nothing Yet", "channels": []}])

    assert client.create_channel_profile.await_args.args[0]["start_empty"] is True
    client.bulk_update_profile_channels.assert_not_awaited()
    assert result["warnings"] == []


@pytest.mark.asyncio
async def test_a_row_without_a_channel_list_is_created_as_before():
    client = _client()
    await _restore(client, [{"id": 1, "name": "No Selection Saved"}])

    assert "start_empty" not in client.create_channel_profile.await_args.args[0]
    client.bulk_update_profile_channels.assert_not_awaited()


@pytest.mark.asyncio
async def test_older_dispatcharr_keeps_the_old_create_and_says_so():
    client = _client(version="0.29.0")
    result = await _restore(client, [{"id": 1, "name": "Kids Safe", "channels": [2, 4]}])

    assert "start_empty" not in client.create_channel_profile.await_args.args[0]
    client.bulk_update_profile_channels.assert_not_awaited()
    (warning,) = result["warnings"]
    assert "Kids Safe" in warning
    assert "every channel enabled" in warning
    assert "0.30" in warning


@pytest.mark.asyncio
async def test_unreadable_channel_list_keeps_the_old_create_and_says_so():
    client = _client()
    client.get_channels = AsyncMock(side_effect=RuntimeError("upstream 500"))
    result = await _restore(client, [{"id": 1, "name": "Kids Safe", "channels": [2, 4]}])

    assert "start_empty" not in client.create_channel_profile.await_args.args[0]
    client.bulk_update_profile_channels.assert_not_awaited()
    assert any("Kids Safe" in w and "every channel enabled" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_failed_enable_is_reported():
    client = _client()
    client.bulk_update_profile_channels = AsyncMock(side_effect=RuntimeError("boom"))
    result = await _restore(client, [{"id": 1, "name": "Kids Safe", "channels": [2, 4]}])

    (warning,) = result["warnings"]
    assert "Kids Safe" in warning
    assert "2 saved channels" in warning


@pytest.mark.asyncio
async def test_restore_section_hands_the_exported_channels_to_the_profile_restore():
    """The YAML's own channels section is what maps the ids."""
    data = {"dispatcharr": {
        "channel_profiles": [{"id": 1, "name": "Kids Safe", "channels": [4]}],
        "channels": [{"id": 4, "name": "Kids", "channel_number": 104}],
    }}
    client = _client()
    with patch("routers.backup.get_client", return_value=client):
        await backup_mod._restore_section(data, "channel_profiles")

    client.bulk_update_profile_channels.assert_awaited_once_with(
        21, {"channel_ids": [1], "enabled": True}
    )


def _recorded(label):
    import json
    from pathlib import Path

    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
    shapes = json.loads(fixture.read_text())["shapes"]
    return shapes["restore_stream_kind_and_profile_selection"]["exchanges"][label]


def test_recorded_create_ignores_a_channels_list():
    """Why the old restore widened every profile, on the real 0.35.1 API."""
    exchange = _recorded("profile_create_channels_ignored")
    assert exchange["request_body"]["channels"] == [2, 4]
    assert exchange["body"]["channels"] == [1, 2, 3, 4, 5]


def test_recorded_start_empty_then_bulk_enable_gives_exactly_the_selection():
    """The sequence the restore now sends, on the real 0.35.1 API."""
    assert _recorded("profile_create_start_empty")["body"]["channels"] == []
    enable = _recorded("profile_bulk_enable")
    assert enable["request_body"] == {
        "channels": [{"channel_id": 2, "enabled": True}, {"channel_id": 4, "enabled": True}]
    }
    assert _recorded("profile_get_after_bulk_enable")["body"]["channels"] == [2, 4]


def test_the_client_sends_the_recorded_bulk_enable_body():
    """ECM's client turns the restore's call into exactly the recorded body."""
    import asyncio
    from unittest.mock import MagicMock

    from dispatcharr_client import DispatcharrClient

    client = DispatcharrClient.__new__(DispatcharrClient)
    response = MagicMock(content=b"{}")
    response.json.return_value = {}
    client._request = AsyncMock(return_value=response)
    asyncio.run(client.bulk_update_profile_channels(8, {"channel_ids": [2, 4], "enabled": True}))
    method, path = client._request.await_args.args
    assert (method, path) == ("PATCH", "/api/channels/profiles/8/channels/bulk-update/")
    assert client._request.await_args.kwargs["json"] == _recorded("profile_bulk_enable")["request_body"]

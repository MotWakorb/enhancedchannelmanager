"""The group-settings save answers in ECM's own shape (bead nlea5).

``PATCH /api/m3u/accounts/{id}/group-settings`` returned Dispatcharr's reply
with ECM's keys added. Dispatcharr's view answers ``{"message": ...}``
(``apps/m3u/api_views.py`` ``update_group_settings``), but nothing held it to
that: a Dispatcharr that echoed the account would have handed its stored
password and credential-bearing playlist URL to the caller, which every other
M3U account response stopped doing in bead nqob0.

What this pins: the 200 body has exactly ``message`` (Dispatcharr's text when
it is a string, else null), ``ecm_profile_apply`` and
``journalRowsUnwritten``, on both save paths (a row that names a group, and a
save with none), whatever Dispatcharr sends back.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

# Test-only values, built so no scanner reads them as a credential.
_STORED = "nlea5-" + "stored-" + "sentinel"
_QUERY_SECRET = "nlea5-" + "query-" + "sentinel"
_STD_URL = f"http://playlist.nlea5.test/get.php?username=sub&password={_QUERY_SECRET}"

_RESPONSE_KEYS = {"message", "ecm_profile_apply", "journalRowsUnwritten"}

_ROW = {
    "channel_group": 7,
    "enabled": True,
    "auto_channel_sync": False,
    "auto_sync_channel_start": None,
    "auto_sync_channel_end": None,
    "custom_properties": {},
}


def _account_echo() -> dict:
    """An upstream reply that embeds the account, as the bead feared."""
    return {
        "message": "Group settings updated successfully",
        "id": 1,
        "name": "Playlist",
        "account_type": "STD",
        "server_url": _STD_URL,
        "password": _STORED,
        "channel_groups": [dict(_ROW)],
    }


def _client(upstream) -> AsyncMock:
    client = AsyncMock()
    client.get_m3u_account.return_value = {
        "id": 1, "name": "Playlist", "channel_groups": [dict(_ROW)],
    }
    client.get_channel_groups.return_value = [{"id": 7, "name": "News"}]
    client.get_all_m3u_group_settings.return_value = []
    client.get_m3u_accounts.return_value = []
    client.update_m3u_group_settings.return_value = upstream
    return client


async def _save(async_client, client, body):
    async def no_live_rules():
        return set()

    with patch("routers.m3u.get_client", return_value=client), \
         patch("routers.m3u.journal"), \
         patch("services.profile_reconcile._resolve_live_rule_ids", no_live_rules):
        return await async_client.patch("/api/m3u/accounts/1/group-settings", json=body)


_BODIES = {
    "a row naming a group": {"group_settings": [{"channel_group": 7, "enabled": False}]},
    "no rows": {"group_settings": []},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("body", list(_BODIES.values()), ids=list(_BODIES))
async def test_an_upstream_account_echo_is_not_passed_through(async_client, body):
    client = _client(_account_echo())
    response = await _save(async_client, client, body)

    assert response.status_code == 200, response.text
    client.update_m3u_group_settings.assert_awaited()
    assert _STORED not in response.text
    assert _QUERY_SECRET not in response.text
    payload = response.json()
    assert set(payload) == _RESPONSE_KEYS
    assert payload["message"] == "Group settings updated successfully"
    assert isinstance(payload["ecm_profile_apply"], list)
    assert payload["journalRowsUnwritten"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "upstream",
    [None, [{"password": _STORED}], {"message": {"password": _STORED}}, "plain text"],
    ids=["null", "list", "object message", "string"],
)
async def test_an_unexpected_upstream_reply_still_gets_the_shape(async_client, upstream):
    client = _client(upstream)
    response = await _save(async_client, client, {"group_settings": []})

    assert response.status_code == 200, response.text
    assert _STORED not in response.text
    payload = response.json()
    assert set(payload) == _RESPONSE_KEYS
    assert payload["message"] is None

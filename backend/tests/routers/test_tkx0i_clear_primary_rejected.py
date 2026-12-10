"""Group-settings CLEAR: Dispatcharr rejects the primary after siblings were cleared (enhancedchannelmanager-tkx0i).

A CLEAR of a channel-profile selection clears the sibling accounts first and
the authoritative primary last (so a failure can never leave a cleared primary
that a stale sibling resurrects). Reordering would reopen that hole, and
Dispatcharr has no dry run to pre-validate against, so when the primary write
is rejected after siblings were cleared the route now says so: the error names
the cleared accounts by name, keeps Dispatcharr's status and safe reason, and
the cleared accounts are journalled in the same shape the sibling-failure
partial already uses. A rejection with no sibling touched is unchanged.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from tests.routers.test_profile_reconcile_hooks import (
    _account,
    _mock_client,
    _no_live_rules,
)


def _named(aid, name, selection):
    account = _account(aid, 1304, selection)
    account["name"] = name
    return account


def _rejection(status: int, body: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://dispatcharr.test/api/m3u/accounts/11/group-settings/")
    response = httpx.Response(status, request=request, text=body)
    return httpx.HTTPStatusError(f"{status} error", request=request, response=response)


def _client(accounts, primary_error):
    client = _mock_client()
    client.get_m3u_account.return_value = _named(11, "Primary IPTV", [12])  # prior HAD [12]
    client.get_all_m3u_group_settings.return_value = {1304: {"custom_properties": {}}}
    client.get_m3u_accounts.return_value = accounts
    calls = []

    async def _update(aid, data):
        calls.append(aid)
        if aid == 11:
            raise primary_error
        return {"message": "ok"}

    client.update_m3u_group_settings.side_effect = _update
    return client, calls


async def _clear(async_client, client):
    with patch("routers.m3u.get_client", return_value=client), \
         patch("routers.m3u.journal") as mock_journal, \
         patch("services.profile_reconcile._resolve_live_rule_ids", _no_live_rules):
        response = await async_client.patch(
            "/api/m3u/accounts/11/group-settings",
            json={"group_settings": [{"channel_group": 1304, "custom_properties": {}}]},
        )
    return response, mock_journal


@pytest.mark.asyncio
async def test_rejected_primary_names_cleared_siblings_and_journals_them(async_client):
    accounts = [
        _named(11, "Primary IPTV", [12]),
        _named(22, "Sling TV", [12]),
        _named(33, "Pluto Backup", [12]),
    ]
    client, calls = _client(
        accounts, _rejection(400, '{"group_settings": ["Invalid channel group."]}'),
    )

    response, mock_journal = await _clear(async_client, client)

    # Siblings first, primary last (ordering unchanged), and the primary failed.
    assert calls == [22, 33, 11]
    # Dispatcharr's status and safe reason are kept ...
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "group_settings: Invalid channel group." in detail
    # ... and the cleared siblings are named, by name, not ID.
    assert "'Sling TV'" in detail and "'Pluto Backup'" in detail
    assert "22" not in detail and "33" not in detail
    assert "re-save" in detail
    # Journalled in the existing partial-clear shape.
    mock_journal.log_entry.assert_called_once()
    kwargs = mock_journal.log_entry.call_args.kwargs
    assert kwargs["category"] == "m3u"
    assert kwargs["action_type"] == "update"
    assert kwargs["entity_id"] == 11
    assert kwargs["entity_name"] == "Primary IPTV"
    assert kwargs["after_value"] == {"cleared_siblings": [22, 33]}
    assert kwargs["before_value"] == {"aborted": True}
    assert "'Sling TV'" in kwargs["description"]
    assert "'Pluto Backup'" in kwargs["description"]


@pytest.mark.asyncio
async def test_non_upstream_primary_failure_still_names_siblings_without_leaking(async_client):
    accounts = [_named(11, "Primary IPTV", [12]), _named(22, "Sling TV", [12])]
    client, _calls = _client(accounts, RuntimeError("internal boom password=hunter2"))

    response, mock_journal = await _clear(async_client, client)

    # 503, not 500: the app-wide handler blanks every 500 detail, which would
    # hide the cleared accounts (same status as the sibling-failure partial).
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "'Sling TV'" in detail
    assert "hunter2" not in response.text and "boom" not in response.text
    mock_journal.log_entry.assert_called_once()


@pytest.mark.asyncio
async def test_unnamed_sibling_is_described_in_words(async_client):
    unnamed = _account(22, 1304, [12])
    unnamed["name"] = "  "
    accounts = [_named(11, "Primary IPTV", [12]), unnamed]
    client, _calls = _client(accounts, _rejection(400, '{"detail": "Bad row."}'))

    response, _journal = await _clear(async_client, client)

    detail = response.json()["detail"]
    assert "1 account whose name could not be read" in detail
    assert "22" not in detail


@pytest.mark.asyncio
async def test_rejected_primary_with_no_sibling_touched_is_unchanged(async_client):
    """No sibling held the selection, so nothing was cleared: plain mapped error, no journal."""
    accounts = [_named(11, "Primary IPTV", [12]), _named(22, "Sling TV", None)]
    client, calls = _client(accounts, _rejection(400, '{"detail": "Bad row."}'))

    response, mock_journal = await _clear(async_client, client)

    assert calls == [11]
    assert response.status_code == 400
    assert response.json()["detail"] == "Bad row."
    mock_journal.log_entry.assert_not_called()


@pytest.mark.asyncio
async def test_successful_clear_is_unchanged(async_client):
    accounts = [_named(11, "Primary IPTV", [12]), _named(22, "Sling TV", [12])]
    client = _mock_client()
    client.get_m3u_account.return_value = _named(11, "Primary IPTV", [12])
    client.get_m3u_accounts.return_value = accounts
    fake_reconcile = AsyncMock(return_value={"status": "no_selection", "group_id": 1304})

    with patch("routers.m3u.get_client", return_value=client), \
         patch("routers.m3u.journal"), \
         patch("services.profile_reconcile._resolve_live_rule_ids", _no_live_rules), \
         patch("services.profile_reconcile.reconcile_group_profiles", fake_reconcile):
        response = await async_client.patch(
            "/api/m3u/accounts/11/group-settings",
            json={"group_settings": [{"channel_group": 1304, "custom_properties": {}}]},
        )

    assert response.status_code == 200
    assert [c.args[0] for c in client.update_m3u_group_settings.await_args_list] == [22, 11]

"""MCP tools for bead h7xxj.2: provider account info (expiry, connections).

* ``get_provider_account_info`` reads expiry and connection limits, printing
  only the allow-listed fields: a username, password or host in an unexpected
  response key never reaches the tool's text.
* ``refresh_provider_account_info`` asks the provider for one profile's info,
  and says plainly that this spends a provider connection.
"""
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.fastmcp import FastMCP

from tools import register_all_tools
from tools._safety_policy import SAFETY_INVENTORY, ToolSafety

CANARY_USER = "example-user-mcp-leakcheck"
CANARY_CREDENTIAL = "fake-test-password-mcp-leakcheck"
CANARY_HOST = "provider-mcp-leakcheck.example.invalid"


def _registry() -> FastMCP:
    mcp = FastMCP("h7xxj2-test")
    register_all_tools(mcp)
    return mcp


def _text(result) -> str:
    return result[0][0].text


# ---------------------------------------------------------------------------
# get_provider_account_info / refresh_provider_account_info
# ---------------------------------------------------------------------------


def _profile(**overrides):
    profile = {
        "profile_id": 3, "profile_name": "Synth XC Default", "is_active": True, "is_default": True,
        "refreshed_at": "2026-12-31T01:37:46.275624Z", "provider_status": "Active",
        "authenticated": True, "is_trial": False, "expires_at": "2027-01-30T01:00:00Z",
        "expiry": "ok", "days_until_expiry": 29, "max_connections": 2, "active_connections": 0,
    }
    profile.update(overrides)
    return profile


def _info_client(listing=None, refresh=None):
    client = AsyncMock()

    async def _endpoint(contract, **kw):
        if contract.name == "m3u_provider_account_info":
            return listing
        if contract.name == "m3u_refresh_account_info":
            return refresh
        raise AssertionError(f"unexpected call {contract.name}")

    client.call_endpoint.side_effect = _endpoint
    return client


@pytest.mark.asyncio
async def test_get_prints_the_allow_listed_fields_and_nothing_else():
    planted = _profile(username=CANARY_USER, password=CANARY_CREDENTIAL, server=CANARY_HOST)
    listing = {
        "refresh": {"supported": True, "reason": None},
        "expiry_warning_days": 7,
        "accounts": [{
            "account_id": 3, "account_name": "Synth XC", "is_active": True,
            "server_url": f"http://{CANARY_HOST}", "profiles": [planted],
        }],
    }
    client = _info_client(listing=listing)
    with patch("tools.m3u.get_ecm_client", return_value=client):
        result = await _registry().call_tool("get_provider_account_info", {})
    text = _text(result)
    assert "Synth XC" in text and "Synth XC Default" in text
    assert "2027-01-30" in text and "29 days" in text
    assert "2 max" in text and "0 active" in text
    for secret in (CANARY_USER, CANARY_CREDENTIAL, CANARY_HOST):
        assert secret not in text


@pytest.mark.asyncio
async def test_get_says_unknown_not_zero_and_warns_near_expiry():
    listing = {
        "refresh": {"supported": True, "reason": None},
        "expiry_warning_days": 7,
        "accounts": [{"account_id": 3, "account_name": "Synth XC", "is_active": True, "profiles": [
            _profile(profile_id=3, expiry="unknown", expires_at=None, days_until_expiry=None,
                     max_connections=None, active_connections=None, refreshed_at=None),
            _profile(profile_id=4, profile_name="Second", expiry="soon", days_until_expiry=3),
        ]}],
    }
    client = _info_client(listing=listing)
    with patch("tools.m3u.get_ecm_client", return_value=client):
        text = _text(await _registry().call_tool("get_provider_account_info", {}))
    assert "expiry unknown" in text
    assert "connections unknown" in text
    assert "never refreshed" in text
    assert "WARNING" in text and "3 days" in text


@pytest.mark.asyncio
async def test_refresh_reports_updated_and_the_cost():
    refresh = {"status": "updated", "requested_at": "2026-12-31T12:00:00Z", "account_id": 3,
               "account_name": "Synth XC", "profile": _profile(active_connections=1)}
    client = _info_client(refresh=refresh)
    with patch("tools.m3u.get_ecm_client", return_value=client):
        text = _text(await _registry().call_tool(
            "refresh_provider_account_info", {"account_id": 3, "profile_id": 3},
        ))
    assert "updated" in text and "1 active" in text
    call = client.call_endpoint.await_args
    assert call.kwargs["path_args"] == {"account_id": 3, "profile_id": 3}


@pytest.mark.asyncio
async def test_refresh_pending_is_said_plainly():
    refresh = {"status": "pending", "requested_at": "2026-12-31T12:00:00Z", "account_id": 3,
               "account_name": "Synth XC", "profile": _profile()}
    client = _info_client(refresh=refresh)
    with patch("tools.m3u.get_ecm_client", return_value=client):
        text = _text(await _registry().call_tool(
            "refresh_provider_account_info", {"account_id": 3, "profile_id": 3},
        ))
    assert "not reported" in text


def test_refresh_description_names_the_connection_cost():
    tool = _registry()._tool_manager._tools["refresh_provider_account_info"]
    assert "connection" in tool.description
    assert SAFETY_INVENTORY["refresh_provider_account_info"] is ToolSafety.MUTATING
    assert SAFETY_INVENTORY["get_provider_account_info"] is ToolSafety.READ_ONLY

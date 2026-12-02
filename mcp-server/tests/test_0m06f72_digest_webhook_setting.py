"""Bead 0m06f.7.2: the M3U digest's webhook delivery setting through MCP.

``update_m3u_digest_settings`` gains ``send_to_webhook`` and
``get_m3u_digest_settings`` shows it. The update runs through a REAL
``ECMClient`` with only the HTTP verb mocked, so the endpoint contract's
``request_fields`` guard runs as it does in production.
"""
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.fastmcp import FastMCP

from ecm_client import ECMClient


def _mcp():
    from tools.m3u import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _settings(**overrides) -> dict:
    # Real shape: backend models.py M3UDigestSettings.to_dict()
    settings = {
        "id": 1, "enabled": True, "frequency": "daily", "email_recipients": [],
        "include_group_changes": True, "include_stream_changes": True,
        "show_detailed_list": True, "min_changes_threshold": 1,
        "send_to_discord": False, "send_to_webhook": False,
        "exclude_group_patterns": [], "exclude_stream_patterns": [], "account_ids": [],
        "last_digest_at": None, "created_at": "2026-12-02T00:00:00Z",
        "updated_at": "2026-12-02T00:00:00Z",
    }
    settings.update(overrides)
    return settings


@pytest.mark.asyncio
async def test_update_forwards_send_to_webhook_past_the_contract_guard():
    client = ECMClient()
    client.put = AsyncMock(return_value=_settings(send_to_webhook=True))
    with patch("tools.m3u.get_ecm_client", return_value=client):
        result = await _mcp().call_tool("update_m3u_digest_settings", {"send_to_webhook": True})

    assert client.put.call_args.kwargs["json_data"] == {"send_to_webhook": True}
    assert "webhook=True" in result[0][0].text


@pytest.mark.asyncio
async def test_get_shows_the_webhook_setting():
    client = AsyncMock()
    client.call_endpoint.return_value = _settings(send_to_webhook=True)
    with patch("tools.m3u.get_ecm_client", return_value=client):
        result = await _mcp().call_tool("get_m3u_digest_settings", {})

    assert "Send to webhooks: True" in result[0][0].text

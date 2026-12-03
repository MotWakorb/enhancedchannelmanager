"""GH #1069 / bead w17a3: M3U digest include patterns through MCP.

``update_m3u_digest_settings`` gains ``include_group_patterns`` and
``include_stream_patterns``; ``get_m3u_digest_settings`` shows them. The
update runs through a REAL ``ECMClient`` with only the HTTP verb mocked, so
the endpoint contract's ``request_fields`` guard runs as in production.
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
        "exclude_group_patterns": [], "exclude_stream_patterns": [],
        "include_group_patterns": [], "include_stream_patterns": [], "account_ids": [],
        "last_digest_at": None, "created_at": "2026-12-03T00:00:00Z",
        "updated_at": "2026-12-03T00:00:00Z",
    }
    settings.update(overrides)
    return settings


@pytest.mark.asyncio
async def test_update_forwards_include_patterns_past_the_contract_guard():
    client = ECMClient()
    client.put = AsyncMock(return_value=_settings(
        include_group_patterns=["^Sports"], include_stream_patterns=["ESPN"],
    ))
    with patch("tools.m3u.get_ecm_client", return_value=client):
        result = await _mcp().call_tool("update_m3u_digest_settings", {
            "include_group_patterns": ["^Sports"], "include_stream_patterns": ["ESPN"],
        })

    assert client.put.call_args.kwargs["json_data"] == {
        "include_group_patterns": ["^Sports"], "include_stream_patterns": ["ESPN"],
    }
    assert "include groups=^Sports" in result[0][0].text
    assert "include streams=ESPN" in result[0][0].text


@pytest.mark.asyncio
async def test_update_can_clear_include_patterns_with_an_empty_list():
    client = ECMClient()
    client.put = AsyncMock(return_value=_settings())
    with patch("tools.m3u.get_ecm_client", return_value=client):
        await _mcp().call_tool("update_m3u_digest_settings", {"include_group_patterns": []})

    assert client.put.call_args.kwargs["json_data"] == {"include_group_patterns": []}


@pytest.mark.asyncio
async def test_get_shows_include_patterns_and_says_when_none_are_set():
    client = AsyncMock()
    client.call_endpoint.return_value = _settings(
        include_group_patterns=["^Sports", "News"], include_stream_patterns=["ESPN"],
    )
    with patch("tools.m3u.get_ecm_client", return_value=client):
        result = await _mcp().call_tool("get_m3u_digest_settings", {})
    text = result[0][0].text
    assert "Include group patterns: ^Sports, News" in text
    assert "Include stream patterns: ESPN" in text

    client.call_endpoint.return_value = _settings()
    with patch("tools.m3u.get_ecm_client", return_value=client):
        result = await _mcp().call_tool("get_m3u_digest_settings", {})
    assert "Include patterns: none (every group and stream is in scope)" in result[0][0].text

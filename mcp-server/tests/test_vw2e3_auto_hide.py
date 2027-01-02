"""bead enhancedchannelmanager-vw2e3: MCP tools for auto-hiding broken channels."""
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from ecm_client import ECMClient
from tools._safety_policy import SAFETY_INVENTORY, ToolSafety


def _register() -> FastMCP:
    from tools.channel_health_visibility import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _text(result) -> str:
    return result[0][0].text


SETTINGS = {
    "enabled": True, "broken_flags": ["black_screen"], "outage_guard_percent": 25,
    "available_flags": ["black_screen", "low_fps", "low_bitrate"],
    "support": {"supported": True, "reason": None},
}


async def _call(tool, args, response):
    client = AsyncMock()
    if isinstance(response, Exception):
        client.call_endpoint.side_effect = response
    else:
        client.call_endpoint.return_value = response
    with patch("tools.channel_health_visibility.get_ecm_client", return_value=client):
        text = _text(await _register().call_tool(tool, args))
    return client, text


@pytest.mark.asyncio
async def test_get_settings():
    client, text = await _call("get_auto_hide_settings", {}, SETTINGS)
    client.call_endpoint.assert_awaited_once_with(ENDPOINTS["auto_hide_settings_get"])
    assert "ON" in text and "25%" in text and "black_screen" in text


@pytest.mark.asyncio
async def test_get_settings_says_why_unavailable():
    unsupported = {**SETTINGS, "enabled": False, "support": {
        "supported": False, "reason": "Hiding channels from Dispatcharr's output needs Dispatcharr 0.25 or later; this Dispatcharr is 0.24.0.",
    }}
    _client, text = await _call("get_auto_hide_settings", {}, unsupported)
    assert "Unavailable" in text and "0.25" in text


@pytest.mark.asyncio
async def test_update_sends_only_what_was_given():
    client, text = await _call(
        "update_auto_hide_settings", {"enabled": True, "outage_guard_percent": 40}, SETTINGS,
    )
    client.call_endpoint.assert_awaited_once_with(
        ENDPOINTS["auto_hide_settings_update"], body={"enabled": True, "outage_guard_percent": 40},
    )
    assert text.startswith("Saved.")


@pytest.mark.asyncio
async def test_update_with_nothing_sends_nothing():
    client, text = await _call("update_auto_hide_settings", {}, SETTINGS)
    client.call_endpoint.assert_not_awaited()
    assert text.startswith("Nothing to change")


@pytest.mark.asyncio
async def test_a_refusal_reaches_the_agent():
    _client, text = await _call(
        "update_auto_hide_settings", {"enabled": True},
        RuntimeError("409: Hiding channels from Dispatcharr's output needs Dispatcharr 0.25 or later. Auto-hide was not turned on."),
    )
    assert "0.25" in text and "not turned on" in text


@pytest.mark.asyncio
async def test_preview_lists_each_section_and_the_guard():
    preview = {
        "settings": SETTINGS,
        "would_hide": [{"channel_id": 1, "channel_name": "Synth One", "channel_number": 701.0, "reason": "All 1 stream broken"}],
        "blocked_by_guard": [], "would_show": [],
        "overrides_kept": [], "overrides_cleared": [],
        "hidden_by_hand": [{"channel_id": 2, "channel_name": "Synth Two", "channel_number": 702.0, "reason": "All 1 stream broken"}],
        "guard": {"checked": 4, "would_hide": 1, "share_percent": 25.0, "threshold_percent": 25, "blocked": False},
    }
    client, text = await _call("preview_auto_hide", {}, preview)
    client.call_endpoint.assert_awaited_once_with(ENDPOINTS["auto_hide_preview"])
    assert "Would hide (1)" in text and "701 Synth One (id=1)" in text
    assert "hidden by hand" in text and "1 of 4" in text and "BLOCKED" not in text


@pytest.mark.asyncio
async def test_list_channels():
    rows = {"channels": [
        {"channel_id": 1, "channel_name": "Synth One", "channel_number": 701.0, "state": "hidden", "reason": "All 1 stream broken"},
        {"channel_id": 3, "channel_name": "Synth Three", "channel_number": 703.0, "state": "operator_shown", "reason": "All 2 streams broken"},
    ]}
    _client, text = await _call("list_auto_hidden_channels", {}, rows)
    assert "auto-hidden" in text and "shown again by the operator" in text


@pytest.mark.asyncio
async def test_show_channel_uses_the_path_arg():
    client, text = await _call(
        "show_auto_hidden_channel", {"channel_id": 7},
        {"channel_id": 7, "channel_name": "Synth Seven", "state": "operator_shown"},
    )
    client.call_endpoint.assert_awaited_once_with(
        ENDPOINTS["auto_hide_show_channel"], path_args={"channel_id": 7},
    )
    assert "Synth Seven" in text and "will not hide it again" in text


@pytest.mark.asyncio
async def test_the_contract_accepts_what_the_tool_sends():
    client = ECMClient.__new__(ECMClient)
    client.patch = AsyncMock(return_value=SETTINGS)
    await client.call_endpoint(
        ENDPOINTS["auto_hide_settings_update"],
        body={"enabled": True, "broken_flags": ["low_fps"], "outage_guard_percent": 10},
    )
    client.patch.assert_awaited_once()


def test_safety_classification():
    assert SAFETY_INVENTORY["get_auto_hide_settings"] is ToolSafety.READ_ONLY
    assert SAFETY_INVENTORY["preview_auto_hide"] is ToolSafety.READ_ONLY
    assert SAFETY_INVENTORY["list_auto_hidden_channels"] is ToolSafety.READ_ONLY
    assert SAFETY_INVENTORY["update_auto_hide_settings"] is ToolSafety.MUTATING
    assert SAFETY_INVENTORY["show_auto_hidden_channel"] is ToolSafety.MUTATING

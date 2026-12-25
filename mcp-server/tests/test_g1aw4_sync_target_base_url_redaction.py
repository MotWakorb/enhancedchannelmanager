"""MCP sync-target tools never print base_url userinfo (bead g1aw4).

``list_sync_targets`` printed ``base_url`` verbatim, and so did the
``delete_sync_target`` preview, so a URL stored as ``https://user:pass@host``
put the user name and password into the agent transcript. The backend read
shape now redacts the userinfo too, but these tools redact on their own as
well: a backend from before that change, or any other path that hands them a
raw URL, must not reach the transcript.
"""
import re
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import pytest

# Test-only values, built so no scanner reads them as a credential.
_USER = "replica-" + "user"
_PASS = "replica-" + "pass-" + "value"
_RAW = f"https://{_USER}:{_PASS}@b.example.com:8443/dispatcharr"


def _sync_mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.sync_targets import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _text(result) -> str:
    return result[0][0].text


def _printed_url(text: str):
    """The one URL the tool printed, parsed."""
    urls = re.findall(r"https://[^\s,)]+", text)
    assert len(urls) == 1, urls
    return urlsplit(urls[0])


@pytest.mark.asyncio
async def test_list_redacts_userinfo_and_keeps_the_host():
    mcp = _sync_mcp()
    client = AsyncMock()
    client.call_endpoint.return_value = [
        {"id": 1, "name": "DR Site", "enabled": True, "base_url": _RAW},
    ]

    with patch("tools.sync_targets.get_ecm_client", return_value=client):
        text = _text(await mcp.call_tool("list_sync_targets", {}))

    assert _PASS not in text
    assert _USER not in text
    url = _printed_url(text)
    assert (url.hostname, url.port, url.path) == ("b.example.com", 8443, "/dispatcharr")
    assert url.password is None
    assert "DR Site" in text


@pytest.mark.asyncio
async def test_delete_preview_redacts_userinfo():
    mcp = _sync_mcp()
    client = AsyncMock()
    client.call_endpoint.return_value = {"id": 1, "name": "DR Site", "base_url": _RAW}

    with patch("tools.sync_targets.get_ecm_client", return_value=client):
        text = _text(await mcp.call_tool("delete_sync_target", {"target_id": 1}))

    assert _PASS not in text
    assert _USER not in text
    url = _printed_url(text)
    assert (url.hostname, url.port) == ("b.example.com", 8443)
    assert url.password is None
    # Bead so7fl: the preview says the confirmed delete is refused to the MCP key.
    assert "would be deleted" in text


@pytest.mark.asyncio
async def test_a_url_without_userinfo_is_printed_as_is():
    mcp = _sync_mcp()
    client = AsyncMock()
    client.call_endpoint.return_value = [
        {"id": 1, "name": "DR Site", "enabled": True, "base_url": "https://dr.example.com/x"},
    ]

    with patch("tools.sync_targets.get_ecm_client", return_value=client):
        text = _text(await mcp.call_tool("list_sync_targets", {}))

    url = _printed_url(text)
    assert url.geturl() == "https://dr.example.com/x"

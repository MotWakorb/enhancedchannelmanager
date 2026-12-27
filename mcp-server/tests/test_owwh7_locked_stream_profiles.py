"""list_stream_profiles names locked profiles earlier restores left (bead enhancedchannelmanager-owwh7).

Before beads iu79c and shx57, ECM restores could create Dispatcharr stream
profiles with ``locked: true``, which Dispatcharr never lets anyone delete. The
backend's ``GET /api/stream-profiles/locked-report`` names them; the MCP read
tool relays that message so an agent sees it where it lists profiles.
"""
import pytest
from unittest.mock import AsyncMock, patch

PROFILES = [
    {"id": 1, "name": "FFmpeg", "is_active": True, "locked": True},
    {"id": 9, "name": "Restored HEVC", "is_active": True, "locked": True},
]
MESSAGE = (
    "Dispatcharr has 1 locked stream profile that is not one of its built-in "
    "profiles: 'Restored HEVC' (id 9). ..."
)
# The tool never reads the guide reference; any opaque value will do.
GUIDE = "guide-ref"


def _mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.profiles import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


async def _call(report):
    mcp = _mcp()
    calls = []

    async def call_endpoint(endpoint, **kwargs):
        calls.append(endpoint.name)
        if endpoint.name == "stream_profiles_list":
            return PROFILES
        if isinstance(report, Exception):
            raise report
        return report

    client = AsyncMock()
    client.call_endpoint.side_effect = call_endpoint
    with patch("tools.profiles.get_ecm_client", return_value=client):
        result = await mcp.call_tool("list_stream_profiles", {})
    content = result[0] if isinstance(result, tuple) else result
    return calls, "\n".join(getattr(item, "text", str(item)) for item in content)


@pytest.mark.asyncio
async def test_relays_the_locked_report_message():
    report = {"profiles": [{"id": 9, "name": "Restored HEVC", "reason": "not_built_in"}],
              "basis": "locked_not_built_in", "guide": GUIDE, "message": MESSAGE}
    calls, text = await _call(report)

    assert calls == ["stream_profiles_list", "stream_profiles_locked_report"]
    assert "Restored HEVC (id=9)" in text
    assert MESSAGE in text


@pytest.mark.asyncio
async def test_says_nothing_extra_when_none_are_suspect():
    report = {"profiles": [], "basis": "locked_not_built_in", "guide": GUIDE, "message": None}
    _calls, text = await _call(report)

    assert "Warning" not in text
    assert "None" not in text


@pytest.mark.asyncio
async def test_a_failed_report_still_lists_profiles():
    _calls, text = await _call(RuntimeError("boom"))

    assert "Found 2 stream profiles" in text
    assert "could not check for locked profiles" in text

"""assign_epg help must say epg_id is an EPG SOURCE id (bead enhancedchannelmanager-p58el).

In a pipeline rule, assign_epg's ``epg_id`` is an EPG source id (what
``list_epg_sources`` prints as ``id=``), not an EPG data row id such as the
``epg_id`` in an EPG match candidate.
"""
import pytest


async def _tool_description(mcp, name: str) -> str:
    for t in await mcp.list_tools():
        if t.name == name:
            return t.description or ""
    raise AssertionError(f"tool {name!r} not registered")


@pytest.mark.asyncio
async def test_create_rule_help_says_epg_id_is_a_source_id():
    from mcp.server.fastmcp import FastMCP
    from tools.channel_pipeline import register

    mcp = FastMCP("test")
    register(mcp)
    doc = await _tool_description(mcp, "create_channel_pipeline_rule")
    line = next(ln for ln in doc.splitlines() if "assign_epg" in ln and "epg_id" in ln)
    assert "source" in line.lower(), line
    assert "list_epg_sources" in doc

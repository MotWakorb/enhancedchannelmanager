"""Bead rmjpm — rolling back a no-snapshot run that merged nothing restores,
warns and reports like a merged run, so the MCP tools describe one rule for
every no-snapshot rollback.
"""
import pytest
from unittest.mock import AsyncMock, patch


def _mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.channel_pipeline import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _descriptions():
    tools = {tool.name: tool for tool in _mcp()._tool_manager.list_tools()}
    return (
        tools["rollback_channel_pipeline"].description,
        tools["preview_channel_pipeline_rollback"].description,
    )


class TestOneRuleForEveryNoSnapshotRollback:

    def test_the_rollback_tool_no_longer_leaves_numbers_as_found(self):
        rollback, _ = _descriptions()
        assert "left as found" not in rollback
        assert "whether or not it merged streams" in rollback

    def test_the_preview_tool_covers_runs_that_merged_nothing(self):
        _, preview = _descriptions()
        assert "whether or not it merged streams" in preview

    @pytest.mark.asyncio
    async def test_an_unchecked_preview_no_longer_blames_an_unmerged_run(self):
        mcp = _mcp()
        client = AsyncMock()
        client.call_endpoint.return_value = {
            "success": True, "execution_id": 7, "field_restores_checked": False,
            "overwritten_field_changes": [], "skipped_field_restores": [],
        }
        with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
            result = await mcp.call_tool("preview_channel_pipeline_rollback", {"execution_id": 7})
        text = result[0][0].text
        assert "merged no streams" not in text
        assert "pre-run snapshot" in text


STREAM_CHANGES = [
    {"channelId": 3, "channelName": "CNN", "removedStreams": [{"id": 12, "name": "Sky"}, {"id": 13}],
     "restoredStreams": [{"id": 11}], "orderOnly": False},
    {"channelId": 4, "channelName": "BBC", "removedStreams": [], "restoredStreams": [],
     "orderOnly": True},
    {"channelId": 5, "channelName": "TNT", "unread": True},
]


async def _call(tool, response):
    mcp = _mcp()
    client = AsyncMock()
    client.call_endpoint.return_value = response
    with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
        result = await mcp.call_tool(tool, {"execution_id": 7})
    return result[0][0].text


class TestStreamListChanges:
    """Review M1 (round 1): the stream lists a run that merged nothing
    recorded are written back whole; the tools say what that changes."""

    @pytest.mark.asyncio
    async def test_the_preview_names_each_stream_list_change(self):
        text = await _call("preview_channel_pipeline_rollback", {
            "success": True, "execution_id": 7, "field_restores_checked": True,
            "overwritten_field_changes": [], "skipped_field_restores": [],
            "stream_list_changes": STREAM_CHANGES,
            "number_collisions": [], "number_collisions_checked": True,
        })
        assert "3 channel stream list(s) would be replaced" in text
        assert "CNN (#3): would take off Sky, stream #13; would put back stream #11" in text
        assert "BBC (#4): would restore the stream order" in text
        assert "TNT (#5): could not be read; its stream list would be replaced unchecked" in text
        assert "no field changed since the run" not in text.lower()

    @pytest.mark.asyncio
    async def test_the_rollback_names_each_stream_list_change(self):
        text = await _call("rollback_channel_pipeline", {
            "success": True, "entities_removed": 0, "entities_restored": 3,
            "overwritten_field_changes": [], "skipped_field_restores": [],
            "stream_list_changes": STREAM_CHANGES[:1],
        })
        assert "1 channel stream list(s) were replaced" in text
        assert "CNN (#3): took off Sky, stream #13; put back stream #11" in text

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

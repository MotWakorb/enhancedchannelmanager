"""enhancedchannelmanager-hjtln.36 — the snapshot restore tool names the
channels it skipped because they were deleted after the run.

The backend now reports a snapshot channel Dispatcharr no longer has in
``skipped_channels`` (reason ``channel_deleted``) instead of
``failed_channels``, and lets the restore complete. The tool must still name
those channels, must not call them failures, and must keep the retry warning
for real failures only.
"""
import pytest
from unittest.mock import AsyncMock, patch


def _register():
    from tools.channel_pipeline import register
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _text(result) -> str:
    return result[0][0].text


async def _restore(response: dict) -> str:
    mcp = _register()
    mock_client = AsyncMock()
    mock_client.call_endpoint.return_value = response
    with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
        result = await mcp.call_tool(
            "restore_channel_pipeline_snapshot",
            {"execution_id": 9, "confirm": True},
        )
    return _text(result)


GONE = {"id": 11, "name": "Gone Sports", "reason": "channel_deleted", "statusCode": 404}


class TestSkippedDeletedChannels:

    @pytest.mark.asyncio
    async def test_a_skipped_channel_is_named_and_not_called_a_failure(self):
        text = await _restore({
            "success": True,
            "execution_id": 9,
            "rule_name": "News Rule",
            "removed_channels": 0,
            "restored_channels": 3,
            "skipped_channels": [GONE],
            "failed_channels": [],
        })

        assert "1 channel(s) skipped" in text
        assert "Dispatcharr reports them as not found" in text
        assert "deleted since the run" in text
        assert "#11 Gone Sports" in text
        assert "FAILED" not in text
        assert "re-running" not in text.lower()

    @pytest.mark.asyncio
    async def test_a_mix_lists_the_skipped_and_the_failed_channel_separately(self):
        text = await _restore({
            "success": False,
            "execution_id": 9,
            "rule_name": "News Rule",
            "removed_channels": 0,
            "restored_channels": 2,
            "skipped_channels": [GONE],
            "failed_channels": [
                {"id": 12, "name": "Flaky", "error": "Dispatcharr returned an error (HTTP 503)."},
            ],
        })

        skipped_line = next(line for line in text.splitlines() if "skipped" in line)
        failed_line = next(line for line in text.splitlines() if "FAILED" in line)
        assert "#11 Gone Sports" in skipped_line
        assert "Flaky" not in skipped_line
        assert "#12 Flaky" in failed_line
        assert "Gone Sports" not in failed_line

    @pytest.mark.asyncio
    async def test_an_older_server_without_the_list_still_renders(self):
        text = await _restore({
            "success": True,
            "execution_id": 9,
            "rule_name": "News Rule",
            "removed_channels": 1,
            "restored_channels": 3,
            "failed_channels": [],
        })

        assert "3 channel(s) restored" in text
        assert "skipped" not in text

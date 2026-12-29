"""enhancedchannelmanager-hjtln.38 — the snapshot restore tool names the
references Dispatcharr no longer has, with what each channel got instead.

The backend now restores a snapshot channel whose stream, channel group or
EPG entry was deleted since the run without that reference, and reports it
in ``dropped_references``. The tool must name each one, must not call it a
failure, and must keep the retry warning for real failures only.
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


DROPPED = [
    {"id": 3, "name": "News", "field": "streams", "referenceId": 30,
     "reason": "stream_deleted", "result": "removed"},
    {"id": 4, "name": "Sports", "field": "channel_group_id", "referenceId": 5,
     "reason": "group_deleted", "result": "kept_current"},
    {"id": 4, "name": "Sports", "field": "epg_data_id", "referenceId": 9,
     "reason": "epg_deleted", "result": "set_to_none"},
]


class TestDroppedReferences:

    @pytest.mark.asyncio
    async def test_each_dropped_reference_is_named_and_not_called_a_failure(self):
        text = await _restore({
            "success": True,
            "execution_id": 9,
            "rule_name": "News Rule",
            "removed_channels": 0,
            "restored_channels": 2,
            "skipped_channels": [],
            "dropped_references": DROPPED,
            "failed_channels": [],
        })

        line = next(line for line in text.splitlines() if "reference(s)" in line)
        assert line.startswith("3 reference(s) no longer in Dispatcharr")
        assert "the rest of each channel was restored" in line
        assert "#3 News: stream 30 removed" in line
        assert "#4 Sports: group 5 kept as current" in line
        assert "#4 Sports: EPG entry 9 set to none" in line
        assert "FAILED" not in text
        assert "re-running" not in text.lower()

    @pytest.mark.asyncio
    async def test_a_mix_keeps_the_dropped_and_the_failed_apart(self):
        text = await _restore({
            "success": False,
            "execution_id": 9,
            "rule_name": "News Rule",
            "removed_channels": 0,
            "restored_channels": 1,
            "skipped_channels": [],
            "dropped_references": DROPPED[:1],
            "failed_channels": [
                {"id": 12, "name": "Flaky", "error": "Dispatcharr returned an error (HTTP 503)."},
            ],
        })

        dropped_line = next(line for line in text.splitlines() if "reference(s)" in line)
        failed_line = next(line for line in text.splitlines() if "FAILED" in line)
        assert "#3 News: stream 30 removed" in dropped_line
        assert "Flaky" not in dropped_line
        assert "#12 Flaky" in failed_line
        assert "News" not in failed_line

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
        assert "reference(s)" not in text

    @pytest.mark.asyncio
    async def test_an_entry_without_a_result_still_renders(self):
        # A server from before the per-reference outcome was reported.
        text = await _restore({
            "success": True, "execution_id": 9, "rule_name": "News Rule",
            "removed_channels": 0, "restored_channels": 1, "failed_channels": [],
            "dropped_references": [
                {"id": 3, "name": "News", "field": "streams", "referenceId": 30, "reason": "stream_deleted"},
            ],
        })

        assert "#3 News: stream 30" in text

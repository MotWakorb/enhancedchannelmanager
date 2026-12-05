"""Bead hjtln.30 — merged-run rollback restores logo, tvg_id, EPG and stream
profile, and the MCP surface says what it overwrote or could not restore.

* rollback_channel_pipeline names every field it restored over a later change
  (``overwritten_field_changes``) and every field it could not restore
  (``skipped_field_restores``), so a caller never reads success for a field
  that was not restored.
* preview_channel_pipeline_rollback is the read-only warning a caller reads
  before rolling back: it calls the GET rollback-preview endpoint and lists
  the same two things, changing nothing.
"""
import pytest
from unittest.mock import AsyncMock, patch

OVERWRITTEN = [{
    "channelId": 3, "channelName": "CNN", "field": "tvg_id",
    "replacedValue": "mine.tvg", "restoredValue": "old.tvg", "runValue": "new.tvg",
    "reason": "changed_since_run",
}]
SKIPPED = [{
    "channelId": 4, "channelName": "BBC", "field": "logo_id",
    "previousValue": 5, "reason": "channel_deleted",
}]


def _mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.channel_pipeline import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


class TestRollbackOutputNamesFields:

    @pytest.mark.asyncio
    async def test_overwritten_and_skipped_fields_are_listed(self):
        mcp = _mcp()
        client = AsyncMock()
        client.call_endpoint.return_value = {
            "success": True, "entities_removed": 0, "entities_restored": 2,
            "skipped_number_restores": [], "streams_not_restored": [],
            "entities_not_reverted": [],
            "overwritten_field_changes": OVERWRITTEN,
            "skipped_field_restores": SKIPPED,
        }
        with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
            result = await mcp.call_tool("rollback_channel_pipeline", {"execution_id": 7})
        text = result[0][0].text

        assert "1 field(s) were restored over a change made after the run" in text
        assert "CNN (#3): TVG-ID was 'mine.tvg'; restored to 'old.tvg'" in text
        assert "1 field(s) were not restored" in text
        assert "BBC (#4): logo (logo #5 before the run): the channel no longer exists in Dispatcharr" in text

    @pytest.mark.asyncio
    async def test_no_field_lines_when_both_lists_are_empty(self):
        mcp = _mcp()
        client = AsyncMock()
        client.call_endpoint.return_value = {
            "success": True, "entities_removed": 1, "entities_restored": 0,
            "overwritten_field_changes": [], "skipped_field_restores": [],
        }
        with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
            result = await mcp.call_tool("rollback_channel_pipeline", {"execution_id": 7})
        text = result[0][0].text
        assert "field(s)" not in text


class TestFieldWording:
    """Shared with the UI (hjtln.30 UX review): ids read as "EPG #17", a
    refusal is said in operator words, and a refusal is not jargon."""

    @pytest.mark.asyncio
    async def test_ids_are_prefixed_and_a_refusal_is_plainly_worded(self):
        mcp = _mcp()
        client = AsyncMock()
        client.call_endpoint.return_value = {
            "success": True, "entities_removed": 0, "entities_restored": 1,
            "overwritten_field_changes": [{
                "channelId": 3, "channelName": "CNN", "field": "epg_data_id",
                "replacedValue": 17, "restoredValue": 4, "runValue": 88,
                "reason": "changed_since_run",
            }],
            "skipped_field_restores": [{
                "channelId": 4, "channelName": "BBC", "field": "stream_profile_id",
                "previousValue": 2, "reason": "rejected", "statusCode": 400,
            }],
        }
        with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
            result = await mcp.call_tool("rollback_channel_pipeline", {"execution_id": 7})
        text = result[0][0].text

        assert "CNN (#3): EPG was EPG #17; restored to EPG #4 (the run had set EPG #88)" in text
        assert (
            "BBC (#4): stream profile (stream profile #2 before the run): "
            "Dispatcharr would not accept this value (HTTP 400)"
        ) in text
        assert "refused the write" not in text


class TestRollbackPreviewTool:

    @pytest.mark.asyncio
    async def test_the_preview_calls_the_read_only_endpoint_and_lists_both(self):
        mcp = _mcp()
        client = AsyncMock()
        client.call_endpoint.return_value = {
            "success": True, "execution_id": 7, "field_restores_checked": True,
            "overwritten_field_changes": OVERWRITTEN, "skipped_field_restores": SKIPPED,
        }
        with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
            result = await mcp.call_tool(
                "preview_channel_pipeline_rollback", {"execution_id": 7},
            )
        text = result[0][0].text

        endpoint = client.call_endpoint.await_args.args[0]
        assert endpoint.name == "ac_rollback_preview"
        assert endpoint.method == "GET"
        assert client.call_endpoint.await_args.kwargs["path_args"] == {"execution_id": 7}
        assert "Nothing was changed" in text
        assert "1 field(s) would be restored over a change made after the run" in text
        assert "CNN (#3): TVG-ID is now 'mine.tvg'; it would be restored to 'old.tvg'" in text
        assert "1 field(s) cannot be restored" in text

    @pytest.mark.asyncio
    async def test_a_preview_with_nothing_to_warn_about_says_so(self):
        mcp = _mcp()
        client = AsyncMock()
        client.call_endpoint.return_value = {
            "success": True, "execution_id": 7, "field_restores_checked": True,
            "overwritten_field_changes": [], "skipped_field_restores": [],
        }
        with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
            result = await mcp.call_tool(
                "preview_channel_pipeline_rollback", {"execution_id": 7},
            )
        text = result[0][0].text
        assert "no field changed since the run would be overwritten" in text.lower()

    @pytest.mark.asyncio
    async def test_a_run_whose_fields_are_not_checked_says_so(self):
        mcp = _mcp()
        client = AsyncMock()
        client.call_endpoint.return_value = {
            "success": True, "execution_id": 7, "field_restores_checked": False,
            "overwritten_field_changes": [], "skipped_field_restores": [],
        }
        with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
            result = await mcp.call_tool(
                "preview_channel_pipeline_rollback", {"execution_id": 7},
            )
        text = result[0][0].text
        assert "does not restore logo, tvg_id, EPG or stream profile fields" in text

    def test_the_preview_is_read_only_and_the_rollback_stays_destructive(self):
        from tools._safety_policy import SAFETY_INVENTORY, ToolSafety

        assert SAFETY_INVENTORY["preview_channel_pipeline_rollback"] is ToolSafety.READ_ONLY
        assert SAFETY_INVENTORY["rollback_channel_pipeline"] is ToolSafety.DESTRUCTIVE

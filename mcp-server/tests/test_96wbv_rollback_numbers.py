"""Bead 96wbv — a merged-run rollback restores channel numbers like the other
channel fields, and the MCP surface says which later numbers it overwrote and
which restored numbers another channel already uses.

* A channel number arrives in ``overwritten_field_changes`` and
  ``skipped_field_restores`` as the field ``channel_number``; it reads as
  "channel number", and 105.0 reads as 105.
* ``number_collisions`` names, per restored number, each other channel that
  currently uses it. Dispatcharr allows that, so the number is restored.
* ``number_collisions_checked`` False says the check could not be made.
"""
import pytest
from unittest.mock import AsyncMock, patch

COLLISIONS = [{
    "channelId": 3, "channelName": "CNN", "number": 105.0,
    "otherChannelId": 77, "otherChannelName": "ESPN",
}]
NUMBER_OVERWRITE = [{
    "channelId": 3, "channelName": "CNN", "field": "channel_number",
    "replacedValue": 555.0, "restoredValue": 105, "runValue": 130,
    "reason": "changed_since_run",
}]


def _mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.channel_pipeline import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


async def _call(tool, response):
    mcp = _mcp()
    client = AsyncMock()
    client.call_endpoint.return_value = response
    with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
        result = await mcp.call_tool(tool, {"execution_id": 7})
    return result[0][0].text


class TestRollbackOutput:

    @pytest.mark.asyncio
    async def test_a_number_restored_over_a_later_change_is_named(self):
        text = await _call("rollback_channel_pipeline", {
            "success": True, "entities_removed": 0, "entities_restored": 1,
            "overwritten_field_changes": NUMBER_OVERWRITE,
            "skipped_field_restores": [],
            "number_collisions": [], "number_collisions_checked": True,
        })
        assert (
            "CNN (#3): channel number was 555; restored to 105 (the run had set 130)"
        ) in text

    @pytest.mark.asyncio
    async def test_a_number_that_could_not_be_restored_is_named(self):
        text = await _call("rollback_channel_pipeline", {
            "success": True, "entities_removed": 0, "entities_restored": 0,
            "overwritten_field_changes": [],
            "skipped_field_restores": [{
                "channelId": 4, "channelName": "BBC", "field": "channel_number",
                "previousValue": 9.0, "reason": "channel_deleted",
            }],
        })
        assert (
            "BBC (#4): channel number (9 before the run): "
            "the channel no longer exists in Dispatcharr"
        ) in text

    @pytest.mark.asyncio
    async def test_a_restored_number_another_channel_uses_is_named(self):
        text = await _call("rollback_channel_pipeline", {
            "success": True, "entities_removed": 0, "entities_restored": 1,
            "overwritten_field_changes": [], "skipped_field_restores": [],
            "number_collisions": COLLISIONS, "number_collisions_checked": True,
        })
        assert "1 restored channel number(s) are also used by another channel" in text
        assert "CNN (#3) is back on 105; ESPN (#77) currently uses 105 too" in text

    @pytest.mark.asyncio
    async def test_an_unchecked_collision_list_is_said(self):
        text = await _call("rollback_channel_pipeline", {
            "success": True, "entities_removed": 0, "entities_restored": 1,
            "overwritten_field_changes": [], "skipped_field_restores": [],
            "number_collisions": [], "number_collisions_checked": False,
        })
        assert "could not check whether a restored channel number is used by another channel" in text.lower()

    @pytest.mark.asyncio
    async def test_no_collision_line_without_the_key(self):
        """Older servers and snapshot restores carry no collision keys."""
        text = await _call("rollback_channel_pipeline", {
            "success": True, "entities_removed": 1, "entities_restored": 0,
        })
        assert "channel number" not in text.lower()


class TestPreviewOutput:

    @pytest.mark.asyncio
    async def test_the_preview_names_numbers_and_collisions(self):
        text = await _call("preview_channel_pipeline_rollback", {
            "success": True, "execution_id": 7, "field_restores_checked": True,
            "overwritten_field_changes": NUMBER_OVERWRITE, "skipped_field_restores": [],
            "number_collisions": COLLISIONS, "number_collisions_checked": True,
        })
        assert "CNN (#3): channel number is now 555; it would be restored to 105" in text
        assert "1 restored channel number(s) would also be used by another channel" in text
        assert "CNN (#3) would go back to 105; ESPN (#77) currently uses 105" in text
        assert "Dispatcharr allows" in text

    @pytest.mark.asyncio
    async def test_a_collision_alone_is_still_a_warning(self):
        text = await _call("preview_channel_pipeline_rollback", {
            "success": True, "execution_id": 7, "field_restores_checked": True,
            "overwritten_field_changes": [], "skipped_field_restores": [],
            "number_collisions": COLLISIONS, "number_collisions_checked": True,
        })
        assert "ESPN (#77) currently uses 105" in text
        assert "no field changed since the run would be overwritten" not in text.lower()

    @pytest.mark.asyncio
    async def test_an_unchecked_preview_collision_list_is_said(self):
        text = await _call("preview_channel_pipeline_rollback", {
            "success": True, "execution_id": 7, "field_restores_checked": True,
            "overwritten_field_changes": [], "skipped_field_restores": [],
            "number_collisions": [], "number_collisions_checked": False,
        })
        assert "could not check whether a restored channel number is used by another channel" in text.lower()


class TestDocstrings:

    def test_the_tools_describe_number_restores(self):
        from tools import channel_pipeline

        mcp = _mcp()
        tools = {tool.name: tool for tool in mcp._tool_manager.list_tools()}
        rollback = tools["rollback_channel_pipeline"].description
        preview = tools["preview_channel_pipeline_rollback"].description
        assert "Channel numbers are not part of this preview" not in preview
        assert "channel number" in preview.lower()
        assert "currently uses" in preview
        assert "currently uses" in rollback
        assert channel_pipeline is not None

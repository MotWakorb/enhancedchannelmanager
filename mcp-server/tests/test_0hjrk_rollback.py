"""bd-0hjrk.2 — MCP rollback_auto_creation: refusal surfacing + success wording.

The engine refuses to roll back an execution with no recorded created/modified
entities (returns ``success=False`` + an error). The backend router turns that
into an HTTP 400 whose ``detail`` is the refusal message, so the MCP client's
``call_endpoint`` raises with that text. The tool must surface it clearly rather
than report a phantom clean rollback.

On success the tool clarifies the wording: it reports channels deleted AND
channels restored to their pre-run stream sets (streams un-merged).
"""
import pytest
from unittest.mock import AsyncMock, patch


def _make_ecm_client_mock(**method_returns):
    mock = AsyncMock()
    for method, return_value in method_returns.items():
        getattr(mock, method).return_value = return_value
    return mock


class TestRollbackRefusalSurfaced:
    """The refusal message reaches the user clearly."""

    @pytest.mark.asyncio
    async def test_refusal_via_http_error_is_surfaced(self):
        """Backend 400 (engine refusal) -> call_endpoint raises -> tool returns
        the refusal text, not a phantom 'rolled back' success line."""
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        refusal = (
            "No recorded created or modified entities for execution 5; cannot "
            "guarantee a rollback (the run predates entity tracking or made no "
            "changes). Refusing to mark it rolled_back."
        )
        mock_client = AsyncMock()
        mock_client.call_endpoint.side_effect = RuntimeError(
            f"POST /api/auto-creation/executions/5/rollback failed (400): {refusal}"
        )

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_auto_creation", {"execution_id": 5})

        text = result[0][0].text
        assert "cannot guarantee a rollback" in text.lower()
        assert "5" in text
        # Must NOT claim a clean rollback happened.
        assert "rolled back. 0 channel" not in text.lower()

    @pytest.mark.asyncio
    async def test_refusal_via_success_false_dict_is_surfaced(self):
        """Defensive: if the engine refusal reaches the tool as a dict
        (success False / error) instead of an exception, surface it too."""
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        refusal = (
            "No recorded created or modified entities for execution 9; cannot "
            "guarantee a rollback. Refusing to mark it rolled_back."
        )
        mock_client = _make_ecm_client_mock(call_endpoint={
            "success": False,
            "error": refusal,
        })

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_auto_creation", {"execution_id": 9})

        text = result[0][0].text
        assert "cannot guarantee a rollback" in text.lower()
        # The tool surfaces the refusal as "Cannot roll back execution 9: ..."
        # The old assertion 'not in ... or "refus" in' was always-True because
        # the error path says "Cannot roll back" (no "rolled back" phrase).
        # Assert the exact prefix so inversion/deletion of the success=False
        # handling would fail this test.
        assert text.startswith("Cannot roll back execution 9"), (
            f"Expected refusal to start with 'Cannot roll back execution 9', got: {text!r}"
        )


class TestRollbackSuccessWording:
    """On success the tool clarifies deleted vs un-merged channels."""

    @pytest.mark.asyncio
    async def test_success_reports_deleted_and_unmerged(self):
        """N deleted + M restored renders both counts and explains un-merge."""
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        mock_client = _make_ecm_client_mock(call_endpoint={
            "success": True,
            "execution_id": 7,
            "rule_name": "Sports Rule",
            "entities_removed": 45,
            "entities_restored": 3,
        })

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_auto_creation", {"execution_id": 7})

        text = result[0][0].text
        assert "45" in text
        assert "3" in text
        assert "delet" in text.lower()
        # Clarified wording: restored channels had their pre-run stream sets put
        # back (streams un-merged).
        assert "un-merg" in text.lower() or "pre-run stream" in text.lower()

    @pytest.mark.asyncio
    async def test_success_with_only_deletions(self):
        """A create-only run rollback reports deletions and 0 restored."""
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        mock_client = _make_ecm_client_mock(call_endpoint={
            "success": True,
            "execution_id": 8,
            "rule_name": "News Rule",
            "entities_removed": 10,
            "entities_restored": 0,
        })

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_auto_creation", {"execution_id": 8})

        text = result[0][0].text
        assert "10" in text
        assert "delet" in text.lower()


class TestRollbackSkippedNumberRestores:
    """Bead wbqlf review W1: a channel number the rollback left as found is
    named in the tool output, not only in the journal."""

    @pytest.mark.asyncio
    async def test_skipped_number_restores_are_listed(self):
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        mock_client = _make_ecm_client_mock(call_endpoint={
            "success": True,
            "execution_id": 7,
            "entities_removed": 0,
            "entities_restored": 0,
            "skipped_number_restores": [
                {"channelId": 3, "channelName": "CNN", "previousNumber": 7,
                 "baselineNumber": 120, "serverNumber": 555,
                 "reason": "changed_since_run"},
                {"channelId": 4, "channelName": "BBC", "previousNumber": 8,
                 "baselineNumber": 121, "reason": "unreadable"},
            ],
        })

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_channel_pipeline", {"execution_id": 7})

        text = result[0][0].text
        assert "2 channel number(s) were left as found" in text
        assert "CNN (#3): now 555, the run set 120; not put back to 7" in text
        assert "BBC (#4): could not be read, so it was not put back to 8" in text

    @pytest.mark.asyncio
    async def test_a_merge_rollback_says_numbers_are_not_restored(self):
        """Review S2 (wbqlf); since bead hjtln.8 sent only for a merged run's
        number record saved before build 0121, which is left as found."""
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        mock_client = _make_ecm_client_mock(call_endpoint={
            "success": True, "execution_id": 9,
            "entities_removed": 0, "entities_restored": 1,
            "skipped_number_restores": [
                {"channelId": 3, "channelName": "CNN", "previousNumber": 7,
                 "baselineNumber": 120, "reason": "not_restored_merge_rollback"},
            ],
        })

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_channel_pipeline", {"execution_id": 9})

        text = result[0][0].text
        assert (
            "CNN (#3): not put back to 7; rolling back a run that merged "
            "streams restores only the streams"
        ) in text

    @pytest.mark.asyncio
    async def test_a_failed_restore_write_is_named(self):
        """Confirmation review (wbqlf): reason restore_failed."""
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        mock_client = _make_ecm_client_mock(call_endpoint={
            "success": True, "execution_id": 9,
            "entities_removed": 0, "entities_restored": 0,
            "skipped_number_restores": [
                {"channelId": 3, "channelName": "CNN", "previousNumber": 50,
                 "baselineNumber": 2001, "reason": "restore_failed"},
            ],
        })

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_channel_pipeline", {"execution_id": 9})

        assert (
            "CNN (#3): the write to put it back to 50 failed, so it is still "
            "where the run left it (2001)"
        ) in result[0][0].text

    @pytest.mark.asyncio
    async def test_streams_not_put_back_are_named(self):
        """Bead hjtln.9: a stream the run removed that the rollback could
        not put back (deleted upstream since the run) is named."""
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        mock_client = _make_ecm_client_mock(call_endpoint={
            "success": True, "execution_id": 9,
            "entities_removed": 0, "entities_restored": 1,
            "streams_not_restored": [
                {"channelId": 3, "channelName": "CNN", "streamId": 30,
                 "reason": "stream_deleted"},
                {"channelId": 4, "channelName": None, "streamId": 41,
                 "reason": "restore_failed"},
            ],
        })

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_channel_pipeline", {"execution_id": 9})

        text = result[0][0].text
        assert "2 stream(s) the run removed were not put back:" in text
        assert "CNN (#3): stream 30 no longer exists in Dispatcharr" in text
        assert "Channel 4 (#4): stream 41 could not be written back" in text

    @pytest.mark.asyncio
    async def test_no_skip_section_when_nothing_was_skipped(self):
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        mock_client = _make_ecm_client_mock(call_endpoint={
            "success": True, "execution_id": 8,
            "entities_removed": 1, "entities_restored": 0,
            "skipped_number_restores": [],
        })

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_channel_pipeline", {"execution_id": 8})

        assert "left as found" not in result[0][0].text


class TestIncompleteRollback:
    """Bead hjtln.17: a rollback whose writes failed is left retryable, and
    the tool says so and names everything not reverted."""

    @pytest.mark.asyncio
    async def test_an_incomplete_rollback_names_what_was_not_reverted(self):
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        mock_client = _make_ecm_client_mock(call_endpoint={
            "success": False, "retryable": True, "execution_id": 9,
            "error": "Rollback of execution 9 is incomplete",
            "entities_removed": 0, "entities_restored": 0,
            "skipped_number_restores": [],
            "streams_not_restored": [
                {"channelId": 3, "channelName": "CNN", "streamId": 20,
                 "reason": "restore_failed"},
                {"channelId": 3, "channelName": "CNN", "streamId": 40,
                 "reason": "remove_failed"},
            ],
            "entities_not_reverted": [
                {"entityType": "channel", "entityId": 900,
                 "entityName": "New Sports", "reason": "delete_failed"},
                {"entityType": "channel", "entityId": 7,
                 "entityName": None, "reason": "restore_failed"},
            ],
        })

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_channel_pipeline", {"execution_id": 9})

        text = result[0][0].text
        assert text.startswith(
            "Rollback of execution 9 is INCOMPLETE. The run was not marked "
            "rolled back; call rollback_channel_pipeline again to retry."
        )
        assert "rolled back. 0 channel" not in text.lower()
        assert "1 stream(s) the run removed were not put back:" in text
        assert "CNN (#3): stream 20 could not be written back" in text
        assert "1 stream(s) the run added were not taken off:" in text
        assert "CNN (#3): stream 40 is still on the channel" in text
        assert "2 channel(s) or group(s) were not reverted:" in text
        assert "channel New Sports (#900): could not be deleted" in text
        assert "channel 7 (#7): its earlier state could not be written back" in text

    @pytest.mark.asyncio
    async def test_permanent_failures_are_named_with_their_reason(self):
        """DI-6 review F-2: a deleted channel or a refused write is reported
        under its own reason, with the HTTP status, on a finished rollback."""
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        mock_client = _make_ecm_client_mock(call_endpoint={
            "success": True, "execution_id": 9,
            "entities_removed": 0, "entities_restored": 0,
            "skipped_number_restores": [
                {"channelId": 8, "channelName": "ESPN", "previousNumber": 5,
                 "baselineNumber": 9, "reason": "channel_deleted", "statusCode": 404},
            ],
            "streams_not_restored": [
                {"channelId": 3, "channelName": "CNN", "streamId": 20,
                 "reason": "channel_deleted", "statusCode": 404},
                {"channelId": 4, "channelName": "BBC", "streamId": 21,
                 "reason": "rejected", "statusCode": 422},
                {"channelId": 4, "channelName": "BBC", "streamId": 40,
                 "reason": "remove_rejected", "statusCode": 422},
            ],
            "entities_not_reverted": [
                {"entityType": "channel", "entityId": 7, "entityName": "Old",
                 "reason": "channel_deleted", "statusCode": 404},
                {"entityType": "group", "entityId": 77, "entityName": "G",
                 "reason": "rejected", "statusCode": 403},
            ],
        })

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_channel_pipeline", {"execution_id": 9})

        text = result[0][0].text
        assert text.startswith("Execution 9 rolled back.")
        assert "ESPN (#8): the channel no longer exists in Dispatcharr, so it was not put back to 5" in text
        assert "CNN (#3): stream 20 was not put back; the channel no longer exists in Dispatcharr" in text
        assert "BBC (#4): stream 21 was not put back; Dispatcharr refused the write (HTTP 422)" in text
        assert "BBC (#4): stream 40 is still on the channel; Dispatcharr refused the write (HTTP 422)" in text
        assert "channel Old (#7): no longer exists in Dispatcharr" in text
        assert "group G (#77): Dispatcharr refused the change (HTTP 403)" in text

    @pytest.mark.asyncio
    async def test_a_group_an_m3u_account_links_is_named_with_the_reason(self):
        """Bead 3smia: Dispatcharr 0.33+ will not delete a group an M3U
        account links; the rollback says so instead of only the status."""
        from tools.channel_pipeline import register
        from mcp.server.fastmcp import FastMCP

        mcp = FastMCP("test")
        register(mcp)

        mock_client = _make_ecm_client_mock(call_endpoint={
            "success": True, "execution_id": 9,
            "entities_removed": 0, "entities_restored": 0,
            "skipped_number_restores": [], "streams_not_restored": [],
            "entities_not_reverted": [
                {"entityType": "group", "entityId": 77, "entityName": "Sports",
                 "reason": "rejected", "statusCode": 400,
                 "refusal": "m3u_account_linked"},
            ],
        })

        with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
            result = await mcp.call_tool("rollback_channel_pipeline", {"execution_id": 9})

        text = result[0][0].text
        assert (
            "group Sports (#77): Dispatcharr refused to delete it because it is "
            "linked to an M3U account (HTTP 400)"
        ) in text

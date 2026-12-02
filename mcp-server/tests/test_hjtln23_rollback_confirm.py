"""rollback_channel_pipeline can confirm a snapshot run's rollback
(bead enhancedchannelmanager-hjtln.23).

For an execution with a pre-run snapshot the backend rollback route is a FULL
restore and answers 409 until ``confirm=true`` is sent. The tool never sent
it, so such a run could not be rolled back. The tool now takes ``confirm``
(default false, as restore_channel_pipeline_snapshot does), sends it as a
query parameter, and explains the confirm-gate 409 instead of printing it raw.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from ecm_client import _http_error

PATH = "/api/channel-pipeline/executions/5/rollback"
CONFIRM_DETAIL = (
    "Execution 5 has a pre-run snapshot, so rollback performs a FULL restore "
    "that overwrites the current stream assignments of every snapshot channel "
    "with the pre-run state — any changes made after the run will be lost. "
    "Re-send with confirm=true (or use /restore-snapshot) to acknowledge."
)


def _conflict(detail):
    request = httpx.Request("POST", f"http://ecm.test{PATH}")
    response = httpx.Response(409, json={"detail": detail}, request=request)
    error = httpx.HTTPStatusError("409 Conflict", request=request, response=response)
    return _http_error("POST", PATH, error)


async def _call(tool, args, side_effect):
    from tools.channel_pipeline import register

    mcp = FastMCP("test")
    register(mcp)
    client = AsyncMock()
    client.call_endpoint.side_effect = side_effect
    with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
        result = await mcp.call_tool(tool, args)
    return result[0][0].text, client


OK = {"success": True, "removed_channels": 1, "restored_channels": 2, "failed_channels": []}


class TestRollbackConfirm:

    @pytest.mark.asyncio
    async def test_confirm_true_is_sent_and_the_rollback_succeeds(self):
        text, client = await _call(
            "rollback_channel_pipeline", {"execution_id": 5, "confirm": True}, [OK],
        )

        assert client.call_endpoint.await_count == 1
        assert client.call_endpoint.await_args.kwargs["query"] == {"confirm": True}
        assert not text.startswith("Error")
        assert "confirm=true" not in text

    @pytest.mark.asyncio
    async def test_the_contract_allows_the_confirm_query_param(self):
        from _endpoint_contracts import ENDPOINTS

        assert "confirm" in ENDPOINTS["ac_rollback"].query_params

    @pytest.mark.asyncio
    async def test_without_confirm_a_snapshot_run_gets_a_clear_message(self):
        text, client = await _call(
            "rollback_channel_pipeline", {"execution_id": 5},
            _conflict(CONFIRM_DETAIL),
        )

        assert "CONFIRMATION REQUIRED" in text
        assert "pre-run snapshot" in text
        assert "overwrite" in text.lower()
        assert "call again with confirm=true" in text
        assert "rollback_channel_pipeline(execution_id=5, confirm=true)" in text
        assert not text.startswith("Error")
        assert "HTTP 409" not in text
        assert "already in progress" not in text
        assert "still running" not in text
        # Without confirm, the tool does not send it.
        assert not client.call_endpoint.await_args.kwargs.get("query")

    @pytest.mark.asyncio
    async def test_a_run_without_a_snapshot_rolls_back_without_confirm(self):
        text, client = await _call(
            "rollback_channel_pipeline", {"execution_id": 5},
            [{"success": True, "entities_removed": 2, "entities_restored": 0}],
        )

        assert "CONFIRMATION REQUIRED" not in text
        assert not text.startswith("Error")

    @pytest.mark.asyncio
    async def test_the_other_409s_are_not_read_as_the_confirm_gate(self):
        in_progress = (
            "A rollback of execution 5 is already in progress. Nothing was "
            "changed; wait for it to finish. Re-send with confirm=true if needed."
        )
        text, _ = await _call(
            "rollback_channel_pipeline", {"execution_id": 5}, _conflict(in_progress),
        )
        assert "already in progress" in text
        assert "CONFIRMATION REQUIRED" not in text

        running = "Execution 5 is still running. Nothing was changed; pre-run snapshot."
        text, _ = await _call(
            "rollback_channel_pipeline", {"execution_id": 5}, _conflict(running),
        )
        assert "still running" in text
        assert "CONFIRMATION REQUIRED" not in text

    @pytest.mark.asyncio
    async def test_the_deprecated_alias_forwards_confirm(self):
        text, client = await _call(
            "rollback_auto_creation", {"execution_id": 5, "confirm": True}, [OK],
        )

        assert client.call_endpoint.await_args.kwargs["query"] == {"confirm": True}
        assert not text.startswith("Error")

    @pytest.mark.asyncio
    async def test_the_deprecated_alias_explains_the_confirm_gate(self):
        text, _ = await _call(
            "rollback_auto_creation", {"execution_id": 5}, _conflict(CONFIRM_DETAIL),
        )

        assert "CONFIRMATION REQUIRED" in text
        assert "confirm=true" in text

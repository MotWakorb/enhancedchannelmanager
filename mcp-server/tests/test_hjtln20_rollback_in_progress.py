"""A rollback refused because another is running is reported plainly
(bead enhancedchannelmanager-hjtln.20).

The backend allows one rollback or snapshot restore of an execution at a
time and answers an overlapping one with HTTP 409 "already in progress".
The tools must say that nothing changed and that the other rollback is still
running, not print a bare HTTP error. The snapshot confirm gate's 409 on
/rollback keeps its own wording.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from ecm_client import _http_error

DETAIL = (
    "A rollback of execution 5 is already in progress. Nothing was changed; "
    "wait for it to finish, then check the execution's status before retrying."
)


def _conflict(path, detail):
    """The error ECMClient raises for a 409 with a FastAPI ``detail``."""
    request = httpx.Request("POST", f"http://ecm.test{path}")
    response = httpx.Response(409, json={"detail": detail}, request=request)
    error = httpx.HTTPStatusError("409 Conflict", request=request, response=response)
    return _http_error("POST", path, error)


def _register():
    from tools.channel_pipeline import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


async def _call(tool, args, side_effect):
    mcp = _register()
    client = AsyncMock()
    client.call_endpoint.side_effect = side_effect
    with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
        result = await mcp.call_tool(tool, args)
    return result[0][0].text


class TestRollbackInProgress:

    @pytest.mark.asyncio
    async def test_rollback_says_another_rollback_is_running(self):
        text = await _call(
            "rollback_channel_pipeline", {"execution_id": 5},
            _conflict("/api/channel-pipeline/executions/5/rollback", DETAIL),
        )

        assert "already in progress" in text
        assert "changed nothing" in text
        assert not text.startswith("Error")

    @pytest.mark.asyncio
    async def test_restore_says_another_rollback_is_running(self):
        text = await _call(
            "restore_channel_pipeline_snapshot", {"execution_id": 5, "confirm": True},
            _conflict("/api/channel-pipeline/executions/5/restore-snapshot", DETAIL),
        )

        assert "already in progress" in text
        assert "changed nothing" in text
        assert not text.startswith("Error")

    @pytest.mark.asyncio
    async def test_an_in_progress_result_dict_is_not_reported_as_a_rollback(self):
        text = await _call(
            "rollback_channel_pipeline", {"execution_id": 5},
            [{"success": False, "rollback_in_progress": True, "error": DETAIL}],
        )

        assert "already in progress" in text
        assert "rolled back." not in text

    @pytest.mark.asyncio
    async def test_the_confirm_gate_409_keeps_its_own_message(self):
        confirm = (
            "Execution 5 has a pre-run snapshot, so rollback performs a FULL "
            "restore ... Re-send with confirm=true (or use /restore-snapshot)."
        )
        text = await _call(
            "rollback_channel_pipeline", {"execution_id": 5},
            _conflict("/api/channel-pipeline/executions/5/rollback", confirm),
        )

        assert "confirm=true" in text
        assert "already in progress" not in text


RUNNING_DETAIL = (
    "Execution 5 is still running. Nothing was changed; wait for the run to "
    "finish, then retry. A run cut off by a shutdown or restart is marked "
    "interrupted or abandoned, and can then be rolled back."
)


class TestARevertThatTimesOut:
    """Review DI22-3: the backend no longer cuts a revert off (bead
    hjtln.24), so this client's own 300 s timeout is the only cap. A revert
    it gives up on may still be running or partly applied; the tools must
    say so rather than report a plain failure."""

    @staticmethod
    def _timeout(path):
        # What ECMClient.post raises on httpx.TimeoutException.
        return TimeoutError(f"POST {path} timed out after 300.0s")

    @pytest.mark.asyncio
    async def test_rollback_says_it_may_still_be_running(self):
        text = await _call(
            "rollback_channel_pipeline", {"execution_id": 404},
            self._timeout("/api/channel-pipeline/executions/404/rollback"),
        )

        assert "timed out after 300" in text
        assert "may still be running or partly applied" in text
        assert "list_channel_pipeline_executions" in text
        assert not text.startswith("Error")

    @pytest.mark.asyncio
    async def test_restore_says_it_may_still_be_running(self):
        # Id 404 also checks the timeout is not read as "no snapshot" (404).
        text = await _call(
            "restore_channel_pipeline_snapshot", {"execution_id": 404, "confirm": True},
            self._timeout("/api/channel-pipeline/executions/404/restore-snapshot"),
        )

        assert "timed out after 300" in text
        assert "may still be running or partly applied" in text
        assert "NO pre-run snapshot" not in text
        assert not text.startswith("Error")


class TestRollbackOfARunStillRunning:
    """Bead hjtln.22: the backend refuses to revert a run that has not
    finished, with HTTP 409 "is still running". The tools say the run is
    still running and nothing changed, not that another rollback is running
    and not a bare HTTP error."""

    @pytest.mark.asyncio
    async def test_rollback_says_the_run_is_still_running(self):
        text = await _call(
            "rollback_channel_pipeline", {"execution_id": 5},
            _conflict("/api/channel-pipeline/executions/5/rollback", RUNNING_DETAIL),
        )

        assert "execution 5 is still running" in text.lower()
        assert "changed nothing" in text
        assert "already in progress" not in text
        assert not text.startswith("Error")

    @pytest.mark.asyncio
    async def test_restore_says_the_run_is_still_running(self):
        text = await _call(
            "restore_channel_pipeline_snapshot", {"execution_id": 5, "confirm": True},
            _conflict("/api/channel-pipeline/executions/5/restore-snapshot", RUNNING_DETAIL),
        )

        assert "execution 5 is still running" in text.lower()
        assert "changed nothing" in text
        assert "already in progress" not in text
        assert not text.startswith("Error")

    @pytest.mark.asyncio
    async def test_a_run_in_progress_result_dict_is_not_reported_as_a_rollback(self):
        text = await _call(
            "rollback_channel_pipeline", {"execution_id": 5},
            [{"success": False, "run_in_progress": True, "error": RUNNING_DETAIL}],
        )

        assert "execution 5 is still running" in text.lower()
        assert "changed nothing" in text
        assert "rolled back." not in text

"""A planned-run commit that outlasts the client is reported as possibly
still running (bead enhancedchannelmanager-hjtln.25, review DI25-3).

The backend no longer cuts ``POST /run/commit`` off at 30 s (hjtln.25), so
it keeps replaying and commits even after this client stops waiting. The
tool waited the client's 30 s default and then said "Error ... timed out",
which reads as "nothing happened". It now waits as long as the revert tools
(300 s) and, if that runs out, says the run may still be running and to
check the execution's status before retrying.
"""
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.fastmcp import FastMCP

PLAN = {"plan_id": "p1", "plan_hash": "h1"}


def _register():
    from tools.channel_pipeline import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


async def _call(tool, side_effect):
    mcp = _register()
    client = AsyncMock()
    client.call_endpoint.side_effect = side_effect
    with patch("tools.channel_pipeline.get_ecm_client", return_value=client), \
         patch("tools.channel_pipeline._poll_sleep", AsyncMock()):
        result = await mcp.call_tool(tool, {"dry_run": False, **PLAN})
    return client, result[0][0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["run_channel_pipeline", "run_auto_creation"])
async def test_the_commit_waits_as_long_as_a_revert(tool):
    from tools.channel_pipeline import _COMMIT_TIMEOUT_SECONDS, _REVERT_TIMEOUT_SECONDS

    client, _ = await _call(tool, TimeoutError("POST /api/channel-pipeline/run/commit timed out"))

    commit = client.call_endpoint.await_args_list[0]
    assert commit.args[0].path.endswith("/run/commit")
    assert commit.kwargs["timeout"] == _COMMIT_TIMEOUT_SECONDS == _REVERT_TIMEOUT_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["run_channel_pipeline", "run_auto_creation"])
async def test_a_timed_out_commit_says_it_may_still_be_running(tool):
    _, text = await _call(
        tool, TimeoutError("POST /api/channel-pipeline/run/commit timed out after 300.0s"),
    )

    assert not text.startswith("Error")
    assert "may still be running" in text
    assert "list_channel_pipeline_executions" in text
    assert "before retrying" in text


@pytest.mark.asyncio
async def test_other_commit_errors_are_still_errors():
    _, text = await _call("run_channel_pipeline", RuntimeError("409 plan already consumed"))

    assert text.startswith("Error running auto-creation")

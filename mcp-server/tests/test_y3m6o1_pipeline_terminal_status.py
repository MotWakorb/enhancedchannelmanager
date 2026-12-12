"""Regression tests for y3m6o.1 review (build 0.17.6-0152) — run_channel_pipeline
poll-loop terminal-status handling.

Blocker 2: ``_TERMINAL_STATUSES`` omitted ``completed_with_errors``, ``capped``,
and ``abandoned``, so a run finalizing in any of those states was polled all
``_POLL_MAX_ATTEMPTS`` times and then falsely reported "still running after N
polls". These tests prove:

  * EACH real terminal status a ChannelPipelineExecution can persist exits the
    poll loop on the FIRST poll — no timeout, exactly one status poll. The
    EXHAUSTIVE persisted-terminal set is completed, failed, rolled_back, capped,
    completed_with_errors, abandoned. ``abandoned`` is persisted by
    task_engine's startup crash-reconciliation (GH #473 / bd-exo4j), NOT a
    task_engine-only concept — an earlier revision of this file omitted it,
    which was a genuine miss.
  * A ``completed_with_errors`` terminal result surfaces the failed-action
    warning/error summary (error_message) to the caller rather than a generic
    "complete".
  * A ``capped`` terminal result surfaces its cap guidance.
  * An ``abandoned`` terminal result surfaces the interrupted outcome + its
    "Abandoned: run was interrupted…" error_message.
"""
import pytest
from unittest.mock import AsyncMock, patch

from mcp.server.fastmcp import FastMCP


def _client(side_effect):
    mock = AsyncMock()
    mock.call_endpoint.side_effect = side_effect
    return mock


def _register() -> FastMCP:
    mcp = FastMCP("test")
    from tools.channel_pipeline import register
    register(mcp)
    return mcp


async def _run(mock_client) -> str:
    """Register the tool against a fresh FastMCP wired to ``mock_client`` and
    invoke run_channel_pipeline, returning the rendered text."""
    with patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client):
        mcp = _register()
        result = await mcp.call_tool("run_channel_pipeline", {"dry_run": False})
    return result[0][0].text


# Every value ChannelPipelineExecution.status can persist that is TERMINAL
# (alembic 0039 + finalization branches in channel_pipeline_engine.py + the
# 'abandoned' crash-reconciliation transition in task_engine, GH #473). This is
# the EXHAUSTIVE persisted-terminal set — keep it in sync with
# tools.channel_pipeline._TERMINAL_STATUSES. 'interrupted' is the
# graceful-shutdown counterpart of 'abandoned' (GH #1206).
_ALL_TERMINAL = [
    "completed", "failed", "rolled_back", "capped", "completed_with_errors",
    "abandoned", "interrupted",
]


@pytest.mark.parametrize("status", _ALL_TERMINAL)
@pytest.mark.asyncio
async def test_each_terminal_status_exits_poll_loop_immediately(status):
    """Each terminal status breaks the poll loop on the first poll: the tool
    calls call_endpoint exactly twice (kickoff + one status poll) and never
    returns the timeout string, even with a tiny attempt cap that would trip
    if the status were treated as non-terminal."""
    kickoff = {"execution_id": 42, "status": "running"}
    final = {
        "id": 42, "status": status, "mode": "execute",
        "streams_evaluated": 10, "streams_matched": 3, "channels_created": 3,
        "duration_seconds": 1.0, "error_message": "some detail",
    }
    mock_client = _client(side_effect=[kickoff, final])
    with (
        patch("tools.channel_pipeline.get_ecm_client", return_value=mock_client),
        patch("tools.channel_pipeline._poll_sleep", new=AsyncMock(return_value=None)),
        patch("tools.channel_pipeline._POLL_MAX_ATTEMPTS", 3),
    ):
        mcp = _register()
        result = await mcp.call_tool("run_channel_pipeline", {"dry_run": False})
    text = result[0][0].text

    # Exactly one status poll after the kickoff — proves an immediate break.
    assert mock_client.call_endpoint.await_count == 2
    assert "still running after" not in text


@pytest.mark.asyncio
async def test_completed_with_errors_surfaces_error_summary():
    """A completed_with_errors run reports it completed WITH ERRORS and includes
    the failed-action summary — not a generic 'complete' with no warning."""
    kickoff = {"execution_id": 9, "status": "running"}
    summary = "1 action failed: 'Movie Rule' sort_group. Rerunning is safe."
    final = {
        "id": 9, "status": "completed_with_errors", "mode": "execute",
        "streams_evaluated": 10, "streams_matched": 5, "channels_created": 5,
        "duration_seconds": 2.0, "error_message": summary,
    }
    mock_client = _client(side_effect=[kickoff, final])
    with patch("tools.channel_pipeline._poll_sleep", new=AsyncMock(return_value=None)):
        result = await _run(mock_client)

    assert "still running after" not in result
    assert "WITH ERRORS" in result
    assert summary in result
    # Not silently reported as a clean completion.
    assert "complete (execution_id=9)" not in result


@pytest.mark.asyncio
async def test_capped_surfaces_cap_guidance():
    """A capped run reports it was CAPPED and surfaces the cap error_message."""
    kickoff = {"execution_id": 11, "status": "running"}
    guidance = "Created-channel cap reached: created 50 of ~120 matched."
    final = {
        "id": 11, "status": "capped", "mode": "execute",
        "streams_evaluated": 200, "streams_matched": 120, "channels_created": 50,
        "duration_seconds": 3.0, "error_message": guidance,
    }
    mock_client = _client(side_effect=[kickoff, final])
    with patch("tools.channel_pipeline._poll_sleep", new=AsyncMock(return_value=None)):
        result = await _run(mock_client)

    assert "still running after" not in result
    assert "CAPPED" in result
    assert guidance in result


@pytest.mark.asyncio
async def test_abandoned_surfaces_interrupted_outcome():
    """An abandoned run (crash-reconciled from 'running' by task_engine, GH #473)
    reports it was ABANDONED, surfaces its "Abandoned: run was interrupted…"
    error_message, and notes the run-on-refresh circuit breaker is tripped —
    instead of a generic "complete" or the false "still running" timeout."""
    kickoff = {"execution_id": 15, "status": "running"}
    abandoned_msg = (
        "Abandoned: run was interrupted by a system restart "
        "(likely an out-of-memory kill). See GH #473."
    )
    final = {
        "id": 15, "status": "abandoned", "mode": "execute",
        "streams_evaluated": 0, "streams_matched": 0, "channels_created": 0,
        "duration_seconds": 0.0, "error_message": abandoned_msg,
    }
    mock_client = _client(side_effect=[kickoff, final])
    with patch("tools.channel_pipeline._poll_sleep", new=AsyncMock(return_value=None)):
        result = await _run(mock_client)

    assert "still running after" not in result
    assert "ABANDONED" in result
    assert abandoned_msg in result
    # Circuit-breaker disclosure so the caller knows why auto-fire is now off.
    assert "circuit breaker" in result
    # Not silently reported as a clean completion.
    assert "complete (execution_id=15)" not in result


@pytest.mark.asyncio
async def test_interrupted_surfaces_clean_shutdown_without_breaker_claim():
    """GH #1206: a run cut off by a graceful shutdown is INTERRUPTED. The
    summary carries its message and says the breaker was NOT tripped, instead
    of the abandoned run's "this trips the circuit breaker" note."""
    kickoff = {"execution_id": 16, "status": "running"}
    interrupted_msg = (
        "Interrupted: ECM was shut down (a graceful stop, for example a "
        "container update) while this run was in progress."
    )
    final = {
        "id": 16, "status": "interrupted", "mode": "execute",
        "streams_evaluated": 0, "streams_matched": 0, "channels_created": 0,
        "duration_seconds": 0.0, "error_message": interrupted_msg,
    }
    mock_client = _client(side_effect=[kickoff, final])
    with patch("tools.channel_pipeline._poll_sleep", new=AsyncMock(return_value=None)):
        result = await _run(mock_client)

    assert "still running after" not in result
    assert "INTERRUPTED" in result
    assert interrupted_msg in result
    assert "circuit breaker was not tripped" in result
    assert "this trips the run-on-refresh circuit breaker" not in result
    assert "complete (execution_id=16)" not in result


@pytest.mark.asyncio
async def test_completed_with_errors_discloses_non_reversible_membership():
    """When the completed_with_errors run also changed channel-profile
    membership, the terminal summary discloses rollback will not restore it."""
    kickoff = {"execution_id": 13, "status": "running"}
    final = {
        "id": 13, "status": "completed_with_errors", "mode": "execute",
        "streams_evaluated": 10, "streams_matched": 5, "channels_created": 0,
        "duration_seconds": 1.0, "error_message": "1 action failed.",
        "has_non_reversible_profile_changes": True,
    }
    mock_client = _client(side_effect=[kickoff, final])
    with patch("tools.channel_pipeline._poll_sleep", new=AsyncMock(return_value=None)):
        result = await _run(mock_client)

    assert "channel-profile membership" in result
    assert "Rollback" in result

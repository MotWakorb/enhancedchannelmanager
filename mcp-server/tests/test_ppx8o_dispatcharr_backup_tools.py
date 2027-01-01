"""MCP tools for bead ppx8o: Dispatcharr-native backups.

Policy: MCP may list Dispatcharr backups and take one, never
download one. A bulk commit of 50 or more channels may be blocked by a failed
backup; the MCP caller proceeds only with the explicit
``proceed_without_dispatcharr_backup`` argument, never by default.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from tools import register_all_tools
from tools._safety_policy import SAFETY_INVENTORY, ToolSafety


def _registry() -> FastMCP:
    mcp = FastMCP("ppx8o-test")
    register_all_tools(mcp)
    return mcp


def _text(result) -> str:
    return result[0][0].text


LISTING = {
    "support": {"supported": True, "reason": None},
    "settings": {"automatic_retention": 5, "bulk_channel_threshold": 50, "wait_seconds": 240},
    "backups": [
        {"name": "dispatcharr-backup-2026.12.31.01.37.48.zip", "size": 53751,
         "created": "2026-12-31T01:37:48.407893+00:00",
         "taken_by_ecm": {"kind": "automatic", "trigger": "bulk_channel_edit"}},
        {"name": "dispatcharr-backup-2026.12.30.03.00.00.zip", "size": 2048,
         "created": "2026-12-30T03:00:00+00:00", "taken_by_ecm": None},
    ],
}


def _client(**answers):
    client = AsyncMock()
    calls = []

    async def _endpoint(contract, **kw):
        calls.append((contract.name, kw))
        answer = answers.get(contract.name)
        if isinstance(answer, list):
            return answer.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    client.call_endpoint.side_effect = _endpoint
    client.calls = calls
    return client


@pytest.mark.asyncio
async def test_list_marks_what_ecm_took():
    client = _client(dispatcharr_backups_list=LISTING)
    with patch("tools.dispatcharr_backups.get_ecm_client", return_value=client):
        text = _text(await _registry().call_tool("list_dispatcharr_backups", {}))
    assert "2 Dispatcharr backup(s)" in text
    assert "before a bulk channel edit" in text
    assert "not taken by ECM" in text
    assert "52.5 KB" in text


@pytest.mark.asyncio
async def test_list_on_an_older_dispatcharr_says_why():
    listing = {"support": {"supported": False, "reason": "Taking and downloading Dispatcharr's own backups needs Dispatcharr 0.15 or later; this Dispatcharr is 0.14.0."}, "backups": []}
    client = _client(dispatcharr_backups_list=listing)
    with patch("tools.dispatcharr_backups.get_ecm_client", return_value=client):
        text = _text(await _registry().call_tool("list_dispatcharr_backups", {}))
    assert "not available" in text and "0.15" in text


@pytest.mark.asyncio
async def test_create_follows_the_backup_to_completion():
    client = _client(
        dispatcharr_backups_create={"task_id": "b68ecfad-604b-4925-8d61-24c5de393f3b", "status": "pending"},
        dispatcharr_backups_status=[
            {"state": "pending"},
            {"state": "completed", "filename": "dispatcharr-backup-2026.12.31.01.37.48.zip", "size_bytes": 53751},
        ],
    )
    with patch("tools.dispatcharr_backups.get_ecm_client", return_value=client), \
            patch("tools.dispatcharr_backups._POLL_INTERVAL_S", 0):
        text = _text(await _registry().call_tool("create_dispatcharr_backup", {}))
    assert "completed" in text and "dispatcharr-backup-2026.12.31.01.37.48.zip" in text
    assert "never deletes" in text
    status_calls = [kw for name, kw in client.calls if name == "dispatcharr_backups_status"]
    assert status_calls[0]["path_args"] == {"task_id": "b68ecfad-604b-4925-8d61-24c5de393f3b"}


@pytest.mark.asyncio
async def test_create_reports_a_failure_with_the_reason():
    client = _client(
        dispatcharr_backups_create={"task_id": "b68ecfad-604b-4925-8d61-24c5de393f3b"},
        dispatcharr_backups_status={"state": "failed", "reason": "Dispatcharr reported that the backup failed."},
    )
    with patch("tools.dispatcharr_backups.get_ecm_client", return_value=client):
        text = _text(await _registry().call_tool("create_dispatcharr_backup", {}))
    assert "FAILED" in text and "reported that the backup failed" in text


@pytest.mark.asyncio
async def test_create_refused_says_not_started():
    client = _client(dispatcharr_backups_create=RuntimeError("POST /api/dispatcharr-backups -> HTTP 409 Conflict: needs Dispatcharr 0.15"))
    with patch("tools.dispatcharr_backups.get_ecm_client", return_value=client):
        text = _text(await _registry().call_tool("create_dispatcharr_backup", {}))
    assert "NOT started" in text and "0.15" in text


def test_no_tool_downloads_restores_uploads_deletes_or_schedules_a_dispatcharr_backup():
    tools = _registry()._tool_manager._tools
    names = [n for n in tools if "dispatcharr_backup" in n]
    assert sorted(names) == ["create_dispatcharr_backup", "list_dispatcharr_backups"]
    assert not any("/download" in ep.path for ep in ENDPOINTS.values() if "dispatcharr-backups" in ep.path)
    assert {ep.method for ep in ENDPOINTS.values() if "dispatcharr-backups" in ep.path} == {"GET", "POST"}


def test_classification_and_plain_effect():
    assert SAFETY_INVENTORY["list_dispatcharr_backups"] is ToolSafety.READ_ONLY
    assert SAFETY_INVENTORY["create_dispatcharr_backup"] is ToolSafety.MUTATING
    description = " ".join(_registry()._tool_manager._tools["create_dispatcharr_backup"].description.split())
    assert "full database dump" in description and "cannot be downloaded over MCP" in description


# ---------------------------------------------------------------------------
# bulk_commit_channels: the explicit override, never by default
# ---------------------------------------------------------------------------

OPS = [{"type": "updateChannel", "channelId": 1000 + i, "data": {"name": f"S{i}"}} for i in range(60)]


async def _bulk(arguments, client):
    # The bare channels module: the registry's two-call confirmation guard has
    # its own tests; these are about what the tool sends and says.
    import tools.channels

    mcp = FastMCP("ppx8o-bulk")
    tools.channels.register(mcp)
    with patch("tools.channels.get_ecm_client", return_value=client):
        return _text(await mcp.call_tool("bulk_commit_channels", arguments))


def _bulk_client(post_answer):
    client = AsyncMock()
    client.call_endpoint = AsyncMock(side_effect=post_answer)
    client.get = AsyncMock(return_value={"status": "completed", "result": {
        "success": True, "operationsApplied": 60, "operationsFailed": 0, "errors": []}})
    return client


@pytest.mark.asyncio
async def test_bulk_commit_sends_no_override_by_default_and_uses_the_long_timeout():
    client = _bulk_client(AsyncMock(return_value={"job_id": "j1", "status": "running"}))
    text = await _bulk({"operations": OPS}, client)
    assert "SUCCESS" in text, text
    kwargs = client.call_endpoint.await_args.kwargs
    assert "proceedWithoutDispatcharrBackup" not in kwargs["body"]
    assert kwargs["timeout"] >= 240


@pytest.mark.asyncio
async def test_bulk_commit_blocked_by_a_failed_backup_says_how_to_proceed():
    request = httpx.Request("POST", "http://ecm/api/channels/bulk-commit")
    detail = {"code": "dispatcharr_backup_failed", "reason": "Dispatcharr reported that the backup failed.",
              "override": "proceedWithoutDispatcharrBackup",
              "message": "The bulk channel edit (60 channels) was not started"}
    error = RuntimeError(f"POST /api/channels/bulk-commit -> HTTP 409 Conflict: {detail}")
    client = _bulk_client(AsyncMock(side_effect=error))
    assert request
    text = await _bulk({"operations": OPS}, client)
    assert "NOT applied" in text and "Nothing was changed" in text
    assert "proceed_without_dispatcharr_backup=True" in text


@pytest.mark.asyncio
async def test_bulk_commit_override_is_sent_when_asked():
    client = _bulk_client(AsyncMock(return_value={"job_id": "j1", "status": "running"}))
    await _bulk({"operations": OPS, "proceed_without_dispatcharr_backup": True}, client)
    assert client.call_endpoint.await_args.kwargs["body"]["proceedWithoutDispatcharrBackup"] is True

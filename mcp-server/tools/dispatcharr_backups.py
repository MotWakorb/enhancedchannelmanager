"""Dispatcharr's own backups (bead ppx8o; Dispatcharr 0.15+).

Wraps backend/routers/dispatcharr_backups.py. Policy: MCP may
list Dispatcharr's backups and ask Dispatcharr to take one; it may NOT
download one (an archive is a full Dispatcharr database dump, provider
credentials included). No tool restores, uploads, deletes or schedules a
Dispatcharr backup.
"""
import asyncio
import logging

from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from ecm_client import get_ecm_client

logger = logging.getLogger(__name__)

_POLL_INTERVAL_S = 2.0
_MAX_WAIT_S = 240


def _size(value) -> str:
    if not isinstance(value, int):
        return "size unknown"
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.1f} KB"
    return f"{value} bytes"


_TRIGGER_TEXT = {
    "dbas_restore": "taken by ECM automatically before a DBAS restore",
    "bulk_channel_edit": "taken by ECM automatically before a bulk channel edit",
    "manual": "taken from ECM on request",
}


def register(mcp: FastMCP):
    @mcp.tool()
    async def list_dispatcharr_backups() -> str:
        """List Dispatcharr's own backups (its full-database backups, not ECM's backups).

        Shows each backup's file name, size and time, and whether ECM took it
        (automatically before a risky operation, or on request). ECM keeps
        its newest five automatic backups and deletes older ones it took;
        it never deletes any other backup. Downloading a backup is not
        available over MCP: a human administrator downloads it from ECM's
        Settings > Backup page.
        """
        try:
            client = get_ecm_client()
            data = await client.call_endpoint(ENDPOINTS["dispatcharr_backups_list"])
        except Exception as e:
            logger.error("[MCP] list_dispatcharr_backups failed: %s", e)
            return f"Error listing Dispatcharr backups: {e}"
        if not isinstance(data, dict):
            return "Unexpected response listing Dispatcharr backups."
        support = data.get("support") or {}
        if not support.get("supported"):
            return f"Dispatcharr backups are not available: {support.get('reason') or 'unsupported'}"
        rows = [r for r in data.get("backups") or [] if isinstance(r, dict)]
        if not rows:
            return "Dispatcharr has no backups."
        lines = [f"{len(rows)} Dispatcharr backup(s), newest first:"]
        for row in rows:
            taken = row.get("taken_by_ecm")
            origin = (
                _TRIGGER_TEXT.get(taken.get("trigger"), "taken by ECM")
                if isinstance(taken, dict) else "not taken by ECM"
            )
            lines.append(
                f"  - {row.get('name')}: {_size(row.get('size'))}, "
                f"{row.get('created') or 'time unknown'}; {origin}"
            )
        return "\n".join(lines)

    @mcp.tool()
    async def create_dispatcharr_backup(wait_seconds: int = 120) -> str:
        """Ask Dispatcharr to take a backup of its whole database now.

        Effect: Dispatcharr writes a new backup file (a full database dump,
        including provider logins) to its own disk. Nothing is changed in
        channels, streams or settings. ECM records it as a manual backup and
        never deletes it; it appears in list_dispatcharr_backups. ECM waits
        for it to finish, up to ``wait_seconds``. The backup cannot be
        downloaded over MCP.

        Args:
            wait_seconds: How long to wait for Dispatcharr to finish (0 to 240).
                The backup keeps going if the wait runs out.
        """
        wait = max(0, min(int(wait_seconds), _MAX_WAIT_S))
        try:
            client = get_ecm_client()
            started = await client.call_endpoint(ENDPOINTS["dispatcharr_backups_create"])
        except Exception as e:
            logger.error("[MCP] create_dispatcharr_backup failed: %s", e)
            return f"Dispatcharr backup NOT started: {e}"
        task_id = started.get("task_id") if isinstance(started, dict) else None
        if not task_id:
            return "Dispatcharr backup NOT started: ECM returned no task id."
        loop = asyncio.get_event_loop()
        deadline = loop.time() + wait
        status: dict = {}
        while True:
            try:
                status = await client.call_endpoint(
                    ENDPOINTS["dispatcharr_backups_status"], path_args={"task_id": task_id},
                ) or {}
            except Exception as e:
                logger.error("[MCP] create_dispatcharr_backup status failed: %s", e)
                return f"Dispatcharr backup started (task {task_id}), but its status could not be read: {e}"
            state = status.get("state")
            if state == "completed":
                return (
                    f"Dispatcharr backup completed: {status.get('filename')} "
                    f"({_size(status.get('size_bytes'))}). Recorded as a manual backup; ECM never deletes it."
                )
            if state == "failed":
                return f"Dispatcharr backup FAILED: {status.get('reason') or 'no reason given'}"
            if loop.time() >= deadline:
                break
            await asyncio.sleep(_POLL_INTERVAL_S)
        return (
            f"Dispatcharr backup started (task {task_id}) and is still running after {wait} s. "
            "It keeps going; check list_dispatcharr_backups later."
        )

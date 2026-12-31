"""Channel groups the channels-without-streams warning skips (bead r8wd3).

Wraps backend/routers/stream_warning_exclusions.py. Channels in an excluded
group are not counted in the Channels pane's "N channels without streams"
warning, its expand action skips their groups, and their rows show
"0 streams" in a neutral style instead of a warning. Nothing else changes:
the stream prober and other diagnostics still count them.

The list is stored as {id, name} pairs and checked against Dispatcharr on
every read: an entry whose group got a new id (a restore onto another
Dispatcharr) follows it by name, and one that no longer resolves is dropped
with a notice rather than applied to whatever group now has the id.
"""
import logging

from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from ecm_client import get_ecm_client

logger = logging.getLogger(__name__)


def _format(result) -> str:
    groups = result.get("groups", []) if isinstance(result, dict) else []
    dropped = result.get("dropped", []) if isinstance(result, dict) else []
    if groups:
        lines = [f"{len(groups)} group(s) excluded from the channels-without-streams warning:"]
        lines += [f"  - {g.get('name')} (id={g.get('id')})" for g in groups]
    else:
        lines = ["No groups are excluded from the channels-without-streams warning."]
    if dropped:
        lines.append(f"{len(dropped)} entry(ies) were dropped because they no longer resolve:")
        lines += [f"  - {d.get('name')} (was id={d.get('id')}): {d.get('reason')}" for d in dropped]
    return "\n".join(lines)


def register(mcp: FastMCP):
    @mcp.tool()
    async def get_stream_warning_exclusions() -> str:
        """List the channel groups the Channels pane's "channels without streams" warning skips.

        Also lists entries ECM dropped because their group no longer exists
        (or its id now names a different group), with the reason.
        """
        try:
            client = get_ecm_client()
            return _format(await client.call_endpoint(ENDPOINTS["stream_warning_exclusions_get"]))
        except Exception as e:
            logger.error("[MCP] get_stream_warning_exclusions failed: %s", e)
            return f"Error getting the stream warning exclusions: {e}"

    @mcp.tool()
    async def update_stream_warning_exclusions(
        add_group_ids: list[int] | None = None,
        remove_group_ids: list[int] | None = None,
        dismiss_dropped: bool = False,
    ) -> str:
        """Add or remove channel groups the "channels without streams" warning skips.

        Use for groups whose channels are meant to sit without streams, such
        as event channels between events. Their channels stop counting in the
        Channels pane warning and their rows show "0 streams" neutrally;
        probing and other diagnostics are unaffected. Group ids come from
        list_channel_groups; ECM stores each group's current name with it.
        Every channel group can be excluded; channels with no group
        ("Ungrouped") are always counted.

        Args:
            add_group_ids: Channel group ids to exclude.
            remove_group_ids: Channel group ids to count again.
            dismiss_dropped: Clear the notices about entries ECM dropped.
        """
        body: dict = {}
        if add_group_ids:
            body["add"] = add_group_ids
        if remove_group_ids:
            body["remove"] = remove_group_ids
        if dismiss_dropped:
            body["dismiss_dropped"] = True
        if not body:
            return "Nothing to change: pass add_group_ids, remove_group_ids or dismiss_dropped."
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(ENDPOINTS["stream_warning_exclusions_update"], body=body)
            return "Saved. " + _format(result)
        except Exception as e:
            logger.error("[MCP] update_stream_warning_exclusions failed: %s", e)
            return f"Error updating the stream warning exclusions: {e}"

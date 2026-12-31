"""Channel group management tools."""
import logging

from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from ecm_client import LONG_TIMEOUT, get_ecm_client

logger = logging.getLogger(__name__)


def register(mcp: FastMCP):
    @mcp.tool()
    async def list_channel_groups(
        compact: bool = False,
        page: int = 1,
        page_size: int = 100,
    ) -> str:
        """List all channel groups with their channel counts.

        The live system can hold ~1000+ groups, so the default human-readable
        call is PAGINATED to stay within the MCP token limit (bd-0hjrk.4).

        Args:
            compact: If True, output pipe-delimited format optimized for agent
                consumption — ``id|name|channel_count`` with a header line.
                Ignores pagination and shows ALL groups (mirrors list_channels).
            page: 1-based page number for the human-readable format (default 1).
            page_size: Rows per page for the human-readable format (default 100).
        """
        try:
            client = get_ecm_client()
            groups = await client.call_endpoint(ENDPOINTS["groups_list"])
            # Backend groups_list returns a flat list with no server-side
            # pagination, so we slice client-side.
            groups = groups or []

            if not groups:
                return "No channel groups found."

            if compact:
                # Pipe-delimited, all rows, no pagination — same idiom as
                # list_channels' compact mode.
                lines = ["id|name|channel_count"]
                for g in groups:
                    gid = g.get("id", "?")
                    name = g.get("name", "Unknown")
                    channel_count = g.get("channel_count", 0)
                    lines.append(f"{gid}|{name}|{channel_count}")
                return "\n".join(lines)

            total = len(groups)
            page = max(page, 1)
            page_size = max(page_size, 1)
            start = (page - 1) * page_size
            end = start + page_size
            shown = groups[start:end]
            total_pages = (total + page_size - 1) // page_size

            if not shown:
                return (
                    f"No channel groups on page {page} "
                    f"(total {total} groups across {total_pages} pages)."
                )

            lines = [
                f"Found {total} channel groups "
                f"(page {page}/{total_pages}, showing {len(shown)}):"
            ]
            for g in shown:
                name = g.get("name", "Unknown")
                gid = g.get("id", "?")
                channel_count = g.get("channel_count", 0)
                lines.append(f"  {name} (id={gid}) — {channel_count} channels")

            if page < total_pages:
                lines.append(
                    f"  ... {total - end} more — request page {page + 1} "
                    f"(or use compact=True for all groups in one call)"
                )

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] list_channel_groups failed: %s", e)
            return f"Error listing channel groups: {e}"

    @mcp.tool()
    async def create_channel_group(name: str) -> str:
        """Create a new channel group.

        Args:
            name: Name for the new channel group
        """
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(ENDPOINTS["groups_create"], body={"name": name})
            # Report the resulting object, not the request — the backend dedupes
            # by name (returns the existing group if one already had this name).
            gid = result.get("id", "?") if isinstance(result, dict) else "?"
            rname = result.get("name", name) if isinstance(result, dict) else name
            return f"Channel group ready: {rname} (id={gid})"
        except Exception as e:
            logger.error("[MCP] create_channel_group failed: %s", e)
            return f"Error creating channel group: {e}"

    @mcp.tool()
    async def rename_channel_group(group_id: int, name: str) -> str:
        """Rename a channel group. Its channels stay in it.

        Only the name changes: ECM refuses MCP any other channel group field.

        Args:
            group_id: The channel group ID to rename
            name: The new name for the group
        """
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(
                ENDPOINTS["groups_update"], path_args={"group_id": group_id}, body={"name": name},
            )
            # Report the name the backend stored, not the one requested.
            rname = result.get("name", name) if isinstance(result, dict) else name
            return f"Channel group {group_id} renamed to {rname}."
        except Exception as e:
            logger.error("[MCP] rename_channel_group failed: %s", e)
            return f"Error renaming channel group {group_id}: {e}"

    @mcp.tool()
    async def claim_custom_channel_group(group_id: int) -> str:
        """Mark a channel group custom, so an M3U refresh never removes it.

        EFFECT: Dispatcharr keeps the group on every M3U refresh, even when it
        is empty or its provider stops sending it ("Kept on M3U refresh" in
        ECM). Every group a channel is saved into is already custom. Needs
        Dispatcharr 0.33 or later; ECM refuses with the reason otherwise.

        Args:
            group_id: The channel group ID (from list_channel_groups)
        """
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(
                ENDPOINTS["groups_claim_custom"], path_args={"group_id": group_id},
            )
            name = result.get("name", group_id) if isinstance(result, dict) else group_id
            return f"Channel group {name} (id={group_id}) is custom: kept on M3U refresh."
        except Exception as e:
            logger.error("[MCP] claim_custom_channel_group failed: %s", e)
            return f"Error claiming channel group {group_id} as custom: {e}"

    @mcp.tool()
    async def release_custom_channel_group(group_id: int) -> str:
        """Release a channel group's custom mark, so provider cleanup may remove it.

        EFFECT: only an EMPTY group can be released. Released, a group no M3U
        provider sends any more can be removed by the next M3U refresh. When the
        group still has channels, ECM refuses and names them (the first ten,
        with the total). Needs Dispatcharr 0.33 or later.

        Args:
            group_id: The channel group ID (from list_channel_groups)
        """
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(
                ENDPOINTS["groups_release_custom"], path_args={"group_id": group_id},
            )
            name = result.get("name", group_id) if isinstance(result, dict) else group_id
            return (
                f"Channel group {name} (id={group_id}) released: it is no longer kept "
                "on M3U refresh."
            )
        except Exception as e:
            logger.error("[MCP] release_custom_channel_group failed: %s", e)
            return f"Error releasing channel group {group_id}: {e}"

    @mcp.tool()
    async def reorder_channel_groups(group_ids: list[int]) -> str:
        """Save the channel group order: the category order IPTV apps show.

        EFFECT: the groups listed take, in the order given, the places they
        hold now; every other group (hidden and empty ones included) keeps its
        place. ECM sends Dispatcharr the complete order. Listing every group
        sets the whole order. Needs Dispatcharr 0.35 or later. To clear the
        order, use reset_channel_group_order.

        Args:
            group_ids: Channel group IDs (from list_channel_groups), in their new order
        """
        if not group_ids:
            return (
                "Error: give at least one group id. To clear the order of every "
                "group, use reset_channel_group_order."
            )
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(ENDPOINTS["groups_order"], body={"group_ids": group_ids})
            order = result.get("group_ids", []) if isinstance(result, dict) else []
            return (
                f"Saved the order of {len(order)} channel groups: "
                f"{', '.join(str(g) for g in order)}."
            )
        except Exception as e:
            logger.error("[MCP] reorder_channel_groups failed: %s", e)
            return f"Error saving the channel group order: {e}"

    @mcp.tool()
    async def reset_channel_group_order() -> str:
        """Reset the channel group order for every group.

        EFFECT: no group keeps a saved place; groups then follow their
        lowest channel number, in ECM and in the category list IPTV apps
        show. Needs Dispatcharr 0.35 or later.
        """
        try:
            client = get_ecm_client()
            await client.call_endpoint(ENDPOINTS["groups_order_reset"])
            return "Reset the channel group order: groups now follow their lowest channel number."
        except Exception as e:
            logger.error("[MCP] reset_channel_group_order failed: %s", e)
            return f"Error resetting the channel group order: {e}"

    @mcp.tool()
    async def get_orphaned_groups() -> str:
        """List channel groups that exist in Dispatcharr but have no channels assigned in ECM."""
        try:
            client = get_ecm_client()
            resp = await client.call_endpoint(ENDPOINTS["groups_orphaned"])
            # Backend returns {"orphaned_groups": [...], "total_groups": N, "groups_with_content": N}
            # unwrap defensively (same class as bd-pvw35 / GH #222).
            groups = resp.get("orphaned_groups", []) if isinstance(resp, dict) else (resp or [])

            if not groups:
                return "No orphaned channel groups found."

            lines = [f"Found {len(groups)} orphaned groups:"]
            for g in groups:
                lines.append(f"  {g.get('name', 'Unknown')} (id={g.get('id', '?')})")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] get_orphaned_groups failed: %s", e)
            return f"Error listing orphaned groups: {e}"

    @mcp.tool()
    async def delete_channel_group(
        group_id: int,
        delete_channels: bool = False,
    ) -> str:
        """Delete a channel group, optionally deleting all its channels with it.

        A group with an M3U account association is hidden, not deleted, and
        then its channels are left untouched even when delete_channels is True.

        Args:
            group_id: The channel group ID to delete
            delete_channels: If True, delete the group's channels instead of
                moving them to the fallback group. Only happens when the group
                itself is deleted.
        """
        try:
            client = get_ecm_client()

            # The backend route owns the channel deletes (bead hjtln.11). This
            # tool used to delete every channel itself and only then ask for the
            # group delete, which the backend answers by HIDING an associated
            # group, so the channels were gone and the group stayed. The route
            # runs its association guard first and deletes channels only when
            # it is going on to delete the group.
            # One upstream request per member channel (a delete or a move), so
            # a large group runs far past the 30s default; the agent would see
            # an error while the backend kept going.
            delete_response = await client.call_endpoint(
                ENDPOINTS["groups_delete"],
                path_args={"group_id": group_id},
                query={"delete_channels": True} if delete_channels else None,
                timeout=LONG_TIMEOUT,
            )
            response = delete_response if isinstance(delete_response, dict) else {}

            # Inspect the backend response status: the backend returns
            # {"status": "hidden"} when an M3U account association (with or
            # without auto-sync) prevents true deletion, and
            # {"status": "deleted"} (or None/204) when truly gone.
            backend_status = response.get("status")

            if backend_status == "hidden":
                # Relay the backend's reason, which names the associated
                # account. The old fixed text said "has M3U sync settings" for
                # associations with auto-sync off (bead 3ot61).
                reason = response.get("message")
                if not isinstance(reason, str) or not reason.strip():
                    reason = (
                        "Group hidden, not deleted: it is associated with an M3U account, "
                        "and Dispatcharr does not delete a group that an M3U account is "
                        "associated with."
                    )
                if delete_channels and "channels were not deleted" not in reason.lower():
                    reason += " Its channels were not deleted."
                return f"Channel group {group_id}: {reason}"

            # Read-back: confirm the group is actually gone.
            try:
                remaining = await client.call_endpoint(ENDPOINTS["groups_list"])
                still_present = any(
                    isinstance(g, dict) and g.get("id") == group_id for g in (remaining or [])
                )
            except Exception:
                still_present = None

            if still_present is True:
                return (
                    f"WARNING: requested deletion of channel group {group_id} but it "
                    f"still appears in the channel-group list (delete may not have applied)."
                )
            moved = response.get("channels_moved")
            # A member the backend could not confirm before deleting is moved
            # to the fallback group instead, so a moved count rides along with
            # the deleted one whenever it is nonzero.
            moved_note = (
                f" Moved {moved} channel(s) to the fallback group instead of deleting them."
                if isinstance(moved, int) and moved else ""
            )
            if delete_channels:
                deleted_count = response.get("channels_deleted")
                if isinstance(deleted_count, int):
                    return f"Channel group {group_id} deleted with {deleted_count} channels.{moved_note}"
                # A backend that predates ``delete_channels`` ignores it and
                # moves the channels instead. Say what actually happened.
                return (
                    f"Channel group {group_id} deleted. The backend did not delete its "
                    f"channels; it moved {moved if isinstance(moved, int) else 'them'} "
                    f"to the fallback group instead."
                )
            if moved_note:
                return (
                    f"Channel group {group_id} deleted. Moved {moved} channel(s) "
                    f"to the fallback group."
                )
            return f"Channel group {group_id} deleted."
        except Exception as e:
            logger.error("[MCP] delete_channel_group failed: %s", e)
            return f"Error deleting channel group {group_id}: {e}"

    @mcp.tool()
    async def get_hidden_groups() -> str:
        """List channel groups that are hidden from the UI."""
        try:
            client = get_ecm_client()
            groups = await client.call_endpoint(ENDPOINTS["groups_hidden"])

            if not groups:
                return "No hidden channel groups."

            lines = [f"Found {len(groups)} hidden groups:"]
            for g in groups:
                lines.append(f"  {g.get('name', 'Unknown')} (id={g.get('id', '?')})")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] get_hidden_groups failed: %s", e)
            return f"Error listing hidden groups: {e}"

    @mcp.tool()
    async def get_auto_created_groups() -> str:
        """List channel groups that contain auto-created channels.

        Each group shows two distinct counts:
          - **channels**: total group membership (every channel in the group,
            regardless of how it was created).
          - **auto-created**: the subset of that membership whose channels were
            produced by the auto-creation pipeline (auto_created=True).

        A group can show e.g. "170 channels (12 auto-created)" — most of the
        group was created manually or by M3U sync; only 12 came from a rule.
        """
        try:
            client = get_ecm_client()
            resp = await client.call_endpoint(ENDPOINTS["groups_auto_created"])
            # Backend returns {"groups": [...], "total_auto_created_channels": N}
            # unwrap defensively (same class as bd-pvw35 / GH #222).
            groups = resp.get("groups", []) if isinstance(resp, dict) else (resp or [])

            if not groups:
                return "No auto-created channel groups."

            lines = [f"Found {len(groups)} groups with auto-created channels:"]
            for g in groups:
                name = g.get("name", "Unknown")
                gid = g.get("id", "?")
                # channel_count = total membership; auto_created_count = subset.
                # bd-0hjrk.3: the tool used to read a non-existent
                # "channel_count" off the old payload and always printed 0;
                # the backend now supplies both, so render both explicitly.
                channel_count = g.get("channel_count", 0)
                auto_created_count = g.get("auto_created_count", 0)
                lines.append(
                    f"  {name} (id={gid}) — {channel_count} channels "
                    f"({auto_created_count} auto-created)"
                )

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] get_auto_created_groups failed: %s", e)
            return f"Error listing auto-created groups: {e}"

    @mcp.tool()
    async def delete_orphaned_groups(group_ids: list[int] | None = None) -> str:
        """Delete orphaned channel groups (groups with no channels assigned).

        Args:
            group_ids: Optional list of specific orphaned group IDs to delete. If None, deletes all orphaned groups.
        """
        try:
            client = get_ecm_client()
            body = {"group_ids": group_ids} if group_ids else None
            result = await client.call_endpoint(ENDPOINTS["groups_delete_orphaned"], body=body)

            if result is None:
                return "No orphaned groups were deleted."

            # Backend returns {"status":..., "message":..., "deleted_groups": [...], "failed_groups": [...]}
            # (bd-1wq7z.5 — old code read non-existent "deleted"/"groups" keys)
            deleted_groups = result.get("deleted_groups", [])
            failed_groups = result.get("failed_groups", [])

            if not deleted_groups:
                return "No orphaned groups were deleted."

            lines = [f"Deleted {len(deleted_groups)} orphaned group(s):"]
            for g in deleted_groups:
                lines.append(f"  {g.get('name', 'Unknown')} (id={g.get('id', '?')})")

            if failed_groups:
                lines.append(f"Failed to delete {len(failed_groups)} group(s):")
                for g in failed_groups:
                    err = g.get("error", "unknown error")
                    lines.append(f"  {g.get('name', 'Unknown')} (id={g.get('id', '?')}) — {err}")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] delete_orphaned_groups failed: %s", e)
            return f"Error deleting orphaned groups: {e}"

    @mcp.tool()
    async def get_groups_with_streams() -> str:
        """List channel groups with their stream count information."""
        try:
            client = get_ecm_client()
            resp = await client.call_endpoint(ENDPOINTS["groups_with_streams"])
            # Backend returns {"groups": [...], "total_groups": N}
            # unwrap defensively (same class as bd-pvw35 / GH #222).
            groups = resp.get("groups", []) if isinstance(resp, dict) else (resp or [])

            if not groups:
                return "No channel groups found."

            # The /api/channel-groups/with-streams endpoint returns {id, name}
            # only — no per-group stream count is available in this payload.
            lines = [f"Found {len(groups)} groups that have channels with streams:"]
            for g in groups:
                name = g.get("name", "Unknown")
                gid = g.get("id", "?")
                lines.append(f"  {name} (id={gid})")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] get_groups_with_streams failed: %s", e)
            return f"Error listing groups with streams: {e}"

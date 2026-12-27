"""Channel and stream profile tools."""
import logging

from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from ecm_client import get_ecm_client

logger = logging.getLogger(__name__)


def register(mcp: FastMCP):
    @mcp.tool()
    async def list_channel_profiles() -> str:
        """List all channel profiles (configuration presets for channels)."""
        try:
            client = get_ecm_client()
            profiles = await client.call_endpoint(ENDPOINTS["channel_profiles_list"])

            if not profiles:
                return "No channel profiles configured."

            lines = [f"Found {len(profiles)} channel profiles:"]
            for p in profiles:
                name = p.get("name", "Unknown")
                pid = p.get("id", "?")
                channel_count = len(p.get("channels", []))
                lines.append(f"  {name} (id={pid}) — {channel_count} channels assigned")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] list_channel_profiles failed: %s", e)
            return f"Error listing channel profiles: {e}"

    @mcp.tool()
    async def list_stream_profiles() -> str:
        """List all stream profiles (FFmpeg/transcoding presets for streams)."""
        try:
            client = get_ecm_client()
            profiles = await client.call_endpoint(ENDPOINTS["stream_profiles_list"])

            if not profiles:
                return "No stream profiles configured."

            lines = [f"Found {len(profiles)} stream profiles:"]
            for p in profiles:
                name = p.get("name", "Unknown")
                pid = p.get("id", "?")
                active = "active" if p.get("is_active") else "inactive"
                locked = " (locked)" if p.get("locked") else ""
                lines.append(f"  {name} (id={pid}) — {active}{locked}")

            # Earlier ECM restores could leave locked profiles Dispatcharr never
            # lets anyone delete (bead owwh7). The backend decides which ones;
            # a failed check must not hide the list itself.
            try:
                report = await client.call_endpoint(ENDPOINTS["stream_profiles_locked_report"])
                message = report.get("message") if isinstance(report, dict) else None
                if message:
                    lines.append("")
                    lines.append(f"Warning: {message}")
            except Exception as report_error:
                logger.warning("[MCP] locked stream profile report failed: %s", report_error)
                lines.append("")
                lines.append("(ECM could not check for locked profiles left by earlier restores.)")

            return "\n".join(lines)
        except Exception as e:
            logger.error("[MCP] list_stream_profiles failed: %s", e)
            return f"Error listing stream profiles: {e}"

    @mcp.tool()
    async def apply_profile_to_channels(
        profile_id: int,
        channel_ids: list[int],
        enabled: bool = True,
    ) -> str:
        """Bulk-assign a channel profile to multiple channels.

        The ``enabled`` flag controls whether the profile is enabled or disabled
        on the targeted channels.  The backend defaults to ``True`` when the
        field is absent, which means omitting it silently enables the profile on
        all channels regardless of intent (bd-1wq7z.13).  Always send explicitly.

        Args:
            profile_id: The channel profile ID to apply
            channel_ids: List of channel IDs to assign the profile to
            enabled: True to enable the profile on the channels (default),
                     False to disable it.
        """
        try:
            client = get_ecm_client()
            await client.call_endpoint(
                ENDPOINTS["channel_profiles_bulk_update"],
                path_args={"profile_id": profile_id},
                body={"channel_ids": channel_ids, "enabled": enabled},
            )
            # Read-back: confirm the profile now lists the requested channels.
            # Note: the list endpoint returns the profile's channel memberships,
            # not necessarily reflecting the enabled state — so we only confirm
            # the request was accepted, not that enabled was applied.
            try:
                profiles = await client.call_endpoint(ENDPOINTS["channel_profiles_list"])
                prof = next(
                    (p for p in (profiles or []) if isinstance(p, dict) and p.get("id") == profile_id),
                    None,
                )
                now_count = len(prof.get("channels", [])) if prof else None
            except Exception:
                now_count = None
            state = "enabled" if enabled else "disabled"
            suffix = f" Profile now has {now_count} channels." if now_count is not None else ""
            return (
                f"Profile {profile_id} {state} on {len(channel_ids)} channels.{suffix}"
            )
        except Exception as e:
            logger.error("[MCP] apply_profile_to_channels failed: %s", e)
            return f"Error applying profile: {e}"

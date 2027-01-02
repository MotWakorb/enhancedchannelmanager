"""Auto-hide channels whose streams all fail probes (bead vw2e3, GH #1269).

Wraps backend/routers/channel_health_visibility.py. Off by default. When on,
after a complete probe run ECM hides (Dispatcharr ``hidden_from_output``, from
every client) each channel whose streams were all probed in that run and all
failed, timed out, or answered with one of the chosen flags (black screen,
low FPS, low bitrate). It shows a channel it hid again once one stream probes
healthy. It never shows a channel someone hid by hand. If the operator shows a
channel ECM hid while it is still broken, ECM leaves it shown until one of its
streams probes healthy, then normal auto-hide applies again. A run that would
hide more than the outage guard's share of the channels it checked hides none
and warns. Needs Dispatcharr 0.25 or later.
"""
import logging

from mcp.server.fastmcp import FastMCP

from _endpoint_contracts import ENDPOINTS
from ecm_client import get_ecm_client

logger = logging.getLogger(__name__)


def _format_settings(result) -> str:
    if not isinstance(result, dict):
        return str(result)
    flags = ", ".join(result.get("broken_flags") or []) or "none (failed or timed-out probes only)"
    lines = [
        f"Auto-hide channels whose streams all fail probes: {'ON' if result.get('enabled') else 'OFF'}",
        f"  Counts as broken: failed or timed-out probes, plus flags: {flags}",
        f"  Outage guard: a run hides nothing if it would hide more than {result.get('outage_guard_percent')}% "
        "of the channels it checked",
    ]
    support = result.get("support") or {}
    if support and not support.get("supported"):
        lines.append(f"  Unavailable: {support.get('reason')}")
    return "\n".join(lines)


def _channel_line(entry: dict) -> str:
    number = entry.get("channel_number")
    label = f"{number:g} " if isinstance(number, (int, float)) else ""
    return f"  - {label}{entry.get('channel_name')} (id={entry.get('channel_id')}): {entry.get('reason')}"


def _format_preview(result) -> str:
    if not isinstance(result, dict):
        return str(result)
    guard = result.get("guard") or {}
    lines = [_format_settings(result.get("settings") or {}), ""]
    sections = (
        ("would_hide", "Would hide"),
        ("blocked_by_guard", "Broken but held back by the outage guard"),
        ("would_show", "Would show again"),
        ("overrides_kept", "Broken but shown again by the operator (left shown)"),
        ("overrides_cleared", "Operator override would clear (a stream is healthy again)"),
        ("hidden_by_hand", "Broken and hidden by hand (ECM never touches these)"),
    )
    for key, title in sections:
        entries = result.get(key) or []
        if entries:
            lines.append(f"{title} ({len(entries)}):")
            lines += [_channel_line(e) for e in entries[:50]]
    lines.append(
        f"Outage guard: {guard.get('would_hide', 0)} of {guard.get('checked', 0)} checked channels "
        f"({guard.get('share_percent', 0)}%), limit {guard.get('threshold_percent')}%"
        + (" - BLOCKED, nothing would be hidden." if guard.get("blocked") else ".")
    )
    lines.append("Based on each stream's latest probe result; a probe run decides with fresh results.")
    return "\n".join(lines)


def register(mcp: FastMCP):
    @mcp.tool()
    async def get_auto_hide_settings() -> str:
        """Show the auto-hide settings for channels whose streams all fail probes.

        Says whether it is on, which probe flags count a stream as broken, the
        outage guard percentage, and whether this Dispatcharr can hide channels.
        """
        try:
            client = get_ecm_client()
            return _format_settings(await client.call_endpoint(ENDPOINTS["auto_hide_settings_get"]))
        except Exception as e:
            logger.error("[MCP] get_auto_hide_settings failed: %s", e)
            return f"Error getting the auto-hide settings: {e}"

    @mcp.tool()
    async def update_auto_hide_settings(
        enabled: bool | None = None,
        broken_flags: list[str] | None = None,
        outage_guard_percent: int | None = None,
    ) -> str:
        """Change the auto-hide settings for channels whose streams all fail probes.

        When on, after each complete probe run ECM hides (from every client)
        channels whose streams all failed, and shows them again when one
        recovers. It never shows a channel someone hid by hand. Needs
        Dispatcharr 0.25 or later; turning it on is refused otherwise.

        Args:
            enabled: Turn auto-hide on or off.
            broken_flags: Probe flags that also count a stream as broken, from
                black_screen, low_fps, low_bitrate. A failed or timed-out probe
                always counts. An empty list means failed probes only.
            outage_guard_percent: 1-100. A run that would hide more than this
                share of the channels it checked hides none and warns.
        """
        body: dict = {}
        if enabled is not None:
            body["enabled"] = enabled
        if broken_flags is not None:
            body["broken_flags"] = broken_flags
        if outage_guard_percent is not None:
            body["outage_guard_percent"] = outage_guard_percent
        if not body:
            return "Nothing to change: pass enabled, broken_flags or outage_guard_percent."
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(ENDPOINTS["auto_hide_settings_update"], body=body)
            return "Saved.\n" + _format_settings(result)
        except Exception as e:
            logger.error("[MCP] update_auto_hide_settings failed: %s", e)
            return f"Error updating the auto-hide settings: {e}"

    @mcp.tool()
    async def preview_auto_hide() -> str:
        """Preview which channels auto-hide would hide or show now. Changes nothing.

        Uses each stream's latest probe result across every channel group, and
        applies the outage guard the way a probe run would.
        """
        try:
            client = get_ecm_client()
            return _format_preview(await client.call_endpoint(ENDPOINTS["auto_hide_preview"]))
        except Exception as e:
            logger.error("[MCP] preview_auto_hide failed: %s", e)
            return f"Error previewing auto-hide: {e}"

    @mcp.tool()
    async def list_auto_hidden_channels() -> str:
        """List the channels ECM auto-hid, with the reason, and the ones the
        operator has shown again while still broken (overrides)."""
        try:
            client = get_ecm_client()
            result = await client.call_endpoint(ENDPOINTS["auto_hide_channels"])
        except Exception as e:
            logger.error("[MCP] list_auto_hidden_channels failed: %s", e)
            return f"Error listing auto-hidden channels: {e}"
        channels = (result or {}).get("channels", []) if isinstance(result, dict) else []
        if not channels:
            return "ECM has not auto-hidden any channel."
        lines = [f"{len(channels)} channel(s):"]
        for row in channels:
            state = {
                "hidden": "auto-hidden",
                "hiding": "hide in progress",
                "operator_shown": "shown again by the operator (ECM will not re-hide until a stream is healthy)",
            }.get(row.get("state"), row.get("state"))
            lines.append(f"{_channel_line(row)} [{state}]")
        return "\n".join(lines)

    @mcp.tool()
    async def show_auto_hidden_channel(channel_id: int) -> str:
        """Show a channel ECM auto-hid, now, and record an operator override.

        ECM then leaves it shown while it stays broken; once one of its streams
        probes healthy the override clears and normal auto-hide applies again.
        Only for channels ECM hid (see list_auto_hidden_channels); a channel
        hidden by hand is refused.

        Args:
            channel_id: The Dispatcharr channel id.
        """
        try:
            client = get_ecm_client()
            row = await client.call_endpoint(
                ENDPOINTS["auto_hide_show_channel"], path_args={"channel_id": channel_id},
            )
        except Exception as e:
            logger.error("[MCP] show_auto_hidden_channel failed: %s", e)
            return f"Error showing channel {channel_id}: {e}"
        return (
            f"Shown: {row.get('channel_name')} (id={channel_id}). ECM will not hide it again "
            "until one of its streams probes healthy."
        )

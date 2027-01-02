"""MCP tool registration — collects all domain tool modules."""
from mcp.server.fastmcp import FastMCP

from . import (
    channels,
    channel_groups,
    streams,
    m3u,
    epg,
    channel_pipeline,
    event_sync_exclusions,
    cloud_targets,
    tasks,
    stats,
    system,
    notifications,
    profiles,
    normalization,
    dedup,
    emby,
    logos,
    tags,
    sync_targets,
    channels_csv,
    # ti939.4.2 — appended at the END (not beside channel_pipeline) to stay
    # clear of the in-flight exclusions PR's insertion point.
    event_sync_aliases,
    # bead r8wd3 — appended at the END to keep the integration merge mechanical.
    stream_warning_exclusions,
    # bead ppx8o — appended at the END to keep the integration merge mechanical.
    dispatcharr_backups,
    # bead vw2e3 — appended at the END to keep the integration merge mechanical.
    channel_health_visibility,
)

_MODULES = [
    channels,
    channel_groups,
    streams,
    m3u,
    epg,
    channel_pipeline,
    event_sync_exclusions,
    cloud_targets,
    tasks,
    stats,
    system,
    notifications,
    profiles,
    normalization,
    dedup,
    emby,
    logos,
    tags,
    sync_targets,
    channels_csv,
    event_sync_aliases,
    stream_warning_exclusions,
    dispatcharr_backups,
    channel_health_visibility,
]


def register_all_tools(mcp: FastMCP):
    """Register all ECM tools with the MCP server."""
    for module in _MODULES:
        module.register(mcp)
    # Central, fail-closed policy is applied only after aliases from every
    # module have joined the live registry.
    from ._safety_policy import install_safety_policy

    install_safety_policy(mcp)

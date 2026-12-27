"""Default-deny backend capabilities for the MCP sidecar's backend credential.

The sidecar's private backend key authenticates a non-human workload, not an
operator, and authentication never grants it blanket administrator authority.
It may reach exactly the routes in ``MCP_ALLOWED_ROUTES``, keyed by HTTP method
and FastAPI route template, and is refused on every other route in every auth
posture. A route added to the backend is therefore refused to the sidecar until
someone allow-lists it; nobody has to remember to reserve it.

The allow-list is the set of routes the MCP server's code calls, minus the ones
in ``MCP_REFUSED_TOOL_ROUTES``. ``tests/unit/test_mcp_sidecar_allow_list.py``
derives that set from the MCP server's source and fails when a tool calls a
route on neither list, when an entry on either list is no longer called, or
when an entry matches no registered backend route.

Enforced in two places, and either one alone refuses every route off the list:
``main.auth_middleware`` checks every ``/api/`` request that presents the
sidecar credential, whatever ``require_auth`` and ``setup_complete`` say and
whether or not the path is exempt; ``auth.dependencies.get_current_user``
checks again where the principal is built. Human JWT administrators never
pass through this list.
"""

from __future__ import annotations


# Routes the MCP server calls that the sidecar credential may reach.
MCP_ALLOWED_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/alert-methods"),
    ("GET", "/api/backup/export-sections"),
    ("GET", "/api/channel-groups"),
    ("POST", "/api/channel-groups"),
    ("GET", "/api/channel-groups/auto-created"),
    ("GET", "/api/channel-groups/hidden"),
    ("DELETE", "/api/channel-groups/orphaned"),
    ("GET", "/api/channel-groups/orphaned"),
    ("GET", "/api/channel-groups/with-streams"),
    ("DELETE", "/api/channel-groups/{group_id}"),
    ("GET", "/api/channel-merges"),
    ("POST", "/api/channel-merges"),
    ("POST", "/api/channel-merges/{merge_id}/accept"),
    ("POST", "/api/channel-merges/{merge_id}/dismiss"),
    ("GET", "/api/channel-pipeline/circuit-breaker"),
    ("POST", "/api/channel-pipeline/event-sync-preview"),
    ("GET", "/api/channel-pipeline/executions"),
    ("GET", "/api/channel-pipeline/executions/{execution_id}"),
    ("POST", "/api/channel-pipeline/executions/{execution_id}/restore-snapshot"),
    ("POST", "/api/channel-pipeline/executions/{execution_id}/rollback"),
    ("GET", "/api/channel-pipeline/executions/{execution_id}/rollback-preview"),
    ("GET", "/api/channel-pipeline/executions/{execution_id}/snapshot"),
    ("GET", "/api/channel-pipeline/fuzzy-preview"),
    ("POST", "/api/channel-pipeline/reset-circuit-breaker"),
    ("GET", "/api/channel-pipeline/rules"),
    ("POST", "/api/channel-pipeline/rules"),
    ("POST", "/api/channel-pipeline/rules/analyze"),
    ("POST", "/api/channel-pipeline/rules/analyze/from-bundle"),
    ("DELETE", "/api/channel-pipeline/rules/{rule_id}"),
    ("GET", "/api/channel-pipeline/rules/{rule_id}"),
    ("PUT", "/api/channel-pipeline/rules/{rule_id}"),
    ("POST", "/api/channel-pipeline/rules/{rule_id}/duplicate"),
    ("POST", "/api/channel-pipeline/rules/{rule_id}/toggle"),
    ("POST", "/api/channel-pipeline/run/commit"),
    ("POST", "/api/channel-pipeline/run/prepare"),
    ("GET", "/api/channel-profiles"),
    ("PATCH", "/api/channel-profiles/{profile_id}/channels/bulk-update"),
    ("GET", "/api/channels"),
    ("POST", "/api/channels"),
    ("POST", "/api/channels/assign-numbers"),
    ("POST", "/api/channels/bulk-commit"),
    ("GET", "/api/channels/bulk-commit/{job_id}"),
    ("POST", "/api/channels/bulk-merge"),
    ("POST", "/api/channels/clear-auto-created"),
    ("GET", "/api/channels/export-csv"),
    ("POST", "/api/channels/find-duplicates"),
    ("POST", "/api/channels/import-csv"),
    ("GET", "/api/channels/logos"),
    ("POST", "/api/channels/logos"),
    ("DELETE", "/api/channels/logos/{logo_id}"),
    ("GET", "/api/channels/logos/{logo_id}"),
    ("PATCH", "/api/channels/logos/{logo_id}"),
    ("POST", "/api/channels/preview-csv"),
    ("DELETE", "/api/channels/{channel_id}"),
    ("GET", "/api/channels/{channel_id}"),
    ("PATCH", "/api/channels/{channel_id}"),
    ("POST", "/api/channels/{channel_id}/add-stream"),
    ("POST", "/api/channels/{channel_id}/add-streams"),
    ("POST", "/api/channels/{channel_id}/remove-stream"),
    ("POST", "/api/channels/{channel_id}/reorder-streams"),
    ("GET", "/api/channels/{channel_id}/streams"),
    ("GET", "/api/cloud-targets"),
    ("POST", "/api/dummy-epg/generate"),
    ("POST", "/api/dummy-epg/preview"),
    ("GET", "/api/dummy-epg/profiles"),
    ("POST", "/api/dummy-epg/profiles"),
    ("DELETE", "/api/dummy-epg/profiles/{profile_id}"),
    ("GET", "/api/dummy-epg/profiles/{profile_id}"),
    ("PATCH", "/api/dummy-epg/profiles/{profile_id}"),
    ("POST", "/api/emby/clear-logos"),
    ("POST", "/api/emby/clear-logos/prepare"),
    ("GET", "/api/emby/clear-logos/{job_id}"),
    ("GET", "/api/epg/audit-duplicates"),
    ("POST", "/api/epg/channels/{channel_id}/link"),
    ("GET", "/api/epg/data/{data_id}"),
    ("GET", "/api/epg/grid"),
    ("POST", "/api/epg/match"),
    ("GET", "/api/epg/sources"),
    ("POST", "/api/epg/sources/{source_id}/refresh"),
    ("GET", "/api/epg/sources/{source_id}/sd-lineups"),
    ("GET", "/api/event-sync-exclusions"),
    ("POST", "/api/event-sync-exclusions"),
    ("DELETE", "/api/event-sync-exclusions/{exclusion_id}"),
    ("GET", "/api/event-sync/team-aliases"),
    ("PUT", "/api/event-sync/team-aliases"),
    ("GET", "/api/journal"),
    ("GET", "/api/m3u/accounts/{account_id}"),
    ("PATCH", "/api/m3u/accounts/{account_id}/group-settings"),
    ("GET", "/api/m3u/changes/exclusions"),
    ("PATCH", "/api/m3u/changes/exclusions"),
    ("GET", "/api/m3u/changes/groups"),
    ("GET", "/api/m3u/digest/settings"),
    ("PUT", "/api/m3u/digest/settings"),
    ("POST", "/api/m3u/refresh"),
    ("POST", "/api/m3u/refresh/{account_id}"),
    ("POST", "/api/normalization/apply-to-channels"),
    ("POST", "/api/normalization/groups"),
    ("DELETE", "/api/normalization/groups/{group_id}"),
    ("GET", "/api/normalization/groups/{group_id}"),
    ("PATCH", "/api/normalization/groups/{group_id}"),
    ("GET", "/api/normalization/rules"),
    ("POST", "/api/normalization/rules"),
    ("DELETE", "/api/normalization/rules/{rule_id}"),
    ("GET", "/api/normalization/rules/{rule_id}"),
    ("PATCH", "/api/normalization/rules/{rule_id}"),
    ("POST", "/api/normalization/test-batch"),
    ("DELETE", "/api/notifications"),
    ("GET", "/api/notifications"),
    ("PATCH", "/api/notifications/mark-all-read"),
    ("GET", "/api/providers"),
    ("GET", "/api/settings"),
    ("POST", "/api/settings"),
    ("GET", "/api/stats/activity"),
    ("GET", "/api/stats/bandwidth"),
    ("GET", "/api/stats/channel-bandwidth"),
    ("GET", "/api/stats/channels"),
    ("GET", "/api/stats/popularity/channel/{channel_id}"),
    ("GET", "/api/stats/popularity/rankings"),
    ("GET", "/api/stats/popularity/trending"),
    ("GET", "/api/stats/providers/bitrate"),
    ("GET", "/api/stats/providers/buffering"),
    ("GET", "/api/stats/providers/channel-heatmap"),
    ("GET", "/api/stats/providers/stream-usage"),
    ("GET", "/api/stats/providers/watch-time"),
    ("GET", "/api/stats/top-watched"),
    ("GET", "/api/stats/unique-viewers"),
    ("GET", "/api/stats/unique-viewers-by-channel"),
    ("GET", "/api/stats/users/dispatcharr/{user_id}"),
    ("GET", "/api/stats/users/emby/{emby_user_id}"),
    ("GET", "/api/stats/watch-history"),
    ("GET", "/api/stats/watch-time"),
    ("GET", "/api/stream-profiles"),
    ("GET", "/api/stream-profiles/locked-report"),
    ("POST", "/api/stream-stats/compute-sort"),
    ("POST", "/api/stream-stats/dismiss"),
    ("GET", "/api/stream-stats/dismissed"),
    ("POST", "/api/stream-stats/probe/all"),
    ("POST", "/api/stream-stats/probe/bulk"),
    ("POST", "/api/stream-stats/probe/cancel"),
    ("GET", "/api/stream-stats/probe/history"),
    ("GET", "/api/stream-stats/probe/progress"),
    ("POST", "/api/stream-stats/probe/reset"),
    ("GET", "/api/stream-stats/probe/results"),
    ("POST", "/api/stream-stats/probe/{stream_id}"),
    ("GET", "/api/stream-stats/stale"),
    ("GET", "/api/stream-stats/struck-out"),
    ("POST", "/api/stream-stats/struck-out/remove"),
    ("GET", "/api/stream-stats/summary"),
    ("GET", "/api/streams"),
    ("POST", "/api/streams/by-ids"),
    ("GET", "/api/streams/stale-ids"),
    ("GET", "/api/sync-targets"),
    ("GET", "/api/sync-targets/{target_id}"),
    ("GET", "/api/tags/groups"),
    ("POST", "/api/tags/groups"),
    ("DELETE", "/api/tags/groups/{group_id}"),
    ("GET", "/api/tags/groups/{group_id}"),
    ("PATCH", "/api/tags/groups/{group_id}"),
    ("POST", "/api/tags/groups/{group_id}/tags"),
    ("DELETE", "/api/tags/groups/{group_id}/tags/{tag_id}"),
    ("PATCH", "/api/tags/groups/{group_id}/tags/{tag_id}"),
    ("POST", "/api/tags/test"),
    ("GET", "/api/tasks"),
    ("GET", "/api/tasks/history/all"),
    ("POST", "/api/tasks/{task_id}/cancel"),
    ("GET", "/api/tasks/{task_id}/history"),
    ("POST", "/api/tasks/{task_id}/run"),
    ("GET", "/api/tasks/{task_id}/schedules"),
    ("POST", "/api/tasks/{task_id}/schedules"),
    ("DELETE", "/api/tasks/{task_id}/schedules/{schedule_id}"),
})


# Routes an MCP tool calls that are nevertheless refused to the sidecar
# credential, because each one is a human operator's decision. The tool exists
# so an agent can explain the refusal and point the operator at the UI; the
# backend answers it with 403.
#
# * Pipeline execution: MCP runs the Channel Pipeline only through the
#   content-bound prepare/commit pair. The one-shot route stays human-only.
# * Backups: a backup can carry credentials, and a restore rewrites the
#   settings wholesale.
# * Outbound destinations and source credentials: creating, changing, deleting
#   or testing a cloud-storage target, sync target, M3U account, EPG source or
#   Schedules Direct lineup, and testing an alert method. Reads stay allowed
#   and masked.
MCP_REFUSED_TOOL_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/api/alert-methods/{method_id}/test"),
    ("POST", "/api/backup/restore-dbas-saved"),
    ("POST", "/api/backup/restore-saved"),
    ("POST", "/api/backup/save"),
    ("GET", "/api/backup/saved"),
    ("DELETE", "/api/backup/saved/{filename}"),
    ("POST", "/api/channel-pipeline/run"),
    ("POST", "/api/cloud-targets"),
    ("POST", "/api/cloud-targets/test"),
    ("DELETE", "/api/cloud-targets/{target_id}"),
    ("PATCH", "/api/cloud-targets/{target_id}"),
    ("POST", "/api/cloud-targets/{target_id}/test"),
    ("POST", "/api/epg/sources"),
    ("DELETE", "/api/epg/sources/{source_id}"),
    ("PATCH", "/api/epg/sources/{source_id}"),
    ("DELETE", "/api/epg/sources/{source_id}/sd-lineups"),
    ("POST", "/api/epg/sources/{source_id}/sd-lineups"),
    ("POST", "/api/epg/sources/{source_id}/sd-lineups/search"),
    ("POST", "/api/m3u/accounts"),
    ("DELETE", "/api/m3u/accounts/{account_id}"),
    ("PATCH", "/api/m3u/accounts/{account_id}"),
    ("POST", "/api/sync-targets"),
    ("DELETE", "/api/sync-targets/{target_id}"),
    ("PUT", "/api/sync-targets/{target_id}"),
})

# The 403 body for every refusal of the sidecar credential on a route off
# MCP_ALLOWED_ROUTES, unless the route's own gate names its surface (see
# ``auth.dependencies.mcp_refusal_detail_for_route``).
MCP_HUMAN_ONLY_DENIAL_DETAIL = (
    "The MCP service principal is not authorized for this operation; "
    "a human operator admin is required"
)


def is_mcp_route_allowed(method: str, route_template: str | None) -> bool:
    """Return the sidecar credential's verdict; anything unlisted is denied."""
    if route_template is None:
        return False
    return (method.upper(), route_template) in MCP_ALLOWED_ROUTES

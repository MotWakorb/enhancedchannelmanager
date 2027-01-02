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

from collections.abc import Iterable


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
    # bead r8wd3: the channels-without-streams warning's excluded groups. MCP
    # may read and edit the whole list; no field is refused to it.
    ("GET", "/api/channel-groups/stream-warning-exclusions"),
    ("PUT", "/api/channel-groups/stream-warning-exclusions"),
    ("GET", "/api/channel-groups/with-streams"),
    ("DELETE", "/api/channel-groups/{group_id}"),
    ("PATCH", "/api/channel-groups/{group_id}"),
    # bead 7bn6e: claim or release a group's custom mark (kept on M3U
    # refresh). Neither route takes a body field; any is refused by name.
    ("POST", "/api/channel-groups/{group_id}/claim-custom"),
    ("POST", "/api/channel-groups/{group_id}/release-custom"),
    # bead cajrr: save or reset the channel group order (the category order
    # IPTV apps show). The order route accepts only ``group_ids`` and always
    # sends Dispatcharr the complete list; reset accepts no field.
    ("POST", "/api/channel-groups/order"),
    ("POST", "/api/channel-groups/order/reset"),
    # bead vw2e3: auto-hide channels whose streams all fail probes. MCP may
    # read and change the three settings (the outage guard included), preview,
    # list ECM's hides and show one again; no field is refused to it.
    ("GET", "/api/channel-health-visibility/channels"),
    ("POST", "/api/channel-health-visibility/channels/{channel_id}/show"),
    ("GET", "/api/channel-health-visibility/preview"),
    ("GET", "/api/channel-health-visibility/settings"),
    ("PATCH", "/api/channel-health-visibility/settings"),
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
    ("POST", "/api/channel-profiles"),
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
    # bead ppx8o. Policy: MCP may list Dispatcharr's own
    # backups and take one (following it with the status route). It may NOT
    # download one: GET /api/dispatcharr-backups/{filename}/download is off
    # this list and its gate refuses the MCP principal by name.
    ("GET", "/api/dispatcharr-backups"),
    ("POST", "/api/dispatcharr-backups"),
    ("GET", "/api/dispatcharr-backups/status/{task_id}"),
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
    ("GET", "/api/m3u/account-options"),
    ("GET", "/api/m3u/accounts/{account_id}"),
    ("GET", "/api/m3u/accounts/{account_id}/delete-preview"),
    # bead p85z2. Policy: MCP has full access to an account's stream
    # identity fields. The route takes hash_key only and refuses every other
    # field by name (422), so it cannot reach the account's credentials the way
    # the refused whole-account PATCH could.
    ("PUT", "/api/m3u/accounts/{account_id}/hash-key"),
    # bead h7xxj.2: provider account info (allow-listed fields only) and its
    # operator-triggered refresh.
    ("POST", "/api/m3u/accounts/{account_id}/profiles/{profile_id}/refresh-account-info"),
    ("PATCH", "/api/m3u/accounts/{account_id}/group-settings"),
    ("GET", "/api/m3u/changes/exclusions"),
    ("PATCH", "/api/m3u/changes/exclusions"),
    ("GET", "/api/m3u/changes/groups"),
    ("GET", "/api/m3u/digest/settings"),
    ("PUT", "/api/m3u/digest/settings"),
    ("GET", "/api/m3u/provider-account-info"),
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
    # bead hg8sd (Policy: full MCP access for live stream control). Switching a
    # playing channel's stream; the route refuses ``url`` and every field but
    # ``stream_id`` by name for every caller, the sidecar included.
    ("POST", "/api/stats/channels/{channel_id}/next-stream"),
    ("POST", "/api/stats/channels/{channel_id}/switch-stream"),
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
    # bead svpj0: the set_stream_radio tool. The route changes only is_radio on
    # a custom stream; any other field is refused by name for every caller,
    # provider streams are refused with the reason.
    ("GET", "/api/streams/stale-ids"),
    ("PATCH", "/api/streams/{stream_id}/radio"),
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


# ``POST /api/channels/bulk-commit`` is allow-listed, and it applies operations
# that each do what one direct route does. Without a check per operation, bulk
# commit would let the sidecar make any of those writes, including ones whose
# direct route refuses it (bead dfq2g: a staged ``clearStreamStats`` cleared
# probe stats although ``POST /api/stream-stats/clear`` is refused).
#
# Each bulk-commit operation type maps to the direct route it mirrors. The
# sidecar may apply an operation type only when that route is on
# MCP_ALLOWED_ROUTES, so the two lists cannot disagree. An operation type with
# no entry is refused, and ``tests/routers/test_dfq2g_*`` fails until a new
# operation type is added here.
#
# Refused today: setProfileMembership, restoreChannelGroup and
# clearStreamStats.
MCP_BULK_COMMIT_OPERATION_ROUTES: dict[str, tuple[str, str]] = {
    "updateChannel": ("PATCH", "/api/channels/{channel_id}"),
    "addStreamToChannel": ("POST", "/api/channels/{channel_id}/add-stream"),
    "removeStreamFromChannel": ("POST", "/api/channels/{channel_id}/remove-stream"),
    "reorderChannelStreams": ("POST", "/api/channels/{channel_id}/reorder-streams"),
    "bulkAssignChannelNumbers": ("POST", "/api/channels/assign-numbers"),
    "createChannel": ("POST", "/api/channels"),
    "deleteChannel": ("DELETE", "/api/channels/{channel_id}"),
    "createGroup": ("POST", "/api/channel-groups"),
    "deleteChannelGroup": ("DELETE", "/api/channel-groups/{group_id}"),
    "renameChannelGroup": ("PATCH", "/api/channel-groups/{group_id}"),
    "setProfileMembership": ("PATCH", "/api/channel-profiles/{profile_id}/channels/{channel_id}"),
    "restoreChannelGroup": ("POST", "/api/channel-groups/{group_id}/restore"),
    "clearStreamStats": ("POST", "/api/stream-stats/clear"),
}


def mcp_bulk_commit_refused_operations(operation_types: Iterable[str]) -> list[str]:
    """The operation types the sidecar may not apply through bulk commit, sorted."""
    refused = set()
    for operation_type in operation_types:
        route = MCP_BULK_COMMIT_OPERATION_ROUTES.get(operation_type)
        if route is None or route not in MCP_ALLOWED_ROUTES:
            refused.add(operation_type)
    return sorted(refused)


def mcp_bulk_commit_refusal_detail(refused: list[str]) -> str:
    """The 403 body naming the operation types bulk commit refused the sidecar."""
    named = ", ".join(refused)
    return (
        f"The MCP service principal cannot apply {named} through bulk commit: "
        "MCP may not make the same change through its own route, so a human "
        "operator admin is required. Nothing was applied."
    )


# ``PATCH /api/channel-groups/{group_id}`` is allow-listed so the MCP
# ``rename_channel_group`` tool can rename a group (bead spdn1). The route
# forwards its whole body to Dispatcharr's channel group PATCH, which can
# change more than the name, so the sidecar may send only these fields. Bulk
# commit's ``renameChannelGroup`` sends only the name too.
MCP_CHANNEL_GROUP_UPDATE_FIELDS: frozenset[str] = frozenset({"name"})


def mcp_channel_group_update_refused_fields(fields: Iterable[str]) -> list[str]:
    """The channel group fields the sidecar may not send, sorted."""
    return sorted(set(fields) - MCP_CHANNEL_GROUP_UPDATE_FIELDS)


def mcp_channel_group_update_refusal_detail(refused: list[str]) -> str:
    """The 403 body naming the channel group fields the sidecar tried to send."""
    named = ", ".join(refused)
    return (
        f"The MCP service principal cannot change the channel group fields {named}: "
        "MCP may only rename a channel group, so a human operator admin is "
        "required. Nothing was changed."
    )


# ``POST /api/channel-profiles`` is allow-listed so the MCP
# ``create_channel_profile`` tool can create a profile, with every channel or
# with none (bead 2qhk4). The route forwards the rest of its body to
# Dispatcharr's profile create, so the sidecar may send only these fields.
MCP_CHANNEL_PROFILE_CREATE_FIELDS: frozenset[str] = frozenset({"name", "start_empty"})


def mcp_channel_profile_create_refused_fields(fields: Iterable[str]) -> list[str]:
    """The channel profile create fields the sidecar may not send, sorted."""
    return sorted(set(fields) - MCP_CHANNEL_PROFILE_CREATE_FIELDS)


def mcp_channel_profile_create_refusal_detail(refused: list[str]) -> str:
    """The 403 body naming the channel profile fields the sidecar tried to send."""
    named = ", ".join(refused)
    return (
        f"The MCP service principal cannot send the channel profile fields {named}: "
        "MCP may only name a new channel profile and choose whether it starts "
        "empty, so a human operator admin is required. Nothing was created."
    )


# ``POST /api/tasks/{task_id}/run`` and the task schedule routes are
# allow-listed, and each task does what one or more direct routes do. Without a
# check per task, a task run would let the sidecar make writes whose direct
# route refuses it (bead 8mijk: ``auto_creation`` with ``run_all_rules`` runs
# the pipeline in one shot, ``yaml_backup`` with ``retention_count`` deletes
# saved backups, ``journal_noise_purge`` deletes journal rows).
#
# Each task maps to the direct routes it mirrors. The sidecar may run, cancel
# or schedule a task only when every one of those routes is on
# MCP_ALLOWED_ROUTES, or the task is in MCP_STORED_CONFIG_TASKS, and the task
# has an entry in MCP_TASK_PARAMETERS. A task with no entry is refused, and
# ``tests/routers/test_8mijk_*`` fails until a new task is classified there.
# Tasks that no route mirrors (``stats_v2_rollup``) have no entry. The
# privileged tasks in ``routers.tasks`` (cleanup, DBAS backup, restore and
# sync) are refused before this check.
#
# Refused today: auto_creation, yaml_backup, journal_noise_purge and
# m3u_digest. The MCP ``run_task`` and ``create_task_schedule`` tools list them
# with the privileged tasks, and ``tests/routers/test_oqda9_*`` fails when that
# list drifts from these tables.
_PROBE_BULK = ("POST", "/api/stream-stats/probe/bulk")
_M3U_REFRESH = ("POST", "/api/m3u/refresh")
_REORDER_STREAMS = ("POST", "/api/channels/{channel_id}/reorder-streams")
MCP_TASK_ROUTES: dict[str, tuple[tuple[str, str], ...]] = {
    "m3u_refresh": (_M3U_REFRESH,),
    # Reads Dispatcharr's own refreshes and records the changes, the
    # post-refresh work an MCP-started refresh already does.
    "m3u_change_monitor": (_M3U_REFRESH,),
    "epg_refresh": (("POST", "/api/epg/sources/{source_id}/refresh"),),
    "dummy_epg_refresh": (
        ("POST", "/api/dummy-epg/generate"),
        ("POST", "/api/epg/sources/{source_id}/refresh"),
    ),
    # A probe run may reorder each channel's streams afterwards.
    "stream_probe": (("POST", "/api/stream-stats/probe/all"), _REORDER_STREAMS),
    "failed_stream_reprobe": (_PROBE_BULK, _REORDER_STREAMS),
    "epg_event_probe": (_PROBE_BULK, _REORDER_STREAMS),
    "black_screen_scan": (_PROBE_BULK,),
    "playback_probe": (_PROBE_BULK,),
    "struck_stream_cleanup": (("POST", "/api/stream-stats/struck-out/remove"),),
    "auto_creation": (("POST", "/api/channel-pipeline/run"),),
    "yaml_backup": (
        ("POST", "/api/backup/save"),
        ("DELETE", "/api/backup/saved/{filename}"),
    ),
    "journal_noise_purge": (("DELETE", "/api/journal/purge"),),
    "m3u_digest": (("POST", "/api/m3u/digest/test"),),
    "popularity_calculation": (("POST", "/api/stats/popularity/calculate"),),
}


# Tasks the sidecar may run, cancel and schedule although no route it may call
# makes the same change, because it may pass them no parameters: each then
# makes only the change its stored configuration describes (bead spdn1).
#
# * ``popularity_calculation`` rescores channel popularity over the stored
#   period. ``POST /api/stats/popularity/calculate`` does the same for any
#   period and stays off the allow-list.
# * ``stats_v2_rollup`` rolls session telemetry up into the daily tables, then
#   prunes raw rows past the stored retention. Its parameters prune data:
#   ``raw_retention_days`` sets the prune age, ``max_days_per_run`` set to 0 or
#   1 during a catch-up lets the prune delete days that were never rolled up,
#   and ``prune_batch_size`` 0 or below never leaves the prune loop.
#
# A stored schedule that a human wrote still runs with its parameters when the
# sidecar runs it by ``schedule_id``; those are stored configuration too.
MCP_STORED_CONFIG_TASKS: frozenset[str] = frozenset({
    "popularity_calculation",
    "stats_v2_rollup",
})

# The run and schedule parameters the sidecar may pass, for each task it may
# use; an empty set means none. A task's parameters overlay its stored
# configuration for that run, so each one is a decision. A task the sidecar
# could use by route or by MCP_STORED_CONFIG_TASKS but has no entry here is
# refused, and ``tests/routers/test_spdn1_mcp_task_parameters.py`` fails until
# it gets one. A request with any other parameter is refused whole.
#
# None of the parameters below prunes or deletes data. ``stream_probe``'s
# ``requested_by_non_admin`` is a requester stamp, not an operator setting, so
# it is left out.
_PROBE_SCOPE = frozenset({"channel_groups", "auto_sync_groups"})
MCP_TASK_PARAMETERS: dict[str, frozenset[str]] = {
    "m3u_refresh": frozenset({"account_ids", "skip_inactive"}),
    "m3u_change_monitor": frozenset({"account_ids", "skip_inactive"}),
    "epg_refresh": frozenset({"source_ids"}),
    "dummy_epg_refresh": frozenset(),
    "stream_probe": _PROBE_SCOPE | {"allow_reorder_after_probe", "timeout", "max_concurrent"},
    "failed_stream_reprobe": frozenset({"timeout", "max_concurrent"}),
    "epg_event_probe": frozenset({"title_pattern", "allow_reorder_after_probe"}),
    "black_screen_scan": _PROBE_SCOPE | {"sample_duration", "max_concurrent"},
    "playback_probe": frozenset({
        "top_channels", "sample_minutes", "playback_retest_days", "run_budget_minutes",
    }),
    "struck_stream_cleanup": frozenset(),
    "popularity_calculation": frozenset(),
    "stats_v2_rollup": frozenset(),
}


def mcp_task_refusal_detail(task_id: str) -> str | None:
    """The 403 body refusing the sidecar ``task_id``, or None when it may run it."""
    routes = MCP_TASK_ROUTES.get(task_id)
    reason = None
    if task_id not in MCP_STORED_CONFIG_TASKS:
        if routes is None:
            reason = "no route MCP may call makes the same change"
        else:
            refused = [f"{method} {path}" for method, path in routes if (method, path) not in MCP_ALLOWED_ROUTES]
            if refused:
                reason = f"it does what {' and '.join(refused)} does, and MCP may not call that route"
    if reason is None and task_id not in MCP_TASK_PARAMETERS:
        reason = "no decision names the parameters MCP may pass it"
    if reason is None:
        return None
    return (
        f"The MCP service principal cannot run, cancel or schedule the {task_id} task: "
        f"{reason}, so a human operator admin is required. Nothing was changed."
    )


def mcp_task_refused_parameters(task_id: str, parameters: Iterable[str] | None) -> list[str]:
    """The parameters the sidecar may not pass ``task_id``, sorted."""
    if not parameters:
        return []
    return sorted(set(parameters) - MCP_TASK_PARAMETERS.get(task_id, frozenset()))


def mcp_task_parameter_refusal_detail(task_id: str, refused: list[str]) -> str:
    """The 403 body naming the task parameters the sidecar tried to pass."""
    named = ", ".join(refused)
    allowed = sorted(MCP_TASK_PARAMETERS.get(task_id, frozenset()))
    if allowed:
        reason = f"MCP may pass it only {', '.join(allowed)}"
    else:
        reason = "MCP runs it with its stored configuration only"
    return (
        f"The MCP service principal cannot pass the {task_id} task the parameters {named}: "
        f"{reason}, so a human operator admin is required. Nothing was changed."
    )


# ``PUT /api/m3u/digest/settings`` is allow-listed, but the sidecar may not send
# a digest: the ``m3u_digest`` task and ``POST /api/m3u/digest/test`` refuse it.
# An M3U refresh, which it may start, sends the digest at once when the
# frequency is ``immediate``. So a sidecar that could set the recipients and
# switch immediate delivery on could send the digest where it chose by
# refreshing an account (bead 0wttx).
#
# The sidecar therefore may not change these delivery settings, which decide
# whether a digest goes out and to whom. Sending a field with its stored value
# is not a change. The content settings (which changes a digest reports, and
# its threshold and account scope) stay open to it.
MCP_REFUSED_M3U_DIGEST_SETTINGS_FIELDS: tuple[str, ...] = (
    "enabled",
    "frequency",
    "email_recipients",
    "send_to_discord",
    "send_to_webhook",
)


def mcp_m3u_digest_settings_refusal_detail(refused: list[str]) -> str:
    """The 403 body naming the digest delivery settings the sidecar tried to change."""
    named = ", ".join(refused)
    return (
        f"The MCP service principal cannot change the M3U digest delivery settings "
        f"{named}: they decide whether a digest is sent and to whom, and MCP may not "
        "send a digest, so a human operator admin is required. Nothing was changed."
    )

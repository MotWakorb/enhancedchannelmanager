"""bead enhancedchannelmanager-vrjwg: every mutating route has a recorded role.

WHY
---

Policy of 2026-12-25: non-admins don't use ECM, so a write that changes
something every user shares is admin-only when authentication is on. Bead
69z37 applied that to ``POST /api/settings``; this module applies it to every
other ``POST``/``PUT``/``PATCH``/``DELETE`` route.

The global auth middleware checks AUTHENTICATION, not role, so a route with no
admin dependency is open to every signed-in user. That is right for a handful
of routes and wrong for the rest, and nothing used to force the choice: a new
write route was silently open. This module walks the live FastAPI app and fails
until every mutating route is either admin-gated or listed below with the
reason it stays open.

HOW A ROUTE COUNTS AS ADMIN-GATED
---------------------------------

* its dependency tree holds a ``require_admin_if_enabled`` gate, either
  family; ``tests/test_admin_gate_inventory.py`` pins those sets exactly and
  records each route's MCP verdict; or
* it is one of the auth module's own admin routes, listed in
  ``AUTH_MODULE_ADMIN`` and tied to its dependency below.

Anything else must be in ``OPEN_WRITES`` with a category and a reason. The
categories:

* ``PER_USER``: changes only the caller's own account or session.
* ``PUBLIC_FLOW``: sign-in, setup and recovery flows that run before there is
  a session, each with its own guard.
* ``NO_STORED_WRITE``: a POST that computes, validates, previews or reads and
  stores nothing (the body was too large or too structured for a query string).
* ``HANDLER_GATED``: refuses a non-admin's install-wide change inside the
  handler, because the route serves a read-shaped request too.
* ``ACKNOWLEDGEMENT``: marks a notification read. Kept open so any signed-in
  user can clear the bell, although read state is stored once for the
  install rather than per user.
* ``DEFERRED``: install-wide and should become admin-only, but was left out of
  bead vrjwg to keep it reviewable. Each is a follow-up, not a decision to
  keep it open; the list is pinned so it cannot grow quietly.
"""
import pytest
from route_resolution import iter_api_routes

from tests.test_admin_gate_inventory import _walk

PER_USER = "per_user"
PUBLIC_FLOW = "public_flow"
NO_STORED_WRITE = "no_stored_write"
HANDLER_GATED = "handler_gated"
ACKNOWLEDGEMENT = "acknowledgement"
DEFERRED = "deferred"

_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}

# Admin routes in ``auth/routes.py`` and ``auth/admin_routes.py`` and the
# debug-bundle starters: gated by a dependency that is not a
# ``require_admin_if_enabled`` closure, so the admin-gate inventory does not
# see them. ``test_auth_module_admin_routes_carry_their_gate`` ties each to it.
_AUTH_MODULE_ADMIN_DEPENDENCIES = {
    "require_admin",
    "get_current_active_admin",
    "require_authenticated_human_admin",
}
AUTH_MODULE_ADMIN = frozenset({
    ("POST", "/api/admin/users"),
    ("PATCH", "/api/admin/users/{user_id}"),
    ("DELETE", "/api/admin/users/{user_id}"),
    ("PUT", "/api/auth/admin/settings"),
    ("PUT", "/api/auth/admin/users/{user_id}"),
    ("DELETE", "/api/auth/admin/users/{user_id}"),
    ("POST", "/api/auto-creation/debug-bundle"),
    ("POST", "/api/channel-pipeline/debug-bundle"),
})

OPEN_WRITES = {
    # --- the caller's own account or session -------------------------------
    ("POST", "/api/auth/change-password"): (
        PER_USER, "Changes the caller's own password and needs the current one."),
    ("PUT", "/api/auth/me"): (
        PER_USER, "Changes the caller's own display name and email."),
    ("POST", "/api/auth/identities/link"): (
        PER_USER, "Links a sign-in identity to the caller's own account."),
    ("DELETE", "/api/auth/identities/{identity_id}"): (
        PER_USER, "Unlinks one of the caller's own sign-in identities."),
    ("POST", "/api/auth/logout"): (
        PER_USER, "Ends the caller's own session."),
    ("POST", "/api/auth/refresh"): (
        PER_USER, "Renews the caller's own session token."),
    ("POST", "/api/client-errors"): (
        PER_USER, "Records an error the caller's own browser hit; bounded and "
        "rate-limited, and off when the operator turns telemetry off."),
    ("POST", "/api/session-start"): (
        PER_USER, "Counts the caller's own page load for the availability SLO; "
        "exempt from auth by design so pre-sign-in sessions count."),
    # --- sign-in, setup and recovery flows ---------------------------------
    ("POST", "/api/auth/login"): (
        PUBLIC_FLOW, "Sign-in. There is no session yet."),
    ("POST", "/api/auth/dispatcharr/login"): (
        PUBLIC_FLOW, "Dispatcharr sign-in. There is no session yet."),
    ("POST", "/api/auth/forgot-password"): (
        PUBLIC_FLOW, "Sends a reset link to an account's own email."),
    ("POST", "/api/auth/reset-password"): (
        PUBLIC_FLOW, "Spends a single-use reset token."),
    ("POST", "/api/auth/setup"): (
        PUBLIC_FLOW, "First-run setup; refused once setup is complete."),
    ("POST", "/api/backup/restore-initial"): (
        PUBLIC_FLOW, "First-run restore; refused in the handler once the "
        "instance has an operator identity (beads lf29s, jy006)."),
    # --- POSTs that store nothing ------------------------------------------
    ("POST", "/api/auto-creation/rules/analyze"): (NO_STORED_WRITE, "Analyzes saved rules."),
    ("POST", "/api/channel-pipeline/rules/analyze"): (NO_STORED_WRITE, "Analyzes saved rules."),
    ("POST", "/api/auto-creation/rules/analyze-body"): (NO_STORED_WRITE, "Analyzes a posted rule."),
    ("POST", "/api/channel-pipeline/rules/analyze-body"): (NO_STORED_WRITE, "Analyzes a posted rule."),
    ("POST", "/api/auto-creation/validate"): (NO_STORED_WRITE, "Validates a posted rule."),
    ("POST", "/api/channel-pipeline/validate"): (NO_STORED_WRITE, "Validates a posted rule."),
    ("POST", "/api/channels/find-duplicates"): (NO_STORED_WRITE, "Lists duplicate channels."),
    ("POST", "/api/channels/normalize-preview-batch"): (NO_STORED_WRITE, "Previews normalized names."),
    ("POST", "/api/channels/preview-csv"): (NO_STORED_WRITE, "Previews a CSV import."),
    ("POST", "/api/cron/validate"): (NO_STORED_WRITE, "Validates a cron expression."),
    ("POST", "/api/dummy-epg/preview"): (NO_STORED_WRITE, "Previews a dummy EPG profile."),
    ("POST", "/api/dummy-epg/preview/batch"): (NO_STORED_WRITE, "Previews dummy EPG profiles."),
    ("POST", "/api/epg/lcn/batch"): (NO_STORED_WRITE, "Reads channel numbers from EPG data."),
    ("POST", "/api/epg/match"): (NO_STORED_WRITE, "Suggests EPG matches; linking is a separate, gated route."),
    ("POST", "/api/normalization/mappings/resolve"): (NO_STORED_WRITE, "Resolves names through saved mappings."),
    ("POST", "/api/normalization/normalize"): (NO_STORED_WRITE, "Normalizes posted text."),
    ("POST", "/api/normalization/test"): (NO_STORED_WRITE, "Tests a posted rule."),
    ("POST", "/api/normalization/test-batch"): (NO_STORED_WRITE, "Tests rules against posted names."),
    ("POST", "/api/stream-stats/by-ids"): (NO_STORED_WRITE, "Reads probe results by id."),
    ("POST", "/api/stream-stats/compute-sort"): (NO_STORED_WRITE, "Computes a stream order without applying it."),
    ("POST", "/api/streams/by-ids"): (NO_STORED_WRITE, "Reads streams by id."),
    ("POST", "/api/tags/test"): (NO_STORED_WRITE, "Tests posted text against saved tags."),
    # --- refused to a non-admin inside the handler -------------------------
    ("POST", "/api/settings"): (
        HANDLER_GATED, "Every field is admin-only (bead 69z37); the handler "
        "refuses a non-admin request that changes any of them and accepts one "
        "that changes nothing, which the Settings page sends on load."),
    # --- install-wide, still open: follow-ups ------------------------------
    ("POST", "/api/stream-stats/probe/all"): (
        DEFERRED, "Starts a probe of every stream (provider load). Its M3U "
        "refresh is already admin-only in the handler."),
    ("POST", "/api/stream-stats/probe/bulk"): (DEFERRED, "Starts a probe of chosen streams."),
    ("POST", "/api/stream-stats/probe/{stream_id}"): (DEFERRED, "Probes one stream."),
    ("POST", "/api/stream-stats/probe/cancel"): (DEFERRED, "Cancels the running probe."),
    ("POST", "/api/stream-stats/probe/pause"): (DEFERRED, "Pauses the running probe."),
    ("POST", "/api/stream-stats/probe/resume"): (DEFERRED, "Resumes the paused probe."),
    ("POST", "/api/stream-stats/probe/reset"): (DEFERRED, "Resets a stuck probe."),
    ("POST", "/api/stream-stats/dismiss"): (DEFERRED, "Hides probe failures from every user's list."),
    ("POST", "/api/stats/popularity/calculate"): (DEFERRED, "Recomputes shared popularity scores."),
    ("POST", "/api/cache/invalidate"): (DEFERRED, "Clears the shared response cache."),
    ("POST", "/api/notifications"): (DEFERRED, "Adds a notification every user sees."),
    # --- acknowledging an alert ---------------------------------------------
    ("PATCH", "/api/notifications/{notification_id}"): (
        ACKNOWLEDGEMENT, "Marks a notification read or unread, the bell's own "
        "control. Read state is stored once for the install, not per user."),
    ("PATCH", "/api/notifications/mark-all-read"): (
        ACKNOWLEDGEMENT, "Marks notifications read; see the single-notification route."),
    ("DELETE", "/api/notifications/{notification_id}"): (DEFERRED, "Deletes a notification for every user."),
    ("DELETE", "/api/notifications"): (DEFERRED, "Deletes notifications for every user."),
    ("DELETE", "/api/notifications/by-source"): (DEFERRED, "Deletes a source's notifications for every user."),
}

# The routes bead vrjwg gated. Pinned so a later change cannot drop one back to
# open without failing here, and so each is proved to carry a NAMED refusal.
VRJWG_GATED = frozenset({
    # Dispatcharr channel groups (and ECM's hidden-group list).
    ("POST", "/api/channel-groups"),
    ("PATCH", "/api/channel-groups/{group_id}"),
    ("DELETE", "/api/channel-groups/{group_id}"),
    ("DELETE", "/api/channel-groups/orphaned"),
    ("POST", "/api/channel-groups/{group_id}/restore"),
    # Dispatcharr channel and stream profiles.
    ("POST", "/api/channel-profiles"),
    ("PATCH", "/api/channel-profiles/{profile_id}"),
    ("DELETE", "/api/channel-profiles/{profile_id}"),
    ("PATCH", "/api/channel-profiles/{profile_id}/channels/bulk-update"),
    ("PATCH", "/api/channel-profiles/{profile_id}/channels/{channel_id}"),
    ("PATCH", "/api/created-channel-profiles/{profile_id}/channels/bulk-update"),
    ("PATCH", "/api/created-channel-profiles/{profile_id}/channels/{channel_id}"),
    ("POST", "/api/stream-profiles"),
    # EPG sources, their Schedules Direct lineups, imports and channel links.
    ("POST", "/api/epg/sources"),
    ("PATCH", "/api/epg/sources/{source_id}"),
    ("DELETE", "/api/epg/sources/{source_id}"),
    ("POST", "/api/epg/sources/{source_id}/refresh"),
    ("POST", "/api/epg/sources/{source_id}/sd-lineups"),
    ("DELETE", "/api/epg/sources/{source_id}/sd-lineups"),
    ("POST", "/api/epg/sources/{source_id}/sd-lineups/search"),
    ("POST", "/api/epg/import"),
    ("POST", "/api/epg/channels/{channel_id}/link"),
    # Streams in channels, live playback and stored probe results.
    ("POST", "/api/stream-stats/struck-out/remove"),
    ("POST", "/api/stats/channels/{channel_id}/stop"),
    ("POST", "/api/stats/channels/{channel_id}/stop-client"),
    ("POST", "/api/stream-stats/clear"),
    ("POST", "/api/stream-stats/clear-all"),
    # Scheduled tasks and their schedules.
    ("PATCH", "/api/tasks/{task_id}"),
    ("POST", "/api/tasks/{task_id}/run"),
    ("POST", "/api/tasks/{task_id}/cancel"),
    ("POST", "/api/tasks/{task_id}/schedules"),
    ("PATCH", "/api/tasks/{task_id}/schedules/{schedule_id}"),
    ("DELETE", "/api/tasks/{task_id}/schedules/{schedule_id}"),
})


def _live_writes():
    from main import app

    return {
        (method, route.path): route
        for route in iter_api_routes(app.routes)
        for method in route.methods & _MUTATING
    }


def _dependency_names(dependant, names=None):
    names = set() if names is None else names
    names.add(getattr(dependant.call, "__name__", ""))
    for sub in dependant.dependencies:
        _dependency_names(sub, names)
    return names


def _admin_gated(route) -> bool:
    return bool({"admitted", "denied"} & _walk(route.dependant))


def _non_admin_detail(route) -> str | None:
    """The non-admin 403 body of the route's admin gate, if it has one."""
    stack = [route.dependant]
    while stack:
        dependant = stack.pop()
        call = dependant.call
        if getattr(call, "__qualname__", "") == "require_admin_if_enabled.<locals>.check_admin":
            captured = dict(zip(
                call.__code__.co_freevars,
                (cell.cell_contents for cell in call.__closure__ or ()),
            ))
            return captured["non_admin_detail"]
        stack.extend(dependant.dependencies)
    return None


def test_the_three_lists_do_not_overlap():
    assert not (set(OPEN_WRITES) & AUTH_MODULE_ADMIN)
    assert not (set(OPEN_WRITES) & VRJWG_GATED)
    assert not (AUTH_MODULE_ADMIN & VRJWG_GATED)


def test_every_mutating_route_has_a_recorded_role():
    """The coverage guard: a new write route fails here until it is decided.

    Gate it (``auth.require_admin_for``), or add it to ``OPEN_WRITES`` with
    the category and reason it stays open to every signed-in user.
    """
    unclassified = sorted(
        key for key, route in _live_writes().items()
        if not _admin_gated(route) and key not in AUTH_MODULE_ADMIN and key not in OPEN_WRITES
    )
    assert not unclassified, unclassified


def test_no_listed_route_is_gone():
    live = set(_live_writes())
    stale = sorted((set(OPEN_WRITES) | AUTH_MODULE_ADMIN | VRJWG_GATED) - live)
    assert not stale, stale


def test_open_routes_really_are_open():
    """A route gated after the fact must leave ``OPEN_WRITES`` in the same change."""
    live = _live_writes()
    gated = sorted(key for key in OPEN_WRITES if _admin_gated(live[key]))
    assert not gated, gated


def test_auth_module_admin_routes_carry_their_gate():
    live = _live_writes()
    missing = sorted(
        key for key in AUTH_MODULE_ADMIN
        if not (_AUTH_MODULE_ADMIN_DEPENDENCIES & _dependency_names(live[key].dependant))
    )
    assert not missing, missing


def test_every_category_is_known_and_every_reason_is_written():
    known = {PER_USER, PUBLIC_FLOW, NO_STORED_WRITE, HANDLER_GATED, ACKNOWLEDGEMENT, DEFERRED}
    for key, (category, reason) in OPEN_WRITES.items():
        assert category in known, key
        assert reason.strip(), key


@pytest.mark.parametrize("key", sorted(VRJWG_GATED), ids=lambda k: f"{k[0]} {k[1]}")
def test_each_vrjwg_route_is_admin_gated_with_a_named_refusal(key):
    """The non-admin refusal names the thing, not just "Admin access required"."""
    route = _live_writes()[key]
    assert _admin_gated(route), key
    detail = _non_admin_detail(route)
    assert detail is not None and detail.startswith("Only an administrator can "), detail


def test_the_deferred_list_is_exactly_the_recorded_follow_ups():
    """Pinned so an install-wide route cannot be parked here quietly."""
    deferred = {key for key, (category, _reason) in OPEN_WRITES.items() if category == DEFERRED}
    assert deferred == {
        ("POST", "/api/stream-stats/probe/all"),
        ("POST", "/api/stream-stats/probe/bulk"),
        ("POST", "/api/stream-stats/probe/{stream_id}"),
        ("POST", "/api/stream-stats/probe/cancel"),
        ("POST", "/api/stream-stats/probe/pause"),
        ("POST", "/api/stream-stats/probe/resume"),
        ("POST", "/api/stream-stats/probe/reset"),
        ("POST", "/api/stream-stats/dismiss"),
        ("POST", "/api/stats/popularity/calculate"),
        ("POST", "/api/cache/invalidate"),
        ("POST", "/api/notifications"),
        ("DELETE", "/api/notifications/{notification_id}"),
        ("DELETE", "/api/notifications"),
        ("DELETE", "/api/notifications/by-source"),
    }

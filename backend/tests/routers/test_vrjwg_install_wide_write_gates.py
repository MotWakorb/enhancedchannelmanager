"""bead enhancedchannelmanager-vrjwg: install-wide writes are admin-only.

Policy of 2026-12-25: non-admins don't use ECM. These routes changed something
every user shares (Dispatcharr channel groups, profiles and EPG sources, live
playback, stored probe results, scheduled tasks) and were open to every
signed-in user, because the global auth middleware checks authentication, not
role. Each now takes the plain admin tier through ``auth.require_admin_for``,
whose non-admin refusal names the thing refused.

Driven through the real ASGI app for every principal, with
``tests/_admin_gate_harness.py``:

* anonymous, auth on      -> 401
* non-admin, auth on      -> 403 with the route's named refusal
* admin, auth on          -> admitted past the gate (any status but 401/403;
                             the Dispatcharr client is dead, so an admitted
                             request stops at the handler's own error path)
* MCP sidecar principal   -> admitted where ``auth.mcp_capabilities`` lists the
                             route, which keeps the shipped tools working;
                             refused by the middleware everywhere else
* anonymous, auth off     -> admitted (auth-disabled posture unchanged)

The role of every other mutating route is pinned in
``tests/test_write_route_roles_inventory.py``.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from auth.mcp_capabilities import is_mcp_route_allowed, mcp_task_refusal_detail
from tests._admin_gate_harness import DeadClient, Posture, bearer, seed_user, sidecar_headers

ABSENT = 999_881
ABSENT_TASK = "vrjwg-absent-task"


def _refusal(action):
    return f"Only an administrator can {action}. Nothing was changed. Ask an ECM administrator to do it."


GROUPS = _refusal("change channel groups")
CHANNEL_PROFILES = _refusal("change channel profiles")
EPG_SOURCES = _refusal("change EPG sources")
EPG_LINEUPS = _refusal("manage Schedules Direct lineups")
EPG_REFRESH = _refusal("refresh or import EPG data")
TASK_CHANGE = _refusal("change scheduled tasks")
TASK_RUN = _refusal("run or cancel scheduled tasks")


class _Case(SimpleNamespace):
    """One gated route: its template, a concrete request, and its refusal."""


def _case(method, template, path, refusal, *, json=None):
    return _Case(method=method, template=template, path=path, refusal=refusal, json=json)


GATED = (
    _case("POST", "/api/channel-groups", "/api/channel-groups", GROUPS, json={"name": "vrjwg"}),
    _case("PATCH", "/api/channel-groups/{group_id}", f"/api/channel-groups/{ABSENT}", GROUPS,
          json={"name": "vrjwg"}),
    _case("DELETE", "/api/channel-groups/{group_id}", f"/api/channel-groups/{ABSENT}", GROUPS),
    _case("DELETE", "/api/channel-groups/orphaned", "/api/channel-groups/orphaned", GROUPS),
    _case("POST", "/api/channel-groups/{group_id}/restore",
          f"/api/channel-groups/{ABSENT}/restore", GROUPS),
    _case("POST", "/api/channel-profiles", "/api/channel-profiles", CHANNEL_PROFILES,
          json={"name": "vrjwg"}),
    _case("PATCH", "/api/channel-profiles/{profile_id}", f"/api/channel-profiles/{ABSENT}",
          CHANNEL_PROFILES, json={"name": "vrjwg"}),
    _case("DELETE", "/api/channel-profiles/{profile_id}", f"/api/channel-profiles/{ABSENT}",
          CHANNEL_PROFILES),
    _case("PATCH", "/api/channel-profiles/{profile_id}/channels/bulk-update",
          f"/api/channel-profiles/{ABSENT}/channels/bulk-update", CHANNEL_PROFILES,
          json={"channels": [{"channel_id": ABSENT, "enabled": True}]}),
    _case("PATCH", "/api/channel-profiles/{profile_id}/channels/{channel_id}",
          f"/api/channel-profiles/{ABSENT}/channels/{ABSENT}", CHANNEL_PROFILES,
          json={"enabled": True}),
    _case("PATCH", "/api/created-channel-profiles/{profile_id}/channels/bulk-update",
          f"/api/created-channel-profiles/{ABSENT}/channels/bulk-update", CHANNEL_PROFILES,
          json={"channels": [{"channel_id": ABSENT, "enabled": True}]}),
    _case("PATCH", "/api/created-channel-profiles/{profile_id}/channels/{channel_id}",
          f"/api/created-channel-profiles/{ABSENT}/channels/{ABSENT}", CHANNEL_PROFILES,
          json={"enabled": True}),
    _case("POST", "/api/stream-profiles", "/api/stream-profiles",
          _refusal("create stream profiles"), json={"name": "vrjwg"}),
    _case("POST", "/api/epg/sources", "/api/epg/sources", EPG_SOURCES, json={"name": "vrjwg"}),
    _case("PATCH", "/api/epg/sources/{source_id}", f"/api/epg/sources/{ABSENT}", EPG_SOURCES,
          json={"name": "vrjwg"}),
    _case("DELETE", "/api/epg/sources/{source_id}", f"/api/epg/sources/{ABSENT}", EPG_SOURCES),
    _case("POST", "/api/epg/sources/{source_id}/refresh",
          f"/api/epg/sources/{ABSENT}/refresh", EPG_REFRESH),
    _case("POST", "/api/epg/import", "/api/epg/import", EPG_REFRESH),
    _case("POST", "/api/epg/sources/{source_id}/sd-lineups",
          f"/api/epg/sources/{ABSENT}/sd-lineups", EPG_LINEUPS, json={"lineup": "USA-VRJWG"}),
    _case("DELETE", "/api/epg/sources/{source_id}/sd-lineups",
          f"/api/epg/sources/{ABSENT}/sd-lineups", EPG_LINEUPS, json={"lineup": "USA-VRJWG"}),
    _case("POST", "/api/epg/sources/{source_id}/sd-lineups/search",
          f"/api/epg/sources/{ABSENT}/sd-lineups/search", EPG_LINEUPS,
          json={"country": "USA", "postalcode": "00000"}),
    _case("POST", "/api/epg/channels/{channel_id}/link", f"/api/epg/channels/{ABSENT}/link",
          _refusal("link channels to EPG data"), json={"epg_data_id": ABSENT}),
    _case("POST", "/api/stream-stats/struck-out/remove", "/api/stream-stats/struck-out/remove",
          _refusal("remove struck-out streams from channels"), json={"stream_ids": [ABSENT]}),
    _case("POST", "/api/stats/channels/{channel_id}/stop", "/api/stats/channels/vrjwg/stop",
          _refusal("stop a playing channel")),
    _case("POST", "/api/stats/channels/{channel_id}/stop-client",
          "/api/stats/channels/vrjwg/stop-client", _refusal("disconnect a viewer")),
    _case("POST", "/api/stream-stats/clear", "/api/stream-stats/clear",
          _refusal("clear stream probe results"), json={"stream_ids": [ABSENT]}),
    _case("POST", "/api/stream-stats/clear-all", "/api/stream-stats/clear-all",
          _refusal("clear stream probe results")),
    _case("PATCH", "/api/tasks/{task_id}", f"/api/tasks/{ABSENT_TASK}", TASK_CHANGE,
          json={"enabled": False}),
    _case("POST", "/api/tasks/{task_id}/run", f"/api/tasks/{ABSENT_TASK}/run", TASK_RUN),
    _case("POST", "/api/tasks/{task_id}/cancel", f"/api/tasks/{ABSENT_TASK}/cancel", TASK_RUN),
    _case("POST", "/api/tasks/{task_id}/schedules", f"/api/tasks/{ABSENT_TASK}/schedules",
          TASK_CHANGE, json={"schedule_type": "daily", "schedule_time": "03:00"}),
    _case("PATCH", "/api/tasks/{task_id}/schedules/{schedule_id}",
          f"/api/tasks/{ABSENT_TASK}/schedules/{ABSENT}", TASK_CHANGE, json={"enabled": False}),
    _case("DELETE", "/api/tasks/{task_id}/schedules/{schedule_id}",
          f"/api/tasks/{ABSENT_TASK}/schedules/{ABSENT}", TASK_CHANGE),
)

# Routes shipped MCP tools drive. Pinned so the sidecar case cannot pass
# vacuously by every route landing in the refused branch.
MCP_TOOL_ROUTES = {
    ("POST", "/api/channel-groups"),
    ("DELETE", "/api/channel-groups/{group_id}"),
    ("DELETE", "/api/channel-groups/orphaned"),
    ("PATCH", "/api/channel-profiles/{profile_id}/channels/bulk-update"),
    ("POST", "/api/epg/sources/{source_id}/refresh"),
    ("POST", "/api/epg/channels/{channel_id}/link"),
    ("POST", "/api/stream-stats/struck-out/remove"),
    ("POST", "/api/tasks/{task_id}/run"),
    ("POST", "/api/tasks/{task_id}/cancel"),
    ("POST", "/api/tasks/{task_id}/schedules"),
    ("DELETE", "/api/tasks/{task_id}/schedules/{schedule_id}"),
}

_DEAD_CLIENT_MODULES = (
    "routers.channel_groups", "routers.profiles", "routers.epg",
    "routers.stats", "routers.stream_stats",
)


def _dead_clients():
    return tuple(
        patch(f"{module}.get_client", return_value=DeadClient())
        for module in _DEAD_CLIENT_MODULES
    )


def _case_id(case):
    return f"{case.method} {case.template}"


async def _send(case, headers=None):
    """Send through a transport that turns an unhandled handler error into a 500."""
    from main import app

    kwargs = {"headers": headers or {}}
    if case.json is not None:
        kwargs["json"] = case.json
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(case.method, case.path, **kwargs)


# ``async_client`` is requested below for its database-session override only.
@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_anonymous_is_refused(async_client, case):
    with Posture(extra=_dead_clients()):
        response = await _send(case)
    assert response.status_code == 401, response.text


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_non_admin_is_refused_with_the_thing_named(async_client, test_session, case):
    user = seed_user(test_session, "vrjwg-regular", is_admin=False)
    with Posture(extra=_dead_clients()):
        response = await _send(case, bearer(user))
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == case.refusal


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_admin_is_admitted(async_client, test_session, case):
    """Positive control: without it the 403 above could be a lockout."""
    user = seed_user(test_session, "vrjwg-admin", is_admin=True)
    with Posture(extra=_dead_clients()):
        response = await _send(case, bearer(user))
    assert response.status_code not in (401, 403), response.text


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_auth_disabled_is_unchanged(async_client, case):
    with Posture(require_auth=False, extra=_dead_clients()):
        response = await _send(case)
    assert response.status_code not in (401, 403), response.text


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_mcp_sidecar_principal(async_client, case):
    """The gate admits the MCP principal; the capability matrix still decides."""
    headers = sidecar_headers(case.method, case.path, case.json)
    with Posture(sidecar=True, extra=_dead_clients()):
        response = await _send(case, headers)
    if is_mcp_route_allowed(case.method, case.template):
        if case.template.startswith("/api/tasks/{task_id}"):
            # Past the gate, the task routes refuse the sidecar a task no
            # route it may call mirrors, an unknown one included (bead 8mijk).
            # That handler refusal names the task; the gate's would not.
            assert response.status_code == 403, response.text
            assert response.json()["detail"] == mcp_task_refusal_detail(ABSENT_TASK)
        else:
            assert response.status_code not in (401, 403), response.text
    else:
        assert response.status_code == 403, response.text
        assert "not authorized for this operation" in response.json()["detail"]


def test_the_mcp_tool_routes_are_still_in_the_capability_matrix():
    allowed = [is_mcp_route_allowed(m, p) for m, p in sorted(MCP_TOOL_ROUTES)]
    assert all(allowed)
    assert MCP_TOOL_ROUTES <= {(c.method, c.template) for c in GATED}


def test_the_cases_cover_every_route_the_audit_gated():
    from tests.test_write_route_roles_inventory import VRJWG_GATED

    cases = {(c.method, c.template) for c in GATED}
    assert cases == VRJWG_GATED

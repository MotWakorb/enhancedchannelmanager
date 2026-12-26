"""bead enhancedchannelmanager-5k016: the last install-wide writes are admin-only.

Policy of 2026-12-25: non-admins don't use ECM. Bead vrjwg gated 33 install-wide
write routes and left these sixteen open, pinned as follow-ups:

* the stream probe controls: start (all, chosen, one stream) and cancel, pause,
  resume and reset of a running probe. A probe loads every provider, and there
  is one probe at a time for the whole install;
* dismissing probe failures, which hides them from every user's list;
* recalculating the shared channel popularity scores;
* clearing ECM's cached data;
* adding and deleting notifications, which every user sees;
* marking notifications read or unread. Read state is stored once for the
  install, not per user, so one user's click clears the bell for everyone.

Each now takes the plain admin tier through ``auth.require_admin_for``, whose
non-admin refusal names the thing refused. Driven through the real ASGI app for
every principal, with ``tests/_admin_gate_harness.py``:

* anonymous, auth on      -> 401
* non-admin, auth on      -> 403 with the route's named refusal
* admin, auth on          -> admitted past the gate (any status but 401/403)
* MCP sidecar principal   -> admitted where ``auth.mcp_capabilities`` lists the
                             route, which keeps the shipped tools working;
                             refused by the middleware everywhere else
* anonymous, auth off     -> admitted (auth-disabled posture unchanged)

The role of every other mutating route is pinned in
``tests/test_write_route_roles_inventory.py``.
"""
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
from httpx import ASGITransport, AsyncClient

from auth.mcp_capabilities import is_mcp_route_allowed
from tests._admin_gate_harness import Posture, bearer, seed_user, sidecar_headers

ABSENT = 999_882


def _refusal(action):
    return f"Only an administrator can {action}. Nothing was changed. Ask an ECM administrator to do it."


PROBE_START = _refusal("probe streams")
PROBE_CONTROL = _refusal("cancel, pause, resume or reset a stream probe")
NOTIFICATION_ADD = _refusal("add notifications")
NOTIFICATION_DELETE = _refusal("delete notifications")
NOTIFICATION_READ = _refusal("mark notifications read or unread")


class _Case(SimpleNamespace):
    """One gated route: its template, a concrete request, and its refusal."""


def _case(method, template, path, refusal, *, json=None, params=None):
    return _Case(
        method=method, template=template, path=path, refusal=refusal, json=json, params=params,
    )


GATED = (
    _case("POST", "/api/stream-stats/probe/all", "/api/stream-stats/probe/all", PROBE_START,
          json={}),
    _case("POST", "/api/stream-stats/probe/bulk", "/api/stream-stats/probe/bulk", PROBE_START,
          json={"stream_ids": [ABSENT]}),
    _case("POST", "/api/stream-stats/probe/{stream_id}", f"/api/stream-stats/probe/{ABSENT}",
          PROBE_START),
    _case("POST", "/api/stream-stats/probe/cancel", "/api/stream-stats/probe/cancel",
          PROBE_CONTROL),
    _case("POST", "/api/stream-stats/probe/pause", "/api/stream-stats/probe/pause",
          PROBE_CONTROL),
    _case("POST", "/api/stream-stats/probe/resume", "/api/stream-stats/probe/resume",
          PROBE_CONTROL),
    _case("POST", "/api/stream-stats/probe/reset", "/api/stream-stats/probe/reset",
          PROBE_CONTROL),
    _case("POST", "/api/stream-stats/dismiss", "/api/stream-stats/dismiss",
          _refusal("dismiss stream probe failures"), json={"stream_ids": [ABSENT]}),
    _case("POST", "/api/stats/popularity/calculate", "/api/stats/popularity/calculate",
          _refusal("recalculate channel popularity")),
    _case("POST", "/api/cache/invalidate", "/api/cache/invalidate",
          _refusal("clear ECM's cached data")),
    _case("POST", "/api/notifications", "/api/notifications", NOTIFICATION_ADD,
          json={"message": "5k016", "send_alerts": False}),
    _case("DELETE", "/api/notifications/{notification_id}", f"/api/notifications/{ABSENT}",
          NOTIFICATION_DELETE),
    _case("DELETE", "/api/notifications", "/api/notifications", NOTIFICATION_DELETE,
          json={"notification_ids": [ABSENT]}),
    _case("DELETE", "/api/notifications/by-source", "/api/notifications/by-source",
          NOTIFICATION_DELETE, params={"source": "5k016-absent"}),
    _case("PATCH", "/api/notifications/{notification_id}", f"/api/notifications/{ABSENT}",
          NOTIFICATION_READ, params={"read": "true"}),
    _case("PATCH", "/api/notifications/mark-all-read", "/api/notifications/mark-all-read",
          NOTIFICATION_READ, json={"notification_ids": [ABSENT]}),
)

# Routes shipped MCP tools drive (cancel_probe, probe_bulk_streams,
# probe_single_stream, probe_streams, reset_probe_state, dismiss_probe_failures,
# delete_all_notifications, mark_notifications_read). Pinned so the sidecar
# case cannot pass vacuously by every route landing in the refused branch.
MCP_TOOL_ROUTES = {
    ("POST", "/api/stream-stats/probe/all"),
    ("POST", "/api/stream-stats/probe/bulk"),
    ("POST", "/api/stream-stats/probe/{stream_id}"),
    ("POST", "/api/stream-stats/probe/cancel"),
    ("POST", "/api/stream-stats/probe/reset"),
    ("POST", "/api/stream-stats/dismiss"),
    ("DELETE", "/api/notifications"),
    ("PATCH", "/api/notifications/mark-all-read"),
}


def _isolation():
    """Keep an admitted request away from a real prober and real scoring work."""
    return (
        patch("routers.stream_stats.ensure_prober", return_value=None),
        patch("popularity_calculator.calculate_popularity", return_value={"status": "stub"}),
    )


def _case_id(case):
    return f"{case.method} {case.template}"


async def _send(case, headers=None):
    """Send through a transport that turns an unhandled handler error into a 500."""
    from main import app

    kwargs = {"headers": headers or {}}
    if case.json is not None:
        kwargs["json"] = case.json
    if case.params is not None:
        kwargs["params"] = case.params
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(case.method, case.path, **kwargs)


# ``async_client`` is requested below for its database-session override only.
@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_anonymous_is_refused(async_client, case):
    with Posture(extra=_isolation()):
        response = await _send(case)
    assert response.status_code == 401, response.text


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_non_admin_is_refused_with_the_thing_named(async_client, test_session, case):
    user = seed_user(test_session, "5k016-regular", is_admin=False)
    with Posture(extra=_isolation()):
        response = await _send(case, bearer(user))
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == case.refusal


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_admin_is_admitted(async_client, test_session, case):
    """Positive control: without it the 403 above could be a lockout."""
    user = seed_user(test_session, "5k016-admin", is_admin=True)
    with Posture(extra=_isolation()):
        response = await _send(case, bearer(user))
    assert response.status_code not in (401, 403), response.text


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_auth_disabled_is_unchanged(async_client, case):
    with Posture(require_auth=False, extra=_isolation()):
        response = await _send(case)
    assert response.status_code not in (401, 403), response.text


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_mcp_sidecar_principal(async_client, case):
    """The gate admits the MCP principal; the capability matrix still decides."""
    path = case.path
    if case.params:
        path = f"{path}?{urlencode(case.params)}"
    headers = sidecar_headers(case.method, path, case.json)
    with Posture(sidecar=True, extra=_isolation()):
        response = await _send(case, headers)
    if is_mcp_route_allowed(case.method, case.template):
        assert response.status_code not in (401, 403), response.text
    else:
        assert response.status_code == 403, response.text
        assert "not authorized for this operation" in response.json()["detail"]


@pytest.mark.asyncio
async def test_an_admin_mark_read_still_marks_the_notification_read(async_client, test_session):
    """The read-state routes moved routers; the write itself is unchanged."""
    from models import Notification

    row = Notification(type="info", message="5k016 read state", read=False)
    test_session.add(row)
    test_session.commit()
    admin = seed_user(test_session, "5k016-reader", is_admin=True)

    case = _case("PATCH", "/api/notifications/{notification_id}",
                 f"/api/notifications/{row.id}", NOTIFICATION_READ, params={"read": "true"})
    with Posture(extra=_isolation()):
        response = await _send(case, bearer(admin))

    assert response.status_code == 200, response.text
    assert response.json()["read"] is True


def test_the_mcp_tool_routes_are_still_in_the_capability_matrix():
    allowed = [is_mcp_route_allowed(m, p) for m, p in sorted(MCP_TOOL_ROUTES)]
    assert all(allowed)
    assert MCP_TOOL_ROUTES <= {(c.method, c.template) for c in GATED}


def test_the_cases_cover_every_route_this_bead_gated():
    from tests.test_write_route_roles_inventory import FIVEK016_GATED

    cases = {(c.method, c.template) for c in GATED}
    assert cases == FIVEK016_GATED

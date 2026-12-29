"""bead enhancedchannelmanager-5k016: handler role checks the route gates made dead.

Beads vrjwg and 5k016 put ``auth.require_admin_for`` on every task route, on
the stream probe routes and on channel group delete. The gate refuses a
non-admin before the handler runs, so the handlers' own role checks refuse
nobody: with authentication off every caller is treated as an admin, and the
MCP principal is an admin. They were removed:

* ``routers.tasks``: the ``requested_by_non_admin`` stamping of Stream Probe
  runs, schedules and task config, and the "Admin access required" checks for
  the privileged and admin-only task ids. The MCP refusal for privileged tasks
  stays: the gate admits the principal.
* ``POST /api/stream-stats/probe/all``: skipping the pre-probe M3U refresh for
  a non-admin.
* ``DELETE /api/channel-groups/{group_id}``: the extra admin gate applied only
  with ``delete_channels=true``; the route's own gate covers every request.

The handler tests below resolve the caller as a non-admin while the route gate
admits (authentication off). A handler that still consulted the role would
refuse or stamp; one that does not behaves as for an admin. The real refusal
of a signed-in non-admin is pinned in ``test_vrjwg_install_wide_write_gates.py``
and ``test_5k016_remaining_install_wide_write_gates.py``.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth import ResolveIsAdminIfEnabled, resolve_is_admin_if_enabled
from routers import stream_stats

FLAG = "requested_by_non_admin"


def _resolve_as_non_admin(app):
    async def _non_admin() -> bool:
        return False

    app.dependency_overrides[ResolveIsAdminIfEnabled.dependency] = _non_admin
    return lambda: app.dependency_overrides.pop(ResolveIsAdminIfEnabled.dependency, None)


def _engine():
    result = MagicMock()
    result.to_dict.return_value = {"success": True}
    engine = MagicMock()
    engine.run_task = AsyncMock(return_value=result)
    engine.cancel_task = AsyncMock(return_value={"status": "cancelled"})
    return engine


def _task_write_routes():
    from route_resolution import iter_api_routes

    from main import app

    return [
        route for route in iter_api_routes(app.routes)
        if route.path.startswith("/api/tasks/") and route.methods & {"POST", "PATCH", "DELETE"}
    ]


def _calls(dependant, found=None):
    found = [] if found is None else found
    found.append(dependant.call)
    for sub in dependant.dependencies:
        _calls(sub, found)
    return found


def _is_role_resolver(call) -> bool:
    return getattr(call, "__qualname__", "") == f"{resolve_is_admin_if_enabled.__name__}.<locals>.check"


def test_no_task_write_handler_resolves_the_callers_role():
    routes = _task_write_routes()
    assert routes, "no task write routes found"
    resolving = sorted(
        f"{sorted(route.methods)} {route.path}" for route in routes
        if any(_is_role_resolver(call) for call in _calls(route.dependant))
    )
    assert not resolving, resolving


@pytest.mark.asyncio
async def test_a_stream_probe_run_is_not_stamped(async_client):
    from main import app

    engine = _engine()
    cleanup = _resolve_as_non_admin(app)
    try:
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post("/api/tasks/stream_probe/run")
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    assert engine.run_task.await_args.kwargs["parameters"] is None


@pytest.mark.asyncio
async def test_a_stream_probe_schedule_keeps_the_parameters_as_sent(async_client, test_session):
    """An admin may clear a flag stamped before bead vrjwg, by leaving it out."""
    from main import app
    from models import ScheduledTask, TaskSchedule

    test_session.add(ScheduledTask(
        task_id="stream_probe", task_name="Stream Probe", description="Probe streams",
        enabled=True, schedule_type="manual", send_alerts=False,
    ))
    test_session.commit()
    cleanup = _resolve_as_non_admin(app)
    try:
        response = await async_client.post(
            "/api/tasks/stream_probe/schedules",
            json={"schedule_type": "interval", "interval_seconds": 3600,
                  "parameters": {FLAG: False}},
        )
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    test_session.expire_all()
    stored = test_session.get(TaskSchedule, response.json()["id"]).get_parameters()
    assert stored == {FLAG: False}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "/api/tasks/m3u_refresh/run",
    "/api/tasks/m3u_refresh/cancel",
    "/api/tasks/cleanup/run",
], ids=["m3u_refresh run", "m3u_refresh cancel", "cleanup run"])
async def test_the_handler_does_not_refuse_by_role(async_client, path):
    from main import app

    engine = _engine()
    cleanup = _resolve_as_non_admin(app)
    try:
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post(path)
    finally:
        cleanup()

    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_probe_all_no_longer_withholds_the_refresh(async_client):
    from main import app

    prober = MagicMock()
    prober.refresh_m3us_before_probe = True
    prober.schedule_probe = MagicMock(return_value={"status": "started"})
    cleanup = _resolve_as_non_admin(app)
    try:
        with patch.object(stream_stats, "ensure_prober", return_value=prober), \
                patch.object(stream_stats, "task_start_alerts_enabled", return_value=False):
            response = await async_client.post("/api/stream-stats/probe/all", json={})
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    assert prober.schedule_probe.call_args.kwargs["skip_m3u_refresh"] is False
    assert response.json() == {"status": "started", "message": "Background probe started"}


def test_group_delete_carries_only_the_routes_own_gate():
    from route_resolution import iter_api_routes

    from main import app
    from tests.test_admin_gate_inventory import _walk

    route = next(
        r for r in iter_api_routes(app.routes)
        if r.path == "/api/channel-groups/{group_id}" and "DELETE" in r.methods
    )
    kinds = _walk(route.dependant)
    assert "admitted" in kinds
    assert not {kind for kind in kinds if kind.startswith("conditional_")}, kinds


@pytest.mark.asyncio
async def test_a_non_admin_still_cannot_delete_channels_through_the_group_route(async_client):
    """Positive control for the removal: the route's own gate refuses first."""
    client = MagicMock()
    client.delete_channel = AsyncMock()
    client.delete_channel_group = AsyncMock()
    auth_settings = SimpleNamespace(require_auth=True, setup_complete=True)
    non_admin = SimpleNamespace(is_admin=False)

    with patch("routers.channel_groups.get_client", return_value=client), \
            patch("auth.dependencies.get_auth_settings", return_value=auth_settings), \
            patch("auth.dependencies.get_current_user", AsyncMock(return_value=non_admin)):
        response = await async_client.delete(
            "/api/channel-groups/999883", params={"delete_channels": "true"},
        )

    assert response.status_code == 403, response.text
    assert response.json()["detail"].startswith("Only an administrator can change channel groups.")
    client.delete_channel.assert_not_awaited()
    client.delete_channel_group.assert_not_awaited()

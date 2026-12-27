"""bead enhancedchannelmanager-f88y3.10, security review: the other ways a
non-admin could make Dispatcharr re-fetch every provider playlist after the
three M3U refresh routes were gated.

A trade-off, with the refresh gate itself:

* The ``m3u_refresh`` task. ``POST /api/tasks/m3u_refresh/run``, ``PATCH
  /api/tasks/m3u_refresh`` (its ``account_ids`` and schedule) and every
  ``/api/tasks/m3u_refresh/schedules`` write were open to any signed-in user.
  They now need an admin. The MCP principal is still admitted: the shipped
  ``run_task`` tool names ``m3u_refresh`` as its example, and the principal
  already reaches ``POST /api/m3u/refresh`` through the capability matrix, so
  refusing it here would remove a capability the routes still grant. That is
  why the task is not in ``PRIVILEGED_TASK_IDS`` (which refuses the principal
  and fails closed on a missing registry).
* ``POST /api/stream-stats/probe/all`` refreshed every M3U account first when
  ``refresh_m3us_before_probe`` was on and the caller did not ask to skip it.
  f88y3.10 skipped the refresh for a non-admin.

Since beads vrjwg and 5k016 every task route and ``probe/all`` are admin-only
at the route (``auth.require_admin_for``), so a non-admin is refused before
the handler runs, and bead 5k016 removed the handlers' own role checks. A
non-admin is simulated at the seam that gate reads (``auth.dependencies``).
"""
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth import ResolveIsMcpServicePrincipalIfEnabled
from routers import stream_stats


def _refusal(action):
    return f"Only an administrator can {action}. Nothing was changed. Ask an ECM administrator to do it."


TASK_RUN = _refusal("run or cancel scheduled tasks")
TASK_CHANGE = _refusal("change scheduled tasks")


def _override(app, *, is_admin: bool, is_mcp: bool = False):
    """A non-admin is refused at the route gate; an admin (auth off) passes."""
    async def _mcp() -> bool:
        return is_mcp

    app.dependency_overrides[ResolveIsMcpServicePrincipalIfEnabled.dependency] = _mcp
    stack = ExitStack()
    if not is_admin:
        stack.enter_context(patch(
            "auth.dependencies.get_auth_settings",
            return_value=SimpleNamespace(require_auth=True, setup_complete=True),
        ))
        stack.enter_context(patch(
            "auth.dependencies.get_current_user",
            AsyncMock(return_value=SimpleNamespace(is_admin=False)),
        ))

    def _cleanup():
        stack.close()
        app.dependency_overrides.pop(ResolveIsMcpServicePrincipalIfEnabled.dependency, None)

    return _cleanup


def _engine():
    result = MagicMock()
    result.to_dict.return_value = {"success": True}
    engine = MagicMock()
    engine.run_task = AsyncMock(return_value=result)
    return engine


TASK_WRITES = [
    ("post", "/api/tasks/m3u_refresh/run", None, TASK_RUN),
    ("patch", "/api/tasks/m3u_refresh", {"config": {"account_ids": [1]}}, TASK_CHANGE),
    ("patch", "/api/tasks/m3u_refresh", {"enabled": True}, TASK_CHANGE),
    ("post", "/api/tasks/m3u_refresh/schedules",
     {"schedule_type": "interval", "interval_seconds": 60}, TASK_CHANGE),
    ("patch", "/api/tasks/m3u_refresh/schedules/999771", {"enabled": True}, TASK_CHANGE),
    ("delete", "/api/tasks/m3u_refresh/schedules/999771", None, TASK_CHANGE),
    ("post", "/api/tasks/m3u_refresh/cancel", None, TASK_RUN),
]


def _ids(case):
    return f"{case[0].upper()} {case[1]}" if isinstance(case, tuple) else str(case)


async def _send(client, method, path, body):
    if body is None:
        return await getattr(client, method)(path)
    return await getattr(client, method)(path, json=body)


# ---------------------------------------------------------------------------
# The m3u_refresh task
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("case", TASK_WRITES, ids=_ids)
async def test_non_admin_cannot_drive_the_m3u_refresh_task(async_client, case):
    from main import app

    method, path, body, refusal = case
    engine = _engine()
    registry = MagicMock()
    cleanup = _override(app, is_admin=False)
    try:
        with patch("task_engine.get_engine", return_value=engine), \
                patch("task_registry.get_registry", return_value=registry):
            response = await _send(async_client, method, path, body)
    finally:
        cleanup()

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == refusal
    engine.run_task.assert_not_called()
    engine.cancel_task.assert_not_called()
    registry.update_task_config.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("is_mcp", [False, True], ids=["admin", "mcp"])
@pytest.mark.parametrize("case", TASK_WRITES, ids=_ids)
async def test_admin_and_mcp_still_drive_the_m3u_refresh_task(async_client, case, is_mcp):
    from main import app

    method, path, body, _refusal_text = case
    cleanup = _override(app, is_admin=True, is_mcp=is_mcp)
    try:
        with patch("task_engine.get_engine", return_value=_engine()):
            response = await _send(async_client, method, path, body)
    finally:
        cleanup()

    assert response.status_code != 403, response.text


@pytest.mark.asyncio
async def test_admin_run_reaches_the_engine(async_client):
    from main import app

    engine = _engine()
    cleanup = _override(app, is_admin=True)
    try:
        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post("/api/tasks/m3u_refresh/run")
    finally:
        cleanup()

    assert response.status_code == 200, response.text
    engine.run_task.assert_called_once()


def test_m3u_refresh_is_admin_only_but_not_human_only():
    """Admin-only at the route; not privileged, so the MCP principal may run it."""
    from routers.tasks import is_privileged_task_id

    assert not is_privileged_task_id("m3u_refresh")
    assert is_privileged_task_id("cleanup")
    assert is_privileged_task_id("dbas_sync_7")


# ---------------------------------------------------------------------------
# POST /api/stream-stats/probe/all
# ---------------------------------------------------------------------------
def _prober(refresh_before_probe=True):
    prober = MagicMock()
    prober.refresh_m3us_before_probe = refresh_before_probe
    prober.schedule_probe = MagicMock(return_value={"status": "started"})
    return prober


async def _probe_all(client, app, *, is_admin, prober, body=None):
    cleanup = _override(app, is_admin=is_admin)
    try:
        with patch.object(stream_stats, "ensure_prober", return_value=prober), \
                patch.object(stream_stats, "task_start_alerts_enabled", return_value=False):
            return await client.post("/api/stream-stats/probe/all", json=body or {})
    finally:
        cleanup()


@pytest.mark.asyncio
async def test_non_admin_cannot_probe_all(async_client):
    from main import app

    prober = _prober()
    response = await _probe_all(async_client, app, is_admin=False, prober=prober)

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == _refusal("probe streams")
    prober.schedule_probe.assert_not_called()


@pytest.mark.asyncio
async def test_admin_probe_all_still_refreshes(async_client):
    from main import app

    prober = _prober()
    response = await _probe_all(async_client, app, is_admin=True, prober=prober)

    assert response.status_code == 200, response.text
    assert prober.schedule_probe.call_args.kwargs["skip_m3u_refresh"] is False
    assert response.json() == {"status": "started", "message": "Background probe started"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("refresh_setting", "body"), [
    (False, {}),
    (True, {"skip_m3u_refresh": True}),
], ids=["setting-off", "caller-skips"])
async def test_probe_all_passes_the_callers_choice_through(
    async_client, refresh_setting, body,
):
    from main import app

    prober = _prober(refresh_before_probe=refresh_setting)
    response = await _probe_all(async_client, app, is_admin=True, prober=prober, body=body)

    assert response.status_code == 200, response.text
    assert response.json() == {"status": "started", "message": "Background probe started"}
    expected_skip = body.get("skip_m3u_refresh", False)
    assert prober.schedule_probe.call_args.kwargs["skip_m3u_refresh"] is expected_skip

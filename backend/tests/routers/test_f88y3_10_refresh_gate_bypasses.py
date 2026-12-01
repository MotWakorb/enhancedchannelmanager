"""bead enhancedchannelmanager-f88y3.10, security review: the other ways a
non-admin could make Dispatcharr re-fetch every provider playlist after the
three M3U refresh routes were gated.

DEFAULTED (PO to review), with the refresh gate itself:

* The ``m3u_refresh`` task. ``POST /api/tasks/m3u_refresh/run``, ``PATCH
  /api/tasks/m3u_refresh`` (its ``account_ids`` and schedule) and every
  ``/api/tasks/m3u_refresh/schedules`` write were open to any signed-in user.
  They now need an admin. The MCP principal is still admitted: the shipped
  ``run_task`` tool names ``m3u_refresh`` as its example, and the principal
  already reaches ``POST /api/m3u/refresh`` through the capability matrix, so
  refusing it here would remove a capability the routes still grant. That is
  why the task sits in ``ADMIN_TASK_IDS`` rather than ``PRIVILEGED_TASK_IDS``
  (which also refuses the principal and fails closed on a missing registry).
* ``POST /api/stream-stats/probe/all`` refreshed every M3U account first when
  ``refresh_m3us_before_probe`` was on and the caller did not ask to skip it.
  A non-admin may still probe; the refresh is skipped for them and the
  response says so. Probing itself is not gated.

Identity is resolved through ``ResolveIsAdminIfEnabled``, overridden here the
way ``test_o8tbv_privileged_task_authz`` does it.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth import ResolveIsAdminIfEnabled, ResolveIsMcpServicePrincipalIfEnabled
from routers import stream_stats


def _override(app, *, is_admin: bool, is_mcp: bool = False):
    async def _admin() -> bool:
        return is_admin

    async def _mcp() -> bool:
        return is_mcp

    app.dependency_overrides[ResolveIsAdminIfEnabled.dependency] = _admin
    app.dependency_overrides[ResolveIsMcpServicePrincipalIfEnabled.dependency] = _mcp

    def _cleanup():
        app.dependency_overrides.pop(ResolveIsAdminIfEnabled.dependency, None)
        app.dependency_overrides.pop(ResolveIsMcpServicePrincipalIfEnabled.dependency, None)

    return _cleanup


def _engine():
    result = MagicMock()
    result.to_dict.return_value = {"success": True}
    engine = MagicMock()
    engine.run_task = AsyncMock(return_value=result)
    return engine


TASK_WRITES = [
    ("post", "/api/tasks/m3u_refresh/run", None),
    ("patch", "/api/tasks/m3u_refresh", {"config": {"account_ids": [1]}}),
    ("patch", "/api/tasks/m3u_refresh", {"enabled": True}),
    ("post", "/api/tasks/m3u_refresh/schedules",
     {"schedule_type": "interval", "interval_seconds": 60}),
    ("patch", "/api/tasks/m3u_refresh/schedules/999771", {"enabled": True}),
    ("delete", "/api/tasks/m3u_refresh/schedules/999771", None),
    ("post", "/api/tasks/m3u_refresh/cancel", None),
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

    method, path, body = case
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
    assert response.json()["detail"] == "Admin access required"
    engine.run_task.assert_not_called()
    engine.cancel_task.assert_not_called()
    registry.update_task_config.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("is_mcp", [False, True], ids=["admin", "mcp"])
@pytest.mark.parametrize("case", TASK_WRITES, ids=_ids)
async def test_admin_and_mcp_still_drive_the_m3u_refresh_task(async_client, case, is_mcp):
    from main import app

    method, path, body = case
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
    from routers.tasks import ADMIN_TASK_IDS, is_privileged_task_id, requires_admin_task_id

    assert "m3u_refresh" in ADMIN_TASK_IDS
    assert requires_admin_task_id("m3u_refresh")
    assert not is_privileged_task_id("m3u_refresh")
    # Privileged ids still need an admin through the same helper.
    assert requires_admin_task_id("cleanup")
    assert requires_admin_task_id("dbas_sync_7")
    assert not requires_admin_task_id("stream_probe")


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
async def test_non_admin_probe_all_skips_the_refresh_and_says_so(async_client):
    from main import app

    prober = _prober()
    response = await _probe_all(async_client, app, is_admin=False, prober=prober)

    assert response.status_code == 200, response.text
    assert prober.schedule_probe.call_args.kwargs["skip_m3u_refresh"] is True
    payload = response.json()
    assert payload["status"] == "started"
    assert payload["m3u_refresh_skipped"] is True
    assert "administrator access is required" in payload["message"]


@pytest.mark.asyncio
async def test_admin_probe_all_still_refreshes(async_client):
    from main import app

    prober = _prober()
    response = await _probe_all(async_client, app, is_admin=True, prober=prober)

    assert response.status_code == 200, response.text
    assert prober.schedule_probe.call_args.kwargs["skip_m3u_refresh"] is False
    assert response.json().get("m3u_refresh_skipped", False) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("refresh_setting", "body"), [
    (False, {}),
    (True, {"skip_m3u_refresh": True}),
], ids=["setting-off", "caller-skips"])
async def test_non_admin_probe_without_a_refresh_is_unchanged(
    async_client, refresh_setting, body,
):
    from main import app

    prober = _prober(refresh_before_probe=refresh_setting)
    response = await _probe_all(async_client, app, is_admin=False, prober=prober, body=body)

    assert response.status_code == 200, response.text
    assert response.json() == {"status": "started", "message": "Background probe started"}
    # The caller's own choice is passed through untouched.
    expected_skip = body.get("skip_m3u_refresh", False)
    assert prober.schedule_probe.call_args.kwargs["skip_m3u_refresh"] is expected_skip

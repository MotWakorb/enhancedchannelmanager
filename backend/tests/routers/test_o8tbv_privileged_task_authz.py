"""Privileged-task admin gate on the generic task-run endpoint (O8TBV-1).

Security review of the DBAS restore work (bead enhancedchannelmanager-o8tbv)
found that ``POST /api/tasks/{task_id}/run`` had NO admin gate — the global auth
middleware only validates the token, it does not check admin. A non-admin (or an
MCP-key holder) could therefore ``POST /api/tasks/dbas_restore/run`` with apply
parameters and drive a destructive restore, bypassing the admin-gated
``/restore-dbas`` upload endpoint. The same gap exposed ``dbas_backup``.

The fix admin-gated exactly the privileged task ids
(``routers.tasks.PRIVILEGED_TASK_IDS``) inside the run/cancel handlers. Since
bead vrjwg every task route is admin-only at the route (``auth.require_admin_for``),
and bead 5k016 removed the handlers' own role checks, which that gate made
dead. The privileged ids still refuse the MCP principal in the handler, because
the route gate admits it. These tests prove:

  * a non-admin POST to a privileged task's run/cancel -> 403, at the route,
  * an admin (or auth-disabled setup mode) POST -> allowed (reaches the engine),
  * an ordinary task is refused to a non-admin too,
  * the MCP principal is refused the privileged tasks.
"""
from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth import ResolveIsMcpServicePrincipalIfEnabled
from routers.tasks import PRIVILEGED_TASK_IDS

TASK_RUN_REFUSAL = (
    "Only an administrator can run or cancel scheduled tasks. Nothing was changed. "
    "Ask an ECM administrator to do it."
)
TASK_CHANGE_REFUSAL = (
    "Only an administrator can change scheduled tasks. Nothing was changed. "
    "Ask an ECM administrator to do it."
)


def _override_admin(app, is_admin: bool):
    """Simulate an authenticated caller of the given privilege at the route's
    admin gate. Returns a cleanup callable.

    Since bead vrjwg every task route carries ``auth.require_admin_for``, and
    bead 5k016 removed the handlers' own role checks, so a non-admin is refused
    by that gate: authentication is turned on and the signed-in user is a
    non-admin, at the seam the gate reads (``auth.dependencies``). An admin
    needs nothing: the suite's default posture has authentication off, which
    every admin gate admits, as in setup mode.
    """
    del app  # kept for the call sites' symmetry with ``_override_mcp``
    if is_admin:
        return lambda: None
    stack = ExitStack()
    stack.enter_context(patch(
        "auth.dependencies.get_auth_settings",
        return_value=SimpleNamespace(require_auth=True, setup_complete=True),
    ))
    stack.enter_context(patch(
        "auth.dependencies.get_current_user",
        AsyncMock(return_value=SimpleNamespace(is_admin=False)),
    ))
    return stack.close


def _override_mcp(app, is_mcp: bool):
    async def _resolved() -> bool:
        return is_mcp

    dependency = ResolveIsMcpServicePrincipalIfEnabled.dependency
    app.dependency_overrides[dependency] = _resolved
    return lambda: app.dependency_overrides.pop(dependency, None)


@pytest.mark.asyncio
class TestPrivilegedTaskRunGate:
    async def test_privileged_run_ids_include_cleanup_and_dbas(self):
        assert PRIVILEGED_TASK_IDS == frozenset(
            {"cleanup", "dbas_restore", "dbas_backup", "dbas_sync"}
        )

    async def test_per_target_sync_prefix_is_privileged(self):
        """7ipq2.3: sync tasks are registered per target (dbas_sync_<id>), so
        the gate matches the prefix family too — the outbound-write surface
        did not stop being privileged because the id grew a suffix."""
        from routers.tasks import is_privileged_task_id

        assert is_privileged_task_id("dbas_sync_1")
        assert is_privileged_task_id("dbas_sync_12345")
        assert is_privileged_task_id("cleanup")

    async def test_non_admin_cannot_run_cleanup_with_retention(self, async_client):
        from main import app

        cleanup = _override_admin(app, is_admin=False)
        engine = MagicMock()
        engine.run_task = AsyncMock()
        try:
            with patch("task_engine.get_engine", return_value=engine):
                response = await async_client.post(
                    "/api/tasks/cleanup/run",
                    json={"parameters": {"event_sync_review_retention_days": 30}},
                )
        finally:
            cleanup()

        assert response.status_code == 403
        engine.run_task.assert_not_awaited()

    async def test_mcp_cannot_run_cleanup_with_retention(self, async_client):
        from main import app

        cleanup_admin = _override_admin(app, is_admin=True)
        cleanup_mcp = _override_mcp(app, is_mcp=True)
        engine = MagicMock()
        engine.run_task = AsyncMock()
        try:
            with patch("task_engine.get_engine", return_value=engine):
                response = await async_client.post(
                    "/api/tasks/cleanup/run",
                    json={"parameters": {"event_sync_review_retention_days": 30}},
                )
        finally:
            cleanup_mcp()
            cleanup_admin()

        assert response.status_code == 403
        assert "MCP service principal" in response.json()["detail"]
        engine.run_task.assert_not_awaited()

    async def test_admin_can_run_cleanup_with_retention(self, async_client):
        from main import app

        cleanup = _override_admin(app, is_admin=True)
        result = MagicMock()
        result.to_dict.return_value = {"success": True}
        engine = MagicMock()
        engine.run_task = AsyncMock(return_value=result)
        try:
            with patch("task_engine.get_engine", return_value=engine):
                response = await async_client.post(
                    "/api/tasks/cleanup/run",
                    json={"parameters": {"event_sync_review_retention_days": 30}},
                )
        finally:
            cleanup()

        assert response.status_code == 200
        engine.run_task.assert_awaited_once_with(
            "cleanup",
            schedule_id=None,
            parameters={"event_sync_review_retention_days": 30},
        )

    @pytest.mark.parametrize("task_id", ["dbas_restore", "dbas_backup", "dbas_sync", "dbas_sync_7"])
    async def test_non_admin_run_privileged_task_forbidden(self, async_client, task_id):
        from main import app

        cleanup = _override_admin(app, is_admin=False)
        engine = MagicMock()
        engine.run_task = AsyncMock(return_value=MagicMock())
        try:
            with patch("task_engine.get_engine", return_value=engine):
                resp = await async_client.post(f"/api/tasks/{task_id}/run")
        finally:
            cleanup()

        assert resp.status_code == 403
        # The engine must never have been reached for a refused privileged task.
        engine.run_task.assert_not_called()

    @pytest.mark.parametrize("task_id", ["dbas_restore", "dbas_backup", "dbas_sync", "dbas_sync_7"])
    async def test_admin_run_privileged_task_allowed(self, async_client, task_id):
        from main import app

        cleanup = _override_admin(app, is_admin=True)
        mock_result = MagicMock()
        mock_result.to_dict.return_value = {"success": True}
        engine = MagicMock()
        engine.run_task = AsyncMock(return_value=mock_result)
        try:
            with patch("task_engine.get_engine", return_value=engine):
                resp = await async_client.post(f"/api/tasks/{task_id}/run")
        finally:
            cleanup()

        assert resp.status_code == 200
        engine.run_task.assert_called_once()

    async def test_non_admin_ordinary_task_is_refused_too(self, async_client):
        """Every task run is admin-only at the route since bead vrjwg."""
        from main import app

        cleanup = _override_admin(app, is_admin=False)
        engine = MagicMock()
        engine.run_task = AsyncMock()
        try:
            with patch("task_engine.get_engine", return_value=engine):
                resp = await async_client.post("/api/tasks/stream_probe/run")
        finally:
            cleanup()

        assert resp.status_code == 403
        assert resp.json()["detail"] == TASK_RUN_REFUSAL
        engine.run_task.assert_not_called()

    async def test_setup_mode_run_privileged_task_allowed(self, async_client):
        """Auth-disabled (setup) mode: the resolver yields admin=True, so the
        privileged task runs exactly as the rest of the app behaves in setup
        mode. This is the default test fixture state (no override)."""
        mock_result = MagicMock()
        mock_result.to_dict.return_value = {"success": True}
        engine = MagicMock()
        engine.run_task = AsyncMock(return_value=mock_result)
        with patch("task_engine.get_engine", return_value=engine):
            resp = await async_client.post("/api/tasks/dbas_restore/run")
        assert resp.status_code == 200
        engine.run_task.assert_called_once()


@pytest.mark.asyncio
class TestPrivilegedTaskCancelGate:
    @pytest.mark.parametrize("task_id", ["dbas_restore", "dbas_backup", "dbas_sync", "dbas_sync_7"])
    async def test_non_admin_cancel_privileged_task_forbidden(self, async_client, task_id):
        from main import app

        cleanup = _override_admin(app, is_admin=False)
        engine = MagicMock()
        engine.cancel_task = AsyncMock(return_value={"status": "cancelled"})
        try:
            with patch("task_engine.get_engine", return_value=engine):
                resp = await async_client.post(f"/api/tasks/{task_id}/cancel")
        finally:
            cleanup()

        assert resp.status_code == 403
        engine.cancel_task.assert_not_called()

    async def test_admin_cancel_privileged_task_allowed(self, async_client):
        from main import app

        cleanup = _override_admin(app, is_admin=True)
        engine = MagicMock()
        engine.cancel_task = AsyncMock(return_value={"status": "cancelled"})
        try:
            with patch("task_engine.get_engine", return_value=engine):
                resp = await async_client.post("/api/tasks/dbas_restore/cancel")
        finally:
            cleanup()

        assert resp.status_code == 200
        engine.cancel_task.assert_called_once()

    async def test_non_admin_cancel_ordinary_task_is_refused_too(self, async_client):
        from main import app

        cleanup = _override_admin(app, is_admin=False)
        engine = MagicMock()
        engine.cancel_task = AsyncMock(return_value={"status": "cancelled"})
        try:
            with patch("task_engine.get_engine", return_value=engine):
                resp = await async_client.post("/api/tasks/stream_probe/cancel")
        finally:
            cleanup()

        assert resp.status_code == 403
        assert resp.json()["detail"] == TASK_RUN_REFUSAL
        engine.cancel_task.assert_not_called()


@pytest.mark.asyncio
class TestPrivilegedTaskScheduleGate:
    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            (
                "patch",
                "/api/tasks/cleanup",
                {"config": {"event_sync_review_retention_days": 30}},
            ),
            (
                "post",
                "/api/tasks/cleanup/schedules",
                {
                    "schedule_type": "daily",
                    "schedule_time": "06:00",
                    "parameters": {"event_sync_review_retention_days": 30},
                },
            ),
            (
                "patch",
                "/api/tasks/cleanup/schedules/1",
                {
                    "enabled": True,
                    "parameters": {"event_sync_review_retention_days": 30},
                },
            ),
        ],
    )
    async def test_non_admin_cannot_configure_cleanup_retention(
        self, async_client, method, path, body
    ):
        from main import app

        cleanup = _override_admin(app, is_admin=False)
        try:
            response = await getattr(async_client, method)(path, json=body)
        finally:
            cleanup()

        assert response.status_code == 403

    async def test_mcp_cannot_create_cleanup_retention_schedule(self, async_client):
        from main import app

        cleanup_admin = _override_admin(app, is_admin=True)
        cleanup_mcp = _override_mcp(app, is_mcp=True)
        try:
            response = await async_client.post(
                "/api/tasks/cleanup/schedules",
                json={
                    "schedule_type": "daily",
                    "schedule_time": "06:00",
                    "parameters": {"event_sync_review_retention_days": 30},
                },
            )
        finally:
            cleanup_mcp()
            cleanup_admin()

        assert response.status_code == 403
        assert "MCP service principal" in response.json()["detail"]

    async def test_admin_can_persist_cleanup_retention_schedule(
        self, async_client, test_session
    ):
        from main import app
        from models import ScheduledTask, TaskSchedule
        from tasks.cleanup import CleanupTask

        test_session.add(ScheduledTask(
            task_id="cleanup",
            task_name="Database Cleanup",
            description="Clean persisted application data",
            enabled=True,
            schedule_type="manual",
        ))
        test_session.commit()
        cleanup = _override_admin(app, is_admin=True)
        registry = MagicMock()
        registry.get_task_class.return_value = CleanupTask
        try:
            with patch("task_registry.get_registry", return_value=registry):
                response = await async_client.post(
                    "/api/tasks/cleanup/schedules",
                    json={
                        "schedule_type": "daily",
                        "schedule_time": "06:00",
                        "parameters": {"event_sync_review_retention_days": 30},
                    },
                )
        finally:
            cleanup()

        assert response.status_code == 200
        test_session.expire_all()
        schedule = test_session.query(TaskSchedule).filter(
            TaskSchedule.task_id == "cleanup"
        ).one()
        assert schedule.get_parameters() == {
            "event_sync_review_retention_days": 30
        }

    async def test_non_admin_cannot_enable_privileged_parent(self, async_client):
        from main import app

        cleanup = _override_admin(app, is_admin=False)
        registry = MagicMock()
        try:
            with patch("task_registry.get_registry", return_value=registry):
                response = await async_client.patch(
                    "/api/tasks/dbas_sync_7", json={"enabled": True}
                )
        finally:
            cleanup()

        assert response.status_code == 403
        registry.update_task_config.assert_not_called()

    async def test_non_admin_cannot_create_privileged_schedule(self, async_client):
        from main import app

        cleanup = _override_admin(app, is_admin=False)
        try:
            response = await async_client.post(
                "/api/tasks/dbas_sync_7/schedules",
                json={
                    "schedule_type": "daily",
                    "schedule_time": "06:00",
                    "parameters": {"confirm_apply": True},
                },
            )
        finally:
            cleanup()

        assert response.status_code == 403

    async def test_non_admin_cannot_update_privileged_schedule(self, async_client):
        from main import app

        cleanup = _override_admin(app, is_admin=False)
        try:
            response = await async_client.patch(
                "/api/tasks/dbas_sync_7/schedules/1",
                json={"enabled": True, "parameters": {"confirm_apply": True}},
            )
        finally:
            cleanup()

        assert response.status_code == 403

    async def test_non_admin_ordinary_schedule_write_is_refused_too(
        self, async_client, test_session
    ):
        from main import app
        from models import ScheduledTask, TaskSchedule

        test_session.add(ScheduledTask(
            task_id="stream_probe",
            task_name="Stream Probe",
            description="Probe streams",
            enabled=True,
            schedule_type="manual",
        ))
        test_session.commit()
        cleanup = _override_admin(app, is_admin=False)
        try:
            response = await async_client.post(
                "/api/tasks/stream_probe/schedules",
                json={"schedule_type": "daily", "schedule_time": "06:00"},
            )
        finally:
            cleanup()

        assert response.status_code == 403
        assert response.json()["detail"] == TASK_CHANGE_REFUSAL
        test_session.expire_all()
        assert test_session.query(TaskSchedule).filter(
            TaskSchedule.task_id == "stream_probe"
        ).count() == 0

    async def test_auth_disabled_privileged_schedule_write_is_allowed(
        self, async_client, test_session
    ):
        from export_models import SyncTarget
        from models import ScheduledTask
        from tasks.dbas_sync import make_sync_task_class

        test_session.add(ScheduledTask(
            task_id="dbas_sync_7",
            task_name="Cross-Instance Sync",
            description="Sync",
            enabled=True,
            schedule_type="manual",
        ))
        test_session.add(SyncTarget(
            id=7,
            name="Replica",
            base_url="https://replica.example.com",
            credentials="{}",
            enabled=True,
            credential_version=3,
            insecure=False,
        ))
        test_session.commit()
        registry = MagicMock()
        registry.get_task_class.return_value = make_sync_task_class(7, "Replica")

        with patch("task_registry.get_registry", return_value=registry):
            response = await async_client.post(
                "/api/tasks/dbas_sync_7/schedules",
                json={
                    "schedule_type": "daily",
                    "schedule_time": "06:00",
                    "parameters": {"confirm_apply": True},
                },
            )

        assert response.status_code == 200
        assert response.json()["parameters"]["cloud_credential_version"] == 3

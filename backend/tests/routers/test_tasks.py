"""
Unit tests for task/cron/schedule endpoints.

Tests: 16 task endpoints covering task listing, get, update, run, cancel,
       history, engine status, parameter schemas, cron presets/validation,
       and schedule CRUD.
Mocks: task_registry, task_engine, cron_parser, schedule_calculator,
       get_session() (via conftest) for ScheduledTask/TaskSchedule models.

NOTE: Routes /api/tasks/engine/status, /api/tasks/history/all, and
/api/tasks/parameter-schemas are shadowed by /api/tasks/{task_id} in the
monolith (they're defined after the parameterized route).
"""
import pytest
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from models import ChannelPipelineRule, ScheduledTask, TaskSchedule
from export_models import SyncTarget


def _create_scheduled_task(session, task_id="stream_probe", **overrides):
    """Insert a ScheduledTask record for testing."""
    defaults = {
        "task_id": task_id,
        "task_name": "Stream Probe",
        "description": "Probe stream health",
        "enabled": True,
        "schedule_type": "manual",
    }
    defaults.update(overrides)
    record = ScheduledTask(**defaults)
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


def _create_task_schedule(session, task_id="stream_probe", **overrides):
    """Insert a TaskSchedule record for testing."""
    defaults = {
        "task_id": task_id,
        "enabled": True,
        "schedule_type": "daily",
        "schedule_time": "03:00",
        "timezone": "UTC",
    }
    defaults.update(overrides)
    record = TaskSchedule(**defaults)
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


def _create_pipeline_rule(session, name: str, priority: int = 0):
    rule = ChannelPipelineRule(
        name=name,
        enabled=True,
        priority=priority,
        conditions='[{"type": "always"}]',
        actions='[{"type": "skip"}]',
    )
    session.add(rule)
    session.commit()
    session.refresh(rule)
    return rule


def _create_sync_target(session, target_id=7, credential_version=1):
    record = SyncTarget(
        id=target_id,
        name="Living Room B",
        base_url="https://living-room.example.com",
        credentials="{}",
        enabled=True,
        credential_version=credential_version,
        insecure=False,
    )
    session.add(record)
    session.commit()
    return record


class TestListTasks:
    """Tests for GET /api/tasks."""

    @pytest.mark.asyncio
    async def test_returns_tasks(self, async_client, test_session):
        """Returns all registered tasks with schedules."""
        _create_scheduled_task(test_session, task_id="stream_probe")

        mock_registry = MagicMock()
        mock_registry.get_all_task_statuses.return_value = [
            {"task_id": "stream_probe", "status": "idle", "task_name": "Stream Probe"},
        ]

        mock_describe = MagicMock(return_value="Every day at 03:00 UTC")

        with patch("task_registry.get_registry", return_value=mock_registry), \
             patch("schedule_calculator.describe_schedule", mock_describe):
            response = await async_client.get("/api/tasks")

        assert response.status_code == 200
        data = response.json()
        assert len(data["tasks"]) == 1
        assert data["tasks"][0]["task_id"] == "stream_probe"

    @pytest.mark.asyncio
    async def test_next_run_sourced_from_schedules_not_stale_instance(self, async_client, test_session):
        """Next Run comes from the child schedule rows, not the registry's stale
        in-memory value (issue #468 / bd-a80u2). The registry reports next_run=None
        (the bug condition) but an enabled schedule has a real next_run_at."""
        _create_scheduled_task(test_session, task_id="stream_probe")
        nr = datetime(2026, 6, 3, 8, 0, 0)
        _create_task_schedule(test_session, task_id="stream_probe", enabled=True, next_run_at=nr)

        mock_registry = MagicMock()
        mock_registry.get_all_task_statuses.return_value = [
            {"task_id": "stream_probe", "status": "idle", "task_name": "Stream Probe", "next_run": None},
        ]

        with patch("task_registry.get_registry", return_value=mock_registry), \
             patch("schedule_calculator.describe_schedule", MagicMock(return_value="Daily")):
            response = await async_client.get("/api/tasks")

        assert response.status_code == 200
        assert response.json()["tasks"][0]["next_run"] == nr.isoformat() + "Z"

    @pytest.mark.asyncio
    async def test_next_run_ignores_disabled_schedule(self, async_client, test_session):
        """A disabled schedule's next_run_at must NOT surface as the Next Run."""
        _create_scheduled_task(test_session, task_id="stream_probe")
        _create_task_schedule(
            test_session, task_id="stream_probe", enabled=False,
            next_run_at=datetime(2026, 6, 3, 8, 0, 0),
        )

        mock_registry = MagicMock()
        mock_registry.get_all_task_statuses.return_value = [
            {"task_id": "stream_probe", "status": "idle", "task_name": "Stream Probe", "next_run": None},
        ]

        with patch("task_registry.get_registry", return_value=mock_registry), \
             patch("schedule_calculator.describe_schedule", MagicMock(return_value="Daily")):
            response = await async_client.get("/api/tasks")

        assert response.status_code == 200
        assert response.json()["tasks"][0]["next_run"] is None

    @pytest.mark.asyncio
    async def test_channel_pipeline_schedule_reports_stale_exact_selection(
        self, async_client, test_session
    ):
        _create_scheduled_task(test_session, task_id="auto_creation")
        _create_task_schedule(
            test_session,
            task_id="auto_creation",
            parameters='{"rule_ids": [7]}',
        )
        registry = MagicMock()
        registry.get_all_task_statuses.return_value = [{
            "task_id": "auto_creation", "status": "idle", "task_name": "Channel Pipeline",
        }]
        error = ValueError("Selected rule 7 is disabled")

        with patch("task_registry.get_registry", return_value=registry), patch(
            "schedule_calculator.describe_schedule", return_value="Daily"
        ), patch(
            "routers.tasks._schedule_parameter_error", return_value=str(error)
        ):
            response = await async_client.get("/api/tasks")

        assert response.status_code == 200
        schedule = response.json()["tasks"][0]["schedules"][0]
        assert schedule["selection_error"] == "Selected rule 7 is disabled"


class TestGetTask:
    """Tests for GET /api/tasks/{task_id}."""

    @pytest.mark.asyncio
    async def test_returns_task(self, async_client, test_session):
        """Returns status for a specific task."""
        _create_scheduled_task(test_session, task_id="stream_probe")

        mock_registry = MagicMock()
        mock_registry.get_task_status.return_value = {
            "task_id": "stream_probe", "status": "idle",
        }

        mock_describe = MagicMock(return_value="Daily at 03:00 UTC")

        with patch("task_registry.get_registry", return_value=mock_registry), \
             patch("schedule_calculator.describe_schedule", mock_describe):
            response = await async_client.get("/api/tasks/stream_probe")

        assert response.status_code == 200
        assert response.json()["task_id"] == "stream_probe"

    @pytest.mark.asyncio
    async def test_next_run_sourced_from_schedules(self, async_client, test_session):
        """GET /api/tasks/{id} reports Next Run from the child schedule rows, not
        the registry's stale in-memory value (issue #468 / bd-a80u2)."""
        _create_scheduled_task(test_session, task_id="stream_probe")
        nr = datetime(2026, 6, 3, 8, 0, 0)
        _create_task_schedule(test_session, task_id="stream_probe", enabled=True, next_run_at=nr)

        mock_registry = MagicMock()
        mock_registry.get_task_status.return_value = {
            "task_id": "stream_probe", "status": "idle", "next_run": None,
        }

        with patch("task_registry.get_registry", return_value=mock_registry), \
             patch("schedule_calculator.describe_schedule", MagicMock(return_value="Daily")):
            response = await async_client.get("/api/tasks/stream_probe")

        assert response.status_code == 200
        assert response.json()["next_run"] == nr.isoformat() + "Z"

    @pytest.mark.asyncio
    async def test_returns_404_for_unknown(self, async_client):
        """Returns 404 for unknown task."""
        mock_registry = MagicMock()
        mock_registry.get_task_status.return_value = None

        with patch("task_registry.get_registry", return_value=mock_registry):
            response = await async_client.get("/api/tasks/nonexistent")

        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", [-1, 3651, 1.5, True, "30"])
    async def test_rejects_invalid_event_sync_review_retention(
        self, async_client, value
    ):
        mock_registry = MagicMock()
        with patch("task_registry.get_registry", return_value=mock_registry):
            response = await async_client.patch("/api/tasks/cleanup", json={
                "config": {"event_sync_review_retention_days": value},
            })

        assert response.status_code == 422
        assert "event_sync_review_retention_days" in response.json()["detail"]
        mock_registry.update_task_config.assert_not_called()


class TestUpdateTask:
    """Tests for PATCH /api/tasks/{task_id}."""

    @pytest.mark.asyncio
    async def test_updates_task(self, async_client):
        """Updates task configuration and returns the registry result verbatim."""
        mock_registry = MagicMock()
        mock_registry.update_task_config.return_value = {
            "task_id": "stream_probe", "enabled": False,
        }

        with patch("task_registry.get_registry", return_value=mock_registry):
            response = await async_client.patch("/api/tasks/stream_probe", json={
                "enabled": False,
            })

        assert response.status_code == 200
        data = response.json()
        assert data["task_id"] == "stream_probe"
        assert data["enabled"] is False
        mock_registry.update_task_config.assert_called_once()

    @pytest.mark.asyncio
    async def test_returns_404_for_unknown(self, async_client):
        """Returns 404 when task not found."""
        mock_registry = MagicMock()
        mock_registry.update_task_config.return_value = None

        with patch("task_registry.get_registry", return_value=mock_registry):
            response = await async_client.patch("/api/tasks/nonexistent", json={
                "enabled": False,
            })

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_returns_422_for_invalid_task_config(self, async_client):
        def refuse(**_kwargs):
            # Raised from backend code, as a task's validate_task_config
            # does: a ValueError raised inside a dependency (MagicMock's own
            # side_effect included) stores the safe mapping instead (f88y3.18).
            raise ValueError("title_pattern must be a non-empty string")

        mock_registry = MagicMock()
        mock_registry.update_task_config.side_effect = refuse

        with patch("task_registry.get_registry", return_value=mock_registry):
            response = await async_client.patch("/api/tasks/epg_event_probe", json={
                "enabled": True,
                "config": {
                    "title_pattern": None,
                    "allow_reorder_after_probe": True,
                },
            })

        assert response.status_code == 422
        assert response.json()["detail"] == "title_pattern must be a non-empty string"


class TestRunTask:
    """Tests for POST /api/tasks/{task_id}/run."""

    @pytest.mark.asyncio
    async def test_runs_task(self, async_client):
        """Manually triggers a task execution."""
        mock_result = MagicMock()
        mock_result.to_dict.return_value = {
            "task_id": "stream_probe", "status": "completed",
            "success": True, "message": "Done",
        }

        mock_engine = MagicMock()
        mock_engine.run_task = AsyncMock(return_value=mock_result)

        with patch("task_engine.get_engine", return_value=mock_engine):
            response = await async_client.post("/api/tasks/stream_probe/run")

        assert response.status_code == 200
        mock_engine.run_task.assert_called_once_with("stream_probe", schedule_id=None, parameters=None)

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("false", id="string"),
            pytest.param(1, id="number"),
            pytest.param(None, id="null"),
            pytest.param([], id="array"),
            pytest.param({}, id="object"),
        ],
    )
    @pytest.mark.asyncio
    async def test_stream_probe_run_rejects_non_boolean_reorder_option(
        self, async_client, value
    ):
        mock_engine = MagicMock()
        mock_engine.run_task = AsyncMock()

        with patch("task_engine.get_engine", return_value=mock_engine):
            response = await async_client.post(
                "/api/tasks/stream_probe/run",
                json={"parameters": {"allow_reorder_after_probe": value}},
            )

        assert response.status_code == 422
        assert response.json()["detail"] == (
            "allow_reorder_after_probe must be a boolean"
        )
        mock_engine.run_task.assert_not_awaited()

    @pytest.mark.parametrize("value", [True, False])
    @pytest.mark.asyncio
    async def test_stream_probe_run_accepts_boolean_reorder_option(
        self, async_client, value
    ):
        mock_result = MagicMock()
        mock_result.to_dict.return_value = {"success": True}
        mock_engine = MagicMock()
        mock_engine.run_task = AsyncMock(return_value=mock_result)

        with patch("task_engine.get_engine", return_value=mock_engine):
            response = await async_client.post(
                "/api/tasks/stream_probe/run",
                json={"parameters": {"allow_reorder_after_probe": value}},
            )

        assert response.status_code == 200
        mock_engine.run_task.assert_awaited_once_with(
            "stream_probe",
            schedule_id=None,
            parameters={"allow_reorder_after_probe": value},
        )

    @pytest.mark.asyncio
    async def test_returns_404_for_unknown(self, async_client):
        """Returns 404 when task not found."""
        mock_engine = MagicMock()
        mock_engine.run_task = AsyncMock(return_value=None)

        with patch("task_engine.get_engine", return_value=mock_engine):
            response = await async_client.post("/api/tasks/nonexistent/run")

        assert response.status_code == 404


class TestCancelTask:
    """Tests for POST /api/tasks/{task_id}/cancel."""

    @pytest.mark.asyncio
    async def test_cancels_task(self, async_client):
        """Cancels a running task and returns the engine result verbatim."""
        mock_engine = MagicMock()
        mock_engine.cancel_task = AsyncMock(return_value={"status": "cancelled"})

        with patch("task_engine.get_engine", return_value=mock_engine):
            response = await async_client.post("/api/tasks/stream_probe/cancel")

        assert response.status_code == 200
        assert response.json() == {"status": "cancelled"}
        mock_engine.cancel_task.assert_called_once_with("stream_probe")

    @pytest.mark.asyncio
    async def test_returns_404_when_not_found(self, async_client):
        """Returns 404 when task not found."""
        mock_engine = MagicMock()
        mock_engine.cancel_task = AsyncMock(return_value={
            "status": "not_found", "message": "Task not found",
        })

        with patch("task_engine.get_engine", return_value=mock_engine):
            response = await async_client.post("/api/tasks/nonexistent/cancel")

        assert response.status_code == 404


class TestGetTaskHistory:
    """Tests for GET /api/tasks/{task_id}/history."""

    @pytest.mark.asyncio
    async def test_returns_history(self, async_client):
        """Returns execution history for a task."""
        mock_engine = MagicMock()
        mock_engine.get_task_history.return_value = [
            {"task_id": "stream_probe", "status": "completed"},
        ]

        with patch("task_engine.get_engine", return_value=mock_engine):
            response = await async_client.get("/api/tasks/stream_probe/history")

        assert response.status_code == 200
        data = response.json()
        assert len(data["history"]) == 1


class TestEngineStatus:
    """Tests for GET /api/tasks/engine/status."""

    @pytest.mark.asyncio
    async def test_returns_status(self, async_client):
        """Returns task engine status."""
        mock_engine = MagicMock()
        mock_engine.get_status.return_value = {"running": True, "tasks": 5}

        with patch("task_engine.get_engine", return_value=mock_engine):
            response = await async_client.get("/api/tasks/engine/status")

        assert response.status_code == 200
        assert response.json()["running"] is True


class TestAllTaskHistory:
    """Tests for GET /api/tasks/history/all."""

    @pytest.mark.asyncio
    async def test_returns_all_history(self, async_client):
        """Returns execution history for all tasks."""
        mock_engine = MagicMock()
        mock_engine.get_task_history.return_value = [
            {"task_id": "stream_probe", "status": "completed"},
            {"task_id": "epg_refresh", "status": "completed"},
        ]

        with patch("task_engine.get_engine", return_value=mock_engine):
            response = await async_client.get("/api/tasks/history/all")

        assert response.status_code == 200
        data = response.json()
        assert len(data["history"]) == 2


class TestGetParameterSchema:
    """Tests for GET /api/tasks/{task_id}/parameter-schema."""

    @pytest.mark.asyncio
    async def test_returns_schema(self, async_client):
        """Returns parameter schema for a known task type."""
        response = await async_client.get("/api/tasks/stream_probe/parameter-schema")

        assert response.status_code == 200
        data = response.json()
        assert data["task_id"] == "stream_probe"
        assert len(data["parameters"]) > 0

    @pytest.mark.asyncio
    async def test_stream_probe_schema_allows_reorder_by_default(self, async_client):
        response = await async_client.get("/api/tasks/stream_probe/parameter-schema")

        assert response.status_code == 200
        parameters = {
            parameter["name"]: parameter for parameter in response.json()["parameters"]
        }
        assert parameters["allow_reorder_after_probe"] == {
            "name": "allow_reorder_after_probe",
            "type": "boolean",
            "label": "Allow stream reordering",
            "description": (
                "Allow this schedule to apply the global auto-reorder setting "
                "after probing"
            ),
            "default": True,
        }

    @pytest.mark.asyncio
    async def test_returns_empty_for_unknown(self, async_client):
        """Returns empty schema for unknown task type."""
        response = await async_client.get("/api/tasks/unknown_task/parameter-schema")

        assert response.status_code == 200
        data = response.json()
        assert data["parameters"] == []

    @pytest.mark.asyncio
    async def test_sync_schedule_schema_requires_visible_apply_confirmation(
        self, async_client
    ):
        from tasks.dbas_sync import make_sync_task_class

        task_class = make_sync_task_class(7, "Living Room B")
        registry = MagicMock()
        registry.get_task_class.return_value = task_class

        with patch("task_registry.get_registry", return_value=registry):
            response = await async_client.get(
                "/api/tasks/dbas_sync_7/parameter-schema"
            )

        assert response.status_code == 200
        assert response.json()["parameters"] == [
            {
                "name": "confirm_apply",
                "type": "boolean",
                "label": "Apply changes on every scheduled run",
                "description": (
                    "Required. Each scheduled run writes source changes to the "
                    "managed replica; manual Sync now remains a preview."
                ),
                "default": False,
                "required": True,
            }
        ]


class TestGetRunParameterSchema:
    """Ad-hoc run parameters are discoverable (bead ``enhancedchannelmanager-sdpzy``).

    ``POST /api/tasks/dbas_backup/run`` is the only way to produce an encrypted,
    credential-bearing artifact, and it honours ``passphrase`` /
    ``include_credentials`` / ``acknowledge_unrecoverable`` inside the
    ``parameters`` object. The schema endpoint used to answer "No configurable
    parameters", so the only discoverable way to call it was the one that
    silently produces a PLAIN artifact.

    These parameters live under a separate ``run_parameters`` key and NOT under
    ``parameters``: ``parameters`` is what ``ScheduleEditor`` renders and
    persists into ``task_schedules.parameters``, and a passphrase must never be
    written to a schedule (``tasks.dbas_backup`` — "there is nowhere safe to keep
    a passphrase at rest for an unattended run").
    """

    @pytest.mark.asyncio
    async def test_lists_the_run_parameters_the_task_honours(self, async_client):
        import tasks  # noqa: F401 — triggers @register_task side effects

        response = await async_client.get("/api/tasks/dbas_backup/parameter-schema")

        assert response.status_code == 200
        data = response.json()
        assert data["task_id"] == "dbas_backup"
        assert [p["name"] for p in data["run_parameters"]] == [
            "passphrase",
            "include_credentials",
            "acknowledge_unrecoverable",
        ]

    @pytest.mark.asyncio
    async def test_each_run_parameter_carries_usable_metadata(self, async_client):
        import tasks  # noqa: F401 — triggers @register_task side effects

        response = await async_client.get("/api/tasks/dbas_backup/parameter-schema")

        params = {p["name"]: p for p in response.json()["run_parameters"]}
        assert params["passphrase"]["type"] == "string"
        assert params["passphrase"]["default"] is None
        assert params["include_credentials"]["type"] == "boolean"
        assert params["include_credentials"]["default"] is False
        assert params["acknowledge_unrecoverable"]["type"] == "boolean"
        assert params["acknowledge_unrecoverable"]["default"] is False
        for param in params.values():
            assert param["required"] is False
            assert param["label"]
            assert param["description"]

    @pytest.mark.asyncio
    async def test_no_longer_claims_the_task_has_no_parameters(self, async_client):
        import tasks  # noqa: F401 — triggers @register_task side effects

        response = await async_client.get("/api/tasks/dbas_backup/parameter-schema")

        assert response.json()["description"] != "No configurable parameters"

    @pytest.mark.asyncio
    async def test_run_parameters_are_not_schedule_configurable(self, async_client):
        """The security-critical half: a passphrase must never reach a schedule."""
        import tasks  # noqa: F401 — triggers @register_task side effects

        response = await async_client.get("/api/tasks/dbas_backup/parameter-schema")

        assert response.json()["parameters"] == []

    @pytest.mark.asyncio
    async def test_a_task_with_no_parameters_is_unchanged(self, async_client):
        """A task that declares neither kind still gets the generic response."""
        import tasks  # noqa: F401 — triggers @register_task side effects

        response = await async_client.get(
            "/api/tasks/journal_noise_purge/parameter-schema"
        )

        assert response.status_code == 200
        data = response.json()
        assert data["description"] == "No configurable parameters"
        assert data["parameters"] == []
        assert "run_parameters" not in data


class TestGetAllParameterSchemas:
    """Tests for GET /api/tasks/parameter-schemas.

    NOTE: Route ordering was fixed during extraction to routers/tasks.py.
    Non-parameterized routes are now defined before /{task_id}, so
    /api/tasks/parameter-schemas is no longer shadowed.
    """

    @pytest.mark.asyncio
    async def test_returns_all_schemas(self, async_client):
        """Returns all parameter schemas."""
        response = await async_client.get("/api/tasks/parameter-schemas")

        assert response.status_code == 200
        data = response.json()
        assert "schemas" in data
        assert "stream_probe" in data["schemas"]


class TestCronPresets:
    """Tests for GET /api/cron/presets."""

    @pytest.mark.asyncio
    async def test_returns_presets(self, async_client):
        """Returns cron presets."""
        mock_presets = [
            {"name": "Every hour", "expression": "0 * * * *"},
        ]

        with patch("cron_parser.get_preset_list", return_value=mock_presets):
            response = await async_client.get("/api/cron/presets")

        assert response.status_code == 200
        data = response.json()
        assert len(data["presets"]) == 1


class TestCronValidate:
    """Tests for POST /api/cron/validate."""

    @pytest.mark.asyncio
    async def test_validates_valid_expression(self, async_client):
        """Validates a valid cron expression."""
        with patch("cron_parser.validate_cron_expression", return_value=(True, None)), \
             patch("cron_parser.describe_cron_expression", return_value="Every hour"), \
             patch("cron_parser.get_next_n_run_times", return_value=[
                 datetime(2024, 6, 15, 13, 0, 0),
             ]):
            response = await async_client.post("/api/cron/validate", json={
                "expression": "0 * * * *",
            })

        assert response.status_code == 200
        data = response.json()
        assert data["valid"] is True
        assert data["description"] == "Every hour"

    @pytest.mark.asyncio
    async def test_rejects_invalid_expression(self, async_client):
        """Rejects an invalid cron expression."""
        with patch("cron_parser.validate_cron_expression", return_value=(False, "Bad format")):
            response = await async_client.post("/api/cron/validate", json={
                "expression": "invalid",
            })

        assert response.status_code == 200
        data = response.json()
        assert data["valid"] is False
        assert data["error"] == "Bad format"


class TestListTaskSchedules:
    """Tests for GET /api/tasks/{task_id}/schedules."""

    @pytest.mark.asyncio
    async def test_returns_schedules(self, async_client, test_session):
        """Returns schedules for a task."""
        _create_scheduled_task(test_session, task_id="stream_probe")
        _create_task_schedule(test_session, task_id="stream_probe", name="Morning Probe")

        mock_describe = MagicMock(return_value="Daily at 03:00 UTC")

        with patch("schedule_calculator.describe_schedule", mock_describe), \
             patch("routers.tasks.get_client", return_value=None):
            response = await async_client.get("/api/tasks/stream_probe/schedules")

        assert response.status_code == 200
        data = response.json()
        assert len(data["schedules"]) == 1

    @pytest.mark.asyncio
    async def test_returns_404_for_unknown_task(self, async_client):
        """Returns 404 when task not found."""
        response = await async_client.get("/api/tasks/nonexistent/schedules")

        assert response.status_code == 404


class TestCreateTaskSchedule:
    """Tests for POST /api/tasks/{task_id}/schedules."""

    @pytest.mark.asyncio
    async def test_creates_schedule(self, async_client, test_session):
        """Creates a new schedule for a task."""
        _create_scheduled_task(test_session, task_id="stream_probe")

        mock_describe = MagicMock(return_value="Daily at 06:00 UTC")
        mock_calc = MagicMock(return_value=datetime(2024, 6, 16, 6, 0, 0))

        with patch("schedule_calculator.describe_schedule", mock_describe), \
             patch("schedule_calculator.calculate_next_run", mock_calc):
            response = await async_client.post("/api/tasks/stream_probe/schedules", json={
                "schedule_type": "daily",
                "schedule_time": "06:00",
            })

        assert response.status_code == 200
        data = response.json()
        assert data["schedule_type"] == "daily"
        assert data["schedule_time"] == "06:00"

    @pytest.mark.asyncio
    async def test_channel_pipeline_persists_exact_selected_rule_ids(
        self, async_client, test_session
    ):
        _create_scheduled_task(test_session, task_id="auto_creation")
        later = _create_pipeline_rule(test_session, "Later", priority=20)
        first = _create_pipeline_rule(test_session, "First", priority=10)

        response = await async_client.post(
            "/api/tasks/auto_creation/schedules",
            json={
                "name": "Chosen rules",
                "schedule_type": "daily",
                "schedule_time": "06:00",
                "parameters": {"rule_ids": [later.id, first.id]},
            },
        )

        assert response.status_code == 200, response.text
        assert response.json()["parameters"] == {"rule_ids": [later.id, first.id]}
        persisted = test_session.get(TaskSchedule, response.json()["id"])
        assert persisted.get_parameters() == {"rule_ids": [later.id, first.id]}

    @pytest.mark.asyncio
    async def test_channel_pipeline_persists_explicit_broad_scope(self, async_client, test_session):
        _create_scheduled_task(test_session, task_id="auto_creation")
        response = await async_client.post(
            "/api/tasks/auto_creation/schedules",
            json={
                "schedule_type": "daily",
                "schedule_time": "06:00",
                "parameters": {"run_all_rules": True},
            },
        )
        assert response.status_code == 200, response.text
        persisted = test_session.get(TaskSchedule, response.json()["id"])
        assert persisted.get_parameters() == {"run_all_rules": True}

    @pytest.mark.asyncio
    async def test_channel_pipeline_rejects_empty_selection(self, async_client, test_session):
        _create_scheduled_task(test_session, task_id="auto_creation")

        response = await async_client.post(
            "/api/tasks/auto_creation/schedules",
            json={
                "schedule_type": "daily",
                "schedule_time": "06:00",
                "parameters": {"rule_ids": []},
            },
        )

        assert response.status_code == 422
        assert test_session.query(TaskSchedule).filter_by(task_id="auto_creation").count() == 0

    @pytest.mark.asyncio
    async def test_persists_stream_probe_reorder_choice_as_json(
        self, async_client, test_session
    ):
        _create_scheduled_task(test_session, task_id="stream_probe")

        response = await async_client.post(
            "/api/tasks/stream_probe/schedules",
            json={
                "schedule_type": "daily",
                "schedule_time": "06:00",
                "parameters": {
                    "channel_groups": [7],
                    "allow_reorder_after_probe": False,
                },
            },
        )

        assert response.status_code == 200
        assert response.json()["parameters"] == {
            "channel_groups": [7],
            "allow_reorder_after_probe": False,
        }
        persisted = test_session.query(TaskSchedule).filter_by(
            id=response.json()["id"]
        ).one()
        assert persisted.get_parameters() == {
            "channel_groups": [7],
            "allow_reorder_after_probe": False,
        }

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("false", id="string"),
            pytest.param(1, id="number"),
            pytest.param(None, id="null"),
            pytest.param([], id="array"),
            pytest.param({}, id="object"),
        ],
    )
    @pytest.mark.asyncio
    async def test_rejects_non_boolean_stream_probe_reorder_option(
        self, async_client, test_session, value
    ):
        _create_scheduled_task(test_session, task_id="stream_probe")

        response = await async_client.post(
            "/api/tasks/stream_probe/schedules",
            json={
                "schedule_type": "daily",
                "schedule_time": "06:00",
                "parameters": {"allow_reorder_after_probe": value},
            },
        )

        assert response.status_code == 422
        assert response.json()["detail"] == (
            "allow_reorder_after_probe must be a boolean"
        )

    @pytest.mark.parametrize("lookup_result", [None, RuntimeError("registry unavailable")])
    @pytest.mark.asyncio
    async def test_rejects_malformed_reorder_when_registry_class_is_unavailable(
        self, async_client, test_session, lookup_result
    ):
        _create_scheduled_task(test_session, task_id="stream_probe")
        registry = MagicMock()
        if isinstance(lookup_result, Exception):
            registry.get_task_class.side_effect = lookup_result
        else:
            registry.get_task_class.return_value = lookup_result

        with patch("task_registry.get_registry", return_value=registry):
            response = await async_client.post(
                "/api/tasks/stream_probe/schedules",
                json={
                    "schedule_type": "daily",
                    "schedule_time": "06:00",
                    "parameters": {"allow_reorder_after_probe": "false"},
                },
            )

        assert response.status_code == 422
        assert response.json()["detail"] == (
            "allow_reorder_after_probe must be a boolean"
        )
        assert test_session.query(TaskSchedule).filter_by(task_id="stream_probe").count() == 0

    @pytest.mark.asyncio
    async def test_returns_404_for_unknown_task(self, async_client):
        """Returns 404 when task not found."""
        response = await async_client.post("/api/tasks/nonexistent/schedules", json={
            "schedule_type": "daily",
            "schedule_time": "06:00",
        })

        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.parametrize("parameters", [None, {}, {"confirm_apply": False}])
    async def test_sync_schedule_requires_explicit_apply(
        self, async_client, test_session, parameters
    ):
        from tasks.dbas_sync import make_sync_task_class

        _create_scheduled_task(test_session, task_id="dbas_sync_7")
        registry = MagicMock()
        registry.get_task_class.return_value = make_sync_task_class(7, "Living Room B")
        payload = {
            "schedule_type": "daily",
            "schedule_time": "06:00",
        }
        if parameters is not None:
            payload["parameters"] = parameters

        with patch("task_registry.get_registry", return_value=registry):
            response = await async_client.post(
                "/api/tasks/dbas_sync_7/schedules", json=payload
            )

        assert response.status_code == 422
        assert "confirm_apply=true" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_sync_schedule_persists_explicit_apply(
        self, async_client, test_session
    ):
        from tasks.dbas_sync import make_sync_task_class

        _create_scheduled_task(test_session, task_id="dbas_sync_7")
        _create_sync_target(test_session, credential_version=4)
        registry = MagicMock()
        registry.get_task_class.return_value = make_sync_task_class(7, "Living Room B")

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
        assert response.json()["parameters"] == {
            "confirm_apply": True,
            "cloud_credential_version": 4,
        }

    @pytest.mark.asyncio
    async def test_sync_schedule_replaces_client_forged_credential_version(
        self, async_client, test_session
    ):
        from tasks.dbas_sync import make_sync_task_class

        _create_scheduled_task(test_session, task_id="dbas_sync_7")
        _create_sync_target(test_session, credential_version=6)
        registry = MagicMock()
        registry.get_task_class.return_value = make_sync_task_class(7, "Living Room B")

        with patch("task_registry.get_registry", return_value=registry):
            response = await async_client.post(
                "/api/tasks/dbas_sync_7/schedules",
                json={
                    "schedule_type": "daily",
                    "schedule_time": "06:00",
                    "parameters": {
                        "confirm_apply": True,
                        "cloud_credential_version": 999,
                    },
                },
            )

        assert response.status_code == 200
        assert response.json()["parameters"]["cloud_credential_version"] == 6

    @pytest.mark.asyncio
    @pytest.mark.parametrize("lookup_result", [None, RuntimeError("registry unavailable")])
    async def test_privileged_schedule_fails_closed_when_task_class_unavailable(
        self, async_client, test_session, lookup_result
    ):
        _create_scheduled_task(test_session, task_id="dbas_sync_7")
        registry = MagicMock()
        if isinstance(lookup_result, Exception):
            registry.get_task_class.side_effect = lookup_result
        else:
            registry.get_task_class.return_value = lookup_result

        with patch("task_registry.get_registry", return_value=registry):
            response = await async_client.post(
                "/api/tasks/dbas_sync_7/schedules",
                json={
                    "schedule_type": "daily",
                    "schedule_time": "06:00",
                    "parameters": {"confirm_apply": True},
                },
            )

        assert response.status_code == 503
        assert "cannot validate privileged task schedule" in response.json()["detail"].lower()


class TestUpdateTaskSchedule:
    """Tests for PATCH /api/tasks/{task_id}/schedules/{schedule_id}."""

    @pytest.mark.asyncio
    async def test_updates_schedule(self, async_client, test_session):
        """Updates a task schedule."""
        _create_scheduled_task(test_session, task_id="stream_probe")
        schedule = _create_task_schedule(test_session, task_id="stream_probe")

        mock_describe = MagicMock(return_value="Daily at 09:00 UTC")
        mock_calc = MagicMock(return_value=datetime(2024, 6, 16, 9, 0, 0))

        with patch("schedule_calculator.describe_schedule", mock_describe), \
             patch("schedule_calculator.calculate_next_run", mock_calc):
            response = await async_client.patch(
                f"/api/tasks/stream_probe/schedules/{schedule.id}",
                json={"schedule_time": "09:00"},
            )

        assert response.status_code == 200
        data = response.json()
        assert data["schedule_time"] == "09:00"

    @pytest.mark.asyncio
    async def test_channel_pipeline_edit_revalidates_and_preserves_previous_scope_on_failure(
        self, async_client, test_session
    ):
        _create_scheduled_task(test_session, task_id="auto_creation")
        rule = _create_pipeline_rule(test_session, "Current")
        schedule = _create_task_schedule(test_session, task_id="auto_creation")
        schedule.set_parameters({"rule_ids": [rule.id]})
        test_session.commit()

        response = await async_client.patch(
            f"/api/tasks/auto_creation/schedules/{schedule.id}",
            json={"parameters": {"rule_ids": [rule.id, rule.id]}},
        )

        assert response.status_code == 422
        test_session.refresh(schedule)
        assert schedule.get_parameters() == {"rule_ids": [rule.id]}

    @pytest.mark.asyncio
    async def test_channel_pipeline_stale_schedule_can_disable_but_not_reenable(
        self, async_client, test_session
    ):
        _create_scheduled_task(test_session, task_id="auto_creation")
        rule = _create_pipeline_rule(test_session, "Removed")
        schedule = _create_task_schedule(test_session, task_id="auto_creation")
        schedule.set_parameters({"rule_ids": [rule.id]})
        test_session.delete(rule)
        test_session.commit()

        disabled = await async_client.patch(
            f"/api/tasks/auto_creation/schedules/{schedule.id}",
            json={"enabled": False, "parameters": {"rule_ids": [rule.id]}},
        )
        blocked_enable = await async_client.patch(
            f"/api/tasks/auto_creation/schedules/{schedule.id}",
            json={"enabled": True},
        )

        assert disabled.status_code == 200
        assert disabled.json()["enabled"] is False
        assert disabled.json()["parameters"] == {"rule_ids": [rule.id]}
        assert blocked_enable.status_code == 422
        test_session.refresh(schedule)
        assert schedule.enabled is False

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("false", id="string"),
            pytest.param(1, id="number"),
            pytest.param(None, id="null"),
            pytest.param([], id="array"),
            pytest.param({}, id="object"),
        ],
    )
    @pytest.mark.asyncio
    async def test_rejects_non_boolean_stream_probe_reorder_option(
        self, async_client, test_session, value
    ):
        _create_scheduled_task(test_session, task_id="stream_probe")
        schedule = _create_task_schedule(test_session, task_id="stream_probe")

        response = await async_client.patch(
            f"/api/tasks/stream_probe/schedules/{schedule.id}",
            json={"parameters": {"allow_reorder_after_probe": value}},
        )

        assert response.status_code == 422
        assert response.json()["detail"] == (
            "allow_reorder_after_probe must be a boolean"
        )

    @pytest.mark.parametrize("lookup_result", [None, RuntimeError("registry unavailable")])
    @pytest.mark.asyncio
    async def test_rejects_malformed_reorder_update_when_registry_class_is_unavailable(
        self, async_client, test_session, lookup_result
    ):
        _create_scheduled_task(test_session, task_id="stream_probe")
        schedule = _create_task_schedule(test_session, task_id="stream_probe")
        schedule.set_parameters({"allow_reorder_after_probe": False})
        test_session.commit()
        registry = MagicMock()
        if isinstance(lookup_result, Exception):
            registry.get_task_class.side_effect = lookup_result
        else:
            registry.get_task_class.return_value = lookup_result

        with patch("task_registry.get_registry", return_value=registry):
            response = await async_client.patch(
                f"/api/tasks/stream_probe/schedules/{schedule.id}",
                json={"parameters": {"allow_reorder_after_probe": "false"}},
            )

        assert response.status_code == 422
        assert response.json()["detail"] == (
            "allow_reorder_after_probe must be a boolean"
        )
        test_session.refresh(schedule)
        assert schedule.get_parameters()["allow_reorder_after_probe"] is False

    @pytest.mark.parametrize("value", [True, False])
    @pytest.mark.asyncio
    async def test_accepts_boolean_stream_probe_reorder_option(
        self, async_client, test_session, value
    ):
        _create_scheduled_task(test_session, task_id="stream_probe")
        schedule = _create_task_schedule(test_session, task_id="stream_probe")

        response = await async_client.patch(
            f"/api/tasks/stream_probe/schedules/{schedule.id}",
            json={"parameters": {"allow_reorder_after_probe": value}},
        )

        assert response.status_code == 200
        assert response.json()["parameters"]["allow_reorder_after_probe"] is value

    @pytest.mark.asyncio
    async def test_returns_404_for_unknown(self, async_client, test_session):
        """Returns 404 when schedule not found."""
        _create_scheduled_task(test_session, task_id="stream_probe")

        response = await async_client.patch(
            "/api/tasks/stream_probe/schedules/999",
            json={"schedule_time": "09:00"},
        )

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_legacy_sync_schedule_cannot_remain_implicit_preview(
        self, async_client, test_session
    ):
        from tasks.dbas_sync import make_sync_task_class

        _create_scheduled_task(test_session, task_id="dbas_sync_7")
        schedule = _create_task_schedule(test_session, task_id="dbas_sync_7")
        registry = MagicMock()
        registry.get_task_class.return_value = make_sync_task_class(7, "Living Room B")

        with patch("task_registry.get_registry", return_value=registry):
            response = await async_client.patch(
                f"/api/tasks/dbas_sync_7/schedules/{schedule.id}",
                json={"schedule_time": "09:00"},
            )

        assert response.status_code == 422
        assert "confirm_apply=true" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_sync_schedule_reauthorization_refreshes_credential_version(
        self, async_client, test_session
    ):
        from tasks.dbas_sync import make_sync_task_class

        _create_scheduled_task(test_session, task_id="dbas_sync_7")
        _create_sync_target(test_session, credential_version=8)
        schedule = _create_task_schedule(
            test_session,
            task_id="dbas_sync_7",
            parameters='{"confirm_apply": true, "cloud_credential_version": 2}',
        )
        registry = MagicMock()
        registry.get_task_class.return_value = make_sync_task_class(7, "Living Room B")

        with patch("task_registry.get_registry", return_value=registry):
            response = await async_client.patch(
                f"/api/tasks/dbas_sync_7/schedules/{schedule.id}",
                json={
                    "parameters": {
                        "confirm_apply": True,
                        "cloud_credential_version": 2,
                    },
                },
            )

        assert response.status_code == 200
        assert response.json()["parameters"]["cloud_credential_version"] == 8


class TestDeleteTaskSchedule:
    """Tests for DELETE /api/tasks/{task_id}/schedules/{schedule_id}."""

    @pytest.mark.asyncio
    async def test_deletes_schedule(self, async_client, test_session):
        """Deletes a task schedule."""
        _create_scheduled_task(test_session, task_id="stream_probe")
        schedule = _create_task_schedule(test_session, task_id="stream_probe")

        response = await async_client.delete(
            f"/api/tasks/stream_probe/schedules/{schedule.id}",
        )

        assert response.status_code == 200
        assert response.json()["status"] == "deleted"

        # Verify deleted from DB
        remaining = test_session.query(TaskSchedule).filter_by(id=schedule.id).first()
        assert remaining is None

    @pytest.mark.asyncio
    async def test_returns_404_for_unknown(self, async_client, test_session):
        """Returns 404 when schedule not found."""
        _create_scheduled_task(test_session, task_id="stream_probe")

        response = await async_client.delete("/api/tasks/stream_probe/schedules/999")

        assert response.status_code == 404


class TestTaskScheduleIntervalPositiveValidator:
    """bd-lbkck: Pydantic + handler defense against task_schedules interval/0.

    DBA spike's verbatim conclusion on the bd-p5b8i scheduling subsystem
    regression: "interval/0 as a valid state is always a bug." The
    ``TaskScheduleCreate`` / ``TaskScheduleUpdate`` ``model_validator``
    rejects ``schedule_type='interval'`` with NULL/<=0 ``interval_seconds``
    at the API surface (HTTP 422). The PATCH handler in
    ``update_task_schedule`` adds a cross-check against the loaded row to
    catch the half-PATCH case (interval_seconds=0 alone with no
    schedule_type in the body, against an existing interval row).

    Alembic migration 0012 is the DB-layer defense for fresh installs and
    DBAS backup-restore; these tests lock the API-layer defense for every
    deployment shape including long-running installs where the
    smart-bootstrap fast-path stamps past the migration.
    """

    @pytest.mark.asyncio
    async def test_create_rejects_interval_zero_with_422(self, async_client, test_session):
        """POST with schedule_type=interval + interval_seconds=0 → 422."""
        _create_scheduled_task(test_session, task_id="cleanup")

        response = await async_client.post("/api/tasks/cleanup/schedules", json={
            "schedule_type": "interval",
            "interval_seconds": 0,
        })

        assert response.status_code == 422, (
            f"expected 422 for interval/0 POST, got {response.status_code}: "
            f"{response.json()!r}"
        )
        # Pydantic surfaces the error message in the detail array.
        detail = response.json().get("detail", [])
        assert any(
            "interval_seconds must be > 0" in str(err.get("msg", ""))
            for err in detail
        ), f"422 detail missing expected message: {detail!r}"

    @pytest.mark.asyncio
    async def test_create_rejects_interval_null_with_422(self, async_client, test_session):
        """POST with schedule_type=interval + no interval_seconds → 422."""
        _create_scheduled_task(test_session, task_id="cleanup")

        # NULL interval_seconds is the other half of the placeholder bug.
        response = await async_client.post("/api/tasks/cleanup/schedules", json={
            "schedule_type": "interval",
        })

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_create_rejects_interval_negative_with_422(self, async_client, test_session):
        """POST with schedule_type=interval + interval_seconds=-1 → 422."""
        _create_scheduled_task(test_session, task_id="cleanup")

        response = await async_client.post("/api/tasks/cleanup/schedules", json={
            "schedule_type": "interval",
            "interval_seconds": -1,
        })

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_create_allows_daily_with_null_interval(self, async_client, test_session):
        """POST with schedule_type=daily + NULL interval_seconds MUST succeed.

        The validator must scope its check to interval schedules — daily,
        weekly, biweekly, and monthly schedules legitimately leave
        ``interval_seconds`` as NULL.
        """
        _create_scheduled_task(test_session, task_id="cleanup")

        mock_describe = MagicMock(return_value="Daily at 02:00 UTC")
        mock_calc = MagicMock(return_value=datetime(2026, 5, 16, 2, 0, 0))

        with patch("schedule_calculator.describe_schedule", mock_describe), \
             patch("schedule_calculator.calculate_next_run", mock_calc):
            response = await async_client.post("/api/tasks/cleanup/schedules", json={
                "schedule_type": "daily",
                "schedule_time": "02:00",
            })

        assert response.status_code == 200, (
            f"expected 200 for daily/NULL POST (legitimate shape), got "
            f"{response.status_code}: {response.json()!r}"
        )

    @pytest.mark.asyncio
    async def test_create_allows_interval_positive(self, async_client, test_session):
        """POST with schedule_type=interval + interval_seconds=3600 succeeds."""
        _create_scheduled_task(test_session, task_id="cleanup")

        mock_describe = MagicMock(return_value="Every 1 hour")
        mock_calc = MagicMock(return_value=datetime(2026, 5, 16, 1, 0, 0))

        with patch("schedule_calculator.describe_schedule", mock_describe), \
             patch("schedule_calculator.calculate_next_run", mock_calc):
            response = await async_client.post("/api/tasks/cleanup/schedules", json={
                "schedule_type": "interval",
                "interval_seconds": 3600,
            })

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_update_rejects_interval_type_change_without_seconds(
        self, async_client, test_session
    ):
        """PATCH changing schedule_type=interval without interval_seconds → 422.

        The ``model_validator`` on ``TaskScheduleUpdate`` rejects the
        explicit-type-change-to-interval case at request validation time
        because the body shape alone is unambiguous: setting
        ``schedule_type='interval'`` without ``interval_seconds`` would
        leave the row with NULL interval_seconds = bug.
        """
        _create_scheduled_task(test_session, task_id="cleanup")
        schedule = _create_task_schedule(
            test_session, task_id="cleanup", schedule_type="daily"
        )

        response = await async_client.patch(
            f"/api/tasks/cleanup/schedules/{schedule.id}",
            json={"schedule_type": "interval"},
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_update_rejects_interval_type_with_zero_seconds(
        self, async_client, test_session
    ):
        """PATCH with schedule_type=interval + interval_seconds=0 → 422."""
        _create_scheduled_task(test_session, task_id="cleanup")
        schedule = _create_task_schedule(
            test_session, task_id="cleanup", schedule_type="daily"
        )

        response = await async_client.patch(
            f"/api/tasks/cleanup/schedules/{schedule.id}",
            json={"schedule_type": "interval", "interval_seconds": 0},
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_update_rejects_zero_seconds_against_existing_interval_row(
        self, async_client, test_session
    ):
        """PATCH interval_seconds=0 alone onto existing interval row → 422.

        This case is NOT catchable at the ``model_validator`` layer because
        the body shape is ambiguous (``interval_seconds=0`` alone could be
        legal if the existing row is daily — the value would be ignored).
        The cross-check in the PATCH handler resolves the ambiguity by
        inspecting the loaded row's schedule_type after applying the
        patch.
        """
        _create_scheduled_task(test_session, task_id="cleanup")
        # Existing row is already an interval schedule.
        schedule = _create_task_schedule(
            test_session,
            task_id="cleanup",
            schedule_type="interval",
            interval_seconds=3600,
            schedule_time=None,
        )

        # Operator patches interval_seconds=0 alone — should be rejected
        # because the resulting row would be interval/0 = the bug.
        response = await async_client.patch(
            f"/api/tasks/cleanup/schedules/{schedule.id}",
            json={"interval_seconds": 0},
        )

        assert response.status_code == 422, (
            f"expected 422 for interval_seconds=0 PATCH onto existing "
            f"interval row, got {response.status_code}: {response.json()!r}"
        )
        # The error message should match the same shape the validator uses
        # so operators see consistent diagnostics regardless of which
        # layer caught the bug.
        body = response.json()
        # FastAPI HTTPException(detail=str) surfaces as {"detail": str}.
        assert "interval_seconds must be > 0" in str(body.get("detail", "")), (
            f"422 detail missing expected message: {body!r}"
        )

    @pytest.mark.asyncio
    async def test_update_allows_zero_seconds_against_existing_daily_row(
        self, async_client, test_session
    ):
        """PATCH interval_seconds=0 onto existing daily row succeeds.

        The cross-check in the PATCH handler must only reject when the
        resulting row would be ``schedule_type='interval'`` AND
        ``interval_seconds`` invalid. A daily row with stray
        interval_seconds=0 is harmless — it's ignored by the calculator.
        Rejecting it would be over-strict and break existing operator
        workflows.
        """
        _create_scheduled_task(test_session, task_id="cleanup")
        schedule = _create_task_schedule(
            test_session,
            task_id="cleanup",
            schedule_type="daily",
            schedule_time="02:00",
        )

        mock_describe = MagicMock(return_value="Daily at 02:00 UTC")
        mock_calc = MagicMock(return_value=datetime(2026, 5, 16, 2, 0, 0))

        # interval_seconds=0 is meaningless on a daily row but should not
        # be rejected — the constraint scopes the check to interval type.
        with patch("schedule_calculator.describe_schedule", mock_describe), \
             patch("schedule_calculator.calculate_next_run", mock_calc):
            response = await async_client.patch(
                f"/api/tasks/cleanup/schedules/{schedule.id}",
                json={"interval_seconds": 0},
            )

        assert response.status_code == 200, (
            f"expected 200 for interval_seconds=0 PATCH onto daily row "
            f"(harmless), got {response.status_code}: {response.json()!r}"
        )

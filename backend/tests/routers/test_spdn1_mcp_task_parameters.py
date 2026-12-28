"""bead enhancedchannelmanager-spdn1 (decision 8mijk (b)): MCP may run
``popularity_calculation`` and ``stats_v2_rollup`` with their stored
configuration, and passes every task only the parameters decided for it.

THE CHANGE
----------

Bead 8mijk refused the MCP sidecar both tasks, because their direct route is
off its allow-list (``popularity_calculation``) or no route makes their change
(``stats_v2_rollup``). Both are now allowed to run, cancel and schedule. But a
task's run and schedule parameters overlay its stored configuration for that
run, and some of these prune data: ``stats_v2_rollup``'s ``raw_retention_days``
prunes raw session telemetry past any age; ``max_days_per_run`` (0 or 1 during
a catch-up) lets the prune delete days that were never rolled up; and
``prune_batch_size`` 0 or below never leaves the prune loop.

THE RULE
--------

``auth.mcp_capabilities.MCP_STORED_CONFIG_TASKS`` names the tasks the sidecar
may use although no route it may call makes the same change; it may pass them
no parameters. ``MCP_TASK_PARAMETERS`` holds, for every task the sidecar may
use, the parameters it may pass; an empty set means none. A task with no entry
is refused, so allowing a task needs a parameter decision too. A run or a new
schedule from the sidecar carrying any other parameter is refused whole with a
403 that names those parameters, before any work, in every auth posture.
Running a stored schedule by ``schedule_id`` stays allowed: a human wrote those
parameters. Human callers are unaffected.

HOW THIS IS TESTED
------------------

Through the real ASGI app with the real auth middleware, a real projected
sidecar credential and a signed claim, and real JWTs for a real admin row. The
task engine is replaced with a recorder; schedule writes go to the test
database.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth.mcp_capabilities import (
    MCP_ALLOWED_ROUTES,
    MCP_STORED_CONFIG_TASKS,
    MCP_TASK_PARAMETERS,
    MCP_TASK_ROUTES,
    mcp_task_refusal_detail,
)
from auth.mcp_service import (
    MCP_CLAIM_HEADER,
    ensure_mcp_service_credentials,
    issue_test_claim,
)
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import ScheduledTask, TaskSchedule, User


PUBLIC_KEY = "synthetic-inbound-client-key-spdn1-tasks"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}

STORED_CONFIG = ["popularity_calculation", "stats_v2_rollup"]

# The decision, pinned per task the sidecar may use: the parameters it may pass.
EXPECTED_PARAMETERS = {
    "m3u_refresh": {"account_ids", "skip_inactive"},
    "m3u_change_monitor": {"account_ids", "skip_inactive"},
    "epg_refresh": {"source_ids"},
    "dummy_epg_refresh": set(),
    "stream_probe": {
        "channel_groups", "auto_sync_groups", "allow_reorder_after_probe",
        "timeout", "max_concurrent",
    },
    "failed_stream_reprobe": {"timeout", "max_concurrent"},
    "epg_event_probe": {"title_pattern", "allow_reorder_after_probe"},
    "black_screen_scan": {"sample_duration", "max_concurrent", "auto_sync_groups", "channel_groups"},
    "playback_probe": {"top_channels", "sample_minutes", "playback_retest_days", "run_budget_minutes"},
    "struck_stream_cleanup": set(),
    "popularity_calculation": set(),
    "stats_v2_rollup": set(),
}

# Every parameter of the two tasks, each of which MCP must not pass.
DAMAGING_PARAMETERS = {
    "popularity_calculation": {"period_days": 1, "evaluate_rules": True, "rules_dry_run": False},
    "stats_v2_rollup": {"raw_retention_days": 0, "max_days_per_run": 0, "prune_batch_size": 0},
}


def _registered_task_ids() -> set[str]:
    """The task classes' ids, without the per-target sync tasks other tests register."""
    import tasks  # noqa: F401 - registers every task class
    from routers.tasks import PRIVILEGED_TASK_ID_PREFIXES
    from task_registry import get_registry

    return {
        task_id
        for task_id in get_registry().list_task_ids()
        if not task_id.startswith(PRIVILEGED_TASK_ID_PREFIXES)
    }


def _usable_by_route_or_decision(task_id: str) -> bool:
    """Whether the sidecar may use the task, before the parameter decision."""
    from routers.tasks import is_privileged_task_id

    if is_privileged_task_id(task_id):
        return False
    if task_id in MCP_STORED_CONFIG_TASKS:
        return True
    routes = MCP_TASK_ROUTES.get(task_id)
    return routes is not None and all(route in MCP_ALLOWED_ROUTES for route in routes)


@pytest.fixture
def sidecar(tmp_path):
    """Project real sidecar credentials and pin the posture at every read site."""
    projection = tmp_path / "mcp-service.json"
    credentials = ensure_mcp_service_credentials(projection)
    state = {"settings": AuthSettings(**POSTURES["auth-enabled"])}
    runtime = SimpleNamespace(mcp_api_key=PUBLIC_KEY)

    def _current():
        return state["settings"]

    with (
        patch("main.get_auth_settings", side_effect=_current),
        patch("auth.dependencies.get_auth_settings", side_effect=_current),
        patch("main.get_settings", return_value=runtime),
        patch("auth.dependencies.get_settings", return_value=runtime),
        patch("main.MCP_SERVICE_FILE", projection),
        patch("auth.dependencies.MCP_SERVICE_FILE", projection),
    ):
        yield SimpleNamespace(
            credentials=credentials,
            set_posture=lambda name: state.__setitem__(
                "settings", AuthSettings(**POSTURES[name])
            ),
        )


@pytest.fixture
def engine():
    """Record every call into the task engine."""
    result = MagicMock()
    result.to_dict.return_value = {"success": True}
    recorder = MagicMock()
    recorder.run_task = AsyncMock(return_value=result)
    recorder.cancel_task = AsyncMock(return_value={"status": "cancelled"})
    with patch("task_engine.get_engine", return_value=recorder):
        yield recorder


@pytest.fixture
def stored_config_tasks(test_session):
    """The two tasks' rows, which a schedule create needs."""
    for task_id in STORED_CONFIG:
        test_session.add(ScheduledTask(
            task_id=task_id, task_name=task_id, description=task_id,
            enabled=True, schedule_type="manual", send_alerts=False,
        ))
    test_session.commit()


async def _as_sidecar(async_client, credentials, method, path, body):
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return await async_client.request(
        method,
        path,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credentials.backend_key}",
            MCP_CLAIM_HEADER: issue_test_claim(credentials, method, path, body),
        },
    )


def _admin_token(test_session) -> str:
    user = User(
        username=f"admin-{uuid.uuid4().hex[:8]}",
        is_admin=True,
        is_active=True,
        auth_provider="local",
    )
    test_session.add(user)
    test_session.commit()
    return create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)


def _schedule_body(parameters=None) -> dict:
    body = {"schedule_type": "interval", "interval_seconds": 86400}
    if parameters is not None:
        body["parameters"] = parameters
    return body


class TestEveryTaskMCPMayUseHasAParameterDecision:

    def test_the_stored_config_tasks_are_the_two_decided(self):
        assert set(MCP_STORED_CONFIG_TASKS) == set(STORED_CONFIG)

    def test_every_task_mcp_may_use_has_a_parameter_decision(self):
        """Fails when a task is allowed by route or by decision with no entry in
        MCP_TASK_PARAMETERS (the server then refuses it, so the allowance is lost)."""
        usable = {t for t in _registered_task_ids() if _usable_by_route_or_decision(t)}
        assert usable == set(MCP_TASK_PARAMETERS)

    def test_the_parameter_decisions_are_pinned(self):
        assert {t: set(p) for t, p in MCP_TASK_PARAMETERS.items()} == EXPECTED_PARAMETERS

    @pytest.mark.parametrize("task_id", STORED_CONFIG)
    def test_a_stored_config_task_takes_no_parameters(self, task_id):
        assert MCP_TASK_PARAMETERS[task_id] == frozenset()

    @pytest.mark.parametrize("task_id", sorted(EXPECTED_PARAMETERS))
    def test_each_allowed_parameter_is_one_the_task_reads(self, task_id):
        from task_registry import get_registry

        _registered_task_ids()
        config = get_registry().get_task_class(task_id)().get_config()
        assert MCP_TASK_PARAMETERS[task_id] <= set(config)

    @pytest.mark.parametrize("task_id", sorted(DAMAGING_PARAMETERS))
    def test_the_instrument_names_every_parameter_of_the_two_tasks(self, task_id):
        """The damaging set is each task's whole configuration, so no parameter
        of either is left out of the refusal tests below."""
        from task_registry import get_registry

        _registered_task_ids()
        config = get_registry().get_task_class(task_id)().get_config()
        assert set(DAMAGING_PARAMETERS[task_id]) == set(config)

    @pytest.mark.parametrize("task_id", STORED_CONFIG)
    def test_the_stored_config_task_is_allowed(self, task_id):
        assert mcp_task_refusal_detail(task_id) is None

    def test_a_task_allowed_by_route_without_a_parameter_decision_is_refused(self):
        trimmed = {t: p for t, p in MCP_TASK_PARAMETERS.items() if t != "m3u_refresh"}
        with patch("auth.mcp_capabilities.MCP_TASK_PARAMETERS", trimmed):
            detail = mcp_task_refusal_detail("m3u_refresh")
        assert detail is not None and "m3u_refresh" in detail and "parameters" in detail

    def test_allowing_a_route_back_without_a_parameter_decision_still_refuses(self):
        widened = MCP_ALLOWED_ROUTES | {("POST", "/api/m3u/digest/test")}
        with patch("auth.mcp_capabilities.MCP_ALLOWED_ROUTES", widened):
            detail = mcp_task_refusal_detail("m3u_digest")
        assert detail is not None and "parameters" in detail

    def test_a_stored_config_task_without_a_parameter_decision_is_refused(self):
        trimmed = {t: p for t, p in MCP_TASK_PARAMETERS.items() if t != "stats_v2_rollup"}
        with patch("auth.mcp_capabilities.MCP_TASK_PARAMETERS", trimmed):
            detail = mcp_task_refusal_detail("stats_v2_rollup")
        assert detail is not None and "stats_v2_rollup" in detail


@pytest.mark.asyncio
class TestTheSidecarRunsTheTwoTasksWithStoredConfig:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    @pytest.mark.parametrize("task_id", STORED_CONFIG)
    async def test_a_run_without_parameters_reaches_the_engine(
        self, async_client, sidecar, engine, task_id, posture
    ):
        sidecar.set_posture(posture)
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", f"/api/tasks/{task_id}/run", {},
        )
        assert response.status_code == 200, response.text
        engine.run_task.assert_awaited_once()
        assert engine.run_task.await_args.args[0] == task_id
        assert engine.run_task.await_args.kwargs["parameters"] is None

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    @pytest.mark.parametrize("task_id", STORED_CONFIG)
    async def test_a_run_with_parameters_is_refused(
        self, async_client, sidecar, engine, task_id, posture
    ):
        sidecar.set_posture(posture)
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", f"/api/tasks/{task_id}/run",
            {"parameters": DAMAGING_PARAMETERS[task_id]},
        )
        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        assert "MCP service principal" in detail and task_id in detail
        assert "stored configuration" in detail
        for name in DAMAGING_PARAMETERS[task_id]:
            assert name in detail
        engine.run_task.assert_not_called()

    @pytest.mark.parametrize("name", sorted(DAMAGING_PARAMETERS["stats_v2_rollup"]))
    async def test_each_rollup_parameter_alone_is_refused(self, async_client, sidecar, engine, name):
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", "/api/tasks/stats_v2_rollup/run",
            {"parameters": {name: DAMAGING_PARAMETERS["stats_v2_rollup"][name]}},
        )
        assert response.status_code == 403, response.text
        assert name in response.json()["detail"]
        engine.run_task.assert_not_called()

    async def test_a_stored_schedule_may_be_run(self, async_client, sidecar, engine):
        """A schedule's parameters were written by a human: stored configuration."""
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", "/api/tasks/stats_v2_rollup/run",
            {"schedule_id": 5},
        )
        assert response.status_code == 200, response.text
        assert engine.run_task.await_args.kwargs["schedule_id"] == 5

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    @pytest.mark.parametrize("task_id", STORED_CONFIG)
    async def test_cancel_reaches_the_engine(self, async_client, sidecar, engine, task_id, posture):
        sidecar.set_posture(posture)
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", f"/api/tasks/{task_id}/cancel", {},
        )
        assert response.status_code == 200, response.text
        engine.cancel_task.assert_awaited_once_with(task_id)


@pytest.mark.asyncio
class TestTheSidecarSchedulesTheTwoTasksWithStoredConfig:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    @pytest.mark.parametrize("task_id", STORED_CONFIG)
    async def test_a_schedule_without_parameters_is_created(
        self, async_client, test_session, sidecar, stored_config_tasks, task_id, posture
    ):
        sidecar.set_posture(posture)
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", f"/api/tasks/{task_id}/schedules",
            _schedule_body(),
        )
        assert response.status_code == 200, response.text
        test_session.expire_all()
        stored = test_session.get(TaskSchedule, response.json()["id"])
        assert stored.task_id == task_id
        assert not stored.get_parameters()

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    @pytest.mark.parametrize("task_id", STORED_CONFIG)
    async def test_a_schedule_with_parameters_is_refused(
        self, async_client, test_session, sidecar, stored_config_tasks, task_id, posture
    ):
        sidecar.set_posture(posture)
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", f"/api/tasks/{task_id}/schedules",
            _schedule_body(DAMAGING_PARAMETERS[task_id]),
        )
        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        assert task_id in detail
        for name in DAMAGING_PARAMETERS[task_id]:
            assert name in detail
        test_session.expire_all()
        assert test_session.query(TaskSchedule).filter(TaskSchedule.task_id == task_id).count() == 0

    async def test_a_schedule_may_be_deleted(self, async_client, test_session, sidecar, stored_config_tasks):
        schedule = TaskSchedule(task_id="stats_v2_rollup", schedule_type="interval", interval_seconds=86400)
        test_session.add(schedule)
        test_session.commit()
        response = await _as_sidecar(
            async_client, sidecar.credentials, "DELETE",
            f"/api/tasks/stats_v2_rollup/schedules/{schedule.id}", {},
        )
        assert response.status_code == 200, response.text


@pytest.mark.asyncio
class TestRouteAllowedTasksTakeOnlyTheirParameters:

    async def test_an_allowed_parameter_reaches_the_engine(self, async_client, sidecar, engine):
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", "/api/tasks/stream_probe/run",
            {"parameters": {"timeout": 30, "channel_groups": ["News"]}},
        )
        assert response.status_code == 200, response.text
        assert engine.run_task.await_args.kwargs["parameters"] == {"timeout": 30, "channel_groups": ["News"]}

    async def test_another_parameter_is_refused_and_named(self, async_client, sidecar, engine):
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", "/api/tasks/m3u_refresh/run",
            {"parameters": {"account_ids": [1], "retention_days": 1}},
        )
        assert response.status_code == 403, response.text
        # The refused parameters come before the colon; the allowed ones after.
        refused_part = response.json()["detail"].split(":", 1)[0]
        assert "retention_days" in refused_part
        assert "account_ids" not in refused_part
        engine.run_task.assert_not_called()

    async def test_the_internal_requester_flag_is_refused(self, async_client, sidecar, engine):
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", "/api/tasks/stream_probe/run",
            {"parameters": {"requested_by_non_admin": True}},
        )
        assert response.status_code == 403, response.text
        assert "requested_by_non_admin" in response.json()["detail"]
        engine.run_task.assert_not_called()


@pytest.mark.asyncio
class TestHumanCallersAreUnaffected:

    @pytest.mark.parametrize("task_id", STORED_CONFIG)
    async def test_admin_may_run_with_parameters(self, async_client, test_session, sidecar, engine, task_id):
        response = await async_client.post(
            f"/api/tasks/{task_id}/run",
            json={"parameters": DAMAGING_PARAMETERS[task_id]},
            headers={"Authorization": f"Bearer {_admin_token(test_session)}"},
        )
        assert response.status_code == 200, response.text
        assert engine.run_task.await_args.kwargs["parameters"] == DAMAGING_PARAMETERS[task_id]

    async def test_anonymous_caller_with_auth_disabled_may_run_with_parameters(
        self, async_client, sidecar, engine
    ):
        sidecar.set_posture("auth-disabled")
        response = await async_client.post(
            "/api/tasks/stats_v2_rollup/run", json={"parameters": {"raw_retention_days": 45}},
        )
        assert response.status_code == 200, response.text
        assert engine.run_task.await_args.kwargs["parameters"] == {"raw_retention_days": 45}

    async def test_admin_may_schedule_with_parameters(
        self, async_client, test_session, sidecar, stored_config_tasks
    ):
        response = await async_client.post(
            "/api/tasks/stats_v2_rollup/schedules",
            json=_schedule_body({"raw_retention_days": 45}),
            headers={"Authorization": f"Bearer {_admin_token(test_session)}"},
        )
        assert response.status_code == 200, response.text
        test_session.expire_all()
        stored = test_session.get(TaskSchedule, response.json()["id"])
        assert stored.get_parameters() == {"raw_retention_days": 45}

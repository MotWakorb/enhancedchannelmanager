"""bead enhancedchannelmanager-8mijk: the MCP sidecar cannot use a task to reach
a write its allow-list refuses.

THE PROBLEM
-----------

``POST /api/tasks/{task_id}/run`` and the task schedule routes are on
``MCP_ALLOWED_ROUTES``, and a task does what one or more direct routes do. The
privileged-task check (cleanup and the DBAS tasks) refused the sidecar a few of
them, but several others did what a route the sidecar may not call does:

* ``auto_creation`` with ``run_all_rules`` runs the whole Channel Pipeline in
  one shot, which ``POST /api/channel-pipeline/run`` refuses the sidecar (it
  runs the pipeline only through the content-bound prepare/commit pair);
* ``yaml_backup`` writes a backup file and deletes the oldest ones beyond
  ``retention_count``, which a run parameter can set to 1
  (``POST /api/backup/save`` and ``DELETE /api/backup/saved/{filename}``);
* ``journal_noise_purge`` deletes journal rows, with ``retention_days`` as low
  as 1 (``DELETE /api/journal/purge``);
* ``m3u_digest`` sends the digest to its recipients now
  (``POST /api/m3u/digest/test``);
* ``popularity_calculation`` recalculates popularity and can apply the
  popularity rules (``POST /api/stats/popularity/calculate``);
* ``stats_v2_rollup`` prunes raw session telemetry with any
  ``raw_retention_days``, and no route makes that change at all.

THE RULE
--------

``auth.mcp_capabilities.MCP_TASK_ROUTES`` maps every registered task to the
direct routes it mirrors. The sidecar may run, cancel or schedule a task only
when every one of those routes is on ``MCP_ALLOWED_ROUTES``; a task with no
entry is refused. The refusal names the task and the route, in every auth
posture, before any work. Human callers are unaffected.

Bead spdn1 later allowed ``popularity_calculation`` and ``stats_v2_rollup``
back, with their stored configuration only (``MCP_STORED_CONFIG_TASKS``).
``test_spdn1_mcp_task_parameters.py`` tests them and the parameter table.

HOW THIS IS TESTED
------------------

Through the real ASGI app with the real auth middleware, a real projected
sidecar credential and a signed claim. The task engine is replaced with a
recorder, so a refusal is proved by the recorder staying empty.
"""

import json
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth.mcp_capabilities import (
    MCP_ALLOWED_ROUTES,
    MCP_TASK_ROUTES,
    mcp_task_refusal_detail,
)
from auth.mcp_service import (
    MCP_CLAIM_HEADER,
    ensure_mcp_service_credentials,
    issue_test_claim,
)
from auth.settings import AuthSettings
from models import StreamStats
from route_resolution import iter_api_routes


PUBLIC_KEY = "synthetic-inbound-client-key-8mijk"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}

PROBE_BULK = ("POST", "/api/stream-stats/probe/bulk")
M3U_REFRESH = ("POST", "/api/m3u/refresh")
REORDER = ("POST", "/api/channels/{channel_id}/reorder-streams")

# The decision, pinned per registered task: the direct routes each one mirrors
# and whether the sidecar may run it. Privileged tasks keep their own refusal
# (routers.tasks.PRIVILEGED_TASK_IDS) and are listed for completeness.
EXPECTED = {
    "m3u_refresh": ((M3U_REFRESH,), "allowed"),
    "m3u_change_monitor": ((M3U_REFRESH,), "allowed"),
    "epg_refresh": ((("POST", "/api/epg/sources/{source_id}/refresh"),), "allowed"),
    "dummy_epg_refresh": (
        (("POST", "/api/dummy-epg/generate"), ("POST", "/api/epg/sources/{source_id}/refresh")),
        "allowed",
    ),
    "stream_probe": ((("POST", "/api/stream-stats/probe/all"), REORDER), "allowed"),
    "failed_stream_reprobe": ((PROBE_BULK, REORDER), "allowed"),
    "epg_event_probe": ((PROBE_BULK, REORDER), "allowed"),
    "black_screen_scan": ((PROBE_BULK,), "allowed"),
    "playback_probe": ((PROBE_BULK,), "allowed"),
    "struck_stream_cleanup": ((("POST", "/api/stream-stats/struck-out/remove"),), "allowed"),
    "auto_creation": ((("POST", "/api/channel-pipeline/run"),), "refused"),
    "yaml_backup": (
        (("POST", "/api/backup/save"), ("DELETE", "/api/backup/saved/{filename}")),
        "refused",
    ),
    "journal_noise_purge": ((("DELETE", "/api/journal/purge"),), "refused"),
    "m3u_digest": ((("POST", "/api/m3u/digest/test"),), "refused"),
    # Allowed with their stored configuration only since bead spdn1, which
    # tests them (test_spdn1_mcp_task_parameters.py).
    "popularity_calculation": ((("POST", "/api/stats/popularity/calculate"),), "stored-config"),
    "stats_v2_rollup": (None, "stored-config"),
    "cleanup": (None, "privileged"),
    "dbas_backup": (None, "privileged"),
    "dbas_restore": (None, "privileged"),
}

ALLOWED = sorted(t for t, (_r, verdict) in EXPECTED.items() if verdict == "allowed")
REFUSED = sorted(t for t, (_r, verdict) in EXPECTED.items() if verdict == "refused")

# A parameter set per refused task that would do the damage the bead names.
DAMAGING_PARAMETERS = {
    "auto_creation": {"run_all_rules": True},
    "yaml_backup": {"retention_count": 1},
    "journal_noise_purge": {"retention_days": 1},
    "m3u_digest": {"email_recipients": ["someone@example.invalid"]},
}


def _is_per_target_sync_task_id(task_id: str) -> bool:
    from tasks.dbas_sync import SYNC_TASK_ID_PREFIX

    suffix = task_id[len(SYNC_TASK_ID_PREFIX):]
    return task_id.startswith(SYNC_TASK_ID_PREFIX) and suffix.isdigit()


def _registered_task_ids() -> set[str]:
    """The task classes' ids, without the per-target sync tasks.

    A ``dbas_sync_<target_id>`` task is registered at runtime for each sync
    target, so the shared registry holds one whenever an earlier test in the
    same process created a target. Those ids are privileged by prefix
    (``routers.tasks.PRIVILEGED_TASK_ID_PREFIXES``), which
    ``test_per_target_sync_tasks_are_privileged`` pins.
    """
    import tasks  # noqa: F401 - registers every task class
    from task_registry import get_registry

    return {
        task_id
        for task_id in get_registry().list_task_ids()
        if not _is_per_target_sync_task_id(task_id)
    }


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


class TestEveryTaskHasAnMCPDecision:

    def test_every_registered_task_is_pinned_here(self):
        """A new task fails here until someone decides whether MCP may run it."""
        assert set(EXPECTED) == _registered_task_ids()

    @pytest.mark.parametrize("task_id", ["dbas_sync_1", "dbas_sync_42"])
    def test_per_target_sync_tasks_are_privileged(self, task_id):
        from routers.tasks import is_privileged_task_id

        assert _is_per_target_sync_task_id(task_id)
        privileged = is_privileged_task_id(task_id)
        assert privileged

    def test_every_non_privileged_task_with_a_direct_route_is_mapped(self):
        mapped = {t for t, (routes, _v) in EXPECTED.items() if routes is not None}
        assert set(MCP_TASK_ROUTES) == mapped

    @pytest.mark.parametrize("task_id", sorted(t for t, (r, _v) in EXPECTED.items() if r))
    def test_each_task_mirrors_the_expected_direct_routes(self, task_id):
        routes, _verdict = EXPECTED[task_id]
        assert MCP_TASK_ROUTES[task_id] == routes

    @pytest.mark.parametrize("task_id", sorted(MCP_TASK_ROUTES))
    def test_each_mirrored_route_is_registered(self, task_id):
        from main import app

        registered = {
            (method, route.path)
            for route in iter_api_routes(app.routes)
            for method in route.methods
        }
        for route in MCP_TASK_ROUTES[task_id]:
            assert route in registered, route

    @pytest.mark.parametrize("task_id", ALLOWED + REFUSED)
    def test_the_verdict_follows_the_direct_route_allow_list(self, task_id):
        routes, verdict = EXPECTED[task_id]
        if routes is not None:
            assert all(r in MCP_ALLOWED_ROUTES for r in routes) == (verdict == "allowed")
        detail = mcp_task_refusal_detail(task_id)
        if verdict == "allowed":
            assert detail is None
        else:
            assert detail is not None and task_id in detail

    def test_a_task_with_no_decision_is_refused(self):
        detail = mcp_task_refusal_detail("some_future_task")
        assert detail is not None and "some_future_task" in detail

    @pytest.mark.parametrize("task_id", ["yaml_backup", "journal_noise_purge"])
    def test_the_refusal_names_the_route(self, task_id):
        detail = mcp_task_refusal_detail(task_id)
        for _method, path in MCP_TASK_ROUTES[task_id]:
            assert path in detail


@pytest.mark.asyncio
class TestTheSidecarIsRefusedTasksOffItsAllowList:

    @pytest.mark.parametrize("task_id", REFUSED)
    async def test_refused_task_run(self, async_client, sidecar, engine, task_id):
        path = f"/api/tasks/{task_id}/run"
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", path,
            {"parameters": DAMAGING_PARAMETERS[task_id]},
        )
        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        assert task_id in detail
        assert "MCP service principal" in detail
        engine.run_task.assert_not_called()

    @pytest.mark.parametrize("task_id", REFUSED)
    async def test_refused_task_run_without_parameters(self, async_client, sidecar, engine, task_id):
        path = f"/api/tasks/{task_id}/run"
        response = await _as_sidecar(async_client, sidecar.credentials, "POST", path, {})
        assert response.status_code == 403, response.text
        engine.run_task.assert_not_called()

    @pytest.mark.parametrize("task_id", REFUSED)
    async def test_refused_task_cancel(self, async_client, sidecar, engine, task_id):
        path = f"/api/tasks/{task_id}/cancel"
        response = await _as_sidecar(async_client, sidecar.credentials, "POST", path, {})
        assert response.status_code == 403, response.text
        assert task_id in response.json()["detail"]
        engine.cancel_task.assert_not_called()

    @pytest.mark.parametrize("task_id", REFUSED)
    async def test_refused_task_schedule(self, async_client, sidecar, engine, task_id):
        path = f"/api/tasks/{task_id}/schedules"
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", path,
            {
                "schedule_type": "interval",
                "interval_seconds": 3600,
                "parameters": DAMAGING_PARAMETERS[task_id],
            },
        )
        assert response.status_code == 403, response.text
        assert task_id in response.json()["detail"]

    async def test_refused_task_schedule_delete(self, async_client, sidecar, engine):
        path = "/api/tasks/auto_creation/schedules/1"
        response = await _as_sidecar(async_client, sidecar.credentials, "DELETE", path, {})
        assert response.status_code == 403, response.text
        assert "auto_creation" in response.json()["detail"]

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_refused_in_every_posture(self, async_client, sidecar, engine, posture):
        sidecar.set_posture(posture)
        response = await _as_sidecar(
            async_client, sidecar.credentials, "POST", "/api/tasks/yaml_backup/run",
            {"parameters": {"retention_count": 1}},
        )
        assert response.status_code == 403, response.text
        assert "yaml_backup" in response.json()["detail"]
        engine.run_task.assert_not_called()

    @pytest.mark.parametrize("task_id", ALLOWED)
    async def test_allowed_task_reaches_the_engine(self, async_client, sidecar, engine, task_id):
        path = f"/api/tasks/{task_id}/run"
        # epg_event_probe validates its run parameters: it needs a title pattern.
        body = {"parameters": {"title_pattern": "News"}} if task_id == "epg_event_probe" else {}
        response = await _as_sidecar(async_client, sidecar.credentials, "POST", path, body)
        assert response.status_code == 200, response.text
        engine.run_task.assert_awaited_once()
        assert engine.run_task.await_args.args[0] == task_id

    @pytest.mark.parametrize("task_id", REFUSED)
    async def test_a_human_admin_may_still_run_it(self, async_client, engine, task_id):
        """The suite's default posture has authentication off; no credential."""
        response = await async_client.post(f"/api/tasks/{task_id}/run", json={})
        assert response.status_code == 200, response.text
        engine.run_task.assert_awaited_once()


@pytest.mark.asyncio
class TestProbeResetDoesNotClearProbeStats:
    """The bead's second question. ``POST /api/stream-stats/probe/reset`` is on
    the allow-list; ``POST /api/stream-stats/clear`` (bulk commit's
    ``clearStreamStats``) is not. Reset only clears the prober's in-memory run
    flags, so it must leave every probe stats row in place."""

    async def test_probe_reset_leaves_probe_stats_in_place(
        self, async_client, test_session, sidecar
    ):
        test_session.add_all([
            StreamStats(stream_id=21, stream_name="Stream A", probe_status="success"),
            StreamStats(stream_id=22, stream_name="Stream B", probe_status="failed"),
        ])
        test_session.commit()

        # The real reset, run on a prober that holds only its run flags: any
        # database work it did would run against the test database.
        from stream_prober import StreamProber

        state = SimpleNamespace(_probing_in_progress=True)
        prober = SimpleNamespace(
            force_reset_probe_state=MethodType(StreamProber.force_reset_probe_state, state),
        )
        with patch("routers.stream_stats.ensure_prober", return_value=prober):
            response = await _as_sidecar(
                async_client, sidecar.credentials, "POST", "/api/stream-stats/probe/reset", {},
            )
        assert response.status_code == 200, response.text

        test_session.expire_all()
        remaining = sorted(
            (row.stream_id, row.probe_status) for row in test_session.query(StreamStats).all()
        )
        assert remaining == [(21, "success"), (22, "failed")]
        assert response.json()["status"] == "reset"
        assert state._probing_in_progress is False

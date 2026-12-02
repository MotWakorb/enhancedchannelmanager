"""Channel Pipeline rollback and snapshot restore are not cut off by the
request timeout (bead enhancedchannelmanager-hjtln.24).

The main process wraps every /api/ request in a 30-second budget
(``request_timeout_middleware`` in main.py) and cancels a handler that runs
past it. A rollback or snapshot restore writes Dispatcharr channel by channel
and can take longer than that. Cancelled mid-way, it had applied only some of
its writes, and its ``number_restored`` marks (bead hjtln.17) were never
committed, while the caller got a 504.

``POST /executions/{id}/rollback`` and ``/restore-snapshot`` on both mounts
(``/api/channel-pipeline`` and the ``/api/auto-creation`` alias) are now
exempt. The HTTPS subprocess runs the same app, so the same exemption covers
it; it forwards these routes to main anyway (bead hjtln.20).

These tests send real requests through the full ASGI app with the budget
shortened to 0.2 s and a fake engine whose revert takes 0.6 s.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

#: The shortened budget, and how long the fake revert takes: three budgets.
BUDGET = 0.2
REVERT_SECONDS = 0.6

MOUNTS = ["/api/channel-pipeline", "/api/auto-creation"]
#: FastAPI reads each of these as the int 12 (see bead hjtln.20 DI20-7).
INT_LIKE_IDS = ["12", "+12", "12.0", "1_2", "%2012"]


class _SlowEngine:
    """A revert that runs past the budget and records the id it was given."""

    def __init__(self):
        self.calls = []

    async def rollback_execution(self, execution_id, rolled_back_by="api", confirm=False):
        self.calls.append(execution_id)
        await asyncio.sleep(REVERT_SECONDS)
        return {"success": True, "entities_removed": 1, "entities_restored": 0}

    async def restore_snapshot(self, execution_id, restored_by="api"):
        self.calls.append(execution_id)
        await asyncio.sleep(REVERT_SECONDS)
        return {"success": True, "removed_channels": 1, "restored_channels": 0,
                "failed_channels": []}


@pytest.fixture
def short_budget(monkeypatch):
    import main as main_module

    monkeypatch.setattr(main_module, "_REQUEST_TIMEOUT_SECONDS", BUDGET)


class TestARevertRunsPastTheBudget:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mount", MOUNTS)
    @pytest.mark.parametrize("action", ["rollback?confirm=true", "restore-snapshot?confirm=true"])
    async def test_the_revert_finishes_instead_of_a_504(
        self, async_client, short_budget, mount, action,
    ):
        engine = _SlowEngine()
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine), \
             patch("routers.channel_pipeline.journal", MagicMock()):
            response = await async_client.post(f"{mount}/executions/12/{action}")

        assert response.status_code == 200, response.text
        assert response.json()["success"] is True
        assert engine.calls == [12]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mount", MOUNTS)
    @pytest.mark.parametrize("execution_id", INT_LIKE_IDS)
    async def test_every_int_like_id_is_exempt(
        self, async_client, short_budget, mount, execution_id,
    ):
        engine = _SlowEngine()
        with patch("channel_pipeline_engine.get_channel_pipeline_engine", return_value=engine), \
             patch("routers.channel_pipeline.journal", MagicMock()):
            response = await async_client.post(
                f"{mount}/executions/{execution_id}/rollback"
            )

        assert response.status_code == 200, response.text
        assert engine.calls == [12]


class TestTheHttpsSubprocess:
    """The HTTPS subprocess runs this app too. Its timeout middleware sits
    outside the forwarding proxy, so without the exemption it cut a forwarded
    revert off at its own budget while main went on running it."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mount", MOUNTS)
    async def test_a_slow_forwarded_revert_is_relayed_not_cut_off(
        self, async_client, short_budget, mount,
    ):
        upstream = MagicMock(status_code=200, content=b'{"success":true}',
                             headers={"content-type": "application/json"})
        forwarded = []

        async def slow_main(method, url, content=None, headers=None):
            forwarded.append((method, url))
            await asyncio.sleep(REVERT_SECONDS)
            return upstream

        client = MagicMock()
        client.request = slow_main
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=client)
        ctx.__aexit__ = AsyncMock(return_value=False)

        with patch("tls.https_server.is_https_subprocess", return_value=True), \
             patch("config.get_http_port", return_value=6100), \
             patch("tls.subprocess_proxy.httpx.AsyncClient", MagicMock(return_value=ctx)):
            response = await async_client.post(
                f"{mount}/executions/12/restore-snapshot?confirm=true"
            )

        assert response.status_code == 200, response.text
        assert response.json() == {"success": True}
        assert forwarded == [(
            "POST",
            f"http://127.0.0.1:6100{mount}/executions/12/restore-snapshot?confirm=true",
        )]


class TestTheExemptionIsNarrow:

    @pytest.mark.parametrize("mount", MOUNTS)
    @pytest.mark.parametrize("action", ["rollback", "restore-snapshot"])
    def test_the_revert_routes_match(self, mount, action):
        from main import _is_timeout_exempt

        for execution_id in INT_LIKE_IDS + [" 12", "12 "]:
            assert _is_timeout_exempt("POST", f"{mount}/executions/{execution_id}/{action}")

    @pytest.mark.parametrize("path", [
        # Other methods on the same path.
        ("GET", "/api/channel-pipeline/executions/12/rollback"),
        # Other routes under the same mounts stay on the budget.
        ("POST", "/api/channel-pipeline/executions/12/rollback/extra"),
        ("POST", "/api/channel-pipeline/executions/12"),
        ("GET", "/api/channel-pipeline/executions"),
        ("POST", "/api/channel-pipeline/rules/12/rollback"),
        ("POST", "/api/auto-creation/run"),
        # /run/commit itself became exempt in bead hjtln.25
        # (test_hjtln25_commit_cancellation.py); its neighbours did not.
        ("POST", "/api/channel-pipeline/run/commit/extra"),
        # Not a pipeline mount.
        ("POST", "/api/channels/executions/12/rollback"),
        ("POST", "/api/channel-pipeline-x/executions/12/rollback"),
    ])
    def test_nothing_else_matches(self, path):
        from main import _is_timeout_exempt

        method, url = path
        assert not _is_timeout_exempt(method, url)

    def test_the_existing_prefixes_are_still_exempt(self):
        from main import _is_timeout_exempt

        assert _is_timeout_exempt("GET", "/api/tasks/x/status")
        assert _is_timeout_exempt("POST", "/api/backup/restore")
        assert _is_timeout_exempt("GET", "/api/stream-preview/1")
        assert not _is_timeout_exempt("GET", "/api/channels")

    @pytest.mark.asyncio
    async def test_another_pipeline_route_still_gets_a_504(self, async_client, short_budget):
        from fastapi.routing import APIRoute

        from main import app

        async def _stall():
            await asyncio.sleep(REVERT_SECONDS)
            return {"unreachable": True}

        path = "/api/channel-pipeline/executions/{execution_id}/_test_stall_hjtln24"
        # Prepend so it wins over the catch-all routes main.py may register.
        app.router.routes.insert(0, APIRoute(path, _stall, methods=["POST"], include_in_schema=False))
        try:
            response = await async_client.post(
                "/api/channel-pipeline/executions/12/_test_stall_hjtln24"
            )
            assert response.status_code == 504
        finally:
            app.router.routes[:] = [
                r for r in app.router.routes if getattr(r, "path", None) != path
            ]

"""The planned-run prepare and commit run in the main process in TLS mode
(bead enhancedchannelmanager-hjtln.27).

With HTTPS on, a second ``uvicorn main:app`` process serves HTTPS requests.
``POST /run/prepare`` and ``POST /run/commit`` (on ``/api/channel-pipeline``
and its ``/api/auto-creation`` alias) were served there. That process has its
own ``mutation_plan_store`` (an in-memory dict), its own
``_MCP_PLANNED_RUN_LOCK`` and its own ``_COMPENSATION_TASKS``. So a plan
prepared over HTTPS could not be committed over HTTP (unknown plan), and an
HTTPS commit and an HTTP commit (the MCP sidecar) did not wait for each other.

Both routes are now forwarded to main together. Forwarding only the commit
would refuse every plan prepared over HTTPS.

Three layers:

* the allowlist itself (``_should_forward``);
* a two-process stand-in: a "main" app and an "HTTPS subprocess" app, each
  with its own ``MutationPlanStore``, the subprocess running the real proxy
  middleware with a real ``httpx`` client wired to main over ASGI. It checks
  the plan lands in main's store, the JSON body and the auth headers arrive
  intact, and a plan prepared on one side is consumed on the other;
* the full ``main.app`` in subprocess mode with a shortened request budget:
  a slow forwarded commit is relayed, not cut off with a 504 by the
  subprocess's own timeout middleware, which wraps the proxy (hjtln.24/25).
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from services.mutation_plan_store import MutationPlanStore
from tls.subprocess_proxy import _should_forward, subprocess_proxy_middleware

MOUNTS = ["/api/channel-pipeline", "/api/auto-creation"]
PHASES = ["prepare", "commit"]
_RealAsyncClient = httpx.AsyncClient


class TestTheAllowlist:

    @pytest.mark.parametrize("mount", MOUNTS)
    @pytest.mark.parametrize("phase", PHASES)
    def test_prepare_and_commit_are_forwarded_on_both_mounts(self, mount, phase):
        assert _should_forward("POST", f"{mount}/run/{phase}")

    @pytest.mark.parametrize("mount", MOUNTS)
    @pytest.mark.parametrize("phase", PHASES)
    def test_only_post_and_only_the_exact_path(self, mount, phase):
        path = f"{mount}/run/{phase}"
        assert not _should_forward("GET", path)
        assert not _should_forward("POST", path + "/extra")
        assert not _should_forward("POST", path + "x")
        assert not _should_forward("POST", f"{mount}/rules/1/run/{phase}")


def _stand_in(name: str, store: MutationPlanStore, served: list) -> FastAPI:
    """An app with the two planned-run routes on both mounts.

    The plan principal is the Authorization header, so a commit whose auth
    header was dropped or changed in transit is refused like a real one.
    """
    app = FastAPI()
    lock = asyncio.Lock()

    async def prepare(request: Request):
        body = await request.json()
        served.append((name, request.url.path))
        plan = store.create(
            "channel_pipeline", body, "state",
            principal=request.headers.get("authorization", "missing"),
        )
        return {
            "plan_id": plan.plan_id, "plan_hash": plan.payload_hash,
            "served_by": name, "body": body,
            "cookie": request.cookies.get("session"),
        }

    async def commit(request: Request):
        body = await request.json()
        served.append((name, request.url.path))
        async with lock:
            try:
                store.consume(
                    body["plan_id"], "channel_pipeline", body["plan_hash"],
                    principal=request.headers.get("authorization", "missing"),
                )
            except ValueError as exc:
                return JSONResponse(status_code=409, content={"detail": str(exc), "served_by": name})
        return JSONResponse(status_code=202, content={"served_by": name})

    for mount in MOUNTS:
        app.add_api_route(f"{mount}/run/prepare", prepare, methods=["POST"])
        app.add_api_route(f"{mount}/run/commit", commit, methods=["POST"])
    return app


@pytest.fixture
def two_processes():
    """(https_client, http_client, main_store, sub_store, served)."""
    main_store, sub_store, served = MutationPlanStore(), MutationPlanStore(), []
    main_app = _stand_in("main", main_store, served)
    sub_app = _stand_in("https-subprocess", sub_store, served)
    sub_app.middleware("http")(subprocess_proxy_middleware)

    def to_main(**kwargs):
        return _RealAsyncClient(transport=httpx.ASGITransport(app=main_app), **kwargs)

    headers = {"authorization": "Bearer operator", "cookie": "session=s3cret"}
    https = _RealAsyncClient(
        transport=httpx.ASGITransport(app=sub_app), base_url="https://ecm", headers=headers,
    )
    http = _RealAsyncClient(
        transport=httpx.ASGITransport(app=main_app), base_url="http://ecm", headers=headers,
    )
    with patch("tls.https_server.is_https_subprocess", return_value=True), \
         patch("config.get_http_port", return_value=6100), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", to_main):
        yield https, http, main_store, sub_store, served


async def _prepare(client, mount):
    response = await client.post(f"{mount}/run/prepare", json={"rule_ids": [7, 9]})
    assert response.status_code == 200, response.text
    return response.json()


async def _commit(client, mount, plan):
    return await client.post(f"{mount}/run/commit", json={
        "plan_id": plan["plan_id"], "plan_hash": plan["plan_hash"], "phase": "execute",
    })


class TestOnePlanStoreAndOneLock:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mount", MOUNTS)
    async def test_an_https_prepare_runs_in_main_with_body_and_auth_intact(
        self, two_processes, mount,
    ):
        https, _, main_store, sub_store, served = two_processes

        plan = await _prepare(https, mount)

        assert plan["served_by"] == "main"
        assert plan["body"] == {"rule_ids": [7, 9]}
        assert plan["cookie"] == "s3cret"
        assert served == [("main", f"{mount}/run/prepare")]
        assert list(main_store._plans) == [plan["plan_id"]]
        assert sub_store._plans == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mount", MOUNTS)
    async def test_a_plan_prepared_over_https_commits_over_https(self, two_processes, mount):
        https, _, main_store, _, served = two_processes

        plan = await _prepare(https, mount)
        response = await _commit(https, mount, plan)

        assert response.status_code == 202, response.text
        assert response.json() == {"served_by": "main"}
        assert [who for who, _ in served] == ["main", "main"]
        assert main_store._plans == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mount", MOUNTS)
    async def test_a_plan_prepared_over_https_commits_over_http(self, two_processes, mount):
        """The MCP sidecar talks HTTP to main; a UI on HTTPS must share its plans."""
        https, http, _, _, _ = two_processes

        plan = await _prepare(https, mount)
        response = await _commit(http, mount, plan)

        assert response.status_code == 202, response.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mount", MOUNTS)
    async def test_a_plan_prepared_over_http_commits_over_https(self, two_processes, mount):
        https, http, _, _, _ = two_processes

        plan = await _prepare(http, mount)
        response = await _commit(https, mount, plan)

        assert response.status_code == 202, response.text
        assert response.json() == {"served_by": "main"}

    @pytest.mark.asyncio
    async def test_a_plan_is_consumed_once_across_both_listeners(self, two_processes):
        https, http, _, _, _ = two_processes
        mount = MOUNTS[0]

        plan = await _prepare(https, mount)
        first = await _commit(https, mount, plan)
        second = await _commit(http, mount, plan)

        assert first.status_code == 202
        assert second.status_code == 409
        assert second.json()["detail"] == "plan is expired, unknown, or already consumed"


#: The shortened budget, and how long the fake forwarded commit takes.
BUDGET = 0.2
COMMIT_SECONDS = 0.6


class TestTheSubprocessTimeoutDoesNotCutAForwardedCommit:
    """The subprocess runs main.py's request-timeout middleware outside the
    proxy (hjtln.24). /run/commit is exempt (hjtln.25), and the same exemption
    must cover the forwarded call there, or the HTTPS caller gets a 504 while
    main keeps replaying the plan."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mount", MOUNTS)
    async def test_a_slow_forwarded_commit_is_relayed(self, async_client, monkeypatch, mount):
        import main

        monkeypatch.setattr(main, "_REQUEST_TIMEOUT_SECONDS", BUDGET)
        upstream = MagicMock(status_code=202, content=b'{"execution_id":5}',
                             headers={"content-type": "application/json"})
        forwarded = []

        async def slow_main(method, url, content=None, headers=None):
            forwarded.append((method, url, content, headers))
            await asyncio.sleep(COMMIT_SECONDS)
            return upstream

        client = MagicMock()
        client.request = slow_main
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=client)
        ctx.__aexit__ = AsyncMock(return_value=False)
        body = {"plan_id": "p", "plan_hash": "h", "phase": "execute"}

        with patch("tls.https_server.is_https_subprocess", return_value=True), \
             patch("config.get_http_port", return_value=6100), \
             patch("tls.subprocess_proxy.httpx.AsyncClient", MagicMock(return_value=ctx)):
            response = await async_client.post(
                f"{mount}/run/commit", json=body,
                headers={"authorization": "Bearer operator", "cookie": "session=s3cret"},
            )

        assert response.status_code == 202, response.text
        assert response.json() == {"execution_id": 5}
        [(method, url, content, headers)] = forwarded
        assert (method, url) == ("POST", f"http://127.0.0.1:6100{mount}/run/commit")
        assert httpx.Response(200, content=content).json() == body
        assert headers["authorization"] == "Bearer operator"
        assert headers["cookie"] == "session=s3cret"
        assert "host" not in {k.lower() for k in headers}

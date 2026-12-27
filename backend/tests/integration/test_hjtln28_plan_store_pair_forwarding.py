"""The Emby and normalization plan pairs run in the main process in TLS mode
(bead enhancedchannelmanager-hjtln.28, part 2).

With HTTPS on, a second ``uvicorn main:app`` process serves HTTPS requests.
Two prepare/commit pairs keep their plan in the per-process
``mutation_plan_store``:

* Emby logo clearing: ``POST /api/emby/clear-logos/prepare`` creates the plan
  and ``POST /api/emby/clear-logos`` consumes it, then runs a background job
  held in the per-process ``_CLEAR_LOGOS_JOBS`` and polled with
  ``GET /api/emby/clear-logos/{job_id}``;
* normalization apply: ``POST /api/normalization/apply-to-channels`` creates
  the plan on a dry run with actions and consumes it on execute, under the
  per-process ``_APPLY_TO_CHANNELS_EXECUTE_LOCK``.

Served in the HTTPS process, a plan prepared over one listener was unknown to
the other, and two executes (one per listener) did not exclude each other.
They are now forwarded to main the way hjtln.27 forwarded the planned run:
every route of a pair together, plus the Emby job poll, since a job started
in main can only be polled there.

Three layers: the allowlist itself; each allowlist entry names a route the
real app serves; and a two-process stand-in (a "main" app and an "HTTPS
subprocess" app, each with its own ``MutationPlanStore``, the subprocess
running the real proxy middleware wired to main over ASGI).
"""
import asyncio
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from services.mutation_plan_store import MutationPlanStore
from tls.subprocess_proxy import _should_forward, subprocess_proxy_middleware

_RealAsyncClient = httpx.AsyncClient

EMBY_PREPARE = "/api/emby/clear-logos/prepare"
EMBY_COMMIT = "/api/emby/clear-logos"
EMBY_POLL = "/api/emby/clear-logos/{job_id}"
NORMALIZE = "/api/normalization/apply-to-channels"

#: Every route of both pairs, as (method, path).
PAIR_ROUTES = [
    ("POST", EMBY_PREPARE),
    ("POST", EMBY_COMMIT),
    ("GET", EMBY_POLL.format(job_id="0123abcd")),
    ("POST", NORMALIZE),
]


class TestTheAllowlist:

    @pytest.mark.parametrize("method,path", PAIR_ROUTES)
    def test_both_halves_of_each_pair_are_forwarded(self, method, path):
        assert _should_forward(method, path)

    @pytest.mark.parametrize("method,path", PAIR_ROUTES)
    def test_the_match_is_anchored(self, method, path):
        assert not _should_forward(method, path + "/extra")
        assert not _should_forward(method, "/x" + path)
        if method == "POST":  # the poll's last segment is a [^/]+ job id
            assert not _should_forward(method, path + "x")

    # GET /api/emby/clear-logos/prepare is a poll for job id "prepare": it is
    # forwarded, and main answers 404 exactly as this process would.
    @pytest.mark.parametrize("method,path", [
        ("GET", NORMALIZE),
        ("DELETE", EMBY_COMMIT),
        ("POST", EMBY_POLL.format(job_id="0123abcd")),
        ("GET", "/api/emby/clear-logos"),
        # Other normalization and Emby routes stay local.
        ("POST", "/api/normalization/test"),
        ("GET", "/api/emby/status"),
    ])
    def test_only_the_pair_methods_are_forwarded(self, method, path):
        assert not _should_forward(method, path)

    @pytest.mark.parametrize("segment", [".", ".."])
    def test_a_dot_segment_job_id_is_not_forwarded(self, segment):
        assert not _should_forward("GET", EMBY_POLL.format(job_id=segment))


class TestEachEntryNamesARealRoute:
    """A typo in a pattern would forward nothing and leave the gap open."""

    @pytest.mark.parametrize("method,template", [
        ("POST", EMBY_PREPARE),
        ("POST", EMBY_COMMIT),
        ("GET", EMBY_POLL),
        ("POST", NORMALIZE),
    ])
    def test_the_app_serves_it(self, method, template):
        from main import app
        from route_resolution import resolve_route

        path = template.format(job_id="0123abcd")
        route = resolve_route(app.routes, method, path)

        assert route is not None
        assert route.path == template
        assert _should_forward(method, path)


def _stand_in(name: str, store: MutationPlanStore, served: list) -> FastAPI:
    """An app with both plan pairs, holding its own store, lock and jobs.

    The plan principal is the Authorization header, so a commit whose auth
    header was dropped or changed in transit is refused like a real one.
    """
    app = FastAPI()
    jobs: dict[str, str] = {}
    execute_lock = asyncio.Lock()

    def principal(request: Request) -> str:
        return request.headers.get("authorization", "missing")

    async def emby_prepare(request: Request):
        body = await request.json()
        served.append((name, request.url.path))
        plan = store.create("clear_emby_logos", body, "state", principal(request))
        return {"plan_id": plan.plan_id, "plan_hash": plan.payload_hash, "served_by": name}

    async def emby_commit(request: Request):
        body = await request.json()
        served.append((name, request.url.path))
        try:
            store.consume(
                body["plan_id"], "clear_emby_logos", body["plan_hash"],
                principal=principal(request),
            )
        except ValueError as exc:
            return JSONResponse(status_code=409, content={"detail": str(exc), "served_by": name})
        job_id = f"job-{len(jobs) + 1}"
        jobs[job_id] = "running"
        return JSONResponse(status_code=202, content={"job_id": job_id, "served_by": name})

    async def emby_poll(job_id: str, request: Request):
        served.append((name, request.url.path))
        if job_id not in jobs:
            return JSONResponse(status_code=404, content={"detail": "Job not found", "served_by": name})
        return {"status": jobs[job_id], "served_by": name}

    async def normalize(request: Request, dry_run: bool = True):
        body = await request.json()
        served.append((name, request.url.path))
        if dry_run:
            plan = store.create("normalization_apply", body, "state", principal(request))
            return {"plan_id": plan.plan_id, "plan_hash": plan.payload_hash, "served_by": name}
        if execute_lock.locked():
            return JSONResponse(status_code=409, content={"detail": "busy", "served_by": name})
        async with execute_lock:
            try:
                store.consume(
                    body["plan_id"], "normalization_apply", body["plan_hash"],
                    principal=principal(request),
                )
            except ValueError as exc:
                return JSONResponse(status_code=409, content={"detail": str(exc), "served_by": name})
        return {"executed": True, "served_by": name}

    app.add_api_route(EMBY_PREPARE, emby_prepare, methods=["POST"])
    app.add_api_route(EMBY_COMMIT, emby_commit, methods=["POST"])
    app.add_api_route(EMBY_POLL, emby_poll, methods=["GET"])
    app.add_api_route(NORMALIZE, normalize, methods=["POST"])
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

    headers = {"authorization": "Bearer operator"}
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


class TestEmbyPlanAndJobLiveInMain:

    @pytest.mark.asyncio
    async def test_an_https_prepare_lands_in_main(self, two_processes):
        https, _, main_store, sub_store, served = two_processes

        response = await https.post(EMBY_PREPARE, json={"logo_types": ["Primary"]})

        assert response.status_code == 200, response.text
        plan = response.json()
        assert plan["served_by"] == "main"
        assert list(main_store._plans) == [plan["plan_id"]]
        assert sub_store._plans == {}
        assert served == [("main", EMBY_PREPARE)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("prepare_on,commit_on", [
        ("https", "http"), ("http", "https"), ("https", "https"),
    ])
    async def test_a_plan_commits_across_listeners_and_its_job_polls_over_https(
        self, two_processes, prepare_on, commit_on,
    ):
        https, http, main_store, _, _ = two_processes
        clients = {"https": https, "http": http}

        plan = (await clients[prepare_on].post(
            EMBY_PREPARE, json={"logo_types": ["Primary"]},
        )).json()
        commit = await clients[commit_on].post(
            EMBY_COMMIT, json={"plan_id": plan["plan_id"], "plan_hash": plan["plan_hash"]},
        )

        assert commit.status_code == 202, commit.text
        assert commit.json()["served_by"] == "main"
        assert main_store._plans == {}
        poll = await https.get(EMBY_POLL.format(job_id=commit.json()["job_id"]))
        assert poll.status_code == 200, poll.text
        assert poll.json() == {"status": "running", "served_by": "main"}


class TestNormalizationPlanAndLockLiveInMain:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("prepare_on,commit_on", [
        ("https", "http"), ("http", "https"), ("https", "https"),
    ])
    async def test_a_plan_commits_across_listeners(self, two_processes, prepare_on, commit_on):
        https, http, main_store, sub_store, served = two_processes
        clients = {"https": https, "http": http}

        plan = (await clients[prepare_on].post(
            f"{NORMALIZE}?dry_run=true", json={"actions": [{"channel_id": 1, "action": "rename"}]},
        )).json()
        execute = await clients[commit_on].post(
            f"{NORMALIZE}?dry_run=false",
            json={"plan_id": plan["plan_id"], "plan_hash": plan["plan_hash"]},
        )

        assert execute.status_code == 200, execute.text
        assert execute.json() == {"executed": True, "served_by": "main"}
        assert main_store._plans == {} and sub_store._plans == {}
        assert {who for who, _ in served} == {"main"}

    @pytest.mark.asyncio
    async def test_a_plan_is_consumed_once_across_both_listeners(self, two_processes):
        https, http, _, _, _ = two_processes

        plan = (await https.post(f"{NORMALIZE}?dry_run=true", json={"actions": []})).json()
        body = {"plan_id": plan["plan_id"], "plan_hash": plan["plan_hash"]}
        first = await http.post(f"{NORMALIZE}?dry_run=false", json=body)
        second = await https.post(f"{NORMALIZE}?dry_run=false", json=body)

        assert first.status_code == 200
        assert second.status_code == 409
        assert second.json()["detail"] == "plan is expired, unknown, or already consumed"

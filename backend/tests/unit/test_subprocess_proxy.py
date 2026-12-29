"""B4 (MAIN IS THE SOLE WRITER): the HTTPS subprocess forwards the profile-
mutating route allowlist to the main process; non-mutating (or main-process)
requests are served locally.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tls.subprocess_proxy import subprocess_proxy_middleware, _should_forward


def _request(method: str, path: str, query: str = "", *, raw_path: bytes | None = None,
             extra_headers=(), client=None):
    from starlette.requests import Request

    async def _receive():
        return {"type": "http.request", "body": b'{"x":1}', "more_body": False}

    scope = {
        "type": "http", "method": method, "path": path,
        "query_string": query.encode(), "headers": [
            (b"authorization", b"Bearer tok"),
            (b"content-type", b"application/json"),
            (b"host", b"example:443"),
            *extra_headers,
        ],
    }
    if raw_path is not None:
        scope["raw_path"] = raw_path
    if client is not None:
        scope["client"] = client
    return Request(scope, _receive)


def _fake_httpx(status=200, content=b'{"ok":true}'):
    """Patchable httpx.AsyncClient whose .request returns a canned response."""
    upstream = MagicMock()
    upstream.status_code = status
    upstream.content = content
    upstream.headers = {"content-type": "application/json"}
    client = MagicMock()
    client.request = AsyncMock(return_value=upstream)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=ctx)
    return factory, client


def test_allowlist_matches_only_profile_mutating_and_task_routes():
    assert _should_forward("PATCH", "/api/m3u/accounts/5/group-settings")
    assert _should_forward("POST", "/api/m3u/refresh/5")            # GAP A
    assert _should_forward("POST", "/api/channel-pipeline/run")
    assert _should_forward("POST", "/api/channel-pipeline/rules/7/run")
    # Finding 1a: channel_pipeline_router is dual-mounted; the DEPRECATED alias
    # /api/auto-creation runs the SAME reconcile handler, so it must forward too.
    assert _should_forward("POST", "/api/auto-creation/run")
    assert _should_forward("POST", "/api/auto-creation/rules/7/run")
    assert _should_forward("POST", "/api/tasks/m3u_change_monitor/run")  # GAP B (non-numeric id)
    assert _should_forward("POST", "/api/tasks/channel_pipeline/run")
    # Finding 2: a task CANCEL must hit the same (main) engine as its run.
    assert _should_forward("POST", "/api/tasks/m3u_change_monitor/cancel")
    assert _should_forward("POST", "/api/profile-conflict-reviews/42/accept")
    # Not allowlisted:
    assert not _should_forward("GET", "/api/m3u/accounts/5/group-settings")
    assert not _should_forward("PATCH", "/api/m3u/accounts")
    assert not _should_forward("POST", "/api/channels")
    assert not _should_forward("POST", "/api/m3u/refresh")          # bulk refresh (no poll) stays local
    assert not _should_forward("GET", "/api/tasks/m3u_change_monitor/run")
    assert not _should_forward("POST", "/api/tasks/x/run/extra")    # anchored — no sub-path
    assert not _should_forward("GET", "/api/profile-conflict-reviews/42/accept")


@pytest.mark.asyncio
async def test_subprocess_forwards_mutating_route_to_main_not_local():
    """In the subprocess, an allowlisted profile-mutating request is FORWARDED to
    main (localhost) and the LOCAL handler does NOT run."""
    factory, http_client = _fake_httpx(status=503, content=b'{"detail":"nope"}')
    call_next = AsyncMock()  # local handler — must NOT be called

    with patch("tls.https_server.is_https_subprocess", return_value=True), \
         patch("config.get_http_port", return_value=6100), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", factory):
        resp = await subprocess_proxy_middleware(
            _request("PATCH", "/api/m3u/accounts/5/group-settings"), call_next
        )

    call_next.assert_not_awaited()  # local write handler bypassed
    # Forwarded to main's local HTTP port, same method + path, and the status is
    # relayed verbatim (503 stays 503).
    assert http_client.request.await_args.args[0] == "PATCH"
    assert "127.0.0.1:6100/api/m3u/accounts/5/group-settings" in http_client.request.await_args.args[1]
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_subprocess_forwards_m3u_refresh_to_main_not_local():
    """GAP A: the single-account M3U refresh (which spawns the post-refresh poll
    -> full reconcile sweep) is FORWARDED to main; the local handler/poll does
    NOT run in the subprocess."""
    factory, http_client = _fake_httpx(status=200, content=b'{"ok":true}')
    call_next = AsyncMock()  # local refresh handler + poll spawn — must NOT run

    with patch("tls.https_server.is_https_subprocess", return_value=True), \
         patch("config.get_http_port", return_value=6100), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", factory):
        resp = await subprocess_proxy_middleware(
            _request("POST", "/api/m3u/refresh/5"), call_next
        )

    call_next.assert_not_awaited()
    assert http_client.request.await_args.args[0] == "POST"
    assert "127.0.0.1:6100/api/m3u/refresh/5" in http_client.request.await_args.args[1]
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_subprocess_forwards_task_run_to_main_not_local():
    """GAP B: a task run (m3u_change_monitor / channel_pipeline execute inline)
    is FORWARDED to main; the local run_task does NOT execute in the subprocess."""
    factory, http_client = _fake_httpx(status=202, content=b'{"queued":true}')
    call_next = AsyncMock()  # local run_task — must NOT execute

    with patch("tls.https_server.is_https_subprocess", return_value=True), \
         patch("config.get_http_port", return_value=6100), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", factory):
        resp = await subprocess_proxy_middleware(
            _request("POST", "/api/tasks/m3u_change_monitor/run"), call_next
        )

    call_next.assert_not_awaited()
    assert "127.0.0.1:6100/api/tasks/m3u_change_monitor/run" in http_client.request.await_args.args[1]
    assert resp.status_code == 202


@pytest.mark.parametrize("path", [
    "/api/auto-creation/run",
    "/api/auto-creation/rules/7/run",
])
@pytest.mark.asyncio
async def test_subprocess_forwards_auto_creation_alias_to_main(path):
    """Finding 1a: the deprecated /api/auto-creation alias of the channel-pipeline
    router runs the SAME assign-profile handler, so it MUST forward to main — not
    run its membership write locally in the subprocess."""
    factory, http_client = _fake_httpx(status=200, content=b'{"ok":true}')
    call_next = AsyncMock()  # local pipeline handler — must NOT run

    with patch("tls.https_server.is_https_subprocess", return_value=True), \
         patch("config.get_http_port", return_value=6100), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", factory):
        resp = await subprocess_proxy_middleware(_request("POST", path), call_next)

    call_next.assert_not_awaited()
    assert f"127.0.0.1:6100{path}" in http_client.request.await_args.args[1]
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_subprocess_forwards_task_cancel_to_main_not_local():
    """Finding 2: a task CANCEL must reach the SAME (main) engine as the run —
    a forwarded run tracked in main's _active_tasks can only be cancelled there
    (the subprocess has a DIFFERENT per-process _active_tasks)."""
    factory, http_client = _fake_httpx(status=200, content=b'{"cancelled":true}')
    call_next = AsyncMock()  # local cancel — must NOT run

    with patch("tls.https_server.is_https_subprocess", return_value=True), \
         patch("config.get_http_port", return_value=6100), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", factory):
        resp = await subprocess_proxy_middleware(
            _request("POST", "/api/tasks/m3u_change_monitor/cancel"), call_next
        )

    call_next.assert_not_awaited()
    assert "127.0.0.1:6100/api/tasks/m3u_change_monitor/cancel" in http_client.request.await_args.args[1]
    assert resp.status_code == 200


_REVERT_ROUTES = [
    f"/api/{mount}/executions/12/{action}"
    for mount in ("channel-pipeline", "auto-creation")
    for action in ("rollback", "restore-snapshot")
]


@pytest.mark.parametrize("path", _REVERT_ROUTES)
def test_allowlist_forwards_rollback_and_restore_on_both_mounts(path):
    # Bead hjtln.20 (review DI20-6): the one-revert-per-execution claim is
    # held in memory, so every rollback and snapshot restore must run in the
    # main process, wherever the request arrived.
    assert _should_forward("POST", path)
    assert not _should_forward("GET", path)
    assert not _should_forward("POST", path + "/extra")


# FastAPI parses ``execution_id: int`` from each of these as 12. Starlette
# hands the middleware the percent-decoded path, so ``%2012`` arrives as
# `` 12`` and ``12%20`` as ``12 `` (review DI20-7).
_INT_LOOKALIKE_IDS = ["+12", "12.0", "1_2", " 12", "12 "]


@pytest.mark.parametrize("execution_id", _INT_LOOKALIKE_IDS)
@pytest.mark.parametrize("mount", ["channel-pipeline", "auto-creation"])
@pytest.mark.parametrize("action", ["rollback", "restore-snapshot"])
def test_every_id_fastapi_reads_as_an_int_is_forwarded(execution_id, mount, action):
    path = f"/api/{mount}/executions/{execution_id}/{action}"
    assert _should_forward("POST", path)
    assert not _should_forward("POST", path + "/extra")


# Bead f88y3.23: the other forwarded routes with an int path param. Each
# handler declares that param as ``int`` (account_id, rule_id, review_id), so
# FastAPI serves every spelling in _INT_LOOKALIKE_IDS as the same id. A \d+
# pattern let those spellings run in this process instead of main, outside
# main's in-process lock for that route.
_INT_PARAM_ROUTES = [
    ("PATCH", "/api/m3u/accounts/{id}/group-settings"),
    ("POST", "/api/m3u/refresh/{id}"),
    ("POST", "/api/channel-pipeline/rules/{id}/run"),
    ("POST", "/api/auto-creation/rules/{id}/run"),
    ("POST", "/api/profile-conflict-reviews/{id}/accept"),
]


@pytest.mark.parametrize("raw_id", ["12", *_INT_LOOKALIKE_IDS])
@pytest.mark.parametrize("method,template", _INT_PARAM_ROUTES)
def test_every_int_param_spelling_is_forwarded(method, template, raw_id):
    path = template.format(id=raw_id)
    assert _should_forward(method, path)
    assert not _should_forward(method, path + "/extra")


def test_no_allowlist_entry_matches_ids_with_digits_only():
    # Any future \d-based id segment reopens the gap above.
    from tls.subprocess_proxy import _FORWARD_ALLOWLIST

    offenders = [p.pattern for _, p in _FORWARD_ALLOWLIST if r"\d" in p.pattern]
    assert offenders == []


# Every allowlist entry with a [^/]+ segment, as (method, template).
_WIDENED_ROUTES = [
    *_INT_PARAM_ROUTES,
    *[("POST", f"/api/{mount}/executions/{{id}}/{action}")
      for mount in ("channel-pipeline", "auto-creation")
      for action in ("rollback", "restore-snapshot")],
    ("POST", "/api/tasks/{id}/run"),
    ("POST", "/api/tasks/{id}/cancel"),
]


async def _forward(request):
    """Run the middleware in subprocess mode; return (call_next, client)."""
    factory, http_client = _fake_httpx()
    call_next = AsyncMock(return_value="LOCAL")
    with patch("tls.https_server.is_https_subprocess", return_value=True), \
         patch("config.get_http_port", return_value=6100), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", factory):
        await subprocess_proxy_middleware(request, call_next)
    return call_next, http_client


@pytest.mark.parametrize("segment", [".", ".."])
@pytest.mark.parametrize("method,template", _WIDENED_ROUTES)
def test_a_dot_segment_is_never_forwarded(method, template, segment):
    # TLS-1: httpx removes dot-segments, so /api/m3u/refresh/. would reach
    # main's refresh-all and rules/../run the full /run. Served locally
    # instead, where it fails as before (422/404).
    assert not _should_forward(method, template.format(id=segment))


@pytest.mark.parametrize("raw_id,decoded_id", [
    ("12", "12"), ("+12", "+12"), ("%2012", " 12"), ("12%20", "12 "), ("1_2", "1_2"),
])
@pytest.mark.parametrize("method,template", _WIDENED_ROUTES)
@pytest.mark.asyncio
async def test_main_receives_the_path_bytes_the_client_sent(method, template, raw_id, decoded_id):
    raw = template.format(id=raw_id)
    call_next, http_client = await _forward(_request(
        method, template.format(id=decoded_id), query="confirm=true",
        raw_path=raw.encode(),
    ))

    call_next.assert_not_awaited()
    assert http_client.request.await_args.args[1] == f"http://127.0.0.1:6100{raw}?confirm=true"


@pytest.mark.asyncio
async def test_an_encoded_percent_is_not_decoded_twice():
    # TLS-1: the client sent %252F (a literal "%2F" id). Re-encoding the
    # decoded path handed main "%2F", which it decodes to "/".
    call_next, http_client = await _forward(_request(
        "POST", "/api/m3u/refresh/%2F", raw_path=b"/api/m3u/refresh/%252F",
    ))

    call_next.assert_not_awaited()
    assert http_client.request.await_args.args[1] == "http://127.0.0.1:6100/api/m3u/refresh/%252F"


@pytest.mark.parametrize("method,template", _WIDENED_ROUTES + [
    ("POST", "/api/channel-pipeline/run"),
    ("POST", "/api/{id}/run/commit"),
])
def test_a_prefixed_path_is_not_forwarded(method, template):
    # TLS-4: pins the start anchor.
    path = template.format(id="channel-pipeline" if "{id}/run/commit" in template else "12")
    assert _should_forward(method, path)
    assert not _should_forward(method, "/x" + path)


@pytest.mark.asyncio
async def test_forwarded_headers_come_from_this_process_not_the_client():
    # TLS-2: main's uvicorn trusts X-Forwarded-* from loopback, which is
    # where every forwarded request comes from. A client's own values must
    # not reach it; main gets the real peer and the real scheme.
    _, http_client = await _forward(_request(
        "POST", "/api/m3u/refresh/5",
        extra_headers=[
            (b"x-forwarded-for", b"6.6.6.6"),
            (b"x-forwarded-proto", b"http"),
            (b"x-forwarded-host", b"evil.example"),
            (b"x-forwarded-port", b"80"),
            (b"forwarded", b"for=6.6.6.6;proto=http"),
            (b"cookie", b"session=s3cret"),
        ],
        client=("203.0.113.9", 51234),
    ))

    sent = {k.lower(): v for k, v in http_client.request.await_args.kwargs["headers"].items()}
    assert sent["x-forwarded-for"] == "203.0.113.9"
    assert sent["x-forwarded-proto"] == "https"
    assert "x-forwarded-host" not in sent
    assert "x-forwarded-port" not in sent
    assert "forwarded" not in sent
    assert sent["authorization"] == "Bearer tok"
    assert sent["cookie"] == "session=s3cret"
    assert "host" not in sent


@pytest.mark.parametrize("path", _REVERT_ROUTES)
@pytest.mark.asyncio
async def test_a_forwarded_rollback_relays_main_409_verbatim(path):
    """A second rollback refused in main (bead hjtln.20) reaches the HTTPS
    caller as the same 409 with the same body, the query string (confirm)
    is forwarded, and the local handler does not run."""
    body = b'{"detail":"A rollback of execution 12 is already in progress."}'
    factory, http_client = _fake_httpx(status=409, content=body)
    call_next = AsyncMock()

    with patch("tls.https_server.is_https_subprocess", return_value=True), \
         patch("config.get_http_port", return_value=6100), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", factory):
        resp = await subprocess_proxy_middleware(
            _request("POST", path, query="confirm=true"), call_next
        )

    call_next.assert_not_awaited()
    assert http_client.request.await_args.args[1] == f"http://127.0.0.1:6100{path}?confirm=true"
    assert resp.status_code == 409
    assert resp.body == body
    assert factory.call_args.kwargs.get("timeout", "MISSING") is None


@pytest.mark.asyncio
async def test_proxy_imposes_no_timeout_ceiling_on_forwarded_run():
    """Finding 2: the proxy imposes NO timeout ceiling (httpx timeout=None) — main's
    own request-timeout middleware is authoritative and EXEMPTS long task runs, so
    the proxy must NOT cut a legitimately long forwarded run to a false 502."""
    factory, _ = _fake_httpx(status=202, content=b'{"queued":true}')
    call_next = AsyncMock()

    with patch("tls.https_server.is_https_subprocess", return_value=True), \
         patch("config.get_http_port", return_value=6100), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", factory):
        await subprocess_proxy_middleware(
            _request("POST", "/api/tasks/m3u_change_monitor/run"), call_next
        )

    # The AsyncClient was constructed with NO ceiling — main decides the budget.
    assert factory.call_args.kwargs.get("timeout", "MISSING") is None


@pytest.mark.asyncio
async def test_subprocess_serves_non_mutating_route_locally():
    """A non-allowlisted route is served LOCALLY even in the subprocess."""
    factory, http_client = _fake_httpx()
    call_next = AsyncMock(return_value="LOCAL")

    with patch("tls.https_server.is_https_subprocess", return_value=True), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", factory):
        result = await subprocess_proxy_middleware(
            _request("GET", "/api/channels"), call_next
        )

    call_next.assert_awaited_once()
    http_client.request.assert_not_awaited()
    assert result == "LOCAL"


@pytest.mark.asyncio
async def test_main_process_never_forwards():
    """In the MAIN process a mutating request is served locally (no forward)."""
    factory, http_client = _fake_httpx()
    call_next = AsyncMock(return_value="LOCAL")

    with patch("tls.https_server.is_https_subprocess", return_value=False), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", factory):
        result = await subprocess_proxy_middleware(
            _request("PATCH", "/api/m3u/accounts/5/group-settings"), call_next
        )

    call_next.assert_awaited_once()
    http_client.request.assert_not_awaited()
    assert result == "LOCAL"


# Bead hjtln.28 (part 1): POST /run-selected runs the same pipeline as the
# forwarded /run, and takes part in the in-process revert/run mutex (bead
# hjtln.26). Served by the HTTPS process, a run started there would not see
# a rollback in flight in main, and the reverse.
_RUN_SELECTED = ["/api/channel-pipeline/run-selected", "/api/auto-creation/run-selected"]


@pytest.mark.parametrize("path", _RUN_SELECTED)
def test_run_selected_is_forwarded_on_both_mounts(path):
    assert _should_forward("POST", path)
    assert not _should_forward("GET", path)
    assert not _should_forward("POST", path + "/x")
    assert not _should_forward("POST", "/prefix" + path)


@pytest.mark.parametrize("path", _RUN_SELECTED)
@pytest.mark.asyncio
async def test_run_selected_runs_in_main_and_its_409_is_relayed(path):
    detail = b'{"detail":"Refused: a rollback is in progress"}'
    factory, http_client = _fake_httpx(status=409, content=detail)
    call_next = AsyncMock()  # the local handler must NOT start a run here

    with patch("tls.https_server.is_https_subprocess", return_value=True), \
         patch("config.get_http_port", return_value=6100), \
         patch("tls.subprocess_proxy.httpx.AsyncClient", factory):
        resp = await subprocess_proxy_middleware(_request("POST", path), call_next)

    call_next.assert_not_awaited()
    assert http_client.request.await_args.args[0] == "POST"
    assert http_client.request.await_args.args[1] == f"http://127.0.0.1:6100{path}"
    assert http_client.request.await_args.kwargs["content"] == b'{"x":1}'
    assert resp.status_code == 409
    assert resp.body == detail

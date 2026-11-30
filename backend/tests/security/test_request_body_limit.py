"""Request body size limits enforced before parsing (bead enhancedchannelmanager-d5ck7).

Starlette spools multipart FILE parts to disk with no size limit before a
handler runs, and FastAPI reads a JSON body in full before Pydantic's
``max_length`` applies. ``request_body_limit.RequestBodyLimitMiddleware``
refuses a declared ``Content-Length`` above the route limit before reading
anything, and counts streamed bytes so a body without ``Content-Length`` is
cut off one chunk past the limit at most.

Most tests drive ``main.app`` with raw ASGI messages so the number of body
bytes the server hands the application is counted exactly. An HTTP client
would buffer or read ahead and hide that number.
"""

import asyncio

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.websockets import WebSocket

import main
import request_body_limit
from request_body_limit import RequestBodyLimitMiddleware

VALIDATE_PATH = "/api/backup/validate"
BOUNDARY = "d5ck7boundary"
CHUNK = 64 * 1024


def _multipart(payload: bytes, *, field: str = "file", filename: str = "export.yaml") -> bytes:
    head = (
        "--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
        "Content-Type: application/x-yaml\r\n\r\n" % (BOUNDARY, field, filename)
    ).encode()
    return head + payload + ("\r\n--%s--\r\n" % BOUNDARY).encode()


class _Body:
    """An ASGI ``receive`` that serves body chunks and counts what it served."""

    def __init__(self, parts=None, *, head: bytes = b"", chunk: int = CHUNK):
        # ``parts`` is a finite body; ``None`` means an endless body of
        # ``chunk``-sized pieces after ``head``, always with more_body=True.
        self._parts = parts
        self._head = head
        self._chunk = chunk
        self._index = 0
        self.bytes_served = 0
        self.calls = 0
        self.done = asyncio.Event()

    async def receive(self):
        self.calls += 1
        if self._parts is None:
            piece = self._head if self._index == 0 and self._head else b"x" * self._chunk
            more = True
        elif self._index < len(self._parts):
            piece = self._parts[self._index]
            more = self._index < len(self._parts) - 1
        else:
            # Body finished: behave like a server waiting for a disconnect.
            await self.done.wait()
            return {"type": "http.disconnect"}
        self._index += 1
        self.bytes_served += len(piece)
        return {"type": "http.request", "body": piece, "more_body": more}


def _finite(body: bytes, chunk: int = CHUNK) -> _Body:
    return _Body([body[i:i + chunk] for i in range(0, len(body), chunk)] or [b""])


def _endless(chunk: int = CHUNK, head: bytes = b"") -> _Body:
    return _Body(None, head=head, chunk=chunk)


async def _post(app, path, receiver: _Body, *, content_length=None,
                content_type="multipart/form-data; boundary=" + BOUNDARY):
    headers = [(b"host", b"test"), (b"content-type", content_type.encode())]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
    }
    sent = []

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            receiver.done.set()

    await asyncio.wait_for(app(scope, receiver.receive, send), timeout=30)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], body


@pytest.fixture
def validate_calls(monkeypatch):
    """Record whether the /validate handler ever began reading its upload."""
    import routers.backup as backup

    calls = []
    original = backup._read_legacy_yaml_upload

    async def recording(file):
        calls.append(file.filename)
        return await original(file)

    monkeypatch.setattr(backup, "_read_legacy_yaml_upload", recording)
    return calls


@pytest.fixture
def small_validate_limit(monkeypatch):
    limit = 256 * 1024
    monkeypatch.setitem(request_body_limit.ROUTE_BODY_LIMITS, VALIDATE_PATH, limit)
    return limit


class TestRealApp:
    async def test_declared_length_over_limit_is_refused_before_any_read(
        self, async_client, small_validate_limit, validate_calls
    ):
        receiver = _finite(_multipart(b"x" * (small_validate_limit * 2)))
        status, body = await _post(
            main.app, VALIDATE_PATH, receiver, content_length=small_validate_limit * 2 + 200
        )
        assert status == 413
        assert b"too large" in body.lower()
        assert receiver.calls == 0
        assert receiver.bytes_served == 0
        assert validate_calls == []

    async def test_streamed_body_without_length_is_cut_off_one_chunk_past_limit(
        self, async_client, small_validate_limit, validate_calls
    ):
        # A real multipart head, then file bytes forever: this is the shape
        # Starlette spools to disk without a limit.
        head = _multipart(b"")[: -len("\r\n--%s--\r\n" % BOUNDARY)]
        receiver = _endless(head=head)
        status, _ = await _post(main.app, VALIDATE_PATH, receiver)
        assert status == 413
        assert receiver.bytes_served <= small_validate_limit + CHUNK
        assert validate_calls == []

    async def test_body_exactly_at_limit_passes(self, async_client, monkeypatch, validate_calls):
        body = _multipart(b"ecm_export: {version: '0.18.2'}\n")
        monkeypatch.setitem(request_body_limit.ROUTE_BODY_LIMITS, VALIDATE_PATH, len(body))
        status, _ = await _post(main.app, VALIDATE_PATH, _finite(body), content_length=len(body))
        assert status == 200
        assert validate_calls == ["export.yaml"]

        streamed = _finite(body, chunk=7)
        status, _ = await _post(main.app, VALIDATE_PATH, streamed)
        assert status == 200

    async def test_one_byte_over_limit_is_refused(self, async_client, monkeypatch, validate_calls):
        body = _multipart(b"ecm_export: {version: '0.18.2'}\n")
        monkeypatch.setitem(request_body_limit.ROUTE_BODY_LIMITS, VALIDATE_PATH, len(body) - 1)
        status, _ = await _post(main.app, VALIDATE_PATH, _finite(body, chunk=7))
        assert status == 413
        assert validate_calls == []

    async def test_json_body_over_default_is_refused_before_parsing(self, async_client, monkeypatch):
        monkeypatch.setattr(request_body_limit, "DEFAULT_BODY_LIMIT_BYTES", 1024)
        receiver = _endless()
        status, _ = await _post(
            main.app, "/api/tags/import", receiver, content_type="application/json"
        )
        assert status == 413
        assert receiver.bytes_served <= 1024 + CHUNK

    async def test_normal_requests_are_unaffected(self, async_client):
        assert (await async_client.get("/api/health")).status_code == 200
        response = await async_client.post(
            VALIDATE_PATH,
            files={"file": ("export.yaml", b"ecm_export: {version: '0.18.2'}\n", "application/x-yaml")},
        )
        assert response.status_code == 200
        assert response.json()["valid"] is True

    async def test_unauthenticated_request_is_refused_by_auth_first(
        self, async_client, monkeypatch, small_validate_limit, validate_calls
    ):
        class _AuthOn:
            require_auth = True
            setup_complete = True

        class _Settings:
            mcp_api_key = None

        monkeypatch.setattr(main, "get_auth_settings", lambda: _AuthOn())
        monkeypatch.setattr(main, "get_settings", lambda: _Settings())
        monkeypatch.setattr(main, "get_token_from_request", lambda request: None)
        receiver = _finite(_multipart(b"x" * (small_validate_limit * 2)))
        status, _ = await _post(
            main.app, VALIDATE_PATH, receiver, content_length=small_validate_limit * 2 + 200
        )
        assert status == 401
        assert receiver.calls == 0

    def test_route_limits_match_the_in_handler_caps(self):
        import dbas.importers.logos as logos
        import routers.backup as backup
        import routers.channel_pipeline as channel_pipeline

        envelope = request_body_limit.MULTIPART_ENVELOPE_BYTES
        limits = request_body_limit.ROUTE_BODY_LIMITS
        restore = backup._RESTORE_MAX_UPLOAD_BYTES + envelope
        yaml_cap = backup._LEGACY_YAML_MAX_UPLOAD_BYTES + envelope
        bundle = channel_pipeline._BUNDLE_MAX_UPLOAD_BYTES + envelope
        assert limits["/api/backup/restore"] == restore
        assert limits["/api/backup/restore-initial"] == restore
        assert limits["/api/backup/restore-dbas"] == restore
        assert limits["/api/backup/validate"] == yaml_cap
        assert limits["/api/backup/restore-yaml"] == yaml_cap
        assert limits["/api/channel-pipeline/rules/analyze/from-bundle"] == bundle
        assert limits["/api/auto-creation/rules/analyze/from-bundle"] == bundle
        assert limits["/api/channels/logos/upload"] == logos.MAX_LOGO_BYTES + envelope
        assert "/api/m3u/upload" in limits
        # Every limit an upload route relies on is above the global default
        # only where a handler cap justifies it.
        assert request_body_limit.DEFAULT_BODY_LIMIT_BYTES == 32 * 1024 * 1024

    def test_unauthenticated_exempt_routes_get_tight_limits(self):
        """Every AUTH_EXEMPT_PATHS entry is pinned small; the list is derived."""
        limits = request_body_limit.ROUTE_BODY_LIMITS
        assert request_body_limit.UNAUTHENTICATED_BODY_LIMIT_BYTES == 64 * 1024
        assert request_body_limit.SESSION_START_BODY_LIMIT_BYTES == 4 * 1024
        for path in main.AUTH_EXEMPT_PATHS:
            expected = (
                request_body_limit.SESSION_START_BODY_LIMIT_BYTES
                if path == "/api/session-start"
                else request_body_limit.UNAUTHENTICATED_BODY_LIMIT_BYTES
            )
            assert limits[path] == expected, path
        # restore-initial is reachable before setup but is not exempt; it
        # keeps the restore cap.
        assert "/api/backup/restore-initial" not in main.AUTH_EXEMPT_PATHS
        assert limits["/api/backup/restore-initial"] > 1024 * 1024 * 1024

    def test_derived_from_the_live_exempt_set(self, monkeypatch):
        monkeypatch.setattr(main, "AUTH_EXEMPT_PATHS", main.AUTH_EXEMPT_PATHS | {"/api/new-public"})
        assert main._request_body_route_limits()["/api/new-public"] == (
            request_body_limit.UNAUTHENTICATED_BODY_LIMIT_BYTES
        )

    async def test_anonymous_one_mib_login_is_cut_off_at_the_tight_limit(
        self, async_client, monkeypatch
    ):
        class _AuthOn:
            require_auth = True
            setup_complete = True

        class _Settings:
            mcp_api_key = None

        monkeypatch.setattr(main, "get_auth_settings", lambda: _AuthOn())
        monkeypatch.setattr(main, "get_settings", lambda: _Settings())
        limit = request_body_limit.UNAUTHENTICATED_BODY_LIMIT_BYTES

        receiver = _endless(chunk=CHUNK)
        status, _ = await _post(
            main.app, "/api/auth/login", receiver, content_type="application/json"
        )
        assert status == 413
        assert receiver.bytes_served <= limit + CHUNK
        assert receiver.bytes_served < 1024 * 1024

        declared = _finite(b"x" * (1024 * 1024))
        status, _ = await _post(
            main.app, "/api/auth/login", declared,
            content_length=1024 * 1024, content_type="application/json",
        )
        assert status == 413
        assert declared.bytes_served == 0

    def test_instances_bracket_auth_middleware(self):
        """Outer lazy instance, then auth, then the inner eager instance."""
        stack = main.app.user_middleware  # outermost first
        positions = {}
        for index, entry in enumerate(stack):
            if entry.cls is RequestBodyLimitMiddleware:
                positions[entry.kwargs["refuse_declared_length"]] = index
            elif entry.kwargs.get("dispatch") is main.auth_middleware:
                positions["auth"] = index
        assert positions[False] < positions["auth"] < positions[True]

    def test_trailing_slash_uses_the_same_route_limit(self):
        middleware = RequestBodyLimitMiddleware(None)
        assert middleware.limit_for("/api/backup/validate/") == middleware.limit_for(
            "/api/backup/validate"
        )


def _mini_app(*, eager: bool = True, limit: int = 1024):
    app = FastAPI()

    @app.post("/echo-stream")
    async def echo_stream(request: Request):
        body = await request.body()

        async def chunks():
            for i in range(3):
                yield body + b"|%d" % i

        return StreamingResponse(chunks(), media_type="text/plain")

    @app.post("/swallow")
    async def swallow(request: Request):
        try:
            await request.json()
        except Exception:
            return JSONResponse({"detail": "bad"}, status_code=400)
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        message = await websocket.receive_text()
        await websocket.send_text("echo:" + message)
        await websocket.close()

    return RequestBodyLimitMiddleware(
        app, default_limit=limit, route_limits={}, refuse_declared_length=eager
    )


class TestMiddlewareContract:
    def test_websocket_passes_through(self):
        with TestClient(_mini_app()) as client:
            with client.websocket_connect("/ws") as websocket:
                websocket.send_text("x" * 5000)
                assert websocket.receive_text() == "echo:" + "x" * 5000

    def test_streaming_response_is_delivered_whole(self):
        with TestClient(_mini_app()) as client:
            response = client.post("/echo-stream", content=b"abc")
        assert response.status_code == 200
        assert response.text == "abc|0abc|1abc|2"

    async def test_handler_that_swallows_the_refusal_still_answers_413(self):
        receiver = _endless(chunk=512)
        status, _ = await _post(_mini_app(), "/swallow", receiver, content_type="application/json")
        assert status == 413
        assert receiver.bytes_served <= 1024 + 512

    async def test_app_that_swallows_the_refusal_and_sends_nothing_still_answers_413(self):
        async def swallow_silently(scope, receive, send):
            try:
                while True:
                    await receive()
            except Exception:
                return  # no response at all

        receiver = _endless(chunk=512)
        app = RequestBodyLimitMiddleware(swallow_silently, default_limit=1024, route_limits={})
        status, body = await _post(app, "/x", receiver, content_type="application/json")
        assert status == 413
        assert b"too large" in body.lower()
        assert receiver.bytes_served <= 1024 + 512

    async def test_lazy_instance_bounds_a_body_read_by_an_outer_layer(self):
        """The instance outside auth bounds auth's own body read (MCP claim check)."""
        reads = []

        class ReadsBody(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                reads.append(len(await request.body()))
                return await call_next(request)

        inner = FastAPI()

        @inner.post("/x")
        async def x():
            return {"ok": True}

        inner.add_middleware(ReadsBody)
        app = RequestBodyLimitMiddleware(
            inner, default_limit=1024, route_limits={}, refuse_declared_length=False
        )
        receiver = _endless(chunk=512)
        status, _ = await _post(app, "/x", receiver, content_type="application/json")
        assert status == 413
        assert receiver.bytes_served <= 1024 + 512
        assert reads == []

    async def test_lazy_instance_refuses_declared_length_at_first_read_only(self):
        inner = FastAPI()

        @inner.post("/x")
        async def x():
            return {"ok": True}

        app = RequestBodyLimitMiddleware(
            inner, default_limit=10, route_limits={}, refuse_declared_length=False
        )
        receiver = _finite(b"y" * 100)
        status, _ = await _post(app, "/x", receiver, content_length=100,
                                content_type="application/json")
        # No layer read the body, so nothing was refused and nothing was read.
        assert status == 200
        assert receiver.bytes_served == 0

        async def reads(scope, receive, send):
            await receive()

        app = RequestBodyLimitMiddleware(
            reads, default_limit=10, route_limits={}, refuse_declared_length=False
        )
        receiver = _finite(b"y" * 100)
        status, _ = await _post(app, "/x", receiver, content_length=100,
                                content_type="application/json")
        assert status == 413
        assert receiver.bytes_served == 0

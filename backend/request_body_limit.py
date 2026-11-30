"""Per-route request body limits, enforced before the body is parsed.

Bead enhancedchannelmanager-d5ck7. Starlette writes multipart FILE parts to a
``SpooledTemporaryFile`` with no size limit before a handler runs, and FastAPI
reads and parses a JSON body in full before Pydantic's ``max_length`` applies.
The capped readers inside the upload handlers bound memory, not what the server
receives: without this layer a 50 GB upload can fill the temp disk.

``RequestBodyLimitMiddleware`` is pure ASGI. For every HTTP request it:

1. looks up the limit for the request path (``ROUTE_BODY_LIMITS``, else
   ``DEFAULT_BODY_LIMIT_BYTES``);
2. refuses a declared ``Content-Length`` above that limit with 413 before
   reading a single body byte (``refuse_declared_length=True``), or, in the
   lazy mode, at the first attempt to read the body;
3. wraps ``receive`` and counts body bytes as they arrive. The chunk that
   crosses the limit is never handed on: the wrapper raises
   :class:`RequestBodyTooLarge` instead, and every later read raises too. At
   most the limit plus one server chunk is ever read from the connection.

A handler can catch that exception and answer with something else (a 400 from
a broad ``except``, say). Once the limit has been crossed, the middleware
replaces whatever response the application starts with its own 413, so the
refusal is the same everywhere.

WebSocket and lifespan scopes pass through untouched. Responses, streaming ones
included, are not inspected or buffered.

``main.py`` registers two instances around ``auth_middleware``; see the
comment there for the ordering.
"""

import json
import logging
from typing import Mapping, Optional

from fastapi import HTTPException

logger = logging.getLogger(__name__)

# DEFAULTED (PO to review), bead d5ck7. Every route without its own entry gets
# this. ECM has no pre-existing global request-size setting; the largest
# capped JSON field is the YAML import ``yaml_content`` at IMPORT_MAX_CHARS
# (4 Mi characters), which JSON-escapes to at most about 24 MiB. 32 MiB keeps
# that and large bulk-commit / bulk-update bodies working while bounding every
# other JSON and form body.
DEFAULT_BODY_LIMIT_BYTES = 32 * 1024 * 1024

# DEFAULTED (PO to review). Routes in main.AUTH_EXEMPT_PATHS answer anonymous
# callers, so they must not buffer up to the 32 MiB default before their own
# checks run. Their bodies are credentials, a setup form or a reset token:
# 64 KiB is far above any of those.
UNAUTHENTICATED_BODY_LIMIT_BYTES = 64 * 1024

# DEFAULTED (PO to review). /api/session-start takes one UUID and enforces a
# 256-byte cap itself, but only after reading the whole body. 4 KiB bounds that
# read and still leaves the handler's own 413 (and its log line) to decide
# anything between 256 bytes and 4 KiB.
SESSION_START_BODY_LIMIT_BYTES = 4 * 1024

# Multipart framing around an uploaded file: boundaries, part headers and any
# small form fields sent beside it. Route limits are the handler's file cap
# plus this, so a file exactly at the handler cap is still accepted here and
# refused, if at all, by the handler's own check. 1 MiB matches Starlette's
# default ``max_part_size`` for non-file fields.
MULTIPART_ENVELOPE_BYTES = 1024 * 1024

# Path -> byte limit. ``main.py`` fills this after the routers are imported, so
# each value is computed from the handler constant it mirrors. Read at request
# time, so tests can override one entry with ``monkeypatch.setitem``.
ROUTE_BODY_LIMITS: dict[str, int] = {}


class RequestBodyTooLarge(HTTPException):
    """The request body crossed the route's limit.

    A ``fastapi.HTTPException`` so FastAPI's body parsing and handlers written
    as ``except HTTPException: raise`` pass it through unchanged.
    """

    def __init__(self, limit: int):
        super().__init__(status_code=413, detail=_detail(limit))
        self.limit = limit


def _detail(limit: int) -> str:
    return "Request body too large (limit %d bytes)" % limit


def _declared_length(headers) -> Optional[int]:
    """The request's ``Content-Length``, or ``None`` if absent or unusable.

    An unusable value is not refused here: the streamed byte count still
    enforces the limit, and the server has already validated framing.
    """
    for name, value in headers:
        if name.lower() == b"content-length":
            try:
                length = int(value)
            except ValueError:
                return None
            return length if length >= 0 else None
    return None


async def _send_refusal(send, limit: int) -> None:
    body = json.dumps({"detail": _detail(limit), "max_bytes": limit}).encode()
    await send({
        "type": "http.response.start",
        "status": 413,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            # The unread remainder of the body is still on the connection.
            (b"connection", b"close"),
        ],
    })
    await send({"type": "http.response.body", "body": body, "more_body": False})


class RequestBodyLimitMiddleware:
    """Refuse request bodies over the per-route limit before they are parsed.

    Args:
        app: The ASGI application to wrap.
        default_limit: Limit for paths without an entry. ``None`` reads
            :data:`DEFAULT_BODY_LIMIT_BYTES` at request time.
        route_limits: Exact path -> limit. ``None`` reads
            :data:`ROUTE_BODY_LIMITS` at request time.
        refuse_declared_length: True refuses an over-limit ``Content-Length``
            before the application runs. False defers that refusal to the
            first read of the body, so a layer inside this one that answers
            without reading (auth's 401) answers first.
    """

    def __init__(
        self,
        app,
        *,
        default_limit: Optional[int] = None,
        route_limits: Optional[Mapping[str, int]] = None,
        refuse_declared_length: bool = True,
    ):
        self.app = app
        self._default_limit = default_limit
        self._route_limits = route_limits
        self._eager = refuse_declared_length

    def limit_for(self, path: str) -> int:
        routes = ROUTE_BODY_LIMITS if self._route_limits is None else self._route_limits
        default = DEFAULT_BODY_LIMIT_BYTES if self._default_limit is None else self._default_limit
        key = path.rstrip("/") or "/"
        return routes.get(key, default)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self.limit_for(scope["path"])
        declared = _declared_length(scope.get("headers") or [])
        declared_over = declared is not None and declared > limit
        method = scope.get("method", "")
        path = scope["path"]

        if declared_over and self._eager:
            logger.warning(
                "[BODY-LIMIT] Refused %s %s: Content-Length %d exceeds %d bytes",
                method, path, declared, limit,
            )
            await _send_refusal(send, limit)
            return

        received = 0
        exceeded = False
        app_started = False
        refusal_sent = False

        async def limited_receive():
            nonlocal received, exceeded
            if exceeded:
                raise RequestBodyTooLarge(limit)
            if declared_over:
                exceeded = True
                logger.warning(
                    "[BODY-LIMIT] Refused %s %s: Content-Length %d exceeds %d bytes",
                    method, path, declared, limit,
                )
                raise RequestBodyTooLarge(limit)
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    logger.warning(
                        "[BODY-LIMIT] Refused %s %s: streamed body exceeds %d bytes",
                        method, path, limit,
                    )
                    raise RequestBodyTooLarge(limit)
            return message

        async def guarded_send(message):
            nonlocal app_started, refusal_sent
            if exceeded and not app_started:
                # Whatever the application answers after the limit was
                # crossed, the client gets the 413.
                if not refusal_sent:
                    refusal_sent = True
                    await _send_refusal(send, limit)
                return
            if message["type"] == "http.response.start":
                app_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if not exceeded or app_started:
                raise
            if not refusal_sent:
                refusal_sent = True
                await _send_refusal(send, limit)
            return
        # The application caught the refusal and returned without answering;
        # without this the server would send its generic 500.
        if exceeded and not refusal_sent and not app_started:
            refusal_sent = True
            await _send_refusal(send, limit)

"""ECM MCP Server — exposes Enhanced Channel Manager operations as MCP tools.

Runs as a standalone Streamable HTTP server that Claude Desktop/Code can connect
to (single ``/mcp`` endpoint, session carried via the ``Mcp-Session-Id`` header).
Communicates with the ECM backend via HTTP API using an API key for auth.
"""
import contextlib
import hmac
import ipaddress
import logging

import log_redaction
from config import (
    MCP_ALLOWED_HOSTS,
    MCP_ALLOWED_ORIGINS,
    MCP_BIND_ADDRESS,
    MCP_PORT,
    MCP_REQUIRE_HTTPS,
    MCP_TRUSTED_PROXY_IPS,
    get_mcp_api_key,
    get_mcp_api_key_status,
    get_mcp_backend_credentials_status,
    normalize_mcp_allowed_host,
)
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings as FastMCPSettings
from mcp.server.transport_security import TransportSecuritySettings

# MCP OAuth offering RETIRED (bd-9axgc). The OAuth Resource-Server verify path
# (oauth_rs.verify_oauth_token), the RFC 9728 discovery module (oauth_discovery),
# and the config OAuth helpers (get_signing_key / get_signing_key_status /
# get_oauth_allow_insecure / OAUTH_ISSUER / MCP_RESOURCE_URL) were REMOVED with
# the feature. The only symbol still needed from oauth_rs is ``looks_like_jwt``,
# used to SHAPE-classify and REJECT JWT-shaped Bearer tokens (so they can never
# fall through to the static-key path — CD1 no-fail-cascade).
from oauth_rs import looks_like_jwt
from resources import register_all_resources
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route
from tools import register_all_tools

# Configure logging: every line, and any uncaught traceback, is scrubbed of
# credentials before it reaches the container log (enhancedchannelmanager-f88y3.32).
log_redaction.install_logging(level=logging.INFO)
logger = logging.getLogger(__name__)

# Create MCP server using the high-level FastMCP API.
#
# MCP 1.29.0 leaves Settings.lifespan as an unresolved forward reference even
# after its module has finished importing. Rebuild that dependency model before
# FastMCP constructs it so pydantic-settings can inspect the field correctly.
FastMCPSettings.model_rebuild()

_MCP_SDK_ALLOWED_HOSTS = [
    variant
    for host in MCP_ALLOWED_HOSTS
    for variant in (host, f"{host}:*")
]

# The home-lab defaults admit loopback and the canonical Compose service name.
# Operators serving the sidecar at a LAN IP/hostname add it explicitly through
# MCP_ALLOWED_HOSTS. The SDK performs the same check again at the transport
# boundary, so a future outer-app routing change cannot silently remove it.
mcp = FastMCP(
    "ecm-mcp",
    instructions=(
        "You are connected to ECM (Enhanced Channel Manager), an IPTV channel "
        "management system. You can list, create, update, and delete channels, "
        "manage M3U accounts, EPG sources, run auto-creation pipelines, probe "
        "stream health, view statistics, and more."
    ),
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_MCP_SDK_ALLOWED_HOSTS,
        allowed_origins=list(MCP_ALLOWED_ORIGINS),
    ),
)

# Register tools and resources
register_all_tools(mcp)
register_all_resources(mcp)


#: The 401 challenge header (RFC 6750). Signals that a Bearer credential is
#: required. The supported credential is the static MCP API key presented as
#: a non-JWT-shaped ``Bearer <key>`` (OAuth retired — bd-9axgc).
_WWW_AUTHENTICATE = {"WWW-Authenticate": "Bearer"}


class MCPSafeAccessLogMiddleware:
    """Log bounded request metadata without raw targets, headers, or bodies."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _route_class(scope) -> str:
        path = scope.get("path")
        if path == "/health":
            return "health"
        if path == "/mcp":
            return "mcp"
        return "other"

    @staticmethod
    def _method_class(scope) -> str:
        method = scope.get("method")
        if method in {"GET", "POST", "DELETE", "OPTIONS", "HEAD"}:
            return method
        return "OTHER"

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        status_code = 500

        async def capture_status(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture_status)
        finally:
            # Both fields come from fixed vocabularies. Never interpolate a
            # raw request target: decoded paths can still carry control chars.
            logger.info(
                "[MCP-ACCESS] request method=%s route=%s status=%d",
                self._method_class(scope),
                self._route_class(scope),
                int(status_code),
            )


class MCPTransportSecurityMiddleware:
    """Enforce exact browser origins and HTTPS for protected remote traffic."""

    def __init__(self, app, allowed_origins: tuple[str, ...], require_https: bool):
        self.app = app
        self.allowed_origins = frozenset(allowed_origins)
        self.require_https = require_https

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        origin = headers.get("origin")
        if origin is not None and origin not in self.allowed_origins:
            response = PlainTextResponse("Invalid Origin header", status_code=403)
            await response(scope, receive, send)
            return

        if (
            self.require_https
            and scope.get("path") != "/health"
            and scope.get("scheme") != "https"
        ):
            response = JSONResponse(
                {"error": "HTTPS is required for remote MCP access"},
                status_code=400,
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _validated_request_host(host_header: str) -> str | None:
    """Return the normalized hostname when an HTTP Host authority is valid."""
    if not host_header or any(character.isspace() for character in host_header):
        return None

    hostname: str
    remainder: str
    if host_header.startswith("["):
        closing_bracket = host_header.find("]")
        if closing_bracket < 0:
            return None
        hostname = host_header[: closing_bracket + 1]
        remainder = host_header[closing_bracket + 1 :]
        try:
            ipaddress.IPv6Address(hostname[1:-1])
        except ValueError:
            return None
    else:
        if host_header.count(":") > 1:
            return None
        hostname, separator, port = host_header.partition(":")
        remainder = f":{port}" if separator else ""

    if remainder:
        if not remainder.startswith(":"):
            return None
        port = remainder[1:]
        if not port.isascii() or not port.isdigit() or int(port) > 65535:
            return None

    try:
        return normalize_mcp_allowed_host(hostname)
    except ValueError:
        return None


class MCPAllowedHostMiddleware:
    """Reject malformed/untrusted Host values before Starlette routing.

    Starlette's generic TrustedHostMiddleware splits on the first colon, which
    cannot correctly validate bracketed IPv6 authorities. This small MCP-only
    boundary validates the full RFC-style authority and compares the normalized
    hostname against the configured exact allowlist.
    """

    def __init__(self, app, allowed_hosts: tuple[str, ...]) -> None:
        self.app = app
        self.allowed_hosts = frozenset(allowed_hosts)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        host = _validated_request_host(Headers(scope=scope).get("host", ""))
        if host not in self.allowed_hosts:
            response = PlainTextResponse("Invalid Host header", status_code=400)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class APIKeyAuthMiddleware(BaseHTTPMiddleware):
    """Static-key auth for the MCP RS. OAuth offering RETIRED (bd-9axgc).

    The MCP OAuth offering was retired by policy decision (bd-9axgc): ECM no longer
    accepts OAuth 2.1 Bearer tokens for MCP. The ONLY supported credential is
    a non-JWT-shaped ``Bearer <key>``. Query-string credentials are rejected
    because request targets leak into logs, histories, and intermediary URLs.

    Routing (decided pre-validation, preserving the CD1 no-fail-cascade
    invariant — a JWT-shaped Bearer must NEVER be compared to the static key):
      - ``Authorization: Bearer <JWT-shaped>`` (3 base64url segments, header
        JSON with ``alg``) → **REJECTED 401**. OAuth/JWT-shaped tokens are no
        longer accepted; the request is NEVER tried against the static key
        (no fail-cascade leakage).
      - ``Bearer <non-JWT-shaped>`` → **static-key path**.
      - ``?api_key=<value>`` → rejected; credentials never belong in URLs.
      - Neither → 401 + ``WWW-Authenticate: Bearer``.

    The OAuth verify path (``oauth_rs.verify_oauth_token``) and the RFC 9728
    discovery endpoint were REMOVED with the feature (bd-9axgc).

    ``/health`` stays public (exempt below). With the Streamable HTTP transport
    every POST and the SSE GET hit the single ``/mcp`` endpoint, so auth is
    checked per request; the static key is re-read from disk per call so
    rotation takes effect without a restart.
    """

    async def dispatch(self, request, call_next):
        # ``scope["path"]`` is the trusted path Uvicorn decoded from the HTTP
        # request target. Never derive an auth exemption from ``request.url``:
        # Starlette <=1.0.0 allowed a malformed Host header to poison its path
        # and make a routed /mcp request appear to be /health (CVE-2026-48710).
        path = request.scope.get("path", "")

        # Health endpoint is always public
        if path == "/health":
            return await call_next(request)

        if "api_key" in request.query_params:
            return JSONResponse(
                {
                    "error": (
                        "Query credentials are not accepted. Use the "
                        "Authorization Bearer header."
                    )
                },
                status_code=400,
            )

        # ── SHAPE CLASSIFICATION (before any validation — CD1 no-fail-cascade) ──
        # RFC 6750 §2.1: the "Bearer" auth-scheme token is case-insensitive and
        # the credential is whitespace-trimmed. Parse leniently so a well-formed
        # request from a spec-compliant client is never rejected on a casing nit
        # (LOW-2 hardening, bd-i3axt); a malformed/absent header still fails safe.
        auth_header = request.headers.get("authorization", "")
        bearer_value = ""
        scheme, _, credential = auth_header.partition(" ")
        if scheme.lower() == "bearer":
            bearer_value = credential.strip()

        if bearer_value and looks_like_jwt(bearer_value):
            # JWT-shaped Bearer → OAuth offering RETIRED (bd-9axgc). Reject with
            # a uniform 401 and NEVER fall through to the static-key check (CD1):
            # an attacker who presents a JWT-shaped value must not be able to
            # have it re-interpreted as a static key. We log only that an OAuth
            # token was rejected — never the token value (CodeQL #1604).
            logger.warning("[MCP] OAuth/JWT-shaped Bearer rejected: MCP OAuth offering retired (bd-9axgc)")
            return JSONResponse(
                {
                    "error": (
                        "OAuth is not supported. Use the static MCP credential "
                        "as an Authorization Bearer header."
                    )
                },
                status_code=401,
                headers=_WWW_AUTHENTICATE,
            )

        # Not JWT-shaped → static-key path ONLY (the supported method).
        return await self._handle_static_key(request, bearer_value, call_next)

    async def _handle_static_key(self, request, bearer_value, call_next):
        """Static-key-only path — existing behavior, PO-locked permanent (EP2)."""
        expected_key = get_mcp_api_key()
        if not expected_key:
            logger.warning("[MCP] Connection rejected: no MCP API key configured in ECM")
            return JSONResponse(
                {"error": "MCP API key not configured. Generate one in ECM Settings."},
                status_code=503,
            )

        api_key = bearer_value

        if not api_key:
            # No credential at all → 401 with the OAuth bootstrap challenge.
            return JSONResponse(
                {"error": "Authentication required"},
                status_code=401,
                headers=_WWW_AUTHENTICATE,
            )

        # Constant-time compare to avoid a timing oracle on the static key
        # (bd-i3axt LOW-1). ``expected_key`` is already known non-empty (guarded
        # above) and ``api_key`` is non-empty here, so compare_digest never sees
        # None; a length/charset mismatch fails closed without leaking timing.
        if not hmac.compare_digest(api_key, expected_key):
            logger.warning("[MCP] Connection rejected: invalid API key")
            return JSONResponse(
                {"error": "Invalid API key"},
                status_code=401,
                headers=_WWW_AUTHENTICATE,
            )

        # Success. AC5: distinguish the auth method in logs.
        logger.info("[MCP] Authenticated request auth_method=static_key")
        return await call_next(request)


async def handle_health(request):
    """Health check endpoint.

    Self-diagnosing /health (bd-ix1g6): in addition to the boolean
    ``api_key_configured`` flag, we surface ``api_key_status`` — a machine-
    readable reason that distinguishes the ways a key can be missing (no
    credential projection, unreadable/malformed projection, empty projection).
    This lets an operator (and the ECM Settings UI's MCP Server Status panel)
    diagnose a misconfigured deployment without container shell access.

    MCP OAuth offering RETIRED (bd-9axgc): the previously-reported
    ``signing_key_status`` / ``signing_key_hint`` OAuth fields were REMOVED —
    OAuth Bearer-JWT auth is no longer accepted, so signing-secret readiness is
    irrelevant. Only the static-key (``api_key_*``) diagnostics remain.
    """
    api_key, status = get_mcp_api_key_status()
    configured = bool(api_key)
    service_status = get_mcp_backend_credentials_status()
    ready = configured and service_status == "ok"

    # Pick a hint tailored to the specific failure mode so the user sees a
    # remediation matching the actual cause, not a one-size-fits-all message.
    setup_hints = {
        "file_not_found": (
            "ECM could not publish the MCP credential. Verify both containers "
            "mount the dedicated ecm-mcp-secrets volume with matching "
            "PUID/PGID, then restart ECM."
        ),
        "invalid_key": (
            "The dedicated MCP credential projection is unreadable or "
            "malformed. Confirm the sidecar runs under the same PUID/PGID as "
            "ECM, then regenerate the key in ECM Settings > MCP Integration."
        ),
        "field_empty": (
            "No MCP API key configured. Generate one in ECM Settings > "
            "MCP Integration."
        ),
    }

    response = {
        "status": "ok" if ready else "not_ready",
        "server": "ecm-mcp",
        "transport": "streamable-http",
        "api_key_configured": configured,
        "api_key_status": status,
        "backend_service_ready": service_status == "ok",
        "backend_service_status": service_status,
        "tools_available": len(mcp._tool_manager.list_tools()),
        "resources_available": len(mcp._resource_manager.list_resources()),
    }
    if not configured and status in setup_hints:
        response["setup_hint"] = setup_hints[status]
    return JSONResponse(response, status_code=200 if ready else 503)


# MCP OAuth offering RETIRED (bd-9axgc). ``handle_protected_resource`` (RFC 9728
# /.well-known/oauth-protected-resource discovery) and
# ``_log_oauth_discovery_posture`` (the one-per-startup discovery WARN) were
# REMOVED with the feature — the RS no longer advertises an OAuth Authorization
# Server, and the oauth_discovery module was deleted.


# The StreamableHTTP transport needs mcp.session_manager.run() active for the
# lifetime of the app. streamable_http_app() wires that up via its own lifespan,
# but Starlette does NOT propagate a Mounted sub-app's lifespan — so the outer
# app must run the session manager itself.
streamable_app = mcp.streamable_http_app()


def mcp_http_middleware() -> list[Middleware]:
    """Build the outer HTTP security stack used by production and E2E tests.

    Authentication deliberately runs first: an unauthenticated poisoned /mcp
    request receives the same 401 as any other missing-credential request.
    Requests admitted by auth, plus public /health requests, then pass through
    strict Host validation before routing.
    """
    return [
        Middleware(MCPSafeAccessLogMiddleware),
        Middleware(
            MCPTransportSecurityMiddleware,
            allowed_origins=MCP_ALLOWED_ORIGINS,
            require_https=MCP_REQUIRE_HTTPS,
        ),
        Middleware(APIKeyAuthMiddleware),
        Middleware(MCPAllowedHostMiddleware, allowed_hosts=MCP_ALLOWED_HOSTS),
    ]


@contextlib.asynccontextmanager
async def lifespan(app):
    # MCP OAuth offering RETIRED (bd-9axgc): the one-per-startup OAuth discovery
    # posture WARN was removed with the discovery endpoint.
    async with mcp.session_manager.run():
        yield


app = Starlette(
    routes=[
        Route("/health", endpoint=handle_health),
        # MCP OAuth offering RETIRED (bd-9axgc): the RFC 9728
        # /.well-known/oauth-protected-resource discovery Route was removed —
        # the RS no longer advertises an OAuth Authorization Server. It now
        # falls through to the Mount and returns 404.
        Mount("/", app=streamable_app),
    ],
    lifespan=lifespan,
    middleware=mcp_http_middleware(),
)

def main() -> None:
    import uvicorn

    logger.info("[MCP] Starting ECM MCP server on %s:%s", MCP_BIND_ADDRESS, MCP_PORT)
    uvicorn.run(
        app,
        host=MCP_BIND_ADDRESS,
        port=MCP_PORT,
        access_log=False,
        proxy_headers=True,
        forwarded_allow_ips=MCP_TRUSTED_PROXY_IPS,
        # uvicorn's own log config would give its loggers handlers of their
        # own that do not scrub. Without it they propagate to the root
        # handler install_logging scrubs (enhancedchannelmanager-f88y3.32).
        log_config=None,
    )


if __name__ == "__main__":
    main()

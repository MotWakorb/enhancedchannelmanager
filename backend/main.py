# First, before any heavy import: a crash while importing the rest of this
# module would otherwise reach Python's default sys.excepthook and print the
# raw traceback, exception text included, to the container log
# (enhancedchannelmanager-f88y3.36). ``exit_diagnostics`` imports only the
# standard library and imports the scrubber lazily, failing closed to the
# exception type when it cannot. Installing it must never stop startup, so a
# failure here is ignored; the call further down retries.
import exit_diagnostics

try:
    exit_diagnostics.install()
except Exception:  # noqa: BLE001 - never let the crash hook itself break startup
    pass

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
import asyncio
import hmac
from fastapi.exceptions import RequestValidationError
from pydantic import TypeAdapter, ValidationError
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
import os
import logging
import re
import time
from collections import defaultdict
from datetime import datetime
from typing import Optional

from dispatcharr_client import get_client
from config import (
    get_settings,
    get_http_port,
    get_request_timeout_seconds,
    CONFIG_DIR,
    CONFIG_FILE,
    MCP_SERVICE_FILE,
    MCP_SERVICE_FILENAME,
    MCPApiKeyStorageError,
    SettingsWriteTimeout,
    mcp_api_key_storage_error_detail,
    settings_file_allows_startup_writes,
    superseded_mcp_service_projection,
    get_log_level_from_env,
    set_log_level,
    sweep_orphaned_settings_temporaries,
    stream_sort_point_rules_for_evaluator,
)
from database import init_db, get_session
from route_resolution import resolve_route, resolve_route_template
from bandwidth_tracker import BandwidthTracker, set_tracker, get_tracker
from stream_prober import StreamProber, set_prober, get_prober
from services.notification_service import (
    create_notification_internal,
    update_notification_internal,
    delete_notifications_by_source_internal,
)
# Import alert method implementations to register their handlers (side-effect imports)
import alert_methods_discord  # noqa: F401
import alert_methods_ntfy  # noqa: F401
import alert_methods_smtp  # noqa: F401
import alert_methods_telegram  # noqa: F401
import alert_methods_webhook  # noqa: F401

# Configure logging
# Start with environment variable, will be updated from settings in startup
initial_log_level = get_log_level_from_env()
logging.basicConfig(
    level=getattr(logging, initial_log_level),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
# Keep noisy third-party loggers quiet regardless of app log level
logging.getLogger("sqlalchemy").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
# HTTPX INFO request logs include reusable provider path/query credentials.
logging.getLogger("httpx").setLevel(logging.WARNING)
# Sanitize all log arguments to prevent log injection (CWE-117)
from log_utils import (  # noqa: E402
    install_http_client_log_redaction,
    install_log_redaction,
    install_persistent_json_logging,
    install_ring_buffer,
    install_safe_logging,
    redact_exception,
    redact_exception_text,
    redact_stored_credentials,
    register_sensitive_values_from_object,
)
install_safe_logging()
install_ring_buffer()

# Install structured JSON logging + Prometheus metric registry. Must run
# before any logger handler captures output so every line gets rendered as
# JSON with a trace_id attached. Safe to call repeatedly (idempotent).
from observability import (  # noqa: E402
    install_observability,
    get_metric,
    set_trace_id,
    reset_trace_id,
    generate_trace_id,
    render_metrics,
    CONTENT_TYPE_LATEST,
)

install_observability(level=getattr(logging, initial_log_level))
# Scrub credentials from every handler present now, uvicorn's own included
# (it configures them before importing the app and they do not propagate to
# root), the same way ecm.log does (enhancedchannelmanager-f88y3.29).
install_log_redaction()
# httpx and httpcore records name only a URL's origin, whatever their level
# (enhancedchannelmanager-evoj1); the WARNING pin above is no longer the only guard.
install_http_client_log_redaction()
# warnings.warn() would print its text raw to stderr; route it through the
# scrubbed handlers instead (enhancedchannelmanager-f88y3.31).
logging.captureWarnings(True)

# Exit-path diagnostics (bd-0gt2i / GH #546): make any silent process death
# self-diagnosing from docker logs. atexit + sys.excepthook +
# threading.excepthook are installed at the top of this module (f88y3.36);
# this call is a no-op unless that one failed. The line saying they are
# installed is logged here, now that logging is configured. The asyncio loop
# exception handler needs a running loop and is installed in startup_event.
exit_diagnostics.install()
exit_diagnostics.log_installed()

logger = logging.getLogger(__name__)

# OpenAPI tags for organizing endpoints in Swagger UI
tags_metadata = [
    {"name": "Health", "description": "Health check and debug endpoints"},
    {"name": "Settings", "description": "Application settings and configuration"},
    {"name": "Channels", "description": "Channel management - create, update, delete channels"},
    {"name": "Channel Groups", "description": "Organize channels into groups"},
    {"name": "Channel Profiles", "description": "Channel profile configurations"},
    {"name": "Streams", "description": "Stream management and statistics"},
    {"name": "Stream Profiles", "description": "Stream profile configurations"},
    {"name": "M3U", "description": "M3U account management, refresh, and VOD"},
    {"name": "M3U Digest", "description": "M3U change digest email notifications"},
    {"name": "EPG", "description": "Electronic Program Guide sources and data"},
    {"name": "Providers", "description": "Stream providers (M3U accounts)"},
    {"name": "Tasks", "description": "Scheduled tasks and task execution"},
    {"name": "Notifications", "description": "System notifications"},
    {"name": "Alert Methods", "description": "Alert delivery methods (Discord, Email, Telegram, ntfy)"},
    {"name": "Journal", "description": "Activity journal and audit log"},
    {"name": "Stats", "description": "Statistics and analytics"},
    {"name": "Stream Stats", "description": "Stream health monitoring and statistics"},
    {"name": "Normalization", "description": "Channel name normalization rules"},
    {"name": "Tags", "description": "Tag management for channels"},
    {"name": "Cache", "description": "Cache management"},
    {"name": "Cron", "description": "Cron expression utilities"},
    {"name": "Authentication", "description": "User authentication and session management"},
    {"name": "TLS", "description": "TLS/SSL certificate management with Let's Encrypt"},
    {"name": "Auto-Creation", "description": "Automatic channel creation from streams based on rules"},
    {"name": "Enhanced Stats", "description": "Advanced analytics: unique viewers, channel bandwidth, watch history"},
    {"name": "Popularity", "description": "Channel popularity scores, rankings, and trending analysis"},
    {"name": "Stream Preview", "description": "Live stream and channel preview endpoints"},
    {"name": "Admin", "description": "User management (admin only)"},
    {"name": "Backup", "description": "Backup and restore ECM configuration"},
    {"name": "Lookup Tables", "description": "Named key→value tables used by the dummy EPG template engine"},
    {"name": "Observability", "description": "Telemetry endpoints — frontend runtime error reporting (ADR-006)"},
    {"name": "Channel Health Visibility", "description": "Auto-hide channels whose streams all fail probes: settings, preview, the channels ECM hid, and showing one again (bd-vw2e3)"},
    {"name": "Channel Merges", "description": "Interactive stream-to-channel deduplication — candidate lookup and merge queue (ADR-008, bd-1v4ht)"},
    {"name": "Event Sync Reviews", "description": "Event Sync ambiguous-match review queue — fingerprint-keyed accept/reject decisions (bead ti939.3.2)"},
    {"name": "Profile Conflict Reviews", "description": "Human review queue for contradictory M3U channel-profile settings"},
    {"name": "Event Sync Exclusions", "description": "Event Sync operator never-attach exclusions — fingerprint-keyed standing orders consulted before the attach band (bead ti939.3.5)"},
    {"name": "Emby", "description": "Emby actions — clear cached channel logos so Emby re-fetches them (GH #475)"},
    {"name": "Sync Targets", "description": "Cross-instance live-sync destinations (remote Dispatcharr-B) — CRUD for sync targets (epic i39wu)"},
    {"name": "Event Sync", "description": "Event Sync operator settings — team-alias dictionary consulted by the matcher's team-token layer (bead ti939.4.2)"},
    {"name": "Dispatcharr Backups", "description": "Dispatcharr's own database backups: list, take, follow and download through ECM (bead ppx8o)"},
]

app = FastAPI(
    title="Enhanced Channel Manager API",
    description="""
## Overview
Enhanced Channel Manager (ECM) provides a powerful API for managing IPTV channels,
M3U playlists, EPG data, and more.

## Features
- **Channel Management**: Create, organize, and manage TV channels
- **M3U Integration**: Import and sync M3U playlists from multiple providers
- **EPG Support**: Manage Electronic Program Guide data sources
- **Stream Monitoring**: Track stream health and statistics
- **Scheduled Tasks**: Automate refresh and maintenance tasks
- **Notifications**: Get alerts via Discord, Email, Telegram, or ntfy

## Authentication
All API endpoints require JWT authentication. Obtain a token via `POST /api/auth/login`
and include it as a Bearer token or session cookie. The interactive docs at `/api/docs`
handle authentication automatically when accessed through the web UI.

## Rate Limiting
Login endpoints are rate-limited to 5 requests per minute per IP address.
    """,

    version="0.19.0-0009",
    openapi_tags=tags_metadata,
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)


@app.get("/swagger", include_in_schema=False)
async def swagger_redirect():
    return RedirectResponse(url="/api/docs")


from fastapi.openapi.utils import get_openapi


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
    )
    openapi_schema["components"]["securitySchemes"] = {
        "BearerAuth": {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
            "description": (
                "Obtain a JWT via `POST /api/auth/login` with "
                '`{"username": "...", "password": "..."}`. '
                "Use the `access_token` from the response."
            ),
        }
    }
    openapi_schema["security"] = [{"BearerAuth": []}]
    app.openapi_schema = openapi_schema
    return app.openapi_schema


app.openapi = custom_openapi

# Rate limiting (login endpoints only — configured via @limiter.limit in auth/routes.py)
from auth.routes import limiter
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# BaseException containment (GH #546 / bead xzdx9) — MUST stay the FIRST
# add_middleware call so it is the INNERMOST user middleware. Starlette's
# add_middleware prepends (later registration = more OUTER), so being first
# here places this guard directly around the router, inside the same asyncio
# task that runs route handlers and their dependencies. That position is what
# lets it catch a SystemExit/KeyboardInterrupt raised by handler code BEFORE
# asyncio.Task.__step re-raises it out of the event loop and silently kills
# the whole process with ExitCode 0 (uvicorn skips its shutdown sequence and
# a bare SystemExit prints nothing). See exit_diagnostics.py for the full
# mechanism write-up.
app.add_middleware(exit_diagnostics.BaseExceptionContainmentMiddleware)

# CORS for development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Accept", "Authorization"],
)


# GH #720 Part B round-9 (B4 — MAIN IS THE SOLE WRITER): in the HTTPS subprocess
# ONLY, forward the profile-mutating route allowlist to the main process so
# channel-profile writes + reconcile execute only there (the in-process lock is
# authoritative). No-op in the main process. See tls/subprocess_proxy.py.
from tls.subprocess_proxy import MCP_SIDECAR_SCOPE_KEY, subprocess_proxy_middleware  # noqa: E402
app.middleware("http")(subprocess_proxy_middleware)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    """Add security headers to all responses."""
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # Assert HSTS only from the request scheme this process was handed. ECM's
    # own code adds no trust in X-Forwarded-Proto / X-Forwarded-Host /
    # Forwarded on top of that, because the ECM backend has no trusted-proxy
    # allowlist of its own. Note the narrow claim: uvicorn's
    # ProxyHeadersMiddleware is enabled by default (proxy_headers=True,
    # forwarded_allow_ips defaulting to 127.0.0.1) and runs OUTSIDE this
    # application, so for a loopback client it may itself have rewritten
    # scope['scheme'] before anything here runs. That is uvicorn's policy, not
    # ECM's, and HSTS asserted over genuine cleartext is ignored by the client
    # anyway (RFC 6797 8.1).
    #
    # No includeSubDomains and no preload: this pin is deliberately scoped to
    # this host, and both of those extend it past what ECM can promise.
    # max-age is one year, which per RFC 6797 8.3 is HOST-scoped and
    # PORT-AGNOSTIC — visiting the HTTPS listener also force-upgrades
    # http://<host>:6100 for a year with no click-through. That interaction is
    # documented in README.md under "Port Configuration", including how to
    # reach the break-glass recovery once a pin exists.
    if request.url.scheme.lower() == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


# Observability Middleware — trace-id correlation + Prometheus instrumentation
# The trace-id middleware must run first so every downstream handler (and
# every log line) can pick up the id from the contextvar. The metrics
# middleware piggy-backs on the same request cycle to emit counter/histogram
# samples labeled by route *pattern* — NOT raw path — so cardinality stays
# bounded regardless of traffic mix.
#
# NOTE (bd-cng0d): deliberately NOT registered with @app.middleware here.
# Starlette's add_middleware() prepends, so the LAST registration becomes the
# OUTERMOST layer. This middleware is registered explicitly at the end of the
# middleware section (after auth_middleware / actor_source_middleware) so it
# wraps EVERYTHING — including requests the auth middleware rejects with 401.
# When it was registered first (innermost), auth rejections short-circuited
# before ever reaching it: no structured ecm.access line, no metrics sample,
# no X-Request-ID header on 401s.
async def observability_middleware(request: Request, call_next):
    """Correlate requests and instrument them for Prometheus.

    Correlation rules:
    - If the caller sent ``X-Request-ID``, we honor it (trim to a sane
      length to defend against pathological inputs).
    - Otherwise we mint a fresh UUIDv4.
    - Either way the id is stashed in the ``trace_id`` contextvar so every
      log line emitted during the request carries it, and echoed back in
      the response so callers (and downstream services they call) can
      continue the chain.

    Instrumentation rules:
    - Increment ``ecm_http_requests_total`` and record a latency sample on
      ``ecm_http_request_duration_seconds`` for every request, successful
      or not.
    - Label by ``method`` and route pattern (``request.scope["route"].path``
      when FastAPI has resolved a route, else the literal request path with
      the query string stripped). This keeps the label set bounded —
      /api/channels/123 and /api/channels/456 both collapse to
      /api/channels/{channel_id}.
    - Skip the ``/metrics`` endpoint itself so the exporter doesn't pollute
      its own time series.
    """
    incoming = request.headers.get("x-request-id")
    if incoming:
        # Defensive length cap — a client supplying a 1 MB header should not
        # be allowed to balloon our log volume per line. 128 chars is more
        # than enough for a UUID with surrounding decoration (e.g. a prefix
        # added by a proxy).
        trace_id = incoming[:128]
    else:
        trace_id = generate_trace_id()
    token = set_trace_id(trace_id)

    start = time.perf_counter()
    status_code = "500"
    try:
        response = await call_next(request)
        status_code = str(response.status_code)
        response.headers["X-Request-ID"] = trace_id
        return response
    finally:
        duration = time.perf_counter() - start
        path_label = _metric_path_label(request)
        method = request.method
        # Skip the exporter itself — self-instrumentation would inflate
        # counters every time Prometheus scrapes.
        if path_label != "/metrics":
            try:
                get_metric("http_requests_total").labels(
                    method=method, path=path_label, status=status_code
                ).inc()
                get_metric("http_request_duration_seconds").labels(
                    method=method, path=path_label
                ).observe(duration)
                # bd-skqln.12: emit the Stats v2 query histogram alongside
                # the generic HTTP histogram so the SLI surface has a
                # clean handle distinct from background traffic. Filter
                # by the matched route pattern (``path_label``), not the
                # raw URL — the matched pattern is what keeps cardinality
                # bounded. ``granularity`` is sourced from the
                # ``group_by`` query param when present (``total`` /
                # ``day`` for the current endpoints, with future
                # additions in skqln.16); ``"none"`` is the bounded
                # sentinel for endpoints that don't accept a group-by
                # axis. The combined ceiling sits at ~5 endpoints × 3
                # granularities per the bead's SRE-approved envelope.
                if path_label.startswith("/api/stats/") or path_label == "/api/stats":
                    granularity = _stats_granularity_label(request)
                    get_metric("stats_query_duration_seconds").labels(
                        endpoint=path_label, granularity=granularity
                    ).observe(duration)
            except Exception as metric_exc:  # pragma: no cover — never block requests
                logger.warning(
                    "[OBSERVABILITY] Metric emit failed: %s", redact_exception_text(metric_exc)
                )
            # Emit one structured line per request while the trace id is
            # still bound. This is the log line operators grep for when
            # they have a user report of "this failed" — the trace id on
            # this record correlates to everything else the request did.
            try:
                _access_log.info(
                    "%s %s -> %s in %.1fms",
                    method, path_label, status_code, duration * 1000.0,
                    extra={
                        "event": "http_request",
                        "method": method,
                        "path": path_label,
                        "status": status_code,
                        "duration_ms": round(duration * 1000.0, 2),
                    },
                )
            except Exception:  # pragma: no cover
                pass
        reset_trace_id(token)


# Dedicated access logger — kept separate from the per-module ``logger`` so
# operators can tune its level (or route it to a different handler) without
# dialing down every module's log verbosity.
_access_log = logging.getLogger("ecm.access")


def _metric_path_label(request: Request) -> str:
    """Return the bounded-cardinality path label for a request.

    Prefers the matched FastAPI route pattern (``/api/channels/{channel_id}``)
    because raw paths include arbitrary ids and would explode the Prometheus
    label set. Falls back to the literal path (query string stripped) when
    no route matched — 404s and static file requests mostly land here, and
    their set is still bounded in practice.
    """
    route = request.scope.get("route")
    pattern = getattr(route, "path", None)
    if pattern:
        # From fastapi 0.137 scope["route"] is the route as declared on its
        # router, so for include_router(prefix=...) its path lacks the prefix.
        # A route whose own regex does not match the request path is such a
        # route; resolve its full template instead, keeping the bare pattern
        # only if that finds nothing.
        path_regex = getattr(route, "path_regex", None)
        path = request.scope["path"]
        if path_regex is None or path_regex.fullmatch(path):
            return pattern
        return resolve_route_template(
            request.app.routes, request.method, path
        ) or pattern
    # Strip query string just in case — request.url.path already excludes it
    # but this is defensive for any caller that reconstructs a URL.
    raw = request.url.path or "/"
    return raw


# Bounded enum of granularity values the Stats v2 endpoints accept today
# via the ``group_by`` query parameter. Unknown / absent values collapse
# to ``"none"`` so the Prometheus label cardinality stays bounded
# regardless of what query string a misbehaving client sends. bd-skqln.16
# may extend this enum (e.g. ``hour``, ``week``); update here when a new
# value is intentionally added — every addition is an SRE cardinality
# decision.
_STATS_GRANULARITY_ALLOWED = frozenset({"total", "day"})


def _stats_granularity_label(request: Request) -> str:
    """Return the bounded ``granularity`` label for a Stats v2 query.

    Sources the value from the ``group_by`` query parameter. Unknown
    values collapse to ``"none"`` so a malicious or buggy client cannot
    inflate the metric's label cardinality by sending arbitrary
    ``group_by`` values. The ``request.query_params`` accessor is the
    pre-parsed Starlette view — no manual URL parsing required.
    """
    try:
        raw = request.query_params.get("group_by")
    except Exception:  # pragma: no cover — never break the request
        return "none"
    if not raw:
        return "none"
    value = str(raw).strip().lower()
    if value in _STATS_GRANULARITY_ALLOWED:
        return value
    return "none"


# ``/metrics`` — Prometheus scrape endpoint. Intentionally open (no auth).
#
# Auth decision (documented in docs/backend_architecture.md): Prometheus
# scrapers have no session context. Gating /metrics behind the JWT
# middleware would make the exporter unusable. For now the endpoint is
# reachable without authentication, on the assumption that ECM's network
# surface is trusted (LAN / reverse proxy / tailnet). If that assumption
# ever stops holding, the follow-up is either:
#   - IP allowlist at the reverse proxy (simplest, no code change), or
#   - a separate bearer-token scrape credential validated in the handler.
# Both are future beads — this commit ships the substrate only.
@app.get("/metrics", include_in_schema=False)
async def metrics_endpoint():
    return Response(
        content=render_metrics(),
        media_type=CONTENT_TYPE_LATEST,
    )


# Request Timeout Middleware (bd-w3z4h)
# Wraps every request in asyncio.wait_for(..., timeout=ECM_REQUEST_TIMEOUT_SECONDS).
# If a handler exceeds the timeout, returns 504 Gateway Timeout and cancels the
# handler coroutine. This is a secondary line of defense behind the thread-pool
# offload + uvicorn --limit-concurrency: a runaway handler cannot hold a worker
# slot indefinitely.
#
# Exempt paths (streaming / long-poll): /api/health is fast so included;
# endpoints that stream responses or generate large XMLTV exports may need
# explicit exemption if they legitimately exceed the budget.
_REQUEST_TIMEOUT_SECONDS = get_request_timeout_seconds()
# Paths that legitimately stream or take longer than the default budget.
# XMLTV generation for large catalogs can take 10-30s; keep them above the budget
# by exempting here until we move XMLTV to a background cache refresh.
_TIMEOUT_EXEMPT_PREFIXES = (
    "/api/stream-preview/",   # streaming endpoints
    "/api/tasks/",             # task triggering / status
    "/api/backup/",            # backup/restore can be large
    # Note: /api/auto-creation/ was previously exempt as a hotfix (bd-zv6pi)
    # for synchronous /run handlers that could exceed the 30s budget. As of
    # bd-enfsy those handlers are now 202+poll background tasks (the
    # supervisor lives in routers/channel_pipeline.py), so the prefix is back
    # under the timeout — every CRUD and the now-fast enqueue must respect
    # the budget.
)
# Single routes exempt by (method, full-path pattern), for long work under a
# prefix that otherwise stays on the budget.
_TIMEOUT_EXEMPT_ROUTES = (
    # Rollback and snapshot restore of a Channel Pipeline execution (bead
    # hjtln.24), on both mounts of channel_pipeline_router. They write
    # Dispatcharr channel by channel and can run past the budget; cancelled
    # part-way, a revert has applied only some writes and never commits its
    # number_restored marks (bead hjtln.17). The id segment is [^/]+,
    # Starlette's own match for a {param}, because FastAPI reads "+12",
    # "12.0", "1_2" and " 12" as the int 12 (bead hjtln.20, DI20-7). The
    # HTTPS subprocess runs this same app and forwards these routes to main
    # (tls/subprocess_proxy.py _FORWARD_ALLOWLIST), so main's budget is the
    # one that matters.
    ("POST", re.compile(
        r"^/api/(?:channel-pipeline|auto-creation)/executions/[^/]+/"
        r"(?:rollback|restore-snapshot)$"
    )),
    # The planned-run commit (bead hjtln.25), on both mounts. It replays every
    # planned Dispatcharr write in the request (and its refresh phase runs an
    # M3U refresh). Cancelled mid-replay by the budget, it had applied part of
    # the plan, and its run row stayed 'running', which no rollback can touch
    # (bead hjtln.22). The handler also fails the run on any other
    # cancellation, after the replay's compensation. On this uvicorn/Starlette
    # stack a client disconnect does not cancel a handler; event-loop teardown
    # at shutdown does, and before this exemption the budget did.
    ("POST", re.compile(r"^/api/(?:channel-pipeline|auto-creation)/run/commit$")),
    # Bead ppx8o. A bulk commit touching 50 or more channels first waits for
    # a Dispatcharr backup, bounded by dispatcharr_backups.BACKUP_WAIT_SECONDS
    # (240 s); cut off by this budget, the request would 504 while the backup
    # and then the commit went ahead. Without a backup it only enqueues.
    ("POST", re.compile(r"^/api/channels/bulk-commit$")),
    # A Dispatcharr backup download streams the archive for as long as it takes.
    ("GET", re.compile(r"^/api/dispatcharr-backups/[^/]+/download$")),
)
# The normalization apply execute (bead sn3la): POST
# /api/normalization/apply-to-channels with dry_run false renames and merges
# channels in Dispatcharr one by one inside the request. Cut off by the budget,
# it had renamed or merged some channels and not the rest, and never wrote its
# audit summary. A dry run of the same route only reads, so it stays on the
# budget. The HTTPS subprocess forwards this route to main (bead hjtln.28).
_NORMALIZATION_APPLY_PATH = "/api/normalization/apply-to-channels"
# FastAPI's own reading of a bool query parameter, so the exemption and the
# handler always agree on which requests are executes.
_QUERY_BOOL = TypeAdapter(bool)


def _is_normalization_apply_execute(method: str, path: str, query_params) -> bool:
    if method != "POST" or path != _NORMALIZATION_APPLY_PATH or query_params is None:
        return False
    # The handler's default is a dry run. With the parameter repeated, both
    # Starlette's get() and FastAPI take the last value.
    raw = query_params.get("dry_run")
    if raw is None:
        return False
    try:
        return _QUERY_BOOL.validate_python(raw) is False
    except ValidationError:
        # FastAPI answers 422 before the handler runs.
        return False


def _is_timeout_exempt(method: str, path: str, query_params=None) -> bool:
    """True when the request-timeout middleware must not cut ``path`` off.

    Args:
        method: The request method.
        path: The decoded request path.
        query_params: The request's query parameters, for the one route whose
            exemption depends on them. ``None`` treats the query as empty.
    """
    if not path.startswith("/api/"):
        return True
    if any(path.startswith(p) for p in _TIMEOUT_EXEMPT_PREFIXES):
        return True
    if _is_normalization_apply_execute(method, path, query_params):
        return True
    return any(
        method == m and pattern.match(path) for m, pattern in _TIMEOUT_EXEMPT_ROUTES
    )


@app.middleware("http")
async def request_timeout_middleware(request: Request, call_next):
    """Enforce a per-request timeout; return 504 on exceed."""
    path = request.url.path
    # Skip timeout for streaming / long-running endpoints + non-api requests
    if _is_timeout_exempt(request.method, path, request.query_params):
        return await call_next(request)
    try:
        return await asyncio.wait_for(
            call_next(request), timeout=_REQUEST_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        logger.warning(
            "[TIMEOUT] %s %s exceeded %.1fs budget — returning 504",
            request.method, path, _REQUEST_TIMEOUT_SECONDS,
        )
        return JSONResponse(
            status_code=504,
            content={
                "detail": "Gateway Timeout",
                "timeout_seconds": _REQUEST_TIMEOUT_SECONDS,
            },
        )


# Global Auth Middleware — secure-by-default for all /api/* endpoints
# Paths that are intentionally public (no auth required even when auth is enabled)
AUTH_EXEMPT_PATHS = {
    # Health check (Docker, load balancers)
    "/api/health",
    # Rich readiness check (load balancers, orchestrators)
    "/api/health/ready",
    # Schema version — public so DBAS restore/sync can gate on revision
    "/api/health/schema",
    # Build identity — public so operators can detect container drift from
    # origin/dev (bd-h0wfu) without authenticating. Echoes the same env
    # vars baked into the image at Docker build time. No subsystem access.
    "/api/version",
    # SLO-6 denominator counter ingest — public by design (bd-m3vej,
    # follow-up to bd-arp3o) so pre-auth sessions count in the denominator.
    # Without this, the SLO-6 SLI is structurally biased: the numerator
    # (/api/client-errors) stays JWT-required, so pre-auth bootstrap
    # failures (login-page chunk-load errors, pre-mount crashes) cannot
    # be observed at all, while pre-auth sessions WERE invisible to the
    # denominator. Opening only this endpoint reduces the asymmetry —
    # pre-auth sessions are now counted, accepting that pre-auth errors
    # remain uncounted (PO option B). The endpoint accepts a single
    # opaque UUIDv4 (no PII, never logged, never persisted). Documented
    # as a known measurement bias in docs/sre/slos.md (SLO-6) and
    # ADR-006 §1.
    "/api/session-start",
    # Auth flow (must be public by definition)
    "/api/auth/login",
    "/api/auth/refresh",
    "/api/auth/logout",
    "/api/auth/status",
    "/api/auth/setup-required",
    "/api/auth/setup",
    "/api/auth/forgot-password",
    "/api/auth/reset-password",
    "/api/auth/providers",
    "/api/auth/dispatcharr/login",
    # NOTE: /api/auth/admin/settings was listed here from the middleware's
    # introduction until bead enhancedchannelmanager-04c0u.15. Its route
    # dependency (auth.routes.require_admin) always demanded a token, so the
    # exemption granted no human caller anything, but it did skip the MCP
    # capability check below, which let the sidecar credential read the auth
    # settings and turn require_auth off. The sidecar check below now runs
    # ahead of the exemption, in every posture.
    # NOTE: /api/backup/restore-initial was listed here until bead
    # enhancedchannelmanager-lf29s. It rewrites journal.db wholesale — the
    # users table, admin password hashes included — and carried no auth
    # dependency of its own, so the exemption made an unauthenticated instance
    # takeover reachable on any instance whose Dispatcharr connection was not
    # yet configured. It is deliberately NOT exempt now:
    #   * first-run reachability is unaffected. This middleware only enforces
    #     when ``require_auth and setup_complete`` are both true, and a genuine
    #     first run has setup_complete False, so it never engages there.
    #   * the endpoint's real gate lives in the handler
    #     (``routers.backup._guard_initial_restore``), which inspects instance
    #     state — does a user row exist? — independently of setup_complete, so
    #     the restore gate remains safe if configuration persistence is ever
    #     interrupted or damaged.
    # Removing the exemption therefore adds no new refusal; it prevents the
    # handler from accepting and applying the upload on an owned instance.
    # Multipart parsing can still spool file data before handler dependencies
    # run, so bounded upload/decompression enforcement also lives in the
    # restore handler (bead enhancedchannelmanager-9kwzp.3).
    # OpenAPI docs
    "/api/docs",
    "/api/redoc",
    "/api/openapi.json",
}

# Dispatcharr fetches generated XMLTV without a human ECM session (GH #1000).
# Only GET is registered by these handlers. Match numeric profile IDs and at
# most one trailing slash for FastAPI's redirect, never the whole router.
_AUTH_EXEMPT_XMLTV_RE = re.compile(r"/api/dummy-epg/xmltv(?:/[0-9]+)?/?")


def _is_auth_exempt_request(method: str, path: str) -> bool:
    return path in AUTH_EXEMPT_PATHS or (
        method == "GET" and _AUTH_EXEMPT_XMLTV_RE.fullmatch(path) is not None
    )


from auth.settings import get_auth_settings
from auth.dependencies import (
    get_token_from_request,
    decode_token_safe,
    mcp_refusal_detail_for_route,
    require_admin_for,
    token_matches_user_auth_epoch,
)
from auth.mcp_capabilities import is_mcp_route_allowed
from auth.mcp_service import load_mcp_service_credentials, verify_mcp_service_claim
from models import User

# Request body limits (bead enhancedchannelmanager-d5ck7). Two instances of one
# pure-ASGI middleware bracket auth_middleware (add_middleware prepends, so a
# registration BEFORE auth is INSIDE it and one AFTER auth is OUTSIDE it):
#
# * This inner instance is registered first. Auth runs before it, so an
#   unauthenticated request gets auth's 401 without a body byte read. For an
#   authenticated request it refuses an over-limit Content-Length with 413
#   before any inner layer, the subprocess proxy, FastAPI's body parsing or a
#   handler runs, and it cuts a streamed body off past the limit.
# * The outer instance below auth never refuses on Content-Length up front; it
#   only bounds the bytes auth itself reads (the MCP service-claim check reads
#   the body to verify its signature), refusing at auth's first read.
#
# Limits live in request_body_limit.ROUTE_BODY_LIMITS, filled after the routers
# are imported (search "ROUTE_BODY_LIMITS.update").
from request_body_limit import RequestBodyLimitMiddleware  # noqa: E402
import request_body_limit  # noqa: E402

app.add_middleware(RequestBodyLimitMiddleware, refuse_declared_length=True)


@app.middleware("http")
# NOTE: this body runs OUTSIDE BaseExceptionContainmentMiddleware's task
# boundary (that guard is innermost, registered at line 205) — a
# BaseException raised in here escapes containment. Known, accepted
# structural ceiling; see docs/auth_middleware.md "Known limitation" and
# bead enhancedchannelmanager-17v07.
async def auth_middleware(request: Request, call_next):
    """Reject unauthenticated requests to /api/* unless path is exempt."""
    # URL reparsing can strip decoded control characters or treat an encoded
    # '?' as a query delimiter. Authorize the actual ASGI path used by routing.
    path = request.scope["path"]

    # Only gate /api/ paths — static files, SPA routes pass through
    if path.startswith("/api/"):
        auth_settings = get_auth_settings()

        # Credential separation is independent of the human-auth mode. The
        # operator-facing key terminates at the MCP listener and can never
        # become a backend principal, including while JWT auth is disabled.
        presented_token = get_token_from_request(request)
        public_mcp_key = get_settings().mcp_api_key
        if (
            public_mcp_key and presented_token
            and hmac.compare_digest(presented_token, public_mcp_key)
        ):
            return JSONResponse(
                status_code=403,
                content={
                    "detail": (
                        "MCP service principal client credentials are valid only "
                        "at the sidecar and cannot authenticate to the backend"
                    )
                },
            )

        # The sidecar's private backend credential is default-deny in every
        # posture: refused on every route off MCP_ALLOWED_ROUTES whether or not
        # require_auth and setup_complete hold, and on exempt paths too. A new
        # or unregistered route fails closed. Never raises: this runs on every
        # /api request, so a projection directory ECM cannot write must degrade
        # the MCP principal, not 500 every request (…-04c0u.8). ``None`` means
        # no sidecar principal exists, so the token is treated as any other.
        credentials = load_mcp_service_credentials(MCP_SERVICE_FILE)
        # Constant-time compare to avoid a timing oracle on the static key
        # (bd-1wq7z.24 (a)); the truthiness guards keep compare_digest from
        # ever seeing None (it raises on None) and reject an empty key.
        is_sidecar = bool(
            credentials is not None
            and credentials.backend_key
            and presented_token
            and hmac.compare_digest(presented_token, credentials.backend_key)
        )
        if is_sidecar:
            # Match the concrete URL to FastAPI's registered route so path
            # parameters cannot evade the list. Routing has not run yet (this
            # is middleware), so the route is resolved by walking the route
            # tree, included routers expanded.
            route = resolve_route(app.routes, request.method, path)
            route_template = None if route is None else route.path
            if not is_mcp_route_allowed(request.method, route_template):
                logger.warning(
                    "[AUTH] MCP service principal denied: %s %s",
                    request.method,
                    path,
                )
                return JSONResponse(
                    status_code=403,
                    content={"detail": mcp_refusal_detail_for_route(route)},
                )
            # In the HTTPS subprocess the proxy middleware, which runs inside
            # this one, forwards every sidecar request to main, so main's
            # single-use claim ledger decides for both listeners (bead kx1z3).
            request.scope[MCP_SIDECAR_SCOPE_KEY] = True

        # Skip auth when it's not required or setup isn't complete
        if auth_settings.require_auth and auth_settings.setup_complete:
            # Classify the same decoded path the router receives.
            if not _is_auth_exempt_request(request.method, path):
                token = presented_token
                if is_sidecar:
                    # The static key authenticates a service principal; the
                    # allow-list above already admitted this route. Its signed
                    # claim binds the request to the sidecar.
                    try:
                        await verify_mcp_service_claim(request, credentials)
                    except HTTPException as exc:
                        return JSONResponse(
                            status_code=exc.status_code,
                            content={"detail": exc.detail},
                        )
                    return await call_next(request)
                payload = decode_token_safe(token) if token else None
                authenticated = False
                if payload:
                    session = get_session()
                    try:
                        user = session.query(User).filter(User.id == payload.get("sub")).first()
                        authenticated = bool(
                            user
                            and user.is_active
                            and token_matches_user_auth_epoch(payload, user)
                        )
                    finally:
                        session.close()
                if not authenticated:
                    return JSONResponse(
                        status_code=401,
                        content={"detail": "Not authenticated"},
                        headers={"WWW-Authenticate": "Bearer"},
                    )

    return await call_next(request)


# Outer body-limit instance (bead d5ck7): bounds auth_middleware's own body read.
app.add_middleware(RequestBodyLimitMiddleware, refuse_declared_length=False)


_DEPRECATED_ADMIN_ROUTER_PREFIX = "/api/admin"


@app.middleware("http")
async def deprecated_admin_router_middleware(request: Request, call_next):
    """WARNING-log every hit on the legacy, duplicate ``/api/admin/*`` router.

    ``auth.admin_routes`` (main.py:608) fully duplicates the canonical
    ``/api/auth/admin/*`` user-CRUD surface (``auth/routes.py``); the
    frontend exclusively calls the canonical path, so this router is live,
    unreached attack surface. Step 1 of a two-step deprecation
    (bd-d53lz): log every hit — path, method, client IP, and the
    authenticated user if the request carries a decodeable token — so a
    follow-on bead can confirm a zero-traffic observation window before
    deleting the router outright. Never logs the token/credentials
    themselves, only the resolved username.

    Registered AFTER ``auth_middleware`` (later registration = more OUTER
    layer, same Starlette add_middleware-prepends reasoning documented on
    ``observability_middleware`` below) so this fires even when
    ``auth_middleware`` or the route's own ``get_current_active_admin``
    dependency rejects the request with 401/403 — an unauthenticated hit on
    a deprecated admin surface is exactly the signal this log exists to
    catch, not a case to skip.
    """
    if request.url.path.startswith(_DEPRECATED_ADMIN_ROUTER_PREFIX):
        client_ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or (
            request.client.host if request.client else "unknown"
        )
        username = None
        token = get_token_from_request(request)
        if token:
            payload = decode_token_safe(token)
            if payload:
                username = payload.get("username")
        logger.warning(
            "[DEPRECATED-ADMIN-ROUTER] %s %s client_ip=%s user=%s "
            "(duplicate legacy router — canonical path is /api/auth/admin/*, bd-d53lz)",
            request.method, request.url.path, client_ip, username or "anonymous",
        )

    return await call_next(request)


import journal as _journal
from auth.dependencies import _is_mcp_service_token


def _resolve_request_mutation_source(request: Request) -> Optional[str]:
    """Resolve the actor/origin for a journaled mutation from the principal.

    PRINCIPAL-BASED detection (enhancedchannelmanager-vp1rx / W3): the bearer
    credential, not a client-supplied header, decides the actor — a client
    cannot forge or forget it.

    * Static MCP API key  → ``"mcp_ai"`` (the AI agent principal)
    * A decodeable JWT     → ``"ui"``    (an operator via the web UI)
    * Anything else        → ``None``    (unknown — leaves the row's
      ``mutation_source`` NULL rather than mislabeling it)

    Scheduler / auto-creation mutations never reach this middleware (no HTTP
    request); those paths stamp ``mutation_source`` explicitly at their call
    sites.
    """
    token = get_token_from_request(request)
    if not token:
        return None
    if _is_mcp_service_token(token):
        return _journal.MUTATION_SOURCE_MCP_AI
    if decode_token_safe(token):
        return _journal.MUTATION_SOURCE_UI
    return None


@app.middleware("http")
async def actor_source_middleware(request: Request, call_next):
    """Stamp the request-scoped mutation actor/origin for the journal (W3).

    Resolves the actor from the auth principal once per request and stashes it
    in the ``journal`` contextvar so every ``journal.log_entry`` call made while
    handling this request is attributed correctly without each call site having
    to thread the actor through. Only ``/api/*`` requests carry an actor; static
    files and SPA routes do not mutate state.
    """
    source_token = None
    batch_token = None
    automated_token = None
    if request.url.path.startswith("/api/"):
        try:
            # Automation marker (uliyr follow-up): a client that sends a
            # non-empty X-ECM-Automated-Client header self-declares as an
            # automated test client (the backend E2E harness); every other
            # /api/* request is an operator (real UI / MCP). Captured FIRST —
            # before the token decode below — so a principal-resolution
            # failure can never leave an operator row unmarked (NULL is the
            # purgeable legacy classification).
            automated_token = _journal.set_automated_client(
                bool(request.headers.get("X-ECM-Automated-Client"))
            )
            source_token = _journal.set_mutation_source(
                _resolve_request_mutation_source(request)
            )
            # Optional bulk-operation correlation id. The MCP bulk_delete tool
            # sends one X-ECM-Batch-Id for its whole loop so the N single-channel
            # deletes share one journal batch_id. Truncate to the column width
            # (String(50)) and ignore anything non-stringy/oversized.
            raw_batch = request.headers.get("X-ECM-Batch-Id")
            if raw_batch:
                batch_token = _journal.set_request_batch_id(raw_batch[:50])
        except Exception as attribution_err:  # never let attribution break the request
            logger.warning(
                "[JOURNAL] Failed to resolve request mutation source: %s",
                redact_exception(attribution_err),
            )
    try:
        return await call_next(request)
    finally:
        if batch_token is not None:
            _journal.reset_request_batch_id(batch_token)
        if source_token is not None:
            _journal.reset_mutation_source(source_token)
        if automated_token is not None:
            _journal.reset_automated_client(automated_token)


# Include auth router
from auth.routes import router as auth_router
app.include_router(auth_router)

# Include admin router
from auth.admin_routes import router as admin_router
app.include_router(admin_router)

# Include TLS router
from tls.routes import router as tls_router
app.include_router(tls_router)

# Include domain routers
from routers import ADMIN_WRITE_ROUTERS, all_routers
from routers.backup import (
    LEGACY_RESTORE_FAILED_DETAIL,
    LEGACY_RESTORE_RECOVERY_FAILED_DETAIL,
    LEGACY_RESTORE_UNSUPPORTED_VERSION_DETAIL,
    LegacyRestoreFailed,
)
for _router in all_routers:
    app.include_router(_router)
# Admin-only write routers, each mounted behind a gate whose non-admin 403
# names the action (bead suwcv). See ``routers.ADMIN_WRITE_ROUTERS``.
for _router, _action in ADMIN_WRITE_ROUTERS:
    app.include_router(_router, dependencies=[require_admin_for(_action)])

# Channel Pipeline router: mounted explicitly (not via the generic all_routers
# loop) because it needs TWO prefixes during the phase 3/4 migration window —
# the canonical route, and a deprecated alias kept alive until the frontend
# (phase 4, enhancedchannelmanager-xwwe4) stops calling the old path.
from routers.channel_pipeline import router as channel_pipeline_router
app.include_router(channel_pipeline_router, prefix="/api/channel-pipeline", tags=["Channel Pipeline"])
app.include_router(
    channel_pipeline_router,
    prefix="/api/auto-creation",
    tags=["Channel Pipeline (deprecated alias)"],
    include_in_schema=False,
)


def _request_body_route_limits() -> dict[str, int]:
    """Per-route body limits, each derived from the handler cap it mirrors (d5ck7).

    Upload routes get their in-handler file cap plus the multipart envelope, so
    the handler's own, more specific refusal still decides a file at its cap.
    Every other path gets ``request_body_limit.DEFAULT_BODY_LIMIT_BYTES``.
    """
    from dbas.importers.logos import MAX_LOGO_BYTES
    from routers.backup import _LEGACY_YAML_MAX_UPLOAD_BYTES, _RESTORE_MAX_UPLOAD_BYTES
    from routers.channel_pipeline import _BUNDLE_MAX_UPLOAD_BYTES

    envelope = request_body_limit.MULTIPART_ENVELOPE_BYTES
    restore = _RESTORE_MAX_UPLOAD_BYTES + envelope
    legacy_yaml = _LEGACY_YAML_MAX_UPLOAD_BYTES + envelope
    bundle = _BUNDLE_MAX_UPLOAD_BYTES + envelope
    # Derived from AUTH_EXEMPT_PATHS itself, so a newly exempted path is
    # tight by default (a test pins every entry).
    unauthenticated = {
        path: request_body_limit.UNAUTHENTICATED_BODY_LIMIT_BYTES
        for path in AUTH_EXEMPT_PATHS
    }
    unauthenticated["/api/session-start"] = request_body_limit.SESSION_START_BODY_LIMIT_BYTES
    return {
        **unauthenticated,
        "/api/backup/restore": restore,
        "/api/backup/restore-initial": restore,
        "/api/backup/restore-dbas": restore,
        "/api/backup/validate": legacy_yaml,
        "/api/backup/restore-yaml": legacy_yaml,
        "/api/channel-pipeline/rules/analyze/from-bundle": bundle,
        "/api/auto-creation/rules/analyze/from-bundle": bundle,
        # The logo handler reads the whole file; MAX_LOGO_BYTES is the size
        # ECM already accepts for one logo elsewhere (DBAS logo import).
        "/api/channels/logos/upload": MAX_LOGO_BYTES + envelope,
        # Trade-off: the M3U upload handler has no cap of its
        # own. Provider playlists with VOD run to hundreds of MiB, so this is
        # well above the 32 MiB default while still bounding the spool.
        "/api/m3u/upload": 512 * 1024 * 1024,
        # Bead 73cht: neither handler has a cap of its own, so each keeps the
        # default it already had. Listed so every upload route is named here.
        "/api/channels/import-csv": request_body_limit.DEFAULT_BODY_LIMIT_BYTES,
        "/api/tls/upload-cert": request_body_limit.DEFAULT_BODY_LIMIT_BYTES,
    }


request_body_limit.ROUTE_BODY_LIMITS.update(_request_body_route_limits())


# Request Timing and Rate Tracking Middleware (for CPU diagnostics)
# Track request rates per endpoint to detect rapid polling
_request_rate_tracker: dict[str, list[float]] = defaultdict(list)
_rate_window_seconds = 10  # Track requests over 10-second window
_rate_alert_threshold = 20  # Warn if more than 20 requests in window

def _clean_old_timestamps(timestamps: list[float], window: float) -> list[float]:
    """Remove timestamps older than the window."""
    cutoff = time.time() - window
    return [t for t in timestamps if t > cutoff]


@app.middleware("http")
async def request_timing_middleware(request: Request, call_next):
    """Log request timing and detect rapid polling patterns."""
    start_time = time.time()
    path = request.url.path
    method = request.method

    # Skip static files and health checks for timing logs
    skip_timing = path.startswith("/assets") or path == "/api/health" or path == "/api/health/ready"

    # Process the request
    response = await call_next(request)

    # Calculate duration
    duration_ms = (time.time() - start_time) * 1000

    if not skip_timing:
        # Track request rate for this endpoint
        endpoint_key = f"{method} {path}"
        now = time.time()
        _request_rate_tracker[endpoint_key].append(now)
        _request_rate_tracker[endpoint_key] = _clean_old_timestamps(
            _request_rate_tracker[endpoint_key], _rate_window_seconds
        )
        request_count = len(_request_rate_tracker[endpoint_key])

        # Log timing at DEBUG level
        logger.debug(
            "[REQUEST] %s %s - %.1fms - status=%s - rate=%s/%ss",
            method, path, duration_ms, response.status_code,
            request_count, _rate_window_seconds
        )

        # Warn if endpoint is being hit too frequently (possible runaway loop)
        if request_count >= _rate_alert_threshold:
            logger.warning(
                "[RAPID-POLLING] %s hit %s times in %ss - possible polling issue!",
                endpoint_key, request_count, _rate_window_seconds
            )

        # Log slow requests at INFO level
        if duration_ms > 1000:
            logger.info(
                "[SLOW-REQUEST] %s %s took %.1fms",
                method, path, duration_ms
            )

    return response


# Register the observability middleware LAST so it is the OUTERMOST layer
# (Starlette's add_middleware prepends — the last registration wraps every
# earlier one). This guarantees the structured ecm.access log line, the
# Prometheus sample, and the X-Request-ID header are emitted for EVERY
# request, including 401/403 rejections short-circuited by auth_middleware
# (bd-cng0d), and that the trace-id contextvar is bound before any other
# middleware runs. If you add a new @app.middleware("http") below this line,
# move this registration after it.
app.middleware("http")(observability_middleware)


# Diagnostic Endpoint for Request Rate Stats
@app.get("/api/debug/request-rates", tags=["Health"])
async def get_request_rates():
    """Get current request rate statistics for all endpoints.

    Useful for diagnosing CPU issues - shows which endpoints are being
    hit most frequently.
    """
    now = time.time()
    stats = {}
    for endpoint, timestamps in _request_rate_tracker.items():
        clean_timestamps = _clean_old_timestamps(timestamps, _rate_window_seconds)
        if clean_timestamps:
            stats[endpoint] = {
                "count_last_10s": len(clean_timestamps),
                "requests_per_second": len(clean_timestamps) / _rate_window_seconds,
                "last_request_ago_ms": int((now - max(clean_timestamps)) * 1000),
            }

    # Sort by request count descending
    sorted_stats = dict(sorted(stats.items(), key=lambda x: x[1]["count_last_10s"], reverse=True))

    return {
        "window_seconds": _rate_window_seconds,
        "alert_threshold": _rate_alert_threshold,
        "timestamp": datetime.utcnow().isoformat(),
        "endpoints": sorted_stats,
    }


# The 422 handler below never puts a request-body VALUE into a log line or a
# response, on any path. That is unconditional by design, and the design is the
# fix rather than an implementation detail.
#
# WHAT CAME BEFORE. Bead enhancedchannelmanager-2owpi replaced a single
# hardcoded "/api/auth" check with a module constant,
# CREDENTIAL_BEARING_BODY_PREFIXES, seeded with "/api/auth" and "/api/tls" —
# the two the bead had evidence for. A Codex pre-merge review of the same
# branch then named four more credential-bearing routes the constant did not
# cover, all of which were still logging their raw bodies at ERROR and echoing
# them to the caller:
#
#   POST /api/settings          SettingsRequest carries the Dispatcharr
#                               password, the Dispatcharr API key, SMTP
#                               credentials, the Discord webhook URL and the
#                               Telegram bot token.
#   POST|PATCH /api/cloud-targets   an arbitrary ``credentials`` mapping.
#   POST|PUT   /api/sync-targets    an arbitrary ``credentials`` mapping.
#   POST|PATCH /api/admin/users     a plaintext ``password``.
#
# Those four were the ones a human review surfaced. Walking the live app for
# write routes whose request models hold credential-shaped fields put the real
# figure at SIXTEEN route/model pairs outside the two covered prefixes, adding
# among others POST /api/settings/test-smtp, /test-discord, /test-telegram, the
# Emby/Plex/Jellyfin test-connection routes, POST /api/cloud-targets/test and
# POST /api/epg/migration/apply. That walk is
# tests/routers/test_9kwzp_validation_error_body_redaction.py, and the gap
# between "four found by reading" and "sixteen found by walking" is the whole
# argument below.
#
# WHY THE MECHANISM CHANGED AND NOT JUST ITS CONTENTS. Those four are an
# indictment of the allowlist, not of whoever wrote it. A list of
# credential-bearing prefixes has to be extended by hand every time a route
# starts accepting a secret, and the cost of forgetting is paid silently: the
# unlisted route defaults to LEAKING, the tests stay green, and nothing tells
# anyone. Appending the sixteen missing prefixes would have restored exactly
# the state that produced them, and left the seventeenth to be found the same
# way.
#
# ALTERNATIVE CONSIDERED AND REJECTED: redact by field NAME instead of by
# route, matching against the credential-key denylist that routers/backup.py
# already maintains. That has the same shape of defect one layer down. It
# swaps a hand-maintained list of paths for a hand-maintained list of field
# names, and a credential whose name nobody anticipated (an opaque vendor
# token, "pat", "signing_key") defaults to leaking again. A denylist cannot
# have a fail-closed default, because its default IS the deny list being
# incomplete. That is acceptable for the backup redactor, whose job is to
# preserve as much of an artifact as it safely can; it is the wrong trade for a
# debug log line whose entire content is discretionary.
#
# So: no list, no per-route knob, nothing to remember. When someone adds a
# credential-bearing route tomorrow and reads none of this, its body is
# redacted because every body is redacted.
#
# WHAT SURVIVES, SO THIS IS NOT A LOSS OF DIAGNOSTICS. Only body VALUES are
# withheld. Every validation error keeps its ``loc`` (which field), ``msg``
# (what was wrong with it) and ``type`` (the pydantic error class), on every
# path, so a 422 still tells the caller precisely which field to fix and why.
# The one diagnostic that goes is pydantic's ``input`` echo of the offending
# value, and on a missing-field error that ``input`` is the whole request body
# anyway (which is why redacting ``exc.body`` alone was never sufficient).
#
# Note also that cloud_storage.upload_security.redact_secrets does NOT rescue
# this path and never did: its key/value rule needs the key name adjacent to
# the separator, and JSON puts a closing quote in between, so
# {"aws_secret_access_key": "..."} passes through it untouched.
_BODY_REDACTED = "[REDACTED: request bodies are not logged or returned]"


def _redact_validation_errors(errors: list) -> list:
    """Strip pydantic's per-error ``input`` echo from validation errors.

    ``exc.errors()`` carries the offending input alongside each message, and
    for a missing-field error that input is the ENTIRE request body, so
    redacting the body alone would not have been enough (bead 2owpi).

    ``loc``, ``msg`` and ``type`` are left untouched: they name the offending
    field and say what was wrong with it without quoting what was sent.
    """
    redacted = []
    for err in errors:
        safe = dict(err)
        if "input" in safe:
            safe["input"] = _BODY_REDACTED
        redacted.append(safe)
    return redacted


# Custom validation error handler to log details
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Log validation errors without quoting any request-body value."""
    logger.error("[VALIDATION-ERROR] Request path: %s", request.url.path)
    logger.error("[VALIDATION-ERROR] Request method: %s", request.method)

    # Redact sensitive headers before logging
    _redacted_headers = {"authorization", "cookie", "x-api-key"}
    safe_headers = {
        k: "[REDACTED]" if k.lower() in _redacted_headers else v
        for k, v in request.headers.items()
    }
    logger.error("[VALIDATION-ERROR] Request headers: %s", safe_headers)

    # Body SHAPE only: the size and type the client declared. Never the bytes,
    # and never a read of the body (beads 73cht, lz2ef): an upload route reads
    # its own body after its dependencies, so a 422 on a query parameter
    # arrives here with the stream unread, and reading it to measure it would
    # buffer up to the route's body limit (2 GiB on a restore) in memory. The
    # declared length still tells "sent nothing" from "sent something we could
    # not parse"; the ``loc`` of each error below covers the rest.
    logger.error(
        "[VALIDATION-ERROR] Request body: %s (content-length: %s, content-type: %s)",
        _BODY_REDACTED,
        request.headers.get("content-length", "unset"),
        request.headers.get("content-type", "unset"),
    )

    logged_errors = _redact_validation_errors(exc.errors())
    logger.error("[VALIDATION-ERROR] Validation errors: %s", logged_errors)
    # A separate "[VALIDATION-ERROR] Validation body: %s" line used to log
    # exc.body here. It is gone rather than redacted: with the value withheld
    # it would print the same constant on every 422 forever, which is noise
    # that reads like information. The line above already reports the body's
    # size and content type.

    # Sanitize errors for JSON serialization — ctx.error may contain
    # non-serializable ValueError objects from field_validator
    safe_errors = []
    for err in logged_errors:
        safe_err = dict(err)
        if "ctx" in safe_err and isinstance(safe_err["ctx"], dict):
            safe_err["ctx"] = {k: str(v) for k, v in safe_err["ctx"].items()}
        safe_errors.append(safe_err)

    return JSONResponse(
        status_code=422,
        content={
            "detail": safe_errors,
            # Kept as a key so the response shape is unchanged for any client
            # that reads it; the value is constant.
            "body": _BODY_REDACTED,
        },
    )


@app.exception_handler(SettingsWriteTimeout)
async def settings_write_timeout_handler(request: Request, exc: SettingsWriteTimeout):
    """Surface a contended settings write as a retryable 503, not a 500.

    ``save_settings`` takes the cross-process settings lock on a bounded retry
    budget rather than blocking forever (blocking forever stalls the event
    loop, and every caller is on it). Exhausting the budget means the save did
    NOT happen and nothing was written — which is a service-availability
    condition the client should retry, not an internal error.
    """
    logger.error("[MAIN] Settings write lock unavailable on %s: %s", request.url.path, exc)
    return JSONResponse(
        status_code=503,
        content={"detail": "Settings are being saved by another writer. Please retry."},
        headers={"Retry-After": "5"},
    )


@app.exception_handler(MCPApiKeyStorageError)
async def mcp_api_key_storage_error_handler(
    request: Request, exc: MCPApiKeyStorageError
):
    """Fail closed with the stable sanitized contract for public settings writers."""
    logger.error(
        "[MAIN] MCP API key settings save refused on %s because authority "
        "storage is unavailable or untrusted (%s)",
        request.url.path,
        type(exc).__name__,
    )
    return JSONResponse(
        status_code=503,
        content={"detail": mcp_api_key_storage_error_detail("settings save")},
    )


@app.exception_handler(LegacyRestoreFailed)
async def legacy_restore_failed_handler(request: Request, exc: LegacyRestoreFailed):
    """Answer a failed legacy restore with its fixed operator text (bead lqfds.1).

    This handler bypasses the app-wide 500 detail scrub, so it checks the detail
    itself: only the three constants in ``routers.backup`` are sent (the third,
    for a backup too old to restore, is bead lqfds.8). The
    constructor refuses anything else too, but a subclass or a later
    assignment to ``.detail`` would get past it. The restore path has already
    logged the scrubbed cause.
    """
    detail = getattr(exc, "detail", None)
    if detail not in (
        LEGACY_RESTORE_FAILED_DETAIL,
        LEGACY_RESTORE_RECOVERY_FAILED_DETAIL,
        LEGACY_RESTORE_UNSUPPORTED_VERSION_DETAIL,
    ):
        detail = "Internal server error"
    return JSONResponse(status_code=500, content={"detail": detail})


@app.exception_handler(HTTPException)
async def sanitized_http_exception_handler(request: Request, exc: HTTPException):
    """Scrub internal details from 500 responses to prevent information leakage."""
    if exc.status_code == 500:
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )


def _log_public_base_url() -> None:
    """Surface the public-base-URL posture at boot (bead ...-qsqfv).

    The call itself is what warns: config.get_public_base_url() logs once per
    process when the value is unset or unusable, so making it here puts the
    warning near the top of the container log instead of leaving it to appear
    only after somebody happens to request a password reset. Never raises.
    The value is logged without credentials, keeping the host (f88y3.16).
    """
    try:
        from config import get_public_base_url
        public_base_url = get_public_base_url()
        if public_base_url:
            logger.info(
                "[MAIN] Public base URL for outbound links: %s",
                redact_stored_credentials(public_base_url),
            )
    except Exception as public_base_url_err:
        logger.warning(
            "[MAIN] Could not resolve the public base URL at startup: %s",
            redact_exception_text(public_base_url_err),
        )


def _log_dispatcharr_url(url) -> None:
    """Log the configured Dispatcharr URL at boot, without credentials.

    The URL can carry userinfo or a registered secret; the host stays
    visible (f88y3.16).
    """
    if url:
        logger.info("[MAIN] Dispatcharr URL: %s", redact_stored_credentials(url))


@app.on_event("startup")
async def startup_event():
    """Log configuration status on startup."""
    from tls.https_server import is_https_subprocess
    _is_https_subprocess = is_https_subprocess()

    # Remove any .settings.json.*.tmp a SIGKILLed/OOM-killed save left behind.
    # Each orphan is a complete 0600 credential snapshot, so after a rotation
    # that replaced a compromised key the orphan preserves that key forever;
    # nothing else in the codebase removes them. Runs under the settings write
    # lock and is best effort — see config.sweep_orphaned_settings_temporaries.
    sweep_orphaned_settings_temporaries()

    # Valid non-object JSON is not an ECM settings document. Preserve it for
    # operator recovery by suppressing startup-only settings writers below.
    _settings_file_allows_startup_writes = settings_file_allows_startup_writes()

    # Reconcile public MCP credential authority before readiness. This is the
    # first-install generation and legacy-migration point. A present-but-
    # untrusted artifact degrades to no public key without blocking startup;
    # explicit credential transitions remain fail-closed until it is repaired.
    startup_settings = get_settings()

    register_sensitive_values_from_object(startup_settings.model_dump())

    # Install persistence as soon as its settings are available, before the
    # database, credential-integrity, migration, and service diagnostics run.
    install_persistent_json_logging(
        CONFIG_DIR,
        max_bytes=startup_settings.backend_log_file_max_bytes,
        backup_count=startup_settings.backend_log_file_backup_count,
    )

    logger.info("=" * 60)
    logger.info("[MAIN] Enhanced Channel Manager starting up%s", " (HTTPS subprocess)" if _is_https_subprocess else "")
    logger.info("[MAIN] Initial log level from environment: %s", initial_log_level)

    # Remove the journal.db scrub copies and other temp files a killed backup or
    # restore left in the temp directories (bead 4khr9). Runs before the task
    # engine can start a backup in this process; a backup in another process
    # (the HTTPS subprocess runs this startup too) holds a lock on each of its
    # files, and the sweep skips anything locked. Never raises.
    from routers.backup import sweep_stale_backup_temps
    sweep_stale_backup_temps()
    # Debug-bundle artifacts a killed process left in the temp directory
    # (bead pdkke). Only files older than any live job's; never raises.
    from routers.channel_pipeline import sweep_orphaned_debug_bundles
    sweep_orphaned_debug_bundles()

    # Materialize the private sidecar projection before the backend becomes
    # healthy. The MCP container waits on that health check, so its very first
    # tool call can authenticate after a fresh install or restart.
    # Must not raise: an exception out of a startup handler aborts the ASGI
    # lifespan and uvicorn exits, so a projection directory ECM cannot write
    # would take the entire application down rather than degrade the optional
    # sidecar (…-04c0u.8). backend/entrypoint.sh prepares that directory while
    # it is still root; this is the runtime backstop for a mount that changes
    # afterwards.
    if load_mcp_service_credentials(MCP_SERVICE_FILE) is None:
        # The directory is named by the MCP_SECRETS_DIR variable rather than
        # interpolated: it is derived from that environment read, which makes it
        # a CodeQL clear-text-logging finding (alert 1905), and the operator who
        # set the variable can act on its name just as well as on the resolved
        # path. Same rule at the three auth.mcp_service log sites and in
        # mcp-server/config.py; enforced by
        # backend/tests/test_04c0u8_projection_paths_are_not_logged.py.
        logger.error(
            "[MAIN] MCP sidecar backend credentials are UNAVAILABLE — the MCP "
            "sidecar cannot authenticate until the directory named by "
            "MCP_SECRETS_DIR is writable by this account (it must hold %s)",
            MCP_SERVICE_FILENAME,
        )
    else:
        logger.info("[MAIN] MCP sidecar backend credentials are ready")

    # SEC-07 — the pre-…-04c0u.8 private projection is not removed by the move.
    _superseded_projection = superseded_mcp_service_projection()
    if _superseded_projection is not None:
        # The superseded path IS interpolated, and deliberately: the whole point
        # of the warning is to name the exact file the operator should delete,
        # and it is a CONFIG_DIR path built from a constant filename, so it is
        # not derived from the MCP_SECRETS_DIR read (see
        # config.superseded_mcp_service_projection, which builds it from
        # MCP_SERVICE_FILENAME for exactly this reason). The live projection is
        # named by file and variable instead, as everywhere else.
        logger.warning(
            "[MAIN] A superseded MCP credential file remains at %s. It "
            "authenticates nothing — this backend reads only %s under the "
            "directory named by MCP_SECRETS_DIR — but it is still secret "
            "material in the config volume and host-side backups will capture "
            "it. Delete it when convenient; ECM will not delete credential "
            "material for you.",
            _superseded_projection,
            MCP_SERVICE_FILENAME,
        )

    # Exit-path diagnostics (bd-0gt2i / GH #546): the loop exception handler
    # can only be installed once the event loop is running. Logs loudly on
    # any unhandled loop exception, then delegates to the default handler.
    _running_loop = asyncio.get_running_loop()
    exit_diagnostics.install_loop_handler(_running_loop)

    # Runtime proof of the active event-loop implementation (bead wadu3):
    # ECM pins --loop asyncio because uvloop 0.22.1 has open upstream
    # data-exposure (#645) and segfault (#706) issues. This line makes the
    # actual loop in use auditable from docker logs.
    logger.info(
        "[MAIN] Event loop implementation: %s.%s",
        type(_running_loop).__module__,
        type(_running_loop).__qualname__,
    )

    # Initialize journal database
    init_db()

    # Boot-time gauge publishes relocated out of database.init_db() so
    # database.py no longer imports observability — closing the
    # observability↔database static import cycle (bd-0nabr). These run right
    # after init_db() to preserve the original boot ordering and remain
    # best-effort: a failure is logged at DEBUG and never aborts startup.
    #
    # bd-qxi02: publish the task_schedules.next_run_at-IS-NULL count onto the
    # Prometheus gauge so SRE sees the pre-heal boot-time value in the first
    # /metrics scrape after container start.
    try:
        from observability import update_task_schedule_null_count
        update_task_schedule_null_count()
    except Exception as _null_count_err:  # pragma: no cover — best-effort
        logger.debug(
            "[MAIN] task_schedule null-count publish failed: %s",
            redact_exception_text(_null_count_err),
        )

    # bd-ygoqr: publish the DB file size onto the ecm_database_size_bytes /
    # ecm_database_wal_size_bytes gauges so operators see a value as soon as
    # /metrics is scraped, before the first weekly cleanup runs.
    try:
        from observability import update_database_size_metrics
        update_database_size_metrics()
    except Exception as _db_size_err:  # pragma: no cover — best-effort
        logger.debug(
            "[MAIN] DB size metric publish failed: %s", redact_exception_text(_db_size_err)
        )

    # Seed the ecm_pending_merges_queue_depth gauge on startup (bd-wvr1d).
    # This ensures the gauge reflects the actual queue depth immediately
    # after boot — without this, the gauge starts at 0 until the first
    # BD-F insert or BD-E accept/dismiss. Best-effort: a failed COUNT or
    # gauge.set is logged at WARN and does NOT abort startup.
    try:
        from observability import set_pending_merges_queue_depth_gauge
        _gauge_seed_sess = get_session()
        try:
            set_pending_merges_queue_depth_gauge(_gauge_seed_sess)
        finally:
            _gauge_seed_sess.close()
    except Exception as _gauge_seed_err:
        logger.warning(
            "[MAIN] Failed to seed pending_merges queue-depth gauge: %s",
            redact_exception_text(_gauge_seed_err),
        )

    # Probe the credential-bearing config files' integrity at startup (bead
    # m40pn for the cloud-backup Fernet key, extended by bead 2owpi to
    # tls_settings.json, which holds the DNS-01 provider credentials in clear
    # because ECM must renew unattended). Mode/ownership violations surface at
    # every container start instead of at the first scheduled backup or the
    # first renewal. Log-loudly-but-boot — neither probe raises (each logs an
    # unmissable ERROR itself), and actual crypto use remains fail-closed
    # inside cloud_storage.crypto. The outer try only guards an unexpected
    # import/probe crash.
    try:
        from cloud_storage.crypto import verify_key_integrity_at_startup
        verify_key_integrity_at_startup()

        from tls.settings import verify_tls_settings_integrity_at_startup
        verify_tls_settings_integrity_at_startup()
    except Exception as _key_probe_err:
        logger.error(
            "[MAIN] Config secret-file integrity startup probe crashed: %s",
            redact_exception_text(_key_probe_err),
        )

    _log_public_base_url()

    # Bead c6e0u: log ECM accounts still holding the pre-v0.16.0-0037
    # Dispatcharr id "dispatcharr:<name>". Read-only; the owner's next
    # Dispatcharr login moves a lone one, and a duplicate pair needs an admin.
    try:
        from auth.routes import audit_legacy_dispatcharr_accounts
        _legacy_audit_sess = get_session()
        try:
            audit_legacy_dispatcharr_accounts(_legacy_audit_sess)
        finally:
            _legacy_audit_sess.close()
    except Exception as _legacy_audit_err:
        logger.warning(
            "[MAIN] Legacy Dispatcharr account audit failed: %s",
            redact_exception_text(_legacy_audit_err),
        )

    # Purge all expired user sessions
    try:
        from models import UserSession
        sess = get_session()
        try:
            expired_count = sess.query(UserSession).filter(
                UserSession.expires_at < datetime.utcnow(),
            ).delete()
            sess.commit()
            if expired_count:
                logger.info("[MAIN] Purged %d expired user session(s) on startup", expired_count)
        finally:
            sess.close()
    except Exception as e:
        logger.warning("[MAIN] Failed to purge expired sessions: %s", redact_exception_text(e))

    # Remove directional suffixes from Timezone Tags (East/West affect EPG timing)
    try:
        from normalization_migration import fix_timezone_tags_remove_directional
        session = get_session()
        try:
            result = fix_timezone_tags_remove_directional(session)
            if result.get("tags_added", 0) > 0:
                logger.info("[MAIN] Added %s missing tags to Timezone Tags", result["tags_added"])
        finally:
            session.close()
    except Exception as e:
        logger.warning("[MAIN] Could not apply timezone tags fix: %s", redact_exception_text(e))

    # Ensure Provider Tags normalization rule exists for existing installations
    try:
        from normalization_migration import ensure_provider_tags_rule
        session = get_session()
        try:
            result = ensure_provider_tags_rule(session)
            if result.get("created"):
                logger.info("[MAIN] Created Provider Tags normalization rule for existing installation")
        finally:
            session.close()
    except Exception as e:
        logger.warning("[MAIN] Could not ensure Provider Tags rule: %s", redact_exception_text(e))

    # Ensure State/Province Tags normalization rule exists for existing installations
    try:
        from normalization_migration import ensure_state_province_tags_rule
        session = get_session()
        try:
            result = ensure_state_province_tags_rule(session)
            if result.get("created"):
                logger.info("[MAIN] Created Strip State/Province Tags normalization rule for existing installation")
        finally:
            session.close()
    except Exception as e:
        logger.warning(
            "[MAIN] Could not ensure Strip State/Province Tags rule: %s", redact_exception_text(e)
        )

    # Ensure Title Case normalization rule exists for existing installations
    try:
        from normalization_migration import ensure_title_case_rule
        session = get_session()
        try:
            result = ensure_title_case_rule(session)
            if result.get("created"):
                logger.info("[MAIN] Created Title Case normalization rule for existing installation")
        finally:
            session.close()
    except Exception as e:
        logger.warning("[MAIN] Could not ensure Title Case rule: %s", redact_exception_text(e))

    # Backfill tag_group_id on strip rules that were never wired (znc76.3).
    # Pre-existing installs have tag_group rules with NULL tag_group_id, so the
    # engine matcher short-circuits and the strips never fire. This repairs the
    # config drift so quality/country/etc. tags get stripped again.
    try:
        from normalization_migration import backfill_tag_group_rule_ids
        session = get_session()
        try:
            result = backfill_tag_group_rule_ids(session)
            if result.get("rules_wired", 0) > 0:
                logger.info(
                    "[MAIN] Backfilled tag_group_id on %s normalization rule(s)",
                    result["rules_wired"]
                )
        finally:
            session.close()
    except Exception as e:
        logger.warning(
            "[MAIN] Could not backfill tag_group rule ids: %s", redact_exception_text(e)
        )

    # Require a strong delimiter on the league strip rule (bd-0emgo.2) so brands
    # like "NFL RedZone" / "NFL Network" are preserved while "NFL: Buffalo Bills"
    # still strips. This is a ONE-TIME upgrade heal, gated by a persistent settings
    # marker so it runs at most once per install — the previous every-boot call
    # re-flipped require_delimiter False->True on each restart and clobbered
    # operators who deliberately disabled the option (GH #484). A marker (not an
    # Alembic data migration) is required: ECM's smart-bootstrap stamps forward
    # past data-only migrations when the schema already matches (bd-5w6jz).
    try:
        from normalization_migration import apply_league_strip_require_delimiter_once
        from config import save_settings
        if _settings_file_allows_startup_writes:
            settings = get_settings()
            if not settings.league_delimiter_heal_applied:
                session = get_session()
                try:
                    heal = apply_league_strip_require_delimiter_once(session, settings)
                finally:
                    session.close()
                if heal.get("applied"):
                    save_settings(settings)
                    if heal.get("updated", 0) > 0:
                        logger.info(
                            "[MAIN] One-time heal: enabled strong-delimiter requirement "
                            "on %s league strip rule(s)",
                            heal["updated"],
                        )
    except Exception as e:
        logger.warning(
            "[MAIN] Could not apply league strip require_delimiter heal: %s",
            redact_exception_text(e),
        )

    # GH #1026: move the legacy shared Discord / Telegram settings into Alert
    # Methods rows before the task engine starts, so the first alerts already
    # route per destination. Rows are created even when settings.json cannot
    # be written; only clearing the legacy fields waits for a writable file.
    # Not an Alembic data migration for the same reason as the heal above.
    try:
        from notification_migration import migrate_legacy_notification_settings
        migrate_legacy_notification_settings(
            allow_settings_write=_settings_file_allows_startup_writes,
        )
    except Exception as e:
        logger.warning(
            "[MAIN] Could not migrate legacy Discord/Telegram settings: %s",
            redact_exception_text(e),
        )

    # Ensure US/UK/EU are in Abbreviation Tags so Title Case preserves them
    # (otherwise US -> Us). Companion repair to the tag_group_id backfill.
    try:
        from normalization_migration import ensure_abbreviation_tags_acronyms
        session = get_session()
        try:
            result = ensure_abbreviation_tags_acronyms(session)
            if result.get("tags_added", 0) > 0:
                logger.info(
                    "[MAIN] Added %s acronym(s) to Abbreviation Tags",
                    result["tags_added"]
                )
        finally:
            session.close()
    except Exception as e:
        logger.warning(
            "[MAIN] Could not ensure Abbreviation Tags acronyms: %s", redact_exception_text(e)
        )

    # Repair duplicate auto-creation rule priorities
    try:
        from models import ChannelPipelineRule
        sess = get_session()
        try:
            all_rules = sess.query(ChannelPipelineRule).order_by(
                ChannelPipelineRule.priority, ChannelPipelineRule.id
            ).all()
            priorities = [r.priority for r in all_rules]
            if len(priorities) != len(set(priorities)):
                for idx, rule in enumerate(all_rules):
                    rule.priority = idx
                sess.commit()
                logger.info("[MAIN] Repaired duplicate auto-creation rule priorities (%d rules)", len(all_rules))
        finally:
            sess.close()
    except Exception as e:
        logger.warning(
            "[MAIN] Could not check auto-creation rule priorities: %s", redact_exception_text(e)
        )

    # GH #1055: flatten Channel Pipeline actions stored with a nested
    # ``params`` wrapper so the executor and editor see their real values.
    # Every boot, not once behind a marker: it only rewrites rows that still
    # carry a wrapper (flat rows are left byte-for-byte), so it is idempotent
    # and also repairs rules brought back by a database restore. Not an
    # Alembic data migration: smart-bootstrap stamps past data-only revisions
    # when the schema already matches (bd-5w6jz). Runs before the regex scan
    # below so that scan reads the repaired rows.
    try:
        from channel_pipeline_action_shape import repair_nested_action_params
        sess = get_session()
        try:
            repair_nested_action_params(sess)
        finally:
            sess.close()
    except Exception as e:
        logger.warning(
            "[MAIN] Could not flatten nested Channel Pipeline action params: %s",
            redact_exception_text(e),
        )

    # Scan existing rule rows for pathological regex patterns (bd-eio04.7).
    # Read-only diagnostic pass — findings are written to rule_lint_findings
    # so the UI can surface pre-lint rows that would now fail the write-time
    # linter. Does NOT disable or modify any rule.
    try:
        from tasks.rule_lint_scan import run_scan
        sess = get_session()
        try:
            summary = run_scan(sess)
            if summary.get("total_findings", 0) > 0:
                logger.info(
                    "[MAIN] Rule lint scan surfaced %d finding(s) across existing rules",
                    summary["total_findings"],
                )
        finally:
            sess.close()
    except Exception as e:
        logger.warning("[MAIN] Rule lint scan failed (non-fatal): %s", redact_exception_text(e))

    logger.info("[MAIN] CONFIG_DIR: %s", CONFIG_DIR)
    logger.info("[MAIN] CONFIG_FILE: %s", CONFIG_FILE)
    logger.info("[MAIN] CONFIG_DIR exists: %s", CONFIG_DIR.exists())
    logger.info("[MAIN] CONFIG_FILE exists: %s", CONFIG_FILE.exists())

    if CONFIG_DIR.exists():
        try:
            contents = list(CONFIG_DIR.iterdir())
            logger.info("[MAIN] CONFIG_DIR contents: %s", [str(p) for p in contents])
        except Exception as e:
            logger.error("[MAIN] Failed to list CONFIG_DIR: %s", redact_exception(e))

    # Load settings to log status and apply log level from settings
    settings = get_settings()
    logger.info("[MAIN] Settings configured: %s", settings.is_configured())
    _log_dispatcharr_url(settings.url)

    # Apply log level from settings (overrides environment variable)
    if settings.backend_log_level:
        set_log_level(settings.backend_log_level)
        logger.info("[MAIN] Applied log level from settings: %s", settings.backend_log_level)

    # Skip background services in HTTPS subprocess — only the main process
    # should run schedulers, probers, and trackers to avoid duplicate execution
    if _is_https_subprocess:
        logger.info("[MAIN] HTTPS subprocess: skipping background services (task engine, prober, tracker)")
        return

    # Start bandwidth tracker if configured
    if settings.is_configured():
        try:
            logger.debug("[MAIN] Starting bandwidth tracker with poll interval %ss", settings.stats_poll_interval)
            tracker = BandwidthTracker(get_client(), poll_interval=settings.stats_poll_interval)
            set_tracker(tracker)
            await tracker.start()
            logger.info("[MAIN] Bandwidth tracker started successfully")
        except Exception as e:
            logger.error("[MAIN] Failed to start bandwidth tracker: %s", redact_exception(e))

        # Always create stream prober for on-demand probing support
        # Note: Scheduled probing is now controlled by the Task Engine (StreamProbeTask)
        try:
            logger.debug(
                "[MAIN] Initializing stream prober (timeout: %ss, max_concurrent: %s)",
                settings.stream_probe_timeout, settings.max_concurrent_probes
            )
            prober = StreamProber(
                get_client(),
                probe_timeout=settings.stream_probe_timeout,
                use_resdet_for_resolution=settings.use_resdet_for_resolution,
                user_timezone=settings.user_timezone,
                bitrate_sample_duration=settings.bitrate_sample_duration,
                parallel_probing_enabled=settings.parallel_probing_enabled,
                max_concurrent_probes=settings.max_concurrent_probes,
                probe_capacity_wait_timeout=settings.probe_capacity_wait_timeout,
                profile_distribution_strategy=settings.profile_distribution_strategy,
                skip_recently_probed_hours=settings.skip_recently_probed_hours,
                refresh_m3us_before_probe=settings.refresh_m3us_before_probe,
                auto_reorder_after_probe=settings.auto_reorder_after_probe,
                probe_retry_count=settings.probe_retry_count,
                probe_retry_delay=settings.probe_retry_delay,
                deprioritize_failed_streams=settings.deprioritize_failed_streams,
                deprioritize_black_screen=settings.deprioritize_black_screen,
                deprioritize_low_fps=settings.deprioritize_low_fps,
                deprioritize_low_bitrate=settings.deprioritize_low_bitrate,
                low_bitrate_threshold=settings.low_bitrate_threshold,
                deprioritize_unstable=settings.deprioritize_unstable,
                deprioritize_stalled=settings.deprioritize_stalled,
                playback_reconnect_threshold=settings.playback_reconnect_threshold,
                playback_start_failure_threshold=settings.playback_start_failure_threshold,
                black_screen_detection_enabled=settings.black_screen_detection_enabled,
                black_screen_sample_duration=settings.black_screen_sample_duration,
                low_fps_threshold=settings.low_fps_threshold,
                stream_sort_priority=settings.stream_sort_priority,
                stream_sort_enabled=settings.stream_sort_enabled,
                stream_fetch_page_limit=settings.stream_fetch_page_limit,
                m3u_account_priorities=settings.m3u_account_priorities,
                failed_stream_sort_order=settings.failed_stream_sort_order,
                stream_sort_strategy=settings.stream_sort_strategy,
                stream_sort_point_rules=stream_sort_point_rules_for_evaluator(settings),
                stream_sort_tie_order=settings.stream_sort_tie_order,
            )
            prober.set_notification_callbacks(
                create_callback=create_notification_internal,
                update_callback=update_notification_internal,
                delete_by_source_callback=delete_notifications_by_source_internal
            )
            logger.info("[MAIN] Notification callbacks configured for stream prober")
            logger.info("[MAIN] StreamProber instance created: %s", prober is not None)

            set_prober(prober)
            logger.info("[MAIN] set_prober() called successfully")

            await prober.start()
            logger.info("[MAIN] prober.start() completed")

            # Verify prober is accessible via get_prober()
            test_prober = get_prober()
            logger.info("[MAIN] Verification: get_prober() returns: %s", test_prober is not None)

            logger.info("[MAIN] Stream prober initialized (scheduled probing via Task Engine)")
        except Exception as e:
            logger.error("[MAIN] Failed to initialize stream prober: %s", redact_exception(e))
            logger.error("[MAIN] Stream probing will not be available!")

    # Start the task execution engine
    try:
        # Import tasks module to trigger @register_task decorators
        import tasks  # noqa: F401 - imported for side effects
        logger.info("[MAIN] Task modules loaded and registered")

        # Register one cross-instance sync task per SyncTarget row (7ipq2.3 /
        # ADR-013 S6: task_id dbas_sync_<target_id>, per-target overlap guard)
        # and migrate any legacy shared-id 'dbas_sync' schedule rows. MUST run
        # BEFORE start_engine(): sync_from_database creates scheduled_tasks
        # rows only for ids registered at that point. Defensive internally —
        # never raises into startup.
        from tasks.dbas_sync import register_sync_target_tasks
        register_sync_target_tasks()

        # Start the task engine
        from task_engine import start_engine, get_engine
        await start_engine()
        logger.info("[MAIN] Task execution engine started")

        # Set notification callbacks on the task engine for progress updates
        engine = get_engine()
        engine.set_notification_callbacks(
            create_callback=create_notification_internal,
            update_callback=update_notification_internal,
            delete_callback=delete_notifications_by_source_internal,
        )
        logger.info("[MAIN] Task engine notification callbacks configured")

        # Connect the prober to the StreamProbeTask AFTER tasks are registered
        prober = get_prober()
        if prober:
            try:
                from task_registry import get_registry
                registry = get_registry()
                stream_probe_task = registry.get_task_instance("stream_probe")
                if stream_probe_task:
                    stream_probe_task.set_prober(prober)
                    logger.info("[MAIN] Connected StreamProber to StreamProbeTask")
                else:
                    logger.warning("[MAIN] StreamProbeTask not found in registry")

                epg_event_probe_task = registry.get_task_instance("epg_event_probe")
                if epg_event_probe_task:
                    epg_event_probe_task.set_prober(prober)
                    logger.info("[MAIN] Connected StreamProber to EPGEventProbeTask")
                else:
                    logger.warning("[MAIN] EPGEventProbeTask not found in registry")

                failed_reprobe_task = registry.get_task_instance("failed_stream_reprobe")
                if failed_reprobe_task:
                    failed_reprobe_task.set_prober(prober)
                    logger.info("[MAIN] Connected StreamProber to FailedStreamReprobeTask")
                else:
                    logger.warning("[MAIN] FailedStreamReprobeTask not found in registry")

                black_screen_scan_task = registry.get_task_instance("black_screen_scan")
                if black_screen_scan_task:
                    black_screen_scan_task.set_prober(prober)
                    logger.info("[MAIN] Connected StreamProber to BlackScreenScanTask")
                else:
                    logger.warning("[MAIN] BlackScreenScanTask not found in registry")

                playback_probe_task = registry.get_task_instance("playback_probe")
                if playback_probe_task:
                    playback_probe_task.set_prober(prober)
                    logger.info("[MAIN] Connected StreamProber to PlaybackProbeTask")
                else:
                    logger.warning("[MAIN] PlaybackProbeTask not found in registry")
            except Exception as e:
                logger.warning(
                    "[MAIN] Failed to connect prober to task: %s", redact_exception_text(e)
                )
    except Exception as e:
        logger.error("[MAIN] Failed to start task engine: %s", redact_exception(e))
        logger.error("[MAIN] Scheduled tasks will not be available!")

    # Schedule a background auto-sync for channel groups in probe schedules
    # Removes stale groups and adds new groups automatically
    async def _check_stale_groups_on_startup():
        await asyncio.sleep(15)  # Wait for services to be ready
        try:
            from models import TaskSchedule as TaskScheduleModel, Notification as NotificationModel
            client = get_client()
            current_groups = await client.get_channel_groups()
            current_by_id = {g["id"]: g.get("name") for g in current_groups}

            sess = get_session()
            try:
                schedules = sess.query(TaskScheduleModel).filter(
                    TaskScheduleModel.task_id == "stream_probe"
                ).all()
                total_stale = 0
                for sched in schedules:
                    params = sched.get_parameters()
                    stored = params.get("channel_groups", [])
                    if not stored:
                        continue

                    if isinstance(stored[0], int):
                        valid = [gid for gid in stored if gid in current_by_id]
                        stale = [gid for gid in stored if gid not in current_by_id]
                    else:
                        current_by_name = {g.get("name"): g["id"] for g in current_groups}
                        valid = [current_by_name[n] for n in stored if n in current_by_name]
                        stale = [n for n in stored if n not in current_by_name]

                    # Only remove stale groups — do NOT auto-add new groups.
                    # Users control which groups to probe via the schedule editor.
                    # The auto_sync_groups parameter handles "probe all groups" when enabled.
                    if stale:
                        params["channel_groups"] = valid
                        params.pop("_stale_groups", None)
                        sched.set_parameters(params)
                        sess.add(sched)
                        total_stale += len(stale)

                        logger.info("[MAIN] Startup: auto-removed %s stale group(s) from probe schedule %s", len(stale), sched.id)

                if total_stale:
                    sess.commit()
                    logger.info("[MAIN] Startup: auto-removed %s stale group(s) from probe schedules", total_stale)

                # Clean up any stale group notifications since we auto-fix
                stale_notifs = sess.query(NotificationModel).filter(
                    NotificationModel.source_id == "stream_probe_stale_groups",
                ).all()
                for n in stale_notifs:
                    sess.delete(n)
                if stale_notifs:
                    sess.commit()
            finally:
                sess.close()
        except Exception as e:
            logger.debug(
                "[MAIN] Stale groups startup check skipped: %s", redact_exception_text(e)
            )

    asyncio.create_task(_check_stale_groups_on_startup())

    # Start the daily update-availability check (bead
    # enhancedchannelmanager-nhkd4). This replaces the header's client-side
    # "Update available" pill with a reconciling notification-centre entry.
    # It sits below the `_is_https_subprocess` early return above, so exactly
    # one process per container writes the row — the single-writer property the
    # (unenforceable at the schema level) source/source_id dedup key relies on.
    try:
        from services.version_check import start_version_check_loop
        start_version_check_loop()
        logger.info("[MAIN] Update-availability check scheduled (every 24 hours)")
    except Exception as e:
        logger.warning(
            "[MAIN] Failed to start update-availability check: %s", redact_exception_text(e)
        )

    # Break-glass visibility (bead 04c0u.9 remediation). The environment form
    # of the escape hatch is read on every cookie issue and was previously
    # silent everywhere: no startup line, no status field, no UI signal. An
    # operator who set it at 02:00 to recover and then forgot it had every
    # session cookie shipping without Secure indefinitely. Put it at the top of
    # the log where a restart cannot hide it.
    try:
        from tls.settings import break_glass_environment_override
        if break_glass_environment_override():
            logger.warning(
                "[MAIN] ECM_ALLOW_HTTP_SESSION_COOKIES is set: browser session "
                "cookies will be issued WITHOUT Secure even when this instance "
                "terminates TLS, so anyone who can observe the HTTP port can "
                "steal a live session. This is emergency recovery only — unset "
                "it and restart ECM once HTTPS is reachable."
            )
    except Exception as e:
        logger.warning(
            "[MAIN] Failed to check session-cookie break-glass state: %s",
            redact_exception_text(e),
        )

    # Start TLS certificate renewal manager
    try:
        from tls.settings import get_tls_settings
        from tls.renewal import renewal_manager
        tls_settings = get_tls_settings()
        if tls_settings.enabled and tls_settings.mode == "letsencrypt" and tls_settings.auto_renew:
            renewal_manager.start(check_interval=86400)  # Check every 24 hours
            logger.info("[MAIN] TLS certificate renewal manager started")
        else:
            logger.info("[MAIN] TLS auto-renewal not enabled, skipping renewal manager")
    except Exception as e:
        logger.warning("[MAIN] Failed to start TLS renewal manager: %s", redact_exception_text(e))

    # Start HTTPS server if TLS is configured
    try:
        from tls.https_server import start_https_if_configured
        await start_https_if_configured()
    except Exception as e:
        logger.warning("[MAIN] Failed to start HTTPS server: %s", redact_exception_text(e))

    logger.info("=" * 60)


@app.on_event("shutdown")
async def shutdown_event():
    """Clean up on shutdown."""
    logger.info("[MAIN] Enhanced Channel Manager shutting down")

    # First, before anything that can block: record in-flight Channel Pipeline
    # runs as interrupted and write the clean-shutdown marker, so a stop
    # timeout that kills ECM later in this hook is not mistaken for a crash at
    # the next startup (GH #1206). stop_engine() below waits for active tasks.
    try:
        from task_engine import begin_engine_shutdown
        await begin_engine_shutdown()
    except Exception as e:
        logger.error(
            "[MAIN] Error recording clean shutdown: %s", redact_exception_text(e)
        )

    # Stop HTTPS server
    try:
        from tls.https_server import stop_https_server
        await stop_https_server()
        logger.info("[MAIN] HTTPS server stopped")
    except Exception as e:
        logger.error("[MAIN] Error stopping HTTPS server: %s", redact_exception_text(e))

    # Debug-bundle jobs live only in this process: delete their artifacts
    # rather than leave them in the temp directory (bead pdkke).
    try:
        from routers.channel_pipeline import discard_debug_bundle_jobs
        discard_debug_bundle_jobs()
    except Exception as e:
        logger.warning(
            "[MAIN] Error discarding debug bundle jobs: %s", redact_exception_text(e)
        )

    # Stop the update-availability check
    try:
        from services.version_check import stop_version_check_loop
        stop_version_check_loop()
    except Exception as e:
        logger.warning(
            "[MAIN] Error stopping update-availability check: %s", redact_exception_text(e)
        )

    # Stop TLS renewal manager
    try:
        from tls.renewal import renewal_manager
        renewal_manager.stop()
        logger.info("[MAIN] TLS renewal manager stopped")
    except Exception as e:
        logger.error("[MAIN] Error stopping TLS renewal manager: %s", redact_exception_text(e))

    # Stop task engine
    try:
        from task_engine import stop_engine
        await stop_engine()
        logger.info("[MAIN] Task execution engine stopped")
    except Exception as e:
        logger.error("[MAIN] Error stopping task engine: %s", redact_exception_text(e))

    # Stop bandwidth tracker
    tracker = get_tracker()
    if tracker:
        await tracker.stop()

    # Stop stream prober
    prober = get_prober()
    if prober:
        await prober.stop()

    # Deliver alerts still in the digest window (GH #1026). After the task
    # engine and prober stop, so their final alerts are already queued.
    try:
        from alert_methods import flush_pending_alerts
        await flush_pending_alerts()
    except Exception as e:
        logger.warning("[MAIN] Error flushing pending alerts: %s", redact_exception_text(e))

    # Shut down the CPU-bound thread pool (bd-w3z4h)
    try:
        from concurrency import shutdown_cpu_pool
        shutdown_cpu_pool(wait=False)
        logger.info("[MAIN] CPU-bound thread pool shut down")
    except Exception as e:
        logger.warning("[MAIN] Error shutting down CPU pool: %s", redact_exception_text(e))


# Serve static files in production
#
# Cache-Control defaults (bd-hl603):
#   /assets/*  -> "public, max-age=31536000, immutable"
#       Vite emits content-hashed filenames in frontend/dist/assets/* (see
#       frontend/vite.config.ts). The bytes at /assets/index-<hash>.js never
#       change for that hash — a new build produces a new filename. They are
#       eternal-cache-safe.
#   /          -> "no-cache, must-revalidate"
#   /index.html (served via the SPA fallback)
#       The entry-point HTML references the hashed bundles by name. It MUST
#       be revalidated on every load so a fresh deploy's bundle URLs are
#       picked up. Without this, browsers / proxies that apply heuristic
#       caching to HTML hand users a stale index.html pointing at a
#       /assets/index-<old-hash>.js that has been removed from disk —
#       producing 404s and the kind:"chunk_load" client-error spike that
#       docs/runbooks/frontend_error_rate.md alerts on.
#
# Operator-facing cache-invalidation procedure:
#   docs/runbooks/infra-cache-invalidation.md (companion runbook, covers
#   reverse proxies and CDNs that may override or mask these defaults).
ASSETS_CACHE_CONTROL = "public, max-age=31536000, immutable"
INDEX_CACHE_CONTROL = "no-cache, must-revalidate"


def spa_headers_for(full_path: str) -> dict[str, str]:
    """Build the response headers for an SPA (index.html) route.

    Every SPA route gets the revalidate-always Cache-Control (bd-hl603).
    """
    return {"Cache-Control": INDEX_CACHE_CONTROL}


class ImmutableStaticFiles(StaticFiles):
    """StaticFiles variant that stamps Cache-Control: immutable on every response.

    Used for /assets/*, where Vite's content-hashed filenames make the bytes
    at any given path immutable for the lifetime of that hash.
    """

    def file_response(self, *args, **kwargs):  # type: ignore[override]
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = ASSETS_CACHE_CONTROL
        return response


static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.exists(static_dir):
    app.mount(
        "/assets",
        ImmutableStaticFiles(directory=os.path.join(static_dir, "assets")),
        name="assets",
    )
    # Serve downloadable scripts (VLC protocol handlers, etc.)
    scripts_dir = os.path.join(static_dir, "scripts")
    if os.path.exists(scripts_dir):
        app.mount(
            "/scripts", StaticFiles(directory=scripts_dir), name="scripts"
        )
    # Serve bundled documentation (ffmpeg reference, etc.)
    docs_dir = os.path.join(static_dir, "docs")
    if os.path.exists(docs_dir):
        app.mount(
            "/docs", StaticFiles(directory=docs_dir, html=True), name="docs"
        )

    # Any /api/* path not claimed by a registered router returns JSON 404.
    # Without this the SPA catch-all below would serve index.html for GET
    # /api/<unknown> (200) and 405 for other methods, masking proper API
    # error semantics and breaking path-injection tests where URL-encoded
    # slashes decode into multi-segment paths that the typed {filename}
    # param cannot match. Registered before the SPA so real routers
    # (registered earlier via include_router) still win by match order.
    @app.api_route(
        "/api/{full_path:path}",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def api_not_found(full_path: str):
        raise HTTPException(status_code=404, detail="Not Found")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        # Serve index.html for all non-API routes (SPA routing).
        # Cache-Control: no-cache, must-revalidate ensures the browser always
        # re-validates the entry-point HTML so it picks up the latest bundle
        # hashes after a deploy. See bd-hl603 and the comment block above the
        # static-file mounts.
        index_path = os.path.join(static_dir, "index.html")
        if os.path.exists(index_path):
            return FileResponse(index_path, headers=spa_headers_for(full_path))
        return {"detail": "Frontend not built"}


if __name__ == "__main__":
    import uvicorn
    from clean_shutdown import UVICORN_GRACEFUL_SHUTDOWN_SECONDS
    from tls.https_server import resolve_loop_choice
    # Support ECM_PORT for direct invocation consistency with entrypoint.sh
    # This is an app-level runtime configuration and is not persisted to settings.json.
    port = get_http_port()
    logger.info("[MAIN] Starting uvicorn on port %s (from ECM_PORT environment variable)", port)
    # loop= mirrors entrypoint.sh --loop (bead wadu3): pin stdlib asyncio,
    # ECM_UVICORN_LOOP is the escape hatch.
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        reload=True,
        loop=resolve_loop_choice(),
        # GH #1206: bound the connection drain like every other launch point.
        timeout_graceful_shutdown=UVICORN_GRACEFUL_SHUTDOWN_SECONDS,
    )

"""HTTPS-subprocess -> main-process proxy for the lock-participating write paths.

GH #720 Part B (policy decision: MAIN IS THE SOLE WRITER OF THE AUTO-SYNC RECONCILE).
In TLS mode a second request-serving ``uvicorn main:app`` subprocess (env
``ECM_HTTPS_SUBPROCESS=1``) can serve requests, while the monitor sweep + the
scheduler run only in the main process. So a request that triggers the auto-sync
reconcile / an ``assign_channel_profile`` pipeline write, or that runs a
background task, could execute in the subprocess and race the main process — and
the IN-PROCESS per-effective-group lock (and the per-process task engine) would
not coordinate across the two processes.

This middleware — active ONLY in the HTTPS subprocess — forwards the small,
explicit allowlist of those routes to the MAIN process's local HTTP port and
relays the response verbatim, so the LOCK-PARTICIPATING writes (the group-
settings save's cascade + reconcile, the channel-pipeline / auto-creation run,
the post-refresh sweep) and ALL background task runs execute ONLY in the main
process, where the lock + scheduler are authoritative. Every other route is
served locally, unchanged.

SCOPE (honest): this covers the AUTO-SYNC RECONCILE + ``assign_channel_profile``
pipeline paths (the ones that participate in ``_group_locks``) and background
task runs — NOT every channel-profile membership write. The DIRECT membership-
edit endpoints (``PATCH /api/channel-profiles/{id}/channels[/bulk-update]``) are
a SEPARATE, PRE-EXISTING concern: they never participated in ``_group_locks``
(even in main they run unlocked), so forwarding them would be theater. They are
tracked in bead nq3ed, not addressed here.

Security: hard-coded target (127.0.0.1 + the main HTTP port), an exact
method+path allowlist (bounded responses only: JSON, and the debug-bundle
archive, which is read whole like any other; no streaming, no websockets, no
open proxy), and a plain header/body pass-through (auth headers preserved).
Requests the auth middleware authenticated as the MCP sidecar are forwarded
whatever their route (bead kx1z3); the sidecar's allow-list limits those to
the JSON routes its tools call. No proxy
timeout ceiling is imposed — the MAIN process's own request-timeout middleware
is authoritative (it 504s non-exempt routes and exempts long-running task runs),
so the proxy must NOT cut a legitimately long task run to a 502.
"""
from __future__ import annotations

import logging
import re
from urllib.parse import quote

import httpx
from starlette.requests import Request
from starlette.responses import Response

logger = logging.getLogger(__name__)

# (HTTP method, compiled path regex) — the ONLY routes forwarded to main. These
# are the routes that mutate channel-profile membership or trigger a reconcile /
# background task, so they must execute ONLY in the main process (where the
# per-effective-group lock is authoritative and the scheduler runs):
#   - the M3U group-settings save (cascade + instant reconcile)
#   - the single-account M3U refresh (spawns the post-refresh poll -> full sweep)
#   - the Channel Pipeline run endpoints, /run-selected included (an
#     assign_channel_profile action; the in-process revert/run mutex)
#   - the Channel Pipeline planned run, prepare and commit (the plan store and
#     the planned-run lock are in-process; bead hjtln.27)
#   - the Channel Pipeline rollback / restore-snapshot endpoints (the
#     per-execution revert claim is in-process; bead hjtln.20)
#   - the Emby clear-logos and normalization apply prepare/commit pairs (the
#     plan store, the clear-logos job table and the apply lock are
#     in-process; bead hjtln.28)
#   - ANY task run (the task registry IS populated in the subprocess, so a
#     subprocess run of m3u_change_monitor would sweep and channel_pipeline would
#     write membership — with a per-process _active_tasks that can't see main's
#     scheduled run of the same task; tasks are background work for main only)
#
# Every id segment is [^/]+, Starlette's own match for a {param}, never \d+.
# FastAPI reads "+12", "12.0", "1_2", " 12" and "12 " as the int 12, so a \d+
# segment would let those spellings run here, outside main's in-process lock
# for that route (review DI20-7, bead f88y3.23). Over-forwarding a non-int id
# is harmless: main answers 404/422.
_FORWARD_ALLOWLIST = [
    ("PATCH", re.compile(r"^/api/m3u/accounts/[^/]+/group-settings$")),
    ("POST", re.compile(r"^/api/m3u/refresh/[^/]+$")),
    # channel_pipeline_router is dual-mounted: the canonical /api/channel-pipeline
    # AND the deprecated alias /api/auto-creation (main.py). BOTH run the same
    # reconcile/assign-profile handler, so BOTH must be forwarded (1a).
    ("POST", re.compile(r"^/api/channel-pipeline/run$")),
    ("POST", re.compile(r"^/api/channel-pipeline/rules/[^/]+/run$")),
    ("POST", re.compile(r"^/api/auto-creation/run$")),
    ("POST", re.compile(r"^/api/auto-creation/rules/[^/]+/run$")),
    # /run-selected runs the same pipeline as /run (bead hjtln.28), and every
    # run takes part in the in-process revert/run mutex (_RUNS_IN_FLIGHT in
    # channel_pipeline_engine, bead hjtln.26): served here, a run would not
    # see a rollback in flight in main, nor a rollback here a run there.
    ("POST", re.compile(r"^/api/(?:channel-pipeline|auto-creation)/run-selected$")),
    # The planned run (bead hjtln.27): prepare stores its plan in the
    # in-memory mutation_plan_store, and commit consumes it under
    # _MCP_PLANNED_RUN_LOCK and refuses while _COMPENSATION_TASKS is busy.
    # All three are per-process, so both routes run in main, where the MCP
    # sidecar's HTTP calls run. Forward them together: a commit forwarded
    # without its prepare could never find a plan prepared here. Main's
    # request-timeout exemption for /run/commit (hjtln.25) also applies to
    # this process's timeout middleware, which wraps this proxy.
    ("POST", re.compile(r"^/api/(?:channel-pipeline|auto-creation)/run/(?:prepare|commit)$")),
    # Rollback and snapshot restore of an execution (bead hjtln.20): the
    # one-revert-per-execution claim (_REVERTS_IN_PROGRESS in
    # channel_pipeline_engine) is in-process, so every revert must run in
    # main, or an HTTPS rollback could overlap an HTTP one. Both mounts.
    ("POST", re.compile(r"^/api/channel-pipeline/executions/[^/]+/(?:rollback|restore-snapshot)$")),
    ("POST", re.compile(r"^/api/auto-creation/executions/[^/]+/(?:rollback|restore-snapshot)$")),
    # Task run AND cancel — both must hit the SAME (main) engine, else a
    # forwarded run cannot be cancelled from HTTPS (per-process _active_tasks).
    ("POST", re.compile(r"^/api/tasks/[^/]+/run$")),
    ("POST", re.compile(r"^/api/tasks/[^/]+/cancel$")),
    ("POST", re.compile(r"^/api/profile-conflict-reviews/[^/]+/accept$")),
    # The other two prepare/commit pairs on the in-memory mutation_plan_store
    # (bead hjtln.28), forwarded together as hjtln.27 did for the planned
    # run, so a plan prepared over either listener commits over either.
    # Emby logo clearing: prepare creates the plan, the POST consumes it and
    # starts a job held in this process's _CLEAR_LOGOS_JOBS, so the job's
    # status poll must reach main too, or a job started there is a 404 here.
    ("POST", re.compile(r"^/api/emby/clear-logos(?:/prepare)?$")),
    ("GET", re.compile(r"^/api/emby/clear-logos/[^/]+$")),
    # Normalization apply: one route, a dry run with actions prepares and an
    # execute consumes, under the in-process _APPLY_TO_CHANNELS_EXECUTE_LOCK.
    ("POST", re.compile(r"^/api/normalization/apply-to-channels$")),
    # Background jobs held in a per-process table (bead kx1z3), each POST
    # forwarded with its poll, as for the Emby job above: a job started in
    # main is unknown here. The guide migration also refuses a second apply
    # through _GUIDE_MIGRATION_APPLY_LOCK and the active-job id, both
    # in-process, so two applies (one per listener) did not exclude each other.
    ("POST", re.compile(r"^/api/channels/bulk-commit$")),
    ("GET", re.compile(r"^/api/channels/bulk-commit/[^/]+$")),
    ("POST", re.compile(r"^/api/epg/migration/apply$")),
    ("GET", re.compile(r"^/api/epg/migration/apply/[^/]+$")),
    ("POST", re.compile(r"^/api/(?:channel-pipeline|auto-creation)/debug-bundle$")),
    ("GET", re.compile(r"^/api/(?:channel-pipeline|auto-creation)/debug-bundle/[^/]+$")),
    # A DBAS restore from a saved backup (bead kx1z3): the one-snapshot-at-a-
    # time _SAVED_RESTORE_SNAPSHOT_LOCK is in-process, and the route starts
    # the restore on this process's task engine, whose already-running check
    # cannot see a restore running in main. The upload route,
    # /restore-dbas, is not forwarded: its body is up to 2 GiB, which this
    # proxy would hold in memory.
    ("POST", re.compile(r"^/api/backup/restore-dbas-saved$")),
    # The settings save and restart-services rebuild the bandwidth tracker
    # and stream prober under the in-process _rebuild_lock (bead kx1z3).
    # Those services run only in main. Served here, the rebuild started a
    # second tracker and prober in this process and left main's on the old
    # Dispatcharr client.
    ("POST", re.compile(r"^/api/settings$")),
    ("POST", re.compile(r"^/api/settings/restart-services$")),
]

#: ASGI scope key ``main.auth_middleware`` sets on a request it authenticated
#: as the MCP sidecar's private backend credential.
MCP_SIDECAR_SCOPE_KEY = "ecm.mcp_sidecar"

# Hop-by-hop / length headers that must NOT be copied verbatim (httpx / the
# Starlette Response recompute them).
_STRIP_REQUEST_HEADERS = {"host", "content-length", "connection", "transfer-encoding"}
_STRIP_RESPONSE_HEADERS = {"content-length", "connection", "transfer-encoding", "content-encoding"}


def _is_client_forwarding_header(name: str) -> bool:
    """X-Forwarded-* and Forwarded, which main's uvicorn trusts from loopback.

    Every forwarded request reaches main from loopback, so a client's own
    values would be believed there. This process sets its own instead.
    """
    name = name.lower()
    return name == "forwarded" or name.startswith("x-forwarded-")


def _should_forward(method: str, path: str, *, mcp_sidecar: bool = False) -> bool:
    # A "." or ".." segment matches [^/]+, but httpx removes dot-segments
    # from the URL it sends, so /api/m3u/refresh/. would reach main as the
    # refresh-all route and rules/../run as the full /run. Serve those here,
    # where they fail as they always did (422/404).
    if any(segment in (".", "..") for segment in path.split("/")):
        return False
    # Every MCP sidecar request, whatever its route (bead kx1z3). Its signed
    # claim is single-use, and the ledger of consumed claims
    # (auth.mcp_service._consumed_nonces) is in-process: checked only here, a
    # claim main had accepted could be replayed once against this listener,
    # and the reverse. Main checks every claim again when it serves the
    # request, so its ledger decides for both listeners.
    if mcp_sidecar:
        return True
    for m, pattern in _FORWARD_ALLOWLIST:
        if method == m and pattern.match(path):
            return True
    return False


async def subprocess_proxy_middleware(request: Request, call_next):
    """Forward allowlisted profile-mutating routes to the main process when
    running in the HTTPS subprocess; otherwise serve locally."""
    # Lazily import so the main process never pays for the check beyond the flag.
    from tls.https_server import is_https_subprocess

    if not is_https_subprocess() or not _should_forward(
        request.method, request.url.path,
        mcp_sidecar=request.scope.get(MCP_SIDECAR_SCOPE_KEY) is True,
    ):
        return await call_next(request)

    from config import get_http_port
    # Forward the path exactly as the client sent it. Re-encoding the decoded
    # path would decode it twice in main (%252F -> %2F -> "/"). httpx keeps
    # percent-escapes in a raw path as they are; dot-segments, which it does
    # remove, never reach here (_should_forward).
    raw_path = request.scope.get("raw_path")
    path = raw_path.decode("latin-1") if raw_path else quote(request.url.path)
    target = f"http://127.0.0.1:{get_http_port()}{path}"
    query = request.scope.get("query_string", b"")
    if query:
        target += f"?{query.decode('latin-1')}"

    body = await request.body()
    fwd_headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in _STRIP_REQUEST_HEADERS and not _is_client_forwarding_header(k)
    }
    if request.client is not None:
        fwd_headers["x-forwarded-for"] = request.client.host
    fwd_headers["x-forwarded-proto"] = "https"
    try:
        # timeout=None (finding 2): the MAIN process's request-timeout middleware
        # is authoritative — it 504s non-exempt routes at its budget and EXEMPTS
        # long-running task runs (/api/tasks/, /api/backup/), pipeline
        # rollback/restore-snapshot and /run/commit (main._TIMEOUT_EXEMPT_ROUTES).
        # A proxy ceiling
        # would cut a legitimately long forwarded task run to a false 502 while
        # it keeps running in main. So we impose no ceiling and relay whatever
        # main returns (including main's own 504).
        async with httpx.AsyncClient(timeout=None) as client:
            upstream = await client.request(
                request.method, target, content=body, headers=fwd_headers,
            )
    except Exception as e:  # noqa: BLE001 - main unreachable -> 502
        logger.warning("[TLS-PROXY] forward to main failed for %s %s: %s",
                       request.method, request.url.path, e)
        return Response(
            content=b'{"detail":"upstream (main process) unavailable"}',
            status_code=502, media_type="application/json",
        )

    resp_headers = {
        k: v for k, v in upstream.headers.items()
        if k.lower() not in _STRIP_RESPONSE_HEADERS
    }
    logger.info("[TLS-PROXY] forwarded %s %s -> main (%s)",
                request.method, request.url.path, upstream.status_code)
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=resp_headers,
        media_type=upstream.headers.get("content-type"),
    )

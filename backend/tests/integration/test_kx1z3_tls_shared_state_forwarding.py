"""Per-process state behind routes the HTTPS subprocess served itself
(bead enhancedchannelmanager-kx1z3).

With HTTPS on, a second ``uvicorn main:app`` process serves HTTPS requests,
and every module-level store is separate in each process. Two kinds of route
used such a store without being forwarded to main:

* The MCP sidecar's single-use request claims. ``auth.mcp_service`` records
  each consumed nonce in the per-process ``_consumed_nonces``, so a claim
  consumed over one listener could be replayed once over the other. Every
  request the auth middleware classifies as the sidecar is now forwarded to
  main, so main's ledger decides every claim whichever listener received it.
* Job tables and locks. A job started in one process cannot be polled in the
  other, and a lock in one process does not exclude a holder in the other.
  Each POST that starts a job is forwarded with its GET poll, as hjtln.28
  did for the Emby clear-logos job, and each route that takes one of the
  in-process locks is forwarded.

The MCP layer runs the real app twice over ASGI, once as each listener. The
two "processes" share one Python interpreter, so the test gives each its own
claim ledger and its own answer to ``is_https_subprocess()``, selected by the
listener that received the request; the real auth middleware, claim check and
proxy middleware run unchanged.
"""
import contextvars
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from auth.mcp_service import MCP_CLAIM_HEADER, ensure_mcp_service_credentials, issue_test_claim
from auth.tokens import create_access_token
from models import User
from tls.subprocess_proxy import _should_forward

_RealAsyncClient = httpx.AsyncClient

# An allow-listed sidecar route that no allowlist entry forwards on its own,
# so only the sidecar classification can send it to main.
SIDECAR_ROUTE = "/api/backup/export-sections"

_LISTENER: contextvars.ContextVar[str] = contextvars.ContextVar("listener", default="main")


class _PerListenerLedger:
    """``_consumed_nonces`` as two processes would have it: one dict each."""

    def __init__(self):
        self.by_listener = {"main": {}, "https": {}}

    def _current(self) -> dict:
        return self.by_listener[_LISTENER.get()]

    def items(self):
        return self._current().items()

    def __contains__(self, nonce):
        return nonce in self._current()

    def __len__(self):
        return len(self._current())

    def __setitem__(self, nonce, issued):
        self._current()[nonce] = issued

    def __delitem__(self, nonce):
        del self._current()[nonce]


def _listener(app, name: str):
    async def asgi(scope, receive, send):
        token = _LISTENER.set(name)
        try:
            await app(scope, receive, send)
        finally:
            _LISTENER.reset(token)

    return asgi


@pytest.fixture
def two_listeners(async_client, tmp_path):
    """The real app as main (HTTP) and as the HTTPS subprocess.

    Yields (https, http, credentials, ledger, forwards), where ``forwards``
    counts the requests the HTTPS listener's proxy sent to main.
    """
    from main import app

    projection = tmp_path / "mcp-service.json"
    credentials = ensure_mcp_service_credentials(projection)
    auth_on = SimpleNamespace(require_auth=True, setup_complete=True)
    runtime = SimpleNamespace(mcp_api_key="synthetic-inbound-client-key-kx1z3")
    ledger = _PerListenerLedger()
    forwards = []
    main_listener = _listener(app, "main")

    def to_main(**kwargs):
        forwards.append(kwargs)
        return _RealAsyncClient(transport=httpx.ASGITransport(app=main_listener), **kwargs)

    https = _RealAsyncClient(
        transport=httpx.ASGITransport(app=_listener(app, "https")), base_url="https://ecm",
    )
    http = _RealAsyncClient(transport=httpx.ASGITransport(app=main_listener), base_url="http://ecm")
    with (
        patch("main.get_auth_settings", return_value=auth_on),
        patch("auth.dependencies.get_auth_settings", return_value=auth_on),
        patch("main.get_settings", return_value=runtime),
        patch("auth.dependencies.get_settings", return_value=runtime),
        patch("main.MCP_SERVICE_FILE", projection),
        patch("auth.dependencies.MCP_SERVICE_FILE", projection),
        patch("auth.mcp_service._consumed_nonces", ledger),
        patch("tls.https_server.is_https_subprocess", side_effect=lambda: _LISTENER.get() == "https"),
        patch("config.get_http_port", return_value=6100),
        patch("tls.subprocess_proxy.httpx.AsyncClient", to_main),
    ):
        yield https, http, credentials, ledger, forwards


def _sidecar_headers(credentials, nonce: str) -> dict:
    return {
        "Authorization": f"Bearer {credentials.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(credentials, "GET", SIDECAR_ROUTE, None, nonce=nonce),
    }


class TestAnMcpClaimIsSingleUseAcrossBothListeners:

    @pytest.mark.asyncio
    async def test_a_claim_used_over_http_is_refused_over_https(self, two_listeners):
        https, http, credentials, _, _ = two_listeners
        headers = _sidecar_headers(credentials, "kx1z3-replay-to-https")

        first = await http.get(SIDECAR_ROUTE, headers=headers)
        replay = await https.get(SIDECAR_ROUTE, headers=headers)

        assert first.status_code == 200, first.text
        assert replay.status_code == 403, replay.text
        assert replay.json()["detail"] == "MCP sidecar claim already used"

    @pytest.mark.asyncio
    async def test_a_claim_used_over_https_is_refused_over_http(self, two_listeners):
        https, http, credentials, _, _ = two_listeners
        headers = _sidecar_headers(credentials, "kx1z3-replay-to-http")

        first = await https.get(SIDECAR_ROUTE, headers=headers)
        replay = await http.get(SIDECAR_ROUTE, headers=headers)

        assert first.status_code == 200, first.text
        assert replay.status_code == 403, replay.text
        assert replay.json()["detail"] == "MCP sidecar claim already used"

    @pytest.mark.asyncio
    async def test_an_https_sidecar_request_is_decided_by_mains_ledger(self, two_listeners):
        https, _, credentials, ledger, forwards = two_listeners

        response = await https.get(
            SIDECAR_ROUTE, headers=_sidecar_headers(credentials, "kx1z3-https-once"),
        )

        assert response.status_code == 200, response.text
        assert len(forwards) == 1
        assert "kx1z3-https-once" in ledger.by_listener["main"]

    @pytest.mark.asyncio
    async def test_a_human_request_on_the_same_route_is_served_locally(
        self, two_listeners, test_session,
    ):
        https, _, _, _, forwards = two_listeners
        user = User(
            username=f"admin-{uuid.uuid4().hex[:8]}", is_admin=True, is_active=True,
            auth_provider="local",
        )
        test_session.add(user)
        test_session.commit()
        token = create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)

        response = await https.get(SIDECAR_ROUTE, headers={"Authorization": f"Bearer {token}"})

        assert response.status_code == 200, response.text
        assert forwards == []


# Each POST that starts a job, with the GET that polls it, and each route that
# takes one of the in-process locks. Both mounts of the dual-mounted channel
# pipeline router.
JOB_AND_LOCK_ROUTES = [
    # _BULK_COMMIT_JOBS
    ("POST", "/api/channels/bulk-commit", "/api/channels/bulk-commit"),
    ("GET", "/api/channels/bulk-commit/{job_id}", "/api/channels/bulk-commit/0123abcd"),
    # _GUIDE_MIGRATION_JOBS and _GUIDE_MIGRATION_APPLY_LOCK
    ("POST", "/api/epg/migration/apply", "/api/epg/migration/apply"),
    ("GET", "/api/epg/migration/apply/{batch_id}", "/api/epg/migration/apply/0123abcd"),
    # _DEBUG_BUNDLE_JOBS
    ("POST", "/api/channel-pipeline/debug-bundle", "/api/channel-pipeline/debug-bundle"),
    ("GET", "/api/channel-pipeline/debug-bundle/{job_id}", "/api/channel-pipeline/debug-bundle/0123abcd"),
    ("POST", "/api/auto-creation/debug-bundle", "/api/auto-creation/debug-bundle"),
    ("GET", "/api/auto-creation/debug-bundle/{job_id}", "/api/auto-creation/debug-bundle/0123abcd"),
    # _SAVED_RESTORE_SNAPSHOT_LOCK, and the restore task it starts
    ("POST", "/api/backup/restore-dbas-saved", "/api/backup/restore-dbas-saved"),
    # _rebuild_lock, and the tracker and prober it rebuilds, which run in main
    ("POST", "/api/settings/restart-services", "/api/settings/restart-services"),
    ("POST", "/api/settings", "/api/settings"),
]


class TestJobAndLockRoutesAreForwarded:

    @pytest.mark.parametrize("method,template,path", JOB_AND_LOCK_ROUTES)
    def test_it_is_forwarded(self, method, template, path):
        assert _should_forward(method, path)

    @pytest.mark.parametrize("method,template,path", JOB_AND_LOCK_ROUTES)
    def test_the_match_is_anchored(self, method, template, path):
        assert not _should_forward(method, path + "/extra")
        assert not _should_forward(method, "/x" + path)

    @pytest.mark.parametrize("method,template,path", JOB_AND_LOCK_ROUTES)
    def test_the_app_serves_it(self, method, template, path):
        from main import app
        from route_resolution import resolve_route

        route = resolve_route(app.routes, method, path)

        assert route is not None
        assert route.path == template

    @pytest.mark.parametrize("method,path", [
        # Other routes under the same prefixes stay local.
        ("GET", "/api/settings"),
        ("POST", "/api/settings/test"),
        ("POST", "/api/epg/migration/preview"),
        ("POST", "/api/backup/restore-dbas"),
        ("GET", "/api/channels/bulk-commit"),
        ("DELETE", "/api/channels/bulk-commit/0123abcd"),
        ("POST", "/api/channels/bulk-commit/0123abcd"),
        ("GET", "/api/channel-pipeline/debug-bundle"),
    ])
    def test_other_routes_stay_local(self, method, path):
        assert not _should_forward(method, path)

    @pytest.mark.parametrize("segment", [".", ".."])
    @pytest.mark.parametrize("path", [
        "/api/channels/bulk-commit/{}",
        "/api/epg/migration/apply/{}",
        "/api/channel-pipeline/debug-bundle/{}",
    ])
    def test_a_dot_segment_job_id_is_not_forwarded(self, path, segment):
        assert not _should_forward("GET", path.format(segment))

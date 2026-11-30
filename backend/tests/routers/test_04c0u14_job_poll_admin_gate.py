"""bead 04c0u.14 — the single-shot job-poll routes take their POST's admin gate.

THE GAP
-------

``POST /api/channels/bulk-commit`` and ``POST /api/emby/clear-logos`` are
admin-gated (``RequireAdminIfEnabled``), but their poll routes
``GET /api/channels/bulk-commit/{job_id}`` and
``GET /api/emby/clear-logos/{job_id}`` only had the global
authenticated-user gate. A completed result is evicted on its FIRST read, so
an authenticated non-admin who read the job id first took the result away
from the admin's UI or MCP client that started it.

PO DECISION 2026-11-29: gate both GETs with ``RequireAdminIfEnabled``, the
same dependency as their POSTs. That dependency ADMITS the MCP service
principal (it carries ``is_admin=True``), so the MCP tools that poll these
routes keep working, and it no-ops when authentication is disabled, so that
posture is unchanged. The human-admin-only family is deliberately NOT used.

HOW THIS IS TESTED
------------------

Through the real ASGI app: the real auth middleware and the real
``require_admin_if_enabled`` dependency run. Humans authenticate with real
JWTs minted for real ``User`` rows in the test database; the MCP principal
authenticates with a real private backend key and a signed sidecar claim.
Only the auth-settings posture is pinned, and jobs are seeded directly into
each router's in-memory job store.
"""

from types import SimpleNamespace
from unittest.mock import patch
import uuid

import pytest

from auth.mcp_service import (
    MCP_CLAIM_HEADER,
    ensure_mcp_service_credentials,
    issue_test_claim,
)
from auth.tokens import create_access_token
from models import User
from routers import channels as channels_router
from routers import emby as emby_router


PUBLIC_KEY = "synthetic-inbound-client-key-04c0u14"


def _bulk_store():
    return channels_router._BULK_COMMIT_JOBS, channels_router._BulkCommitJob


def _emby_store():
    return emby_router._CLEAR_LOGOS_JOBS, emby_router._ClearLogosJob


POLL_ROUTES = [
    pytest.param("/api/channels/bulk-commit/{job_id}", _bulk_store, id="bulk-commit"),
    pytest.param("/api/emby/clear-logos/{job_id}", _emby_store, id="emby-clear-logos"),
]


def _posture(require_auth: bool):
    return SimpleNamespace(require_auth=require_auth, setup_complete=True)


@pytest.fixture
def auth_posture(tmp_path):
    """Pin the auth posture at both read sites and project real MCP
    sidecar credentials. Yields a setter so a test can flip the posture."""
    projection = tmp_path / "mcp-service.json"
    credentials = ensure_mcp_service_credentials(projection)
    state = {"settings": _posture(True)}
    runtime = SimpleNamespace(mcp_api_key=PUBLIC_KEY)
    with (
        patch("main.get_auth_settings", side_effect=lambda: state["settings"]),
        patch("auth.dependencies.get_auth_settings", side_effect=lambda: state["settings"]),
        patch("main.get_settings", return_value=runtime),
        patch("auth.dependencies.get_settings", return_value=runtime),
        patch("main.MCP_SERVICE_FILE", projection),
        patch("auth.dependencies.MCP_SERVICE_FILE", projection),
    ):
        yield SimpleNamespace(
            credentials=credentials,
            set_require_auth=lambda value: state.__setitem__("settings", _posture(value)),
        )


def _token_for(test_session, *, is_admin: bool) -> str:
    user = User(
        username=f"{'admin' if is_admin else 'viewer'}-{uuid.uuid4().hex[:8]}",
        is_admin=is_admin,
        is_active=True,
        auth_provider="local",
    )
    test_session.add(user)
    test_session.commit()
    return create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _mcp_headers(credentials, path: str) -> dict:
    return {
        "Authorization": f"Bearer {credentials.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(credentials, "GET", path, None),
    }


@pytest.fixture
def seed_job():
    """Seed jobs into a router's real in-memory store; remove them afterwards."""
    seeded = []

    def _seed(store_factory, *, status: str):
        store, job_cls = store_factory()
        job_id = uuid.uuid4().hex
        job = job_cls()
        job.status = status
        if status == "completed":
            job.result = {"marker": f"result-{job_id}"}
        elif status == "failed":
            job.error = "synthetic failure"
        store[job_id] = job
        seeded.append((store, job_id))
        return job_id, store

    yield _seed
    for store, job_id in seeded:
        store.pop(job_id, None)


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("template,store_factory", POLL_ROUTES)
@pytest.mark.asyncio
async def test_anonymous_caller_is_refused(async_client, auth_posture, seed_job, template, store_factory):
    job_id, store = seed_job(store_factory, status="completed")
    response = await async_client.get(template.format(job_id=job_id))
    assert response.status_code == 401, response.text
    assert job_id in store


@pytest.mark.parametrize("template,store_factory", POLL_ROUTES)
@pytest.mark.asyncio
async def test_non_admin_is_refused_and_does_not_consume_the_result(
    async_client, test_session, auth_posture, seed_job, template, store_factory
):
    """The core of the bead: a non-admin read must neither see nor evict the
    completed result, so the admin's own poll still receives it."""
    job_id, store = seed_job(store_factory, status="completed")
    path = template.format(job_id=job_id)

    refused = await async_client.get(path, headers=_bearer(_token_for(test_session, is_admin=False)))
    assert refused.status_code == 403, refused.text
    assert f"result-{job_id}" not in refused.text
    assert job_id in store, "a refused non-admin read evicted the completed result"

    admin = await async_client.get(path, headers=_bearer(_token_for(test_session, is_admin=True)))
    assert admin.status_code == 200, admin.text
    assert admin.json() == {
        "job_id": job_id,
        "status": "completed",
        "result": {"marker": f"result-{job_id}"},
    }


@pytest.mark.parametrize("template,store_factory", POLL_ROUTES)
@pytest.mark.asyncio
async def test_non_admin_is_refused_on_running_and_failed_jobs(
    async_client, test_session, auth_posture, seed_job, template, store_factory
):
    token = _token_for(test_session, is_admin=False)
    for status in ("running", "failed"):
        job_id, store = seed_job(store_factory, status=status)
        response = await async_client.get(template.format(job_id=job_id), headers=_bearer(token))
        assert response.status_code == 403, (status, response.text)
        assert job_id in store


# ---------------------------------------------------------------------------
# Admitted principals
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("template,store_factory", POLL_ROUTES)
@pytest.mark.asyncio
async def test_admin_reads_completed_result_once(
    async_client, test_session, auth_posture, seed_job, template, store_factory
):
    job_id, store = seed_job(store_factory, status="completed")
    path = template.format(job_id=job_id)
    token = _token_for(test_session, is_admin=True)

    first = await async_client.get(path, headers=_bearer(token))
    assert first.status_code == 200, first.text
    assert first.json()["result"] == {"marker": f"result-{job_id}"}
    assert job_id not in store

    # Single-shot retrieval is unchanged.
    second = await async_client.get(path, headers=_bearer(token))
    assert second.status_code == 404, second.text


@pytest.mark.parametrize("template,store_factory", POLL_ROUTES)
@pytest.mark.asyncio
async def test_failed_job_stays_readable(
    async_client, test_session, auth_posture, seed_job, template, store_factory
):
    job_id, store = seed_job(store_factory, status="failed")
    path = template.format(job_id=job_id)
    token = _token_for(test_session, is_admin=True)
    for _ in range(2):
        response = await async_client.get(path, headers=_bearer(token))
        assert response.status_code == 200, response.text
        assert response.json() == {
            "job_id": job_id,
            "status": "failed",
            "error": "synthetic failure",
        }
    assert job_id in store


@pytest.mark.parametrize("template,store_factory", POLL_ROUTES)
@pytest.mark.asyncio
async def test_mcp_service_principal_is_admitted(
    async_client, auth_posture, seed_job, template, store_factory
):
    job_id, store = seed_job(store_factory, status="completed")
    path = template.format(job_id=job_id)
    response = await async_client.get(path, headers=_mcp_headers(auth_posture.credentials, path))
    assert response.status_code == 200, response.text
    assert response.json()["result"] == {"marker": f"result-{job_id}"}
    assert job_id not in store


@pytest.mark.parametrize("template,store_factory", POLL_ROUTES)
@pytest.mark.asyncio
async def test_auth_disabled_posture_is_unchanged(
    async_client, test_session, auth_posture, seed_job, template, store_factory
):
    """With ``require_auth`` false the gate no-ops, as it does for the POSTs,
    even on an instance that already has an operator identity."""
    _token_for(test_session, is_admin=True)  # an operator identity exists
    auth_posture.set_require_auth(False)
    job_id, _store = seed_job(store_factory, status="completed")
    response = await async_client.get(template.format(job_id=job_id))
    assert response.status_code == 200, response.text
    assert response.json()["result"] == {"marker": f"result-{job_id}"}


# ---------------------------------------------------------------------------
# The gate is the SAME dependency as the POST, not the human-admin family
# ---------------------------------------------------------------------------
def _gate_qualnames(method: str, path: str) -> set:
    from fastapi.routing import APIRoute
    from main import app

    def walk(dep, out):
        if dep.call is not None:
            out.add(getattr(dep.call, "__qualname__", ""))
        for child in dep.dependencies:
            walk(child, out)
        return out

    for route in app.routes:
        if isinstance(route, APIRoute) and route.path == path and method in route.methods:
            return {q for q in walk(route.dependant, set()) if "admin" in q.lower()}
    raise AssertionError(f"route not registered: {method} {path}")


@pytest.mark.parametrize(
    "poll,start",
    [
        ("/api/channels/bulk-commit/{job_id}", "/api/channels/bulk-commit"),
        ("/api/emby/clear-logos/{job_id}", "/api/emby/clear-logos"),
    ],
)
def test_poll_route_uses_its_post_routes_gate(poll, start):
    poll_gates = _gate_qualnames("GET", poll)
    assert poll_gates == {"require_admin_if_enabled.<locals>.check_admin"}
    assert poll_gates == _gate_qualnames("POST", start)

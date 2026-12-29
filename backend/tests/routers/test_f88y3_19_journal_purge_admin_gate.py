"""bead enhancedchannelmanager-f88y3.19: the journal purge is admin-only and
refuses a window under one day.

WHAT WAS WRONG
--------------

``DELETE /api/journal/purge`` (routers/journal.py) had no route-level admin
dependency. The global auth middleware checks authentication, not role, so
any signed-in non-admin could erase the audit journal. ``journal.
purge_old_entries`` also accepted ``days=0`` or a negative value, which puts
the cutoff at or after now and deletes every row. Found by the SEC-9 review
(S9-6).

WHAT THIS PINS
--------------

Through the real ASGI app, the real auth middleware, real signed JWTs and the
real test database:

* anonymous, auth on     -> 401, nothing deleted
* non-admin, auth on     -> 403 "Admin access required", nothing deleted
* admin, auth on         -> 200, only rows older than the window deleted
* admin, ``days`` <= 0   -> 422, nothing deleted
* MCP sidecar principal  -> 403 from the 04c0u.4 capability matrix, which does
                            not list the route (``RequireAdminIfEnabled``
                            itself would admit it)
"""
from contextlib import ExitStack
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from auth.mcp_capabilities import is_mcp_route_allowed
from auth.mcp_service import MCP_CLAIM_HEADER, MCPServiceCredentials, issue_test_claim
from auth.tokens import create_access_token
from models import JournalEntry, User

SIDECAR_CREDENTIALS = MCPServiceCredentials(
    "<synthetic-backend-key-f88y3-19>", "<synthetic-confirmation-key-f88y3-19>"
)


class _Posture:
    def __init__(self, *, require_auth=True, sidecar=False):
        self.require_auth = require_auth
        self.sidecar = sidecar
        self._stack = ExitStack()

    def __enter__(self):
        posture = SimpleNamespace(require_auth=self.require_auth, setup_complete=True)
        enter = self._stack.enter_context
        enter(patch("main.get_auth_settings", return_value=posture))
        enter(patch("auth.dependencies.get_auth_settings", return_value=posture))
        if self.sidecar:
            enter(patch("main.load_mcp_service_credentials",
                        return_value=SIDECAR_CREDENTIALS))
            enter(patch("auth.dependencies.load_mcp_service_credentials",
                        return_value=SIDECAR_CREDENTIALS))
            enter(patch("main.get_settings",
                        return_value=SimpleNamespace(mcp_api_key="")))
            enter(patch("auth.dependencies.get_settings",
                        return_value=SimpleNamespace(mcp_api_key="")))
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)


def _seed_user(session, username, *, is_admin):
    user = User(
        username=username, email=f"{username}@example.com", is_admin=is_admin,
        is_active=True, auth_provider="local",
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def _bearer(user):
    return {"Authorization": f"Bearer {create_access_token(user.id, user.username)}"}


def _seed_journal(session):
    now = datetime.utcnow()
    for days_ago, name in ((200, "old"), (1, "recent")):
        session.add(JournalEntry(
            timestamp=now - timedelta(days=days_ago), category="channel",
            action_type="update", entity_name=name, description=f"{name} row",
        ))
    session.commit()


def _remaining(session):
    session.expire_all()
    return sorted(row.entity_name for row in session.query(JournalEntry).all())


@pytest.mark.asyncio
async def test_anonymous_is_refused(async_client, test_session):
    _seed_journal(test_session)
    with _Posture():
        response = await async_client.delete("/api/journal/purge", params={"days": 90})
    assert response.status_code == 401, response.text
    assert _remaining(test_session) == ["old", "recent"]


@pytest.mark.asyncio
async def test_non_admin_is_refused(async_client, test_session):
    _seed_journal(test_session)
    user = _seed_user(test_session, "f88y3-19-regular", is_admin=False)
    with _Posture():
        response = await async_client.delete(
            "/api/journal/purge", params={"days": 90}, headers=_bearer(user),
        )
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Admin access required"
    assert _remaining(test_session) == ["old", "recent"]


@pytest.mark.asyncio
async def test_admin_purges_only_rows_older_than_the_window(async_client, test_session):
    _seed_journal(test_session)
    user = _seed_user(test_session, "f88y3-19-admin", is_admin=True)
    with _Posture():
        response = await async_client.delete(
            "/api/journal/purge", params={"days": 90}, headers=_bearer(user),
        )
    assert response.status_code == 200, response.text
    assert response.json() == {"deleted": 1, "days": 90}
    assert _remaining(test_session) == ["recent"]


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [0, -1, -365])
async def test_a_window_under_one_day_is_rejected(async_client, test_session, days):
    _seed_journal(test_session)
    user = _seed_user(test_session, "f88y3-19-admin", is_admin=True)
    with _Posture():
        response = await async_client.delete(
            "/api/journal/purge", params={"days": days}, headers=_bearer(user),
        )
    assert response.status_code == 422, response.text
    assert _remaining(test_session) == ["old", "recent"]


def test_purge_old_entries_refuses_a_window_under_one_day():
    """Defence in depth for any non-HTTP caller."""
    import journal

    with pytest.raises(ValueError):
        journal.purge_old_entries(days=0)


@pytest.mark.asyncio
async def test_mcp_sidecar_principal_is_refused_by_the_capability_matrix(
    async_client, test_session,
):
    _seed_journal(test_session)
    assert not is_mcp_route_allowed("DELETE", "/api/journal/purge")
    headers = {
        "Authorization": f"Bearer {SIDECAR_CREDENTIALS.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(
            SIDECAR_CREDENTIALS, "DELETE", "/api/journal/purge?days=90", None
        ),
    }
    with _Posture(sidecar=True):
        response = await async_client.delete(
            "/api/journal/purge", params={"days": 90}, headers=headers,
        )
    assert response.status_code == 403, response.text
    assert _remaining(test_session) == ["old", "recent"]

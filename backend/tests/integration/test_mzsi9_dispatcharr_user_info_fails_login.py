"""A Dispatcharr login whose user lookup fails is a failed login (bead mzsi9).

``POST /api/auth/dispatcharr/login`` makes two requests: the token POST that
checks the password, then ``GET /api/accounts/users/me/`` that says WHO the
token belongs to. ``_get_user_info`` used to swallow every failure of the
second request and fall back to ``external_id = "dispatcharr:<typed
username>"``. ECM finds the local account by that id, so a lookup that missed
signed the caller in as whatever account that string named, or created a new
one. A DNS-controlling attacker could make it miss on purpose: answer the
token POST with the real Dispatcharr, then switch the answer so the pinned
transport refuses the GET (bead 8mpbh), and log in as a duplicate,
mismatched account.

Why the fallback existed (``git log -S``): it came with the first auth module
(2b9e67502, v0.11.1-0010, 2026-02-03) as "optional - some Dispatcharr versions
may not have this", pointed at ``/api/accounts/me/``. That path is no
Dispatcharr API route in any tag checked (v0.5.0 to v0.23.0; a live 0.35.0
answers it with the web UI's HTML), so until 453abe27a (v0.16.0-0037) every
lookup missed and every Dispatcharr user got the fallback id. 453abe27a added
the real ``/api/accounts/users/me/``, which Dispatcharr has served since
v0.6.0; ECM's floor is 0.23.0. No supported Dispatcharr lacks it, so there is
no not-supported status to keep a fallback for, and the legacy path is gone.

Each failure of the lookup now fails the login, no account is created and no
session is issued: an outbound refusal, a timeout, a connection error, a 5xx,
a 404, a refused token, and a body that is not a user record.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

from security.ssrf import SSRFError
from tests.integration.test_api_auth_dispatcharr import mock_dispatcharr_enabled_settings

# Test-only value, built so no scanner reads it as a credential.
_PASSWORD = "typed-" + "login-" + "value"
_BASE = "http://dispatcharr.test:9191"


def _token(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access": "issued-access", "refresh": "issued-refresh"})


def _transport(me_handler):
    """A transport: the token POST succeeds, the user lookup is ``me_handler``."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/api/accounts/token/":
            return _token(request)
        return me_handler(request)

    transport = httpx.MockTransport(handler)
    transport.seen = seen
    return transport


def _raise(exc):
    def handler(request):
        raise exc
    return handler


def _respond(status, body=None, content_type="application/json"):
    def handler(request):
        if isinstance(body, (dict, list)) or body is None:
            content = json.dumps(body if body is not None else {}).encode()
        else:
            content = body.encode()
        return httpx.Response(status, content=content, headers={"Content-Type": content_type})
    return handler


async def _login(async_client, transport):
    with patch("auth.routes.get_auth_settings", return_value=mock_dispatcharr_enabled_settings()), \
         patch("auth.providers.dispatcharr.get_settings", return_value=MagicMock(url=_BASE)), \
         patch("auth.providers.dispatcharr.SSRFPinnedTransport", return_value=transport):
        return await async_client.post(
            "/api/auth/dispatcharr/login",
            json={"username": "viewer", "password": _PASSWORD},
        )


def _dispatcharr_users(test_session) -> list:
    from models import User, UserIdentity

    test_session.expire_all()
    users = test_session.query(User).filter(User.auth_provider == "dispatcharr").all()
    identities = test_session.query(UserIdentity).filter(UserIdentity.provider == "dispatcharr").all()
    return users + identities


_FAILURES = {
    "outbound-refusal": _raise(SSRFError("refused: the name now resolves to a denied address")),
    "timeout": _raise(httpx.ReadTimeout("timed out")),
    "connect-error": _raise(httpx.ConnectError("connection refused")),
    "5xx": _respond(502, {"detail": "bad gateway"}),
    "503": _respond(503, {"detail": "unavailable"}),
    "404": _respond(404, {"detail": "Not found."}),
    "token-refused": _respond(401, {"detail": "Given token not valid"}),
    "html-body": _respond(200, "<!doctype html><html></html>", "text/html"),
    "not-an-object": _respond(200, ["viewer"]),
    "no-id": _respond(200, {"username": "viewer"}),
    "empty-id": _respond(200, {"id": "", "username": "viewer"}),
    "null-id": _respond(200, {"id": None, "username": "viewer"}),
    "no-username": _respond(200, {"id": 7}),
    "bool-id": _respond(200, {"id": True, "username": "viewer"}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", sorted(_FAILURES))
async def test_a_failed_user_lookup_fails_the_login_and_creates_nothing(
    async_client, test_session, failure, caplog,
):
    transport = _transport(_FAILURES[failure])
    caplog.set_level("DEBUG")

    response = await _login(async_client, transport)

    assert response.status_code in (401, 503), response.text
    body = response.json()
    assert "access_token" not in body and "user" not in body
    assert "refresh_token" not in response.cookies and "access_token" not in response.cookies
    assert _dispatcharr_users(test_session) == []
    assert "/api/accounts/users/me/" in transport.seen, "the lookup never ran, so this proves nothing"
    # Only the real lookup path: the legacy /api/accounts/me/ is not a Dispatcharr route.
    assert "/api/accounts/me/" not in transport.seen
    assert _PASSWORD not in caplog.text
    assert "dispatcharr:viewer" not in caplog.text


@pytest.mark.asyncio
async def test_a_refused_lookup_does_not_sign_in_as_the_typed_username(async_client, test_session):
    """The attack: an account already exists under the old fallback id. A
    lookup that misses must not land on it."""
    from models import User, UserIdentity

    victim = User(
        username="viewer", auth_provider="dispatcharr", external_id="dispatcharr:viewer",
        is_admin=True, is_active=True,
    )
    test_session.add(victim)
    test_session.flush()
    test_session.add(UserIdentity(
        user_id=victim.id, provider="dispatcharr", external_id="dispatcharr:viewer", identifier="viewer",
    ))
    test_session.commit()

    response = await _login(async_client, _transport(_FAILURES["outbound-refusal"]))

    assert response.status_code == 503, response.text
    assert "access_token" not in response.json()


@pytest.mark.asyncio
async def test_a_good_lookup_signs_in_by_the_dispatcharr_user_id(async_client, test_session):
    transport = _transport(_respond(200, {"id": 7, "username": "viewer", "email": "v@example.test"}))

    response = await _login(async_client, transport)

    assert response.status_code == 200, response.text
    user = response.json()["user"]
    assert user["external_id"] == "7"
    assert user["username"] == "viewer"
    assert transport.seen == ["/api/accounts/token/", "/api/accounts/users/me/"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["outbound-refusal", "timeout", "5xx", "html-body"])
async def test_linking_with_a_failed_lookup_links_nothing(async_client, test_session, failure):
    """``POST /api/auth/identities/link`` authenticates the same way."""
    from auth.routes import get_current_user
    from main import app
    from models import User, UserIdentity

    owner = User(username="owner", auth_provider="local", is_admin=False, is_active=True)
    test_session.add(owner)
    test_session.commit()
    app.dependency_overrides[get_current_user] = lambda: owner
    try:
        with patch("auth.routes.get_auth_settings", return_value=mock_dispatcharr_enabled_settings()), \
             patch("auth.providers.dispatcharr.get_settings", return_value=MagicMock(url=_BASE)), \
             patch("auth.providers.dispatcharr.SSRFPinnedTransport", return_value=_transport(_FAILURES[failure])):
            response = await async_client.post(
                "/api/auth/identities/link",
                json={"provider": "dispatcharr", "username": "viewer", "password": _PASSWORD},
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code in (401, 503), response.text
    test_session.expire_all()
    assert test_session.query(UserIdentity).filter(UserIdentity.provider == "dispatcharr").count() == 0

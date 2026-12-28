"""A refresh token is not an access token (bead enhancedchannelmanager-uwwtp).

Both JWT kinds are signed with the same key. Before this bead nothing on the
request-authentication path read the ``type`` claim, and refresh tokens carried
no ``auth_epoch`` (read as 0), so for a user still at epoch 0 a refresh token
sent as ``Authorization: Bearer`` or as the ``access_token`` cookie
authenticated API calls for its whole multi-day lifetime. Logout did not stop
it: logout revokes the session row, and only ``/api/auth/refresh`` reads that
row.

Covered here, each layer on its own so one cannot mask the other:

* ``main.auth_middleware`` (auth enabled, a middleware-only route);
* ``auth.dependencies.get_current_user`` (auth disabled, so the middleware is
  out of the way and the route dependency is the only gate);
* the non-gating consumers of ``decode_token_safe``: request attribution for
  the journal and the client-error rate-limit bucket;
* the refresh route's ``auth_epoch`` check, on both the current-token path and
  the predecessor path.
"""
import secrets
from datetime import datetime, timedelta

import jwt
import pytest
from starlette.requests import Request

from auth import settings as auth_settings
from auth.password import hash_password
from models import User, UserSession

_USERNAME = "uwwtp-operator"
_PASSWORD = "<Synthetic-uwwtp-Password-9>"
_SIGNING_KEY = "synthetic-uwwtp-signing-key-" * 3


def _enable_auth(monkeypatch, tmp_path, *, require_auth: bool) -> None:
    monkeypatch.setattr(auth_settings, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(auth_settings, "AUTH_CONFIG_FILE", tmp_path / "auth_settings.json")
    monkeypatch.setattr(auth_settings, "_cached_auth_settings", None)
    monkeypatch.setattr(auth_settings, "_cached_auth_settings_signature", None)
    settings = auth_settings.AuthSettings(require_auth=require_auth, setup_complete=True)
    settings.jwt.secret_key = _SIGNING_KEY
    assert auth_settings.save_auth_settings(settings)


@pytest.fixture
def auth_on_client(async_client, monkeypatch, tmp_path):
    """Auth enabled: ``main.auth_middleware`` gates every non-exempt route."""
    _enable_auth(monkeypatch, tmp_path, require_auth=True)
    return async_client


@pytest.fixture
def auth_off_client(async_client, monkeypatch, tmp_path):
    """Auth disabled: only a route's own ``get_current_user`` dependency gates."""
    _enable_auth(monkeypatch, tmp_path, require_auth=False)
    return async_client


@pytest.fixture
def operator(test_session):
    user = User(
        username=_USERNAME,
        email="uwwtp@example.com",
        password_hash=hash_password(_PASSWORD),
        auth_provider="local",
        is_admin=False,
        is_active=True,
    )
    test_session.add(user)
    test_session.commit()
    test_session.refresh(user)
    assert user.auth_epoch == 0  # the exposed population
    return user


async def _login(client) -> dict:
    """Log in and return both tokens, with the client's cookie jar emptied."""
    response = await client.post(
        "/api/auth/login", json={"username": _USERNAME, "password": _PASSWORD}
    )
    assert response.status_code == 200, response.text
    tokens = {
        "access": response.cookies["access_token"],
        "refresh": response.cookies["refresh_token"],
    }
    # Each request below names exactly one credential.
    client.cookies.clear()
    return tokens


async def _logout(client, refresh_token: str) -> None:
    response = await client.post(
        "/api/auth/logout", cookies={"refresh_token": refresh_token}
    )
    assert response.status_code == 200
    client.cookies.clear()


def _claims(token: str) -> dict:
    return jwt.decode(token, options={"verify_signature": False})


def _request_with(headers: dict | None = None, cookies: dict | None = None) -> Request:
    raw_headers = [
        (name.lower().encode(), value.encode()) for name, value in (headers or {}).items()
    ]
    if cookies:
        raw_headers.append(
            (b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode())
        )
    return Request(
        {"type": "http", "method": "GET", "path": "/api/x", "headers": raw_headers}
    )


# ---------------------------------------------------------------------------
# main.auth_middleware
# ---------------------------------------------------------------------------

# Guarded by the middleware alone; the handler takes no auth dependency.
_MIDDLEWARE_ONLY_ROUTE = "/api/health/container"


class TestMiddlewareRefusesRefreshTokens:
    @pytest.mark.asyncio
    async def test_access_token_is_accepted(self, auth_on_client, operator):
        """Positive control: the route is reachable with the right credential."""
        tokens = await _login(auth_on_client)
        response = await auth_on_client.get(
            _MIDDLEWARE_ONLY_ROUTE, headers={"Authorization": f"Bearer {tokens['access']}"}
        )
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_refresh_token_as_bearer_is_refused(self, auth_on_client, operator):
        tokens = await _login(auth_on_client)
        assert _claims(tokens["refresh"])["type"] == "refresh"
        response = await auth_on_client.get(
            _MIDDLEWARE_ONLY_ROUTE, headers={"Authorization": f"Bearer {tokens['refresh']}"}
        )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_refresh_token_as_access_cookie_is_refused(self, auth_on_client, operator):
        tokens = await _login(auth_on_client)
        response = await auth_on_client.get(
            _MIDDLEWARE_ONLY_ROUTE, cookies={"access_token": tokens["refresh"]}
        )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_refresh_token_is_refused_after_logout(self, auth_on_client, operator):
        tokens = await _login(auth_on_client)
        await _logout(auth_on_client, tokens["refresh"])
        as_bearer = await auth_on_client.get(
            _MIDDLEWARE_ONLY_ROUTE, headers={"Authorization": f"Bearer {tokens['refresh']}"}
        )
        as_cookie = await auth_on_client.get(
            _MIDDLEWARE_ONLY_ROUTE, cookies={"access_token": tokens["refresh"]}
        )
        assert as_bearer.status_code == 401
        assert as_cookie.status_code == 401


# ---------------------------------------------------------------------------
# auth.dependencies.get_current_user
# ---------------------------------------------------------------------------


class TestRouteDependencyRefusesRefreshTokens:
    """Auth disabled, so the middleware passes and ``/api/auth/me``'s
    ``get_current_user`` dependency is the only gate."""

    @pytest.mark.asyncio
    async def test_access_token_is_accepted(self, auth_off_client, operator):
        tokens = await _login(auth_off_client)
        response = await auth_off_client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {tokens['access']}"}
        )
        assert response.status_code == 200
        assert response.json()["user"]["username"] == _USERNAME

    @pytest.mark.asyncio
    async def test_refresh_token_as_bearer_is_refused(self, auth_off_client, operator):
        tokens = await _login(auth_off_client)
        response = await auth_off_client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {tokens['refresh']}"}
        )
        assert response.status_code == 401
        assert response.json()["detail"] == "Invalid token: Not an access token"

    @pytest.mark.asyncio
    async def test_refresh_token_as_access_cookie_is_refused(self, auth_off_client, operator):
        tokens = await _login(auth_off_client)
        response = await auth_off_client.get(
            "/api/auth/me", cookies={"access_token": tokens["refresh"]}
        )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_refresh_token_is_refused_after_logout(self, auth_off_client, operator):
        tokens = await _login(auth_off_client)
        await _logout(auth_off_client, tokens["refresh"])
        as_bearer = await auth_off_client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {tokens['refresh']}"}
        )
        as_cookie = await auth_off_client.get(
            "/api/auth/me", cookies={"access_token": tokens["refresh"]}
        )
        assert as_bearer.status_code == 401
        assert as_cookie.status_code == 401

    @pytest.mark.asyncio
    async def test_token_with_no_type_claim_is_refused(self, auth_off_client, operator):
        """Only an explicit ``type: access`` authenticates; absence is not access."""
        now = datetime.utcnow()
        untyped = jwt.encode(
            {
                "sub": str(operator.id),
                "username": _USERNAME,
                "exp": now + timedelta(minutes=5),
                "iat": now,
                "auth_epoch": 0,
            },
            _SIGNING_KEY,
            algorithm="HS256",
        )
        response = await auth_off_client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {untyped}"}
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# Non-gating decode_token_safe consumers
# ---------------------------------------------------------------------------


class TestAttributionIgnoresRefreshTokens:
    @pytest.mark.asyncio
    async def test_decode_token_safe_returns_none_for_a_refresh_token(
        self, auth_off_client, operator
    ):
        from auth.dependencies import decode_token_safe

        tokens = await _login(auth_off_client)
        refresh_payload = decode_token_safe(tokens["refresh"])
        access_payload = decode_token_safe(tokens["access"])
        assert refresh_payload is None
        assert access_payload is not None
        assert access_payload["sub"] == operator.id

    @pytest.mark.asyncio
    async def test_journal_attribution_does_not_label_a_refresh_token_ui(
        self, auth_off_client, operator
    ):
        import journal
        from main import _resolve_request_mutation_source

        tokens = await _login(auth_off_client)
        with_refresh = _resolve_request_mutation_source(
            _request_with(headers={"Authorization": f"Bearer {tokens['refresh']}"})
        )
        with_access = _resolve_request_mutation_source(
            _request_with(headers={"Authorization": f"Bearer {tokens['access']}"})
        )
        assert with_refresh is None
        assert with_access == journal.MUTATION_SOURCE_UI

    @pytest.mark.asyncio
    async def test_client_error_bucket_is_not_keyed_by_a_refresh_token_subject(
        self, auth_off_client, operator
    ):
        from routers.client_errors import _rate_limit_bucket_key

        tokens = await _login(auth_off_client)
        key = _rate_limit_bucket_key(
            _request_with(headers={"Authorization": f"Bearer {tokens['refresh']}"})
        )
        assert key != f"user:{operator.id}"


# ---------------------------------------------------------------------------
# /api/auth/refresh: auth_epoch on refresh tokens
# ---------------------------------------------------------------------------


def _bump_epoch_without_revoking(test_session, user_id: int) -> None:
    """Move the account epoch while leaving every session row live.

    Every epoch bump shipped today also revokes the rows, which would refuse
    the refresh on its own; leaving them live isolates the epoch check.
    """
    test_session.expire_all()
    user = test_session.query(User).filter(User.id == user_id).one()
    user.auth_epoch += 1
    test_session.commit()


class TestRefreshTokenCarriesAuthEpoch:
    @pytest.mark.asyncio
    async def test_login_mints_a_refresh_token_with_the_current_epoch(
        self, auth_off_client, operator
    ):
        tokens = await _login(auth_off_client)
        assert _claims(tokens["refresh"])["auth_epoch"] == 0

    @pytest.mark.asyncio
    async def test_rotation_carries_the_epoch_forward(
        self, auth_off_client, operator, test_session
    ):
        test_session.expire_all()
        user = test_session.query(User).filter(User.id == operator.id).one()
        user.auth_epoch = 3
        test_session.commit()
        tokens = await _login(auth_off_client)
        response = await auth_off_client.post(
            "/api/auth/refresh", cookies={"refresh_token": tokens["refresh"]}
        )
        assert response.status_code == 200
        assert _claims(response.cookies["refresh_token"])["auth_epoch"] == 3
        assert _claims(response.cookies["access_token"])["auth_epoch"] == 3

    @pytest.mark.asyncio
    async def test_epoch_bump_refuses_the_current_refresh_token(
        self, auth_off_client, operator, test_session
    ):
        tokens = await _login(auth_off_client)
        _bump_epoch_without_revoking(test_session, operator.id)
        response = await auth_off_client.post(
            "/api/auth/refresh", cookies={"refresh_token": tokens["refresh"]}
        )
        assert response.status_code == 401
        assert response.json()["detail"] == "Session has been invalidated"

    @pytest.mark.asyncio
    async def test_epoch_bump_refuses_the_predecessor_refresh_token(
        self, auth_off_client, operator, test_session
    ):
        tokens = await _login(auth_off_client)
        rotated = await auth_off_client.post(
            "/api/auth/refresh", cookies={"refresh_token": tokens["refresh"]}
        )
        assert rotated.status_code == 200
        auth_off_client.cookies.clear()
        _bump_epoch_without_revoking(test_session, operator.id)
        # The pre-rotation token reaches the predecessor path.
        response = await auth_off_client.post(
            "/api/auth/refresh", cookies={"refresh_token": tokens["refresh"]}
        )
        assert response.status_code == 401
        assert response.json()["detail"] == "Session has been invalidated"

    def _legacy_refresh_token(self, test_session, user_id: int) -> str:
        """A refresh token as minted before this bead: no ``auth_epoch``."""
        from auth.tokens import hash_token

        now = datetime.utcnow()
        token = jwt.encode(
            {
                "sub": str(user_id),
                "type": "refresh",
                "exp": now + timedelta(days=1),
                "iat": now,
                # Unique per call: rotation adds the jti to a process-wide
                # revocation set, so a shared value leaks between tests.
                "jti": secrets.token_urlsafe(16),
            },
            _SIGNING_KEY,
            algorithm="HS256",
        )
        test_session.add(
            UserSession(
                user_id=user_id,
                refresh_token_hash=hash_token(token),
                expires_at=now + timedelta(days=1),
            )
        )
        test_session.commit()
        return token

    @pytest.mark.asyncio
    async def test_legacy_refresh_token_keeps_working_at_epoch_zero(
        self, auth_off_client, operator, test_session
    ):
        token = self._legacy_refresh_token(test_session, operator.id)
        response = await auth_off_client.post(
            "/api/auth/refresh", cookies={"refresh_token": token}
        )
        assert response.status_code == 200
        assert _claims(response.cookies["refresh_token"])["auth_epoch"] == 0

    @pytest.mark.asyncio
    async def test_legacy_refresh_token_is_read_as_epoch_zero(
        self, auth_off_client, operator, test_session
    ):
        """A missing claim is epoch 0, the same reading access tokens get."""
        token = self._legacy_refresh_token(test_session, operator.id)
        _bump_epoch_without_revoking(test_session, operator.id)
        response = await auth_off_client.post(
            "/api/auth/refresh", cookies={"refresh_token": token}
        )
        assert response.status_code == 401

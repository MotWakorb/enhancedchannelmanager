"""bead enhancedchannelmanager-04c0u.15 — the MCP sidecar never reaches a human-only route.

THE GAP
-------

``auth.mcp_capabilities.MCP_HUMAN_ONLY_ROUTES`` names the routes the MCP
sidecar's private backend credential must never drive. Until this bead that
list was enforced in exactly one place: ``main.auth_middleware``, and only for
a request the middleware actually classifies. Two things skip that branch:

* ``AUTH_EXEMPT_PATHS``. ``/api/auth/admin/settings`` was in it, so the
  middleware never looked at the sidecar credential there, and the route's own
  ``auth.routes.require_admin`` accepted the sidecar principal (it carries
  ``is_admin=True``). The sidecar could read the auth settings and turn
  ``require_auth`` off.
* The auth-disabled and first-run postures (``require_auth`` false or
  ``setup_complete`` false), where the middleware does not enforce at all.
  Every identity-administration route that depends on ``get_current_user``
  still demands a token from an anonymous caller in that posture, but accepted
  the sidecar's as an admin: user listing, promotion, deactivation, deletion
  and creation (the legacy ``/api/admin/users`` duplicate), and identity
  linking.

THE FIX
-------

``auth.dependencies.get_current_user``, the one place the sidecar principal is
materialized, refuses it on a human-only route whenever the middleware's check
did not run: in the auth-disabled and first-run postures, and on a path the
middleware marks as exempt. The refusal has the middleware's status and body,
except where a gate already refuses the MCP principal with a message naming
its own surface, which it keeps. ``/api/auth/admin/settings`` also leaves
``AUTH_EXEMPT_PATHS``: it always required a token, so the exemption granted
nothing to a human.

HOW THIS IS TESTED
------------------

Through the real ASGI app with real JWTs for real ``User`` rows and a real
projected sidecar credential with a signed claim. Only the auth posture and the
auth-settings persistence are pinned.

``TestNoPostureAdmitsTheSidecarToAHumanOnlyRoute`` is the structural guard. It
walks every registered human-only route in every posture with the handler
stubbed out, so only middleware and dependencies decide, and fails if the
sidecar credential gets further than an anonymous caller. Exempting a
human-only path, or adding a posture that skips the middleware, without a
refusal at the dependency layer fails it.
"""
from types import SimpleNamespace
from unittest.mock import patch
import uuid

import pytest
from fastapi import Response

from auth.mcp_capabilities import (
    MCP_HUMAN_ONLY_DENIAL_DETAIL,
    MCP_HUMAN_ONLY_ROUTES,
)
from auth.mcp_service import (
    MCP_CLAIM_HEADER,
    ensure_mcp_service_credentials,
    issue_test_claim,
)
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import User


AUTH_SETTINGS_PATH = "/api/auth/admin/settings"
PUBLIC_KEY = "synthetic-inbound-client-key-04c0u15"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}


@pytest.fixture
def sidecar(tmp_path):
    """Project real sidecar credentials and pin the posture at every read site.

    Yields a namespace with the credentials, the live ``AuthSettings`` object
    the routes read and write, a posture setter, and the persistence mock.
    """
    projection = tmp_path / "mcp-service.json"
    credentials = ensure_mcp_service_credentials(projection)
    state = {"settings": AuthSettings(**POSTURES["auth-enabled"])}
    runtime = SimpleNamespace(mcp_api_key=PUBLIC_KEY)

    def _current():
        return state["settings"]

    with (
        patch("main.get_auth_settings", side_effect=_current),
        patch("auth.dependencies.get_auth_settings", side_effect=_current),
        patch("auth.routes.get_auth_settings", side_effect=_current),
        patch("auth.routes.save_auth_settings") as save_mock,
        patch("main.get_settings", return_value=runtime),
        patch("auth.dependencies.get_settings", return_value=runtime),
        patch("main.MCP_SERVICE_FILE", projection),
        patch("auth.dependencies.MCP_SERVICE_FILE", projection),
    ):
        yield SimpleNamespace(
            credentials=credentials,
            settings=_current,
            set_posture=lambda name: state.__setitem__(
                "settings", AuthSettings(**POSTURES[name])
            ),
            save_mock=save_mock,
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


def _sidecar_headers(credentials, method: str, path: str, body) -> dict:
    return {
        "Authorization": f"Bearer {credentials.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(credentials, method, path, body),
    }


# ---------------------------------------------------------------------------
# GET and PUT /api/auth/admin/settings
# ---------------------------------------------------------------------------
class TestAuthSettingsRefusesTheSidecar:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_sidecar_read_is_refused(self, posture, async_client, test_session, sidecar):
        _token_for(test_session, is_admin=True)
        sidecar.set_posture(posture)

        response = await async_client.get(
            AUTH_SETTINGS_PATH,
            headers=_sidecar_headers(sidecar.credentials, "GET", AUTH_SETTINGS_PATH, None),
        )

        assert response.status_code == 403
        assert response.json() == {"detail": MCP_HUMAN_ONLY_DENIAL_DETAIL}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_sidecar_cannot_disable_authentication(
        self, posture, async_client, test_session, sidecar
    ):
        _token_for(test_session, is_admin=True)
        sidecar.set_posture(posture)
        before = sidecar.settings().model_dump()
        body = {"require_auth": False, "confirm": "DISABLE AUTHENTICATION"}

        response = await async_client.put(
            AUTH_SETTINGS_PATH,
            json=body,
            headers=_sidecar_headers(sidecar.credentials, "PUT", AUTH_SETTINGS_PATH, body),
        )

        assert response.status_code == 403
        assert response.json() == {"detail": MCP_HUMAN_ONLY_DENIAL_DETAIL}
        sidecar.save_mock.assert_not_called()
        assert sidecar.settings().model_dump() == before

    @pytest.mark.asyncio
    async def test_the_path_is_no_longer_middleware_exempt(self):
        from main import AUTH_EXEMPT_PATHS, _is_auth_exempt_request

        assert AUTH_SETTINGS_PATH not in AUTH_EXEMPT_PATHS
        assert not _is_auth_exempt_request("GET", AUTH_SETTINGS_PATH)
        assert not _is_auth_exempt_request("PUT", AUTH_SETTINGS_PATH)


class TestAuthSettingsStillServesHumans:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_human_admin_reads(self, posture, async_client, test_session, sidecar):
        token = _token_for(test_session, is_admin=True)
        sidecar.set_posture(posture)

        response = await async_client.get(AUTH_SETTINGS_PATH, headers=_bearer(token))

        assert response.status_code == 200
        assert response.json()["require_auth"] is sidecar.settings().require_auth

    @pytest.mark.asyncio
    async def test_human_admin_disables_authentication_with_the_phrase(
        self, async_client, test_session, sidecar
    ):
        token = _token_for(test_session, is_admin=True)

        response = await async_client.put(
            AUTH_SETTINGS_PATH,
            json={"require_auth": False, "confirm": "DISABLE AUTHENTICATION"},
            headers=_bearer(token),
        )

        assert response.status_code == 200
        sidecar.save_mock.assert_called_once()
        assert sidecar.settings().require_auth is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", ["auth-disabled", "first-run"])
    async def test_human_admin_turns_authentication_back_on(
        self, posture, async_client, test_session, sidecar
    ):
        """The way back out of an open posture is a human admin's token."""
        token = _token_for(test_session, is_admin=True)
        sidecar.set_posture(posture)

        response = await async_client.put(
            AUTH_SETTINGS_PATH, json={"require_auth": True}, headers=_bearer(token),
        )

        assert response.status_code == 200
        assert sidecar.settings().require_auth is True

    @pytest.mark.asyncio
    async def test_non_admin_is_refused(self, async_client, test_session, sidecar):
        token = _token_for(test_session, is_admin=False)

        response = await async_client.get(AUTH_SETTINGS_PATH, headers=_bearer(token))

        assert response.status_code == 403
        assert response.json() == {"detail": "Admin access required"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_anonymous_is_refused_in_every_posture(
        self, posture, async_client, test_session, sidecar
    ):
        _token_for(test_session, is_admin=True)
        sidecar.set_posture(posture)

        response = await async_client.put(AUTH_SETTINGS_PATH, json={"require_auth": False})

        assert response.status_code == 401
        sidecar.save_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_first_run_setup_routes_stay_anonymous(self, async_client, sidecar):
        """Removing the settings exemption leaves the first-run flow exempt."""
        response = await async_client.get("/api/auth/setup-required")

        assert response.status_code == 200


# ---------------------------------------------------------------------------
# Identity administration in the postures the middleware does not enforce
# ---------------------------------------------------------------------------
class TestIdentityAdministrationRefusesTheSidecar:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", ["auth-disabled", "first-run"])
    @pytest.mark.parametrize(
        "method,path_for,body",
        [
            pytest.param("GET", lambda uid: "/api/auth/admin/users", None, id="list-users"),
            pytest.param("PUT", lambda uid: f"/api/auth/admin/users/{uid}", {"is_admin": True}, id="promote-user"),
            pytest.param("DELETE", lambda uid: f"/api/auth/admin/users/{uid}", None, id="delete-user"),
            pytest.param("GET", lambda uid: "/api/admin/users", None, id="legacy-list-users"),
            pytest.param("PATCH", lambda uid: f"/api/admin/users/{uid}", {"is_active": False}, id="legacy-deactivate-user"),
            pytest.param("DELETE", lambda uid: f"/api/admin/users/{uid}", None, id="legacy-delete-user"),
            pytest.param(
                "POST",
                lambda uid: "/api/admin/users",
                {"username": "planted", "password": "planted-password-123", "is_admin": True},
                id="legacy-create-admin",
            ),
        ],
    )
    async def test_sidecar_is_refused(
        self, posture, method, path_for, body, async_client, test_session, sidecar
    ):
        victim = User(
            username=f"victim-{uuid.uuid4().hex[:8]}",
            is_admin=False,
            is_active=True,
            auth_provider="local",
        )
        test_session.add(victim)
        test_session.commit()
        sidecar.set_posture(posture)
        path = path_for(victim.id)

        response = await async_client.request(
            method,
            path,
            json=body,
            headers=_sidecar_headers(sidecar.credentials, method, path, body),
        )

        assert response.status_code == 403
        assert response.json() == {"detail": MCP_HUMAN_ONLY_DENIAL_DETAIL}
        test_session.expire_all()
        assert test_session.get(User, victim.id).is_active is True
        assert test_session.get(User, victim.id).is_admin is False
        assert test_session.query(User).filter(User.username == "planted").count() == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", ["auth-disabled", "first-run"])
    @pytest.mark.parametrize("path", ["/api/auth/admin/users", "/api/admin/users"])
    async def test_human_admin_still_lists_users(
        self, posture, path, async_client, test_session, sidecar
    ):
        token = _token_for(test_session, is_admin=True)
        sidecar.set_posture(posture)

        response = await async_client.get(path, headers=_bearer(token))

        assert response.status_code == 200


# ---------------------------------------------------------------------------
# The structural guard
# ---------------------------------------------------------------------------
def _human_only_registered_routes():
    from route_resolution import iter_api_routes

    from main import app

    return sorted(
        (method, route.path, route.path_format.format(**{n: "1" for n in route.param_convertors}))
        for route in iter_api_routes(app.routes)
        for method in route.methods
        if (method, route.path) in MCP_HUMAN_ONLY_ROUTES
    )


class TestNoPostureAdmitsTheSidecarToAHumanOnlyRoute:

    def test_the_sweep_covers_every_human_only_route(self):
        """A human-only entry with no registered route would be swept by nothing."""
        swept = {(method, template) for method, template, _ in _human_only_registered_routes()}

        assert swept == set(MCP_HUMAN_ONLY_ROUTES)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_sidecar_never_gets_further_than_an_anonymous_caller(
        self, posture, async_client, test_session, sidecar
    ):
        """Only middleware and dependencies decide; the handler is stubbed.

        A refusal written inside a handler body does not count, because the
        stub never runs it: the gate has to hold before any handler code does.
        """
        _token_for(test_session, is_admin=True)
        sidecar.set_posture(posture)

        async def _handler_not_reached(**_kwargs):
            return Response(status_code=299)

        admitted = []
        with patch("fastapi.routing.run_endpoint_function", _handler_not_reached):
            for method, template, path in _human_only_registered_routes():
                body = None if method in {"GET", "DELETE"} else {}
                anonymous = await async_client.request(method, path, json=body)
                as_sidecar = await async_client.request(
                    method,
                    path,
                    json=body,
                    headers=_sidecar_headers(sidecar.credentials, method, path, body),
                )
                if anonymous.status_code in {401, 403} and as_sidecar.status_code != 403:
                    admitted.append((method, template, as_sidecar.status_code))

        assert admitted == [], (
            "The MCP sidecar credential got further than an anonymous caller on "
            f"human-only routes in the {posture} posture: {admitted}"
        )


# ---------------------------------------------------------------------------
# GET /api/auth/me
# ---------------------------------------------------------------------------
ME_PATH = "/api/auth/me"


class TestAuthMeRefusesTheSidecar:
    """The sidecar credential is a service key, not a user, so it has no "me".

    With authentication off an anonymous caller still gets 401 here, because
    the route depends on ``get_current_user``. The sidecar credential used to
    get further than that: its synthetic admin identity.
    """

    def test_the_route_is_human_only(self):
        assert ("GET", ME_PATH) in MCP_HUMAN_ONLY_ROUTES

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_sidecar_is_refused(self, posture, async_client, test_session, sidecar):
        _token_for(test_session, is_admin=True)
        sidecar.set_posture(posture)

        response = await async_client.get(
            ME_PATH,
            headers=_sidecar_headers(sidecar.credentials, "GET", ME_PATH, None),
        )

        assert response.status_code == 403
        assert response.json() == {"detail": MCP_HUMAN_ONLY_DENIAL_DETAIL}
        assert "user" not in response.json()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", sorted(POSTURES))
    @pytest.mark.parametrize("is_admin", [True, False], ids=["admin", "normal-user"])
    async def test_humans_still_get_their_identity(
        self, posture, is_admin, async_client, test_session, sidecar
    ):
        token = _token_for(test_session, is_admin=is_admin)
        sidecar.set_posture(posture)

        response = await async_client.get(ME_PATH, headers=_bearer(token))

        assert response.status_code == 200
        user = response.json()["user"]
        assert user["is_admin"] is is_admin
        assert user["auth_provider"] == "local"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_anonymous_is_still_unauthenticated(
        self, posture, async_client, test_session, sidecar
    ):
        _token_for(test_session, is_admin=True)
        sidecar.set_posture(posture)

        response = await async_client.get(ME_PATH)

        assert response.status_code == 401

"""The MCP sidecar credential reaches only allow-listed routes, in every posture.

``auth.mcp_capabilities.MCP_ALLOWED_ROUTES`` is default-deny: the sidecar's
private backend key is refused on every route not on it, with authentication
required, with authentication off, during first run, and on paths the
middleware exempts. An anonymous caller and a signed-in human administrator
are unaffected by that list.

The sweep walks every registered ``/api/`` route in every posture through the
real ASGI app, with a real projected sidecar credential and a signed claim,
real JWTs for a real admin row, and the handler stubbed out. Only middleware
and dependencies decide, so a refusal written inside a handler body does not
count: the gate has to hold before any handler code runs. Adding a route, or a
posture that skips the middleware, without the sidecar being refused fails it.
"""
from types import SimpleNamespace
from unittest.mock import patch
import uuid

import pytest
from fastapi import Response

from auth.dependencies import mcp_refusal_detail_for_route
from auth.mcp_capabilities import (
    MCP_ALLOWED_ROUTES,
    MCP_HUMAN_ONLY_DENIAL_DETAIL,
    MCP_REFUSED_TOOL_ROUTES,
)
from auth.mcp_service import (
    MCP_CLAIM_HEADER,
    ensure_mcp_service_credentials,
    issue_test_claim,
)
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import User
from route_resolution import iter_api_routes

PUBLIC_KEY = "synthetic-inbound-client-key-default-deny"
STUB_STATUS = 299

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}


@pytest.fixture
def sidecar(tmp_path):
    """Project real sidecar credentials and pin the posture at every read site."""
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
        patch("auth.routes.save_auth_settings"),
        patch("main.get_settings", return_value=runtime),
        patch("auth.dependencies.get_settings", return_value=runtime),
        patch("main.MCP_SERVICE_FILE", projection),
        patch("auth.dependencies.MCP_SERVICE_FILE", projection),
    ):
        yield SimpleNamespace(
            credentials=credentials,
            set_posture=lambda name: state.__setitem__(
                "settings", AuthSettings(**POSTURES[name])
            ),
        )


def _admin_token(test_session) -> str:
    user = User(
        username=f"admin-{uuid.uuid4().hex[:8]}",
        is_admin=True,
        is_active=True,
        auth_provider="local",
    )
    test_session.add(user)
    test_session.commit()
    return create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)


def _sidecar_headers(credentials, method: str, path: str, body) -> dict:
    return {
        "Authorization": f"Bearer {credentials.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(credentials, method, path, body),
    }


def _api_routes():
    """Every registered (method, template, concrete path, route) under /api/."""
    from main import app

    rows = []
    for route in iter_api_routes(app.routes):
        if not route.path.startswith("/api/"):
            continue
        concrete = route.path_format.format(**{name: "1" for name in route.param_convertors})
        for method in sorted(route.methods):
            rows.append((method, route.path, concrete, route))
    return sorted(rows, key=lambda row: (row[1], row[0]))


async def _sweep(async_client, test_session, sidecar, posture):
    """Request every route as anonymous, human admin and sidecar."""
    admin = _admin_token(test_session)
    sidecar.set_posture(posture)

    async def _handler_not_reached(**_kwargs):
        return Response(status_code=STUB_STATUS)

    results = []
    with patch("fastapi.routing.run_endpoint_function", _handler_not_reached):
        for method, template, path, route in _api_routes():
            body = None if method in {"GET", "DELETE"} else {}
            anonymous = await async_client.request(method, path, json=body)
            as_admin = await async_client.request(
                method, path, json=body, headers={"Authorization": f"Bearer {admin}"}
            )
            as_sidecar = await async_client.request(
                method,
                path,
                json=body,
                headers=_sidecar_headers(sidecar.credentials, method, path, body),
            )
            results.append(SimpleNamespace(
                method=method,
                template=template,
                route=route,
                anonymous=anonymous,
                admin=as_admin,
                sidecar=as_sidecar,
            ))
    return results


def _detail(response):
    try:
        return response.json().get("detail")
    except (ValueError, AttributeError):
        return None


class TestEverySidecarRequestOffTheAllowListIsRefused:

    def test_the_sweep_covers_every_allow_listed_route(self):
        """Control: the sweep reaches the routes whose admission it checks."""
        swept = {(method, template) for method, template, _, _ in _api_routes()}
        assert MCP_ALLOWED_ROUTES <= swept
        assert MCP_REFUSED_TOOL_ROUTES <= swept
        assert len(swept - MCP_ALLOWED_ROUTES) > 250

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_sweep(self, posture, async_client, test_session, sidecar):
        results = await _sweep(async_client, test_session, sidecar, posture)

        admitted = []
        wrong_detail = []
        refused_allowed = []
        admin_affected = []
        anonymous_affected = []
        for row in results:
            key = f"{row.method} {row.template}"
            allowed = (row.method, row.template) in MCP_ALLOWED_ROUTES
            if not allowed:
                if row.sidecar.status_code != 403:
                    admitted.append((key, row.sidecar.status_code))
                elif _detail(row.sidecar) != mcp_refusal_detail_for_route(row.route):
                    wrong_detail.append((key, _detail(row.sidecar)))
            elif _detail(row.sidecar) == MCP_HUMAN_ONLY_DENIAL_DETAIL:
                refused_allowed.append(key)
            # The allow-list concerns the sidecar credential only.
            if row.admin.status_code == 401 or _detail(row.admin) == MCP_HUMAN_ONLY_DENIAL_DETAIL:
                admin_affected.append((key, row.admin.status_code))
            if _detail(row.anonymous) == MCP_HUMAN_ONLY_DENIAL_DETAIL:
                anonymous_affected.append(key)

        assert admitted == [], (
            f"The sidecar credential was not refused off the allow-list ({posture}): {admitted}"
        )
        assert wrong_detail == [], f"refused with the wrong body ({posture}): {wrong_detail}"
        assert refused_allowed == [], (
            f"allow-listed routes refused to the sidecar ({posture}): {refused_allowed}"
        )
        assert admin_affected == [], f"human admin refused ({posture}): {admin_affected}"
        assert anonymous_affected == [], (
            f"anonymous caller given the sidecar refusal ({posture}): {anonymous_affected}"
        )


class TestTheSidecarStillReachesItsTools:
    """With the handler stubbed, an allow-listed request reaches the stub."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", sorted(POSTURES))
    @pytest.mark.parametrize(
        "method,path",
        [
            ("GET", "/api/channels"),
            ("DELETE", "/api/channels/7"),
            ("GET", "/api/stats/watch-history"),
        ],
    )
    async def test_allow_listed_route_reaches_the_handler(
        self, posture, method, path, async_client, test_session, sidecar
    ):
        _admin_token(test_session)
        sidecar.set_posture(posture)

        async def _handler(**_kwargs):
            return Response(status_code=STUB_STATUS)

        with patch("fastapi.routing.run_endpoint_function", _handler):
            response = await async_client.request(
                method, path, headers=_sidecar_headers(sidecar.credentials, method, path, None)
            )

        assert response.status_code == STUB_STATUS


class TestRoutesAnonymousCallersReachWithAuthOff:
    """Default-deny is the change: the sidecar used to ride these as anonymous."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("posture", ["auth-disabled", "first-run"])
    @pytest.mark.parametrize(
        "method,path",
        [
            ("GET", "/api/health"),
            ("POST", "/api/auto-creation/run/commit"),
            ("GET", "/api/channel-merges/candidates"),
            ("DELETE", "/api/journal/purge"),
        ],
    )
    async def test_sidecar_is_refused_where_anonymous_is_not(
        self, posture, method, path, async_client, test_session, sidecar
    ):
        _admin_token(test_session)
        sidecar.set_posture(posture)

        async def _handler(**_kwargs):
            return Response(status_code=STUB_STATUS)

        with patch("fastapi.routing.run_endpoint_function", _handler):
            anonymous = await async_client.request(method, path)
            as_sidecar = await async_client.request(
                method, path, headers=_sidecar_headers(sidecar.credentials, method, path, None)
            )

        assert anonymous.status_code != 403
        assert as_sidecar.status_code == 403
        assert as_sidecar.json() == {"detail": MCP_HUMAN_ONLY_DENIAL_DETAIL}

"""bead enhancedchannelmanager-f88y3.10: the admin gate on every M3U router write.

WHAT WAS WRONG
--------------

``routers/m3u.py`` had seventeen mutating routes with no route-level admin
dependency: account create, replace, patch and delete; the three refresh
triggers; filter, profile and server-group CRUD; and the group-settings save.
Only the global auth middleware stood in front of them, and that middleware
checks AUTHENTICATION, not role. A signed-in non-admin could therefore
``PATCH /api/m3u/accounts/{id}`` to swap a provider's credentials or its
``server_url`` (so Dispatcharr fetches a URL the caller chose), or delete an
account outright. Found by the f88y3.8 security review, Risk Medium ~5.5.
Bead f88y3.8 had already gated ``POST /api/m3u/upload`` on this router; ti939
had gated the group auto-sync toggle.

WHAT THIS PINS
--------------

The same five principals as the f88y3.8 test, through the real ASGI app with
the real auth middleware and real signed JWTs:

* anonymous, auth on      -> 401, handler never runs
* non-admin, auth on      -> 403 "Admin access required", handler never runs
* admin, auth on          -> handler runs
* MCP sidecar principal   -> handler runs where the 04c0u.4 capability matrix
                             lists the route (refresh, refresh one account,
                             group-settings: the shipped ``refresh_m3u``,
                             ``refresh_all_m3u`` and group-settings tools);
                             refused by the middleware everywhere else, as
                             before this bead
* anonymous, auth off     -> handler runs (auth-disabled posture unchanged)

THE WITNESS is the module ``logger``: every gated handler's first statement is
a ``logger.debug``. The Dispatcharr client is replaced with one whose every
call raises, so an admitted request never reaches an upstream and stops at the
handler's own error path after the witness has fired.

Trade-off: the three refresh triggers are gated. They write
nothing in ECM's own tables, but each one makes Dispatcharr re-fetch the
provider playlist (counted against the provider's connection limits) and the
single-account form spawns a completion poller, so a refresh is an
administrative action rather than a read.

The coverage guard at the bottom fails on any new write route on this router
until it is classified.
"""
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from route_resolution import iter_api_routes

from auth.mcp_capabilities import is_mcp_route_allowed
from auth.mcp_service import MCP_CLAIM_HEADER, MCPServiceCredentials, issue_test_claim
from auth.tokens import create_access_token
from models import User

ACCOUNT = 999_771
CHILD = 999_772
GROUP = 999_773

# Placeholder sidecar credentials. Angle-bracket form per
# docs/pytest_conventions.md -> "Credential Fixtures in Security Tests".
SIDECAR_CREDENTIALS = MCPServiceCredentials(
    "<synthetic-backend-key-f88y3-10>", "<synthetic-confirmation-key-f88y3-10>"
)


class _UpstreamNotReached(RuntimeError):
    """Raised by every client call: an admitted probe never touches Dispatcharr."""


class _DeadClient:
    def __getattr__(self, name):
        async def _refuse(*_args, **_kwargs):
            raise _UpstreamNotReached(name)

        return _refuse


class _Case(SimpleNamespace):
    """One gated route: its template, a concrete request, and its body."""


def _case(method, template, path, *, json=None, module="m3u"):
    return _Case(method=method, template=template, path=path, json=json, module=module)


GATED = (
    # --- accounts ---------------------------------------------------------
    _case("POST", "/api/m3u/accounts", "/api/m3u/accounts",
          json={"name": "f88y3-10-probe"}),
    _case("PUT", "/api/m3u/accounts/{account_id}", f"/api/m3u/accounts/{ACCOUNT}",
          json={"name": "f88y3-10-probe"}),
    _case("PATCH", "/api/m3u/accounts/{account_id}", f"/api/m3u/accounts/{ACCOUNT}",
          json={"is_active": False}),
    _case("DELETE", "/api/m3u/accounts/{account_id}", f"/api/m3u/accounts/{ACCOUNT}"),
    # --- refresh (trade-off: gated) ------------------------------------
    _case("POST", "/api/m3u/refresh", "/api/m3u/refresh"),
    _case("POST", "/api/m3u/refresh/{account_id}", f"/api/m3u/refresh/{ACCOUNT}"),
    _case("POST", "/api/m3u/accounts/{account_id}/refresh-vod",
          f"/api/m3u/accounts/{ACCOUNT}/refresh-vod"),
    # --- filters ----------------------------------------------------------
    _case("POST", "/api/m3u/accounts/{account_id}/filters",
          f"/api/m3u/accounts/{ACCOUNT}/filters",
          json={"filter_type": "group", "regex_pattern": "probe"}),
    _case("PUT", "/api/m3u/accounts/{account_id}/filters/{filter_id}",
          f"/api/m3u/accounts/{ACCOUNT}/filters/{CHILD}",
          json={"regex_pattern": "probe"}),
    _case("DELETE", "/api/m3u/accounts/{account_id}/filters/{filter_id}",
          f"/api/m3u/accounts/{ACCOUNT}/filters/{CHILD}"),
    # --- profiles ---------------------------------------------------------
    _case("POST", "/api/m3u/accounts/{account_id}/profiles/",
          f"/api/m3u/accounts/{ACCOUNT}/profiles/", json={"name": "f88y3-10-probe"}),
    _case("PATCH", "/api/m3u/accounts/{account_id}/profiles/{profile_id}/",
          f"/api/m3u/accounts/{ACCOUNT}/profiles/{CHILD}/", json={"is_active": False}),
    _case("DELETE", "/api/m3u/accounts/{account_id}/profiles/{profile_id}/",
          f"/api/m3u/accounts/{ACCOUNT}/profiles/{CHILD}/"),
    # --- group settings ---------------------------------------------------
    _case("PATCH", "/api/m3u/accounts/{account_id}/group-settings",
          f"/api/m3u/accounts/{ACCOUNT}/group-settings", json={"group_settings": []}),
    # --- server groups ----------------------------------------------------
    _case("POST", "/api/m3u/server-groups", "/api/m3u/server-groups",
          json={"name": "f88y3-10-probe"}),
    _case("PATCH", "/api/m3u/server-groups/{group_id}",
          f"/api/m3u/server-groups/{GROUP}", json={"name": "f88y3-10-probe"}),
    _case("DELETE", "/api/m3u/server-groups/{group_id}",
          f"/api/m3u/server-groups/{GROUP}"),
    # --- routers/m3u_digest.py (security review of this bead) -------------
    # The digest settings name the e-mail recipients, so a non-admin could
    # redirect every digest. An invalid threshold stops an admitted request at
    # the handler's own 400 after the witness fired, with nothing written. It
    # is a content setting: the MCP principal may not change a delivery
    # setting such as the frequency at all (bead 0wttx), so a delivery probe
    # would stop the sidecar at that refusal instead.
    _case("PUT", "/api/m3u/digest/settings", "/api/m3u/digest/settings",
          json={"min_changes_threshold": 0}, module="m3u_digest"),
)

# Gated before this bead: the upload by f88y3.8, the guided auto-sync toggle
# by ti939.3.4, the change-view exclusions by z6jtf (plain admin tier), and the
# digest test send by 9kwzp.6 (human admin). Listed so the coverage guard tells
# them apart from an ungated write.
ALREADY_GATED = {
    ("POST", "/api/m3u/upload"),
    ("POST", "/api/m3u/accounts/{account_id}/group-auto-sync-toggle"),
    ("PATCH", "/api/m3u/changes/exclusions"),
    ("POST", "/api/m3u/digest/test"),
    # bead p85z2: an account's stream identity fields, behind its own named
    # admin gate (tests/routers/test_p85z2_m3u_hash_key.py).
    ("PUT", "/api/m3u/accounts/{account_id}/hash-key"),
    # bead h7xxj.2: the provider account info refresh, behind its own named
    # admin gate (tests/routers/test_h7xxj2_provider_account_info.py).
    ("POST", "/api/m3u/accounts/{account_id}/profiles/{profile_id}/refresh-account-info"),
}

# Reads that are admin-only by their own bead's terms. Bead h7xxj.2: the
# provider account info (expiry and connection limits) is admin-only.
ADMIN_ONLY_READS = {
    ("GET", "/api/m3u/provider-account-info"),
}

# The routes the shipped MCP tools drive on this router. Pinned so the sidecar
# case below cannot pass vacuously by every route landing in the refused branch.
MCP_TOOL_ROUTES = {
    ("POST", "/api/m3u/refresh"),
    ("POST", "/api/m3u/refresh/{account_id}"),
    ("PATCH", "/api/m3u/accounts/{account_id}/group-settings"),
    ("PUT", "/api/m3u/digest/settings"),
}


def _case_id(case):
    return f"{case.method} {case.template}"


def _seed_user(session, username, *, is_admin):
    user = User(
        username=username,
        email=f"{username}@example.com",
        is_admin=is_admin,
        is_active=True,
        auth_provider="local",
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


class _Posture:
    """Patch the auth posture at BOTH seams, the witness and the client.

    Nothing about identity is mocked: the middleware and the route dependency
    read the same posture, and the caller's identity comes from a real token
    (or none). ``sidecar`` additionally makes the private sidecar credential
    the one the backend recognizes.
    """

    def __init__(self, case, *, require_auth=True, sidecar=False):
        self.case = case
        self.require_auth = require_auth
        self.sidecar = sidecar
        self.witness = MagicMock()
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
        enter(patch(f"routers.{self.case.module}.logger", new=self.witness))
        enter(patch("routers.m3u.get_client", return_value=_DeadClient()))
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)

    @property
    def handler_ran(self):
        return bool(self.witness.mock_calls)


async def _send(client, case, headers=None):
    kwargs = {"headers": headers or {}}
    if case.json is not None:
        kwargs["json"] = case.json
    return await client.request(case.method, case.path, **kwargs)


def _bearer(user):
    return {"Authorization": f"Bearer {create_access_token(user.id, user.username)}"}


# ---------------------------------------------------------------------------
# Principals
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_anonymous_is_refused(async_client, case):
    with _Posture(case) as posture:
        response = await _send(async_client, case)
    assert response.status_code == 401, response.text
    assert not posture.handler_ran


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_non_admin_is_refused(async_client, test_session, case):
    """The half this bead closes: a real, valid token that is not an admin's."""
    user = _seed_user(test_session, "f88y3-10-regular", is_admin=False)
    with _Posture(case) as posture:
        response = await _send(async_client, case, _bearer(user))
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Admin access required"
    assert not posture.handler_ran


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_admin_reaches_the_handler(async_client, test_session, case):
    """Positive control: without it the 403 above could be a lockout."""
    user = _seed_user(test_session, "f88y3-10-admin", is_admin=True)
    with _Posture(case) as posture:
        response = await _send(async_client, case, _bearer(user))
    assert response.status_code not in (401, 403), response.text
    assert posture.handler_ran


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_auth_disabled_is_unchanged(async_client, case):
    with _Posture(case, require_auth=False) as posture:
        response = await _send(async_client, case)
    assert response.status_code not in (401, 403), response.text
    assert posture.handler_ran


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_mcp_sidecar_principal(async_client, case):
    """The gate admits the MCP principal; the capability matrix still decides."""
    headers = {
        "Authorization": f"Bearer {SIDECAR_CREDENTIALS.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(
            SIDECAR_CREDENTIALS, case.method, case.path, case.json
        ),
    }
    with _Posture(case, sidecar=True) as posture:
        response = await _send(async_client, case, headers)

    if is_mcp_route_allowed(case.method, case.template):
        assert response.status_code not in (401, 403), response.text
        assert posture.handler_ran
    else:
        assert response.status_code == 403, response.text
        assert "not authorized for this operation" in response.json()["detail"]
        assert not posture.handler_ran


def test_the_mcp_tool_routes_are_still_in_the_capability_matrix():
    assert all(is_mcp_route_allowed(m, p) for m, p in MCP_TOOL_ROUTES)
    assert MCP_TOOL_ROUTES <= {(c.method, c.template) for c in GATED}
    # The credential-bearing account writes stay human-only in the matrix.
    for key in (("POST", "/api/m3u/accounts"),
                ("PUT", "/api/m3u/accounts/{account_id}"),
                ("PATCH", "/api/m3u/accounts/{account_id}"),
                ("DELETE", "/api/m3u/accounts/{account_id}")):
        assert not is_mcp_route_allowed(*key), key


# ---------------------------------------------------------------------------
# Coverage guard
# ---------------------------------------------------------------------------
M3U_PREFIX = "/api/m3u"


def _m3u_router_routes():
    """Every route under ``/api/m3u``, whichever router declares it.

    Keyed on the PATH PREFIX, not only ``routers.m3u``: the security review of
    this bead found ``PUT /api/m3u/digest/settings`` on ``routers.m3u_digest``
    ungated beside the routes this guard already covered.
    """
    from main import app

    return {
        (method, route.path): route
        for route in iter_api_routes(app.routes)
        if (route.path == M3U_PREFIX or route.path.startswith(M3U_PREFIX + "/"))
        for method in route.methods - {"HEAD", "OPTIONS"}
    }


def test_the_prefix_guard_spans_more_than_one_router():
    """Pinned so the prefix key cannot quietly narrow back to one module."""
    modules = {route.endpoint.__module__ for route in _m3u_router_routes().values()}
    assert {"routers.m3u", "routers.m3u_digest"} <= modules


def test_every_write_under_the_m3u_prefix_is_classified():
    """A new mutating route under /api/m3u must be gated here."""
    gated = {(c.method, c.template) for c in GATED}
    live_writes = {key for key in _m3u_router_routes() if key[0] != "GET"}
    assert live_writes == gated | ALREADY_GATED, {
        "unclassified": sorted(live_writes - gated - ALREADY_GATED),
        "gone": sorted((gated | ALREADY_GATED) - live_writes),
    }


def test_every_m3u_write_carries_an_admin_gate():
    """Ties the behavioural cases to the dependency the inventory walks.

    ``POST /api/m3u/digest/test`` carries the human-admin variant ("denied");
    everything else the plain admin tier ("admitted").
    """
    from tests.test_admin_gate_inventory import _walk

    missing = sorted(
        key for key, route in _m3u_router_routes().items()
        if key[0] != "GET" and not ({"admitted", "denied"} & _walk(route.dependant))
    )
    assert not missing


def test_the_reads_stay_open():
    """Reads are open by the bead's terms: no admin dependency on any GET but
    the reviewed ``ADMIN_ONLY_READS``."""
    from tests.test_admin_gate_inventory import _walk

    gated_reads = sorted(
        key for key, route in _m3u_router_routes().items()
        if key[0] == "GET" and _walk(route.dependant)
    )
    assert gated_reads == sorted(ADMIN_ONLY_READS)

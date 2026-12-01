"""bead enhancedchannelmanager-f88y3.8: the admin gate on the tag,
normalization and dummy-EPG write routes, and on ``POST /api/m3u/upload``.

WHAT WAS WRONG
--------------

Before this bead, every create, update, delete, reorder and import route on
``routers/tags.py``, ``routers/normalization.py`` and ``routers/dummy_epg.py``
had no route-level admin dependency. Only the global auth middleware stood in
front of them, and that middleware checks AUTHENTICATION, not role. So any
signed-in non-admin could rewrite the tag vocabularies, the normalization rules
that rename every channel ECM creates, and the dummy EPG profiles. The
Channel Pipeline router beside them already used ``RequireAdminIfEnabled``.

``POST /api/m3u/upload`` had the same gap, and it also reads the whole upload
into memory (bounded at 512 MiB by bead d5ck7). Security review 2026-11-29,
finding 2.

WHAT THIS PINS
--------------

Each gated route is driven through the real ASGI app, with the real auth
middleware and real signed JWTs for real user rows, for every principal:

* anonymous, auth on      -> 401, handler never runs
* non-admin, auth on      -> 403 "Admin access required", handler never runs
* admin, auth on          -> handler runs
* MCP sidecar principal   -> handler runs where the 04c0u.4 capability matrix
                             lists the route (the gate admits the principal,
                             as ``RequireAdminIfEnabled`` always has); where
                             the matrix does not list it, the middleware
                             refuses it exactly as it did before this bead
* anonymous, auth off     -> handler runs (auth-disabled posture unchanged)

THE WITNESS. Every gated handler's first statement is a call on its module's
``logger``. That logger is replaced with a mock, so "the handler ran" is a
recorded call rather than an inference from a status code: a handler that ran
and then 404'd on an absent id still counts as reached, and a 403 is proved to
be the gate rather than a handler that happened to fail.

Routes left OPEN are the reads, the exports, and the POSTs that only compute
over stored rows and write nothing (``/test``, ``/test-batch``, ``/normalize``,
``/mappings/resolve``, ``/preview``, ``/preview/batch``). The coverage guard at
the bottom makes a new mutating route on these routers fail until it is
classified.
"""
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.routing import APIRoute

from auth.mcp_capabilities import is_mcp_route_allowed
from auth.mcp_service import MCP_CLAIM_HEADER, MCPServiceCredentials, issue_test_claim
from auth.tokens import create_access_token
from models import User

ABSENT_ID = 999_777
ABSENT_TAG_ID = 999_778

# Placeholder sidecar credentials. Angle-bracket form per
# docs/pytest_conventions.md -> "Credential Fixtures in Security Tests".
SIDECAR_CREDENTIALS = MCPServiceCredentials(
    "<synthetic-backend-key-f88y3-8>", "<synthetic-confirmation-key-f88y3-8>"
)


class _Case(SimpleNamespace):
    """One gated route: its template, a concrete request, and its witness."""


def _case(method, template, path, module, *, json=None, files=None, extra=()):
    return _Case(
        method=method, template=template, path=path, module=module,
        json=json, files=files, extra=extra,
    )


def _no_channels():
    return AsyncMock(return_value={})


GATED = (
    # --- routers/tags.py ------------------------------------------------
    _case("POST", "/api/tags/groups", "/api/tags/groups", "tags",
          json={"name": "f88y3-8-probe-group"}),
    _case("PATCH", "/api/tags/groups/{group_id}", f"/api/tags/groups/{ABSENT_ID}",
          "tags", json={"description": "probe"}),
    _case("DELETE", "/api/tags/groups/{group_id}", f"/api/tags/groups/{ABSENT_ID}",
          "tags"),
    _case("POST", "/api/tags/groups/{group_id}/tags",
          f"/api/tags/groups/{ABSENT_ID}/tags", "tags", json={"tags": ["probe"]}),
    _case("PATCH", "/api/tags/groups/{group_id}/tags/{tag_id}",
          f"/api/tags/groups/{ABSENT_ID}/tags/{ABSENT_TAG_ID}", "tags",
          json={"enabled": False}),
    _case("DELETE", "/api/tags/groups/{group_id}/tags/{tag_id}",
          f"/api/tags/groups/{ABSENT_ID}/tags/{ABSENT_TAG_ID}", "tags"),
    _case("POST", "/api/tags/import", "/api/tags/import", "tags",
          json={"yaml_content": "tag_groups: []\n", "overwrite": False}),
    # --- routers/normalization.py ---------------------------------------
    _case("POST", "/api/normalization/groups", "/api/normalization/groups",
          "normalization", json={"name": "f88y3-8-probe-group"}),
    _case("PATCH", "/api/normalization/groups/{group_id}",
          f"/api/normalization/groups/{ABSENT_ID}", "normalization",
          json={"enabled": False}),
    _case("DELETE", "/api/normalization/groups/{group_id}",
          f"/api/normalization/groups/{ABSENT_ID}", "normalization"),
    _case("POST", "/api/normalization/groups/reorder",
          "/api/normalization/groups/reorder", "normalization",
          json={"group_ids": []}),
    _case("POST", "/api/normalization/rules", "/api/normalization/rules",
          "normalization",
          json={"group_id": ABSENT_ID, "name": "f88y3-8-probe-rule",
                "action_type": "remove"}),
    _case("PATCH", "/api/normalization/rules/{rule_id}",
          f"/api/normalization/rules/{ABSENT_ID}", "normalization",
          json={"enabled": False}),
    _case("DELETE", "/api/normalization/rules/{rule_id}",
          f"/api/normalization/rules/{ABSENT_ID}", "normalization"),
    _case("POST", "/api/normalization/groups/{group_id}/rules/reorder",
          f"/api/normalization/groups/{ABSENT_ID}/rules/reorder", "normalization",
          json={"rule_ids": []}),
    _case("POST", "/api/normalization/migration/run",
          "/api/normalization/migration/run", "normalization"),
    _case("POST", "/api/normalization/import", "/api/normalization/import",
          "normalization", json={"yaml_content": "groups: []\n", "overwrite": False}),
    # --- routers/dummy_epg.py -------------------------------------------
    _case("POST", "/api/dummy-epg/profiles", "/api/dummy-epg/profiles", "dummy_epg",
          json={"name": "f88y3-8-probe-profile"}),
    _case("PATCH", "/api/dummy-epg/profiles/{profile_id}",
          f"/api/dummy-epg/profiles/{ABSENT_ID}", "dummy_epg",
          json={"enabled": False}),
    _case("DELETE", "/api/dummy-epg/profiles/{profile_id}",
          f"/api/dummy-epg/profiles/{ABSENT_ID}", "dummy_epg"),
    _case("POST", "/api/dummy-epg/profiles/import/yaml",
          "/api/dummy-epg/profiles/import/yaml", "dummy_epg",
          json={"yaml_content": "profiles: []\n", "overwrite": False}),
    _case("POST", "/api/dummy-epg/generate", "/api/dummy-epg/generate", "dummy_epg",
          extra=(("routers.dummy_epg._fetch_all_channels", _no_channels),)),
    # --- routers/m3u.py -------------------------------------------------
    # A ``.txt`` name so an admitted request stops at the extension check and
    # writes nothing; the witness has already fired by then.
    _case("POST", "/api/m3u/upload", "/api/m3u/upload", "m3u",
          files={"file": ("probe.txt", b"#EXTM3U\n", "text/plain")}),
)

# Writes nothing: these compute over stored rows (or over the request alone)
# and return the result. Reads (GET) are open by the bead's terms.
READ_ONLY_POSTS = {
    ("POST", "/api/tags/test"),
    ("POST", "/api/normalization/mappings/resolve"),
    ("POST", "/api/normalization/test"),
    ("POST", "/api/normalization/test-batch"),
    ("POST", "/api/normalization/normalize"),
    ("POST", "/api/dummy-epg/preview"),
    ("POST", "/api/dummy-epg/preview/batch"),
}

# Gated before this bead, by u0ko6 and by the apply-to-channels work. Listed
# so the coverage guard can tell them apart from an ungated write.
ALREADY_GATED = {
    ("POST", "/api/normalization/mappings"),
    ("PUT", "/api/normalization/mappings/{mapping_id}"),
    ("DELETE", "/api/normalization/mappings/{mapping_id}"),
    ("POST", "/api/normalization/apply-to-channels"),
}

CONFIG_PREFIXES = ("/api/tags", "/api/normalization", "/api/dummy-epg")


def _case_id(case):
    return f"{case.method} {case.template}"


def _auth(require_auth=True, setup_complete=True):
    return SimpleNamespace(require_auth=require_auth, setup_complete=setup_complete)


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
    """Patch the auth posture at BOTH seams, plus the case's witness.

    Nothing about identity is mocked: the middleware and the route dependency
    read the same posture, and the caller's identity comes from a real token
    (or none). ``sidecar`` additionally makes the private sidecar credential
    the one the backend recognizes.
    """

    def __init__(self, case, tmp_path, *, require_auth=True, sidecar=False):
        self.case = case
        self.tmp_path = tmp_path
        self.require_auth = require_auth
        self.sidecar = sidecar
        self.witness = MagicMock()
        self._stack = ExitStack()

    def __enter__(self):
        posture = _auth(require_auth=self.require_auth)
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
        if self.case.module == "m3u":
            enter(patch("routers.m3u.CONFIG_DIR", self.tmp_path))
        for target, factory in self.case.extra:
            enter(patch(target, new=factory()))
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
    if case.files is not None:
        kwargs["files"] = case.files
    return await client.request(case.method, case.path, **kwargs)


def _bearer(user):
    return {"Authorization": f"Bearer {create_access_token(user.id, user.username)}"}


# ---------------------------------------------------------------------------
# Principals
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_anonymous_is_refused(async_client, tmp_path, case):
    with _Posture(case, tmp_path) as posture:
        response = await _send(async_client, case)
    assert response.status_code == 401, response.text
    assert not posture.handler_ran


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_non_admin_is_refused(async_client, test_session, tmp_path, case):
    """The half this bead closes: a real, valid token that is not an admin's."""
    user = _seed_user(test_session, "f88y3-8-regular", is_admin=False)
    with _Posture(case, tmp_path) as posture:
        response = await _send(async_client, case, _bearer(user))
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Admin access required"
    assert not posture.handler_ran


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_admin_reaches_the_handler(async_client, test_session, tmp_path, case):
    """Positive control: without it the 403 above could be a lockout."""
    user = _seed_user(test_session, "f88y3-8-admin", is_admin=True)
    with _Posture(case, tmp_path) as posture:
        response = await _send(async_client, case, _bearer(user))
    assert response.status_code not in (401, 403), response.text
    assert posture.handler_ran


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_auth_disabled_is_unchanged(async_client, tmp_path, case):
    with _Posture(case, tmp_path, require_auth=False) as posture:
        response = await _send(async_client, case)
    assert response.status_code not in (401, 403), response.text
    assert posture.handler_ran


@pytest.mark.parametrize("case", GATED, ids=_case_id)
@pytest.mark.asyncio
async def test_mcp_sidecar_principal(async_client, tmp_path, case):
    """The gate admits the MCP principal; the capability matrix still decides.

    Where a shipped MCP tool drives the route, the matrix lists it and the
    request must reach the handler, which is the regression a human-only gate
    would have caused. Where the matrix does not list it, the middleware
    refuses it before any dependency runs, exactly as it did before this bead.
    """
    headers = {"Authorization": f"Bearer {SIDECAR_CREDENTIALS.backend_key}"}
    if case.json is not None or case.files is None:
        headers[MCP_CLAIM_HEADER] = issue_test_claim(
            SIDECAR_CREDENTIALS, case.method, case.path, case.json
        )
    with _Posture(case, tmp_path, sidecar=True) as posture:
        response = await _send(async_client, case, headers)

    if is_mcp_route_allowed(case.method, case.template):
        assert response.status_code not in (401, 403), response.text
        assert posture.handler_ran
    else:
        assert response.status_code == 403, response.text
        assert "not authorized for this operation" in response.json()["detail"]
        assert not posture.handler_ran


def test_the_mcp_tool_routes_are_still_in_the_capability_matrix():
    """The shipped tag, normalization and dummy-EPG MCP tools keep their routes.

    Pinned so the sidecar case above cannot pass vacuously by every route
    falling into the matrix-refused branch.
    """
    tool_routes = {
        ("POST", "/api/tags/groups"),
        ("PATCH", "/api/tags/groups/{group_id}"),
        ("DELETE", "/api/tags/groups/{group_id}"),
        ("POST", "/api/tags/groups/{group_id}/tags"),
        ("PATCH", "/api/tags/groups/{group_id}/tags/{tag_id}"),
        ("DELETE", "/api/tags/groups/{group_id}/tags/{tag_id}"),
        ("POST", "/api/normalization/groups"),
        ("PATCH", "/api/normalization/groups/{group_id}"),
        ("DELETE", "/api/normalization/groups/{group_id}"),
        ("POST", "/api/normalization/rules"),
        ("PATCH", "/api/normalization/rules/{rule_id}"),
        ("DELETE", "/api/normalization/rules/{rule_id}"),
        ("POST", "/api/dummy-epg/profiles"),
        ("PATCH", "/api/dummy-epg/profiles/{profile_id}"),
        ("DELETE", "/api/dummy-epg/profiles/{profile_id}"),
        ("POST", "/api/dummy-epg/generate"),
    }
    assert all(is_mcp_route_allowed(m, p) for m, p in tool_routes)
    assert tool_routes <= {(c.method, c.template) for c in GATED}


# ---------------------------------------------------------------------------
# Coverage guard
# ---------------------------------------------------------------------------
def _live_routes():
    from main import app

    return {
        (method, route.path): route
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods - {"HEAD", "OPTIONS"}
    }


def test_every_write_on_the_three_config_routers_is_classified():
    """A new mutating route here must be gated or declared read-only."""
    gated = {(c.method, c.template) for c in GATED}
    live_writes = {
        key for key in _live_routes()
        if key[0] != "GET" and key[1].startswith(CONFIG_PREFIXES)
    }
    assert live_writes == (gated | READ_ONLY_POSTS | ALREADY_GATED) - {
        ("POST", "/api/m3u/upload")
    }


def test_every_gated_route_carries_the_admin_dependency():
    """Ties the behavioural cases to the dependency the inventory walks."""
    from tests.test_admin_gate_inventory import _walk

    live = _live_routes()
    missing = sorted(
        (c.method, c.template) for c in GATED
        if "admitted" not in _walk(live[(c.method, c.template)].dependant)
    )
    assert not missing

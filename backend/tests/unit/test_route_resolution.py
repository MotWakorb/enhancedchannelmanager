"""Request path -> registered route template, under every supported fastapi.

fastapi 0.137 stopped flattening included routers into ``app.routes``: the
top level now holds one ``_IncludedRouter`` per ``include_router`` call, and
an included route's own ``path`` no longer carries the include prefix. A scan
of ``app.routes`` that worked on 0.136 then resolves nothing, and the MCP
capability gate treats an unresolved template as DENY. These tests pin the
resolution and the gate verdicts so they hold on both sides of that change.
"""

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from starlette.responses import PlainTextResponse
from starlette.staticfiles import StaticFiles

from auth.mcp_capabilities import MCP_ALLOWED_ROUTES, is_mcp_route_allowed
from route_resolution import iter_api_routes, iter_routes, resolve_route_template


def _synthetic_app(static_dir) -> FastAPI:
    """Every routing shape ECM uses, nested one level deeper than ECM does."""
    app = FastAPI()

    leaf = APIRouter(prefix="/leaf")

    @leaf.get("/items/{item_id}")
    async def get_item(item_id: int):
        return {}

    @leaf.delete("/items/{item_id}")
    async def delete_item(item_id: int):
        return {}

    @leaf.get("/files/{name:path}")
    async def get_file(name: str):
        return {}

    mid = APIRouter(prefix="/mid")
    mid.include_router(leaf)

    @mid.post("/run")
    async def run():
        return {}

    # The same router under two prefixes, as main.py does for the
    # channel-pipeline router and its deprecated /api/auto-creation alias.
    app.include_router(mid, prefix="/api/v1")
    app.include_router(mid, prefix="/api/alias")

    @app.get("/api/direct")
    async def direct():
        return {}

    async def plain(request):
        return PlainTextResponse("plain")

    app.add_route("/api/plain", plain, methods=["GET"])

    # Registered after the routers, as main.py registers its /api catch-all.
    @app.api_route("/api/{full_path:path}", methods=["GET", "POST", "DELETE"])
    async def api_not_found(full_path: str):
        return {}

    app.mount("/assets", StaticFiles(directory=static_dir), name="assets")
    return app


@pytest.fixture
def synthetic_app(tmp_path):
    return _synthetic_app(tmp_path)


@pytest.mark.parametrize(
    "method,path,template",
    [
        # Nested include prefixes compose into the template.
        ("GET", "/api/v1/mid/leaf/items/3", "/api/v1/mid/leaf/items/{item_id}"),
        ("DELETE", "/api/alias/mid/leaf/items/3", "/api/alias/mid/leaf/items/{item_id}"),
        ("GET", "/api/v1/mid/leaf/files/a/b.txt", "/api/v1/mid/leaf/files/{name:path}"),
        ("POST", "/api/v1/mid/run", "/api/v1/mid/run"),
        ("POST", "/api/alias/mid/run", "/api/alias/mid/run"),
        ("GET", "/api/direct", "/api/direct"),
        # A plain Starlette Route resolves too, HEAD included as Starlette adds it.
        ("GET", "/api/plain", "/api/plain"),
        ("HEAD", "/api/plain", "/api/plain"),
        # Method is part of the match: GET on a POST-only route falls through
        # to the next registered match, the catch-all.
        ("GET", "/api/v1/mid/run", "/api/{full_path:path}"),
        # ...and with no route allowing the method at all, nothing resolves.
        ("PATCH", "/api/v1/mid/run", None),
        # A route's router-relative path must never match on its own.
        ("POST", "/mid/run", None),
        ("GET", "/leaf/items/3", None),
        # A mount carries no methods, so it never yields a template.
        ("GET", "/assets/app.js", None),
        # A trailing slash is a different path.
        ("GET", "/api/direct/", "/api/{full_path:path}"),
    ],
)
def test_synthetic_resolution(synthetic_app, method, path, template):
    assert resolve_route_template(synthetic_app.routes, method, path) == template


def test_iter_api_routes_yields_every_endpoint_with_its_full_path(synthetic_app):
    found = {
        (method, route.path)
        for route in iter_api_routes(synthetic_app.routes)
        for method in route.methods
    }
    assert found == {
        ("GET", "/api/v1/mid/leaf/items/{item_id}"),
        ("DELETE", "/api/v1/mid/leaf/items/{item_id}"),
        ("GET", "/api/v1/mid/leaf/files/{name:path}"),
        ("POST", "/api/v1/mid/run"),
        ("GET", "/api/alias/mid/leaf/items/{item_id}"),
        ("DELETE", "/api/alias/mid/leaf/items/{item_id}"),
        ("GET", "/api/alias/mid/leaf/files/{name:path}"),
        ("POST", "/api/alias/mid/run"),
        ("GET", "/api/direct"),
        ("GET", "/api/{full_path:path}"),
        ("POST", "/api/{full_path:path}"),
        ("DELETE", "/api/{full_path:path}"),
    }


def test_iter_routes_keeps_registration_order_and_non_api_routes(synthetic_app):
    paths = [route.path for route in iter_routes(synthetic_app.routes)]
    # FastAPI's own docs routes come first; then registration order, which is
    # the order routing tries them in, so first-match resolution relies on it.
    assert paths[paths.index("/api/v1/mid/leaf/items/{item_id}"):] == [
        "/api/v1/mid/leaf/items/{item_id}",
        "/api/v1/mid/leaf/items/{item_id}",
        "/api/v1/mid/leaf/files/{name:path}",
        "/api/v1/mid/run",
        "/api/alias/mid/leaf/items/{item_id}",
        "/api/alias/mid/leaf/items/{item_id}",
        "/api/alias/mid/leaf/files/{name:path}",
        "/api/alias/mid/run",
        "/api/direct",
        "/api/plain",
        "/api/{full_path:path}",
        "/assets",
    ]


def test_api_routes_expose_what_route_introspection_reads(synthetic_app):
    """The attributes the admin-gate inventory tests walk must survive."""
    route = next(
        r for r in iter_api_routes(synthetic_app.routes)
        if r.path == "/api/alias/mid/leaf/items/{item_id}" and "GET" in r.methods
    )
    assert route.path_format == "/api/alias/mid/leaf/items/{item_id}"
    assert set(route.param_convertors) == {"item_id"}
    assert route.endpoint.__name__ == "get_item"
    assert [param.name for param in route.dependant.path_params] == ["item_id"]
    assert route.path_regex.fullmatch("/api/alias/mid/leaf/items/9")


# ---------------------------------------------------------------------------
# The real application: the MCP gate's allow/deny matrix.
#
# Each row is (method, concrete request path, template it must resolve to,
# gate verdict). Verdicts were characterised against the pre-migration
# resolver on fastapi 0.136.1, and are literals here so a resolver that
# returns None (fail-closed on everything) or a router-relative path fails
# loudly instead of agreeing with itself.
# ---------------------------------------------------------------------------
GATE_MATRIX = [
    ("GET", "/api/channels", "/api/channels", True),
    ("GET", "/api/channels/5", "/api/channels/{channel_id}", True),
    ("GET", "/api/channels/5/streams", "/api/channels/{channel_id}/streams", True),
    # The template regex does not type-check the parameter; that stays the
    # handler's job, and the verdict follows the template.
    ("GET", "/api/channels/not-an-int", "/api/channels/{channel_id}", True),
    ("GET", "/api/settings", "/api/settings", True),
    ("GET", "/api/channel-groups/orphaned", "/api/channel-groups/orphaned", True),
    ("DELETE", "/api/channel-groups/7", "/api/channel-groups/{group_id}", True),
    ("DELETE", "/api/tags/groups/3/tags/9", "/api/tags/groups/{group_id}/tags/{tag_id}", True),
    # include_router(prefix=...) routes, and the same router's deprecated alias,
    # which resolves to its own template and is refused: no MCP tool calls it.
    ("GET", "/api/channel-pipeline/rules/7", "/api/channel-pipeline/rules/{rule_id}", True),
    ("POST", "/api/channel-pipeline/run/commit", "/api/channel-pipeline/run/commit", True),
    ("POST", "/api/auto-creation/run/commit", "/api/auto-creation/run/commit", False),
    ("GET", "/api/auto-creation/rules/7", "/api/auto-creation/rules/{rule_id}", False),
    # Declared by the MCP contract but human-only.
    ("GET", "/api/backup/saved/ecm-backup-2026-08-18_010203.zip", "/api/backup/saved/{filename}", False),
    ("DELETE", "/api/backup/saved/ecm-backup-2026-08-18_010203.zip", "/api/backup/saved/{filename}", False),
    ("POST", "/api/settings/mcp-api-key", "/api/settings/mcp-api-key", False),
    # Registered but never declared.
    ("GET", "/api/auth/admin/users", "/api/auth/admin/users", False),
    # Unregistered path, unregistered method, HEAD, trailing slash: no template.
    ("GET", "/api/not-yet-classified", None, False),
    ("PUT", "/api/channels", None, False),
    ("HEAD", "/api/channels", None, False),
    ("GET", "/api/channels/", None, False),
    # A plain Starlette Route (FastAPI's schema endpoint) resolves, and is denied.
    ("GET", "/api/openapi.json", "/api/openapi.json", False),
]


@pytest.mark.parametrize("method,path,template,allowed", GATE_MATRIX)
def test_real_app_gate_matrix(method, path, template, allowed):
    from main import app

    resolved = resolve_route_template(app.routes, method, path)
    assert resolved == template
    assert is_mcp_route_allowed(method, resolved) is allowed


def test_every_allowed_capability_resolves_from_a_concrete_request_path():
    """Exhaustive: no allowed capability may silently fail closed at runtime."""
    from main import app

    by_key = {
        (method, route.path): route
        for route in iter_api_routes(app.routes)
        for method in route.methods
    }
    unresolved = {}
    for method, template in sorted(MCP_ALLOWED_ROUTES):
        route = by_key[(method, template)]
        concrete = route.path_format.format(
            **{name: "1" for name in route.param_convertors}
        )
        resolved = resolve_route_template(app.routes, method, concrete)
        if resolved != template:
            unresolved[(method, template)] = resolved
    assert unresolved == {}
    assert len(MCP_ALLOWED_ROUTES) > 100


def test_real_app_api_route_inventory_is_complete():
    """Every endpoint is visible, prefixed, and not wrapped out of APIRoute."""
    from main import app

    api_routes = list(iter_api_routes(app.routes))
    assert len(api_routes) > 400
    assert all(route.path.startswith("/") for route in api_routes)
    assert all(
        isinstance(getattr(route, "original_route", route), APIRoute)
        for route in api_routes
    )
    paths = {route.path for route in api_routes}
    assert "/api/channel-pipeline/rules/{rule_id}" in paths
    assert "/api/auto-creation/rules/{rule_id}" in paths
    # The channel-pipeline router's own, un-prefixed paths never leak out.
    assert "/rules/{rule_id}" not in paths

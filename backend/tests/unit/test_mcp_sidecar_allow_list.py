"""The MCP sidecar allow-list is exactly the set of routes the MCP server calls.

``auth.mcp_capabilities.MCP_ALLOWED_ROUTES`` is the only list of routes the
sidecar's backend credential may reach; every other route refuses it. That only
holds up if the list tracks the MCP server's code in both directions:

* a tool that starts calling a route nobody allow-listed would be refused at
  runtime, so the build must fail first and force an explicit verdict;
* an allow-list entry no tool calls is authority nobody uses, and an entry that
  matches no registered backend route is a stale alias.

The MCP server's calls are read from its source with ``ast``, not from a list
someone keeps by hand. A call is one of:

* ``ENDPOINTS["<key>"]`` anywhere (the declarative contract registry, passed to
  ``ECMClient.call_endpoint`` directly or through a helper);
* ``<receiver>.get/get_text/post/post_multipart/patch/put/delete(<path>, ...)``
  where ``<path>`` is a string or f-string beginning ``/api/``.

Anything that could hide a call from those two shapes fails the scan instead of
being skipped: a non-literal ``ENDPOINTS[...]`` key, a ``/api/`` string the scan
did not attribute to a call, and a verb call on an ECM client whose path is not
a literal.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path

import pytest

from auth.mcp_capabilities import (
    MCP_ALLOWED_ROUTES,
    MCP_REFUSED_TOOL_ROUTES,
    is_mcp_route_allowed,
)
from route_resolution import iter_api_routes

MCP_DIR = Path(__file__).resolve().parents[3] / "mcp-server"

# ECMClient's verb methods and the HTTP method each one sends.
_CLIENT_VERBS = {
    "get": "GET",
    "get_text": "GET",
    "post": "POST",
    "post_multipart": "POST",
    "patch": "PATCH",
    "put": "PUT",
    "delete": "DELETE",
}
# Receivers that are an ECM client. A verb call on one of these with a
# non-literal path cannot be attributed to a route, so it fails the scan.
_CLIENT_RECEIVERS = {"client", "ecm_client"}
# ECMClient itself forwards a caller's path; its own non-literal calls are the
# transport, not a tool's choice of route.
_TRANSPORT_FILE = "ecm_client.py"


def _load_endpoint_registry():
    path = MCP_DIR / "_endpoint_contracts.py"
    spec = importlib.util.spec_from_file_location("mcp_endpoint_contracts_allow_list", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.ENDPOINTS


def _mcp_source_files() -> list[Path]:
    """Every Python file the MCP server ships, tests and the registry excluded."""
    return sorted(
        path
        for path in MCP_DIR.rglob("*.py")
        if "tests" not in path.relative_to(MCP_DIR).parts
        and "__pycache__" not in path.parts
        and path.name != "_endpoint_contracts.py"
    )


def _path_template(node: ast.AST) -> str | None:
    """A literal path, with each f-string substitution as ``{}``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value if isinstance(part, ast.Constant) else "{}" for part in node.values
        )
    return None


def _normalize(template: str) -> str:
    """``/api/channels/{channel_id}`` and ``/api/channels/{}`` compare equal."""
    return re.sub(r"\{[^}]*\}", "{}", template)


def scan_mcp_backend_calls(
    files: list[Path], endpoints, root: Path = MCP_DIR
) -> tuple[set[tuple[str, str]], list[str]]:
    """Return ``(calls, problems)`` for the given MCP source files.

    ``calls`` holds ``(METHOD, normalized path)``; ``problems`` lists every
    construct that could hide a backend call from the scan.
    """
    calls: set[tuple[str, str]] = set()
    problems: list[str] = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        attributed: set[int] = set()
        for node in ast.walk(tree):
            where = f"{path.relative_to(root)}:{getattr(node, 'lineno', '?')}"
            if isinstance(node, ast.JoinedStr):
                attributed.update(id(part) for part in node.values)
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "ENDPOINTS":
                key = node.slice
                if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                    problems.append(f"{where}: non-literal ENDPOINTS key {ast.unparse(key)}")
                elif key.value not in endpoints:
                    problems.append(f"{where}: unknown ENDPOINTS key {key.value!r}")
                else:
                    endpoint = endpoints[key.value]
                    calls.add((endpoint.method.upper(), _normalize(endpoint.path)))
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            verb = _CLIENT_VERBS.get(node.func.attr)
            if verb is None or not node.args:
                continue
            template = _path_template(node.args[0])
            if template is not None and template.startswith("/api/"):
                calls.add((verb, _normalize(template)))
                attributed.add(id(node.args[0]))
                continue
            receiver = node.func.value
            receiver_name = receiver.id if isinstance(receiver, ast.Name) else None
            if (
                template is None
                and receiver_name in _CLIENT_RECEIVERS
                and path.name != _TRANSPORT_FILE
            ):
                problems.append(
                    f"{where}: {receiver_name}.{node.func.attr}() with a non-literal path"
                )
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Constant, ast.JoinedStr)) or id(node) in attributed:
                continue
            template = _path_template(node)
            if template is not None and template.startswith("/api/"):
                problems.append(
                    f"{path.relative_to(root)}:{node.lineno}: /api/ path {template!r} "
                    "outside a recognised client call"
                )
    return calls, problems


@pytest.fixture(scope="module")
def mcp_calls() -> set[tuple[str, str]]:
    calls, problems = scan_mcp_backend_calls(_mcp_source_files(), _load_endpoint_registry())
    assert problems == [], (
        "The MCP source has backend calls this scan cannot attribute to a route. "
        "Route them through ENDPOINTS[...] or a literal client path:\n  "
        + "\n  ".join(problems)
    )
    return calls


def _normalized(routes) -> set[tuple[str, str]]:
    return {(method, _normalize(template)) for method, template in routes}


def _registered_routes() -> set[tuple[str, str]]:
    from main import app

    return {
        (method, route.path)
        for route in iter_api_routes(app.routes)
        for method in route.methods
    }


def test_the_scan_finds_the_mcp_server_calls(mcp_calls):
    """Control: an empty or tiny scan would make every check below vacuous."""
    assert ("GET", "/api/channels") in mcp_calls
    assert ("GET", "/api/epg/data/{}") in mcp_calls  # f-string, raw client call
    assert ("POST", "/api/channels/import-csv") in mcp_calls  # multi-line call
    assert len(mcp_calls) > 150


def test_every_route_an_mcp_tool_calls_has_a_verdict(mcp_calls):
    """A tool calling an unclassified route would be refused at runtime."""
    classified = _normalized(MCP_ALLOWED_ROUTES) | _normalized(MCP_REFUSED_TOOL_ROUTES)
    unclassified = sorted(mcp_calls - classified)
    assert unclassified == [], (
        "MCP tools call these routes, which are neither on MCP_ALLOWED_ROUTES nor "
        f"deliberately refused in MCP_REFUSED_TOOL_ROUTES: {unclassified}"
    )


def test_every_allow_list_entry_is_called_by_the_mcp_server(mcp_calls):
    """Authority no tool uses is authority a stolen credential gets for free."""
    unused = sorted(_normalized(MCP_ALLOWED_ROUTES) - mcp_calls)
    assert unused == [], f"allow-listed but no MCP code calls them: {unused}"


def test_every_refused_tool_route_is_still_called(mcp_calls):
    """The refused list records tool calls; one no tool makes is stale."""
    stale = sorted(_normalized(MCP_REFUSED_TOOL_ROUTES) - mcp_calls)
    assert stale == [], f"listed as refused tool routes but no MCP code calls them: {stale}"


def test_allowed_and_refused_do_not_overlap():
    assert not (MCP_ALLOWED_ROUTES & MCP_REFUSED_TOOL_ROUTES)
    assert not any(is_mcp_route_allowed(method, route) for method, route in MCP_REFUSED_TOOL_ROUTES)


def test_normalizing_placeholders_loses_no_entry():
    """Two entries differing only in a parameter name would hide one another."""
    assert len(_normalized(MCP_ALLOWED_ROUTES)) == len(MCP_ALLOWED_ROUTES)
    assert len(_normalized(MCP_REFUSED_TOOL_ROUTES)) == len(MCP_REFUSED_TOOL_ROUTES)


@pytest.mark.parametrize("name,routes", [
    ("MCP_ALLOWED_ROUTES", MCP_ALLOWED_ROUTES),
    ("MCP_REFUSED_TOOL_ROUTES", MCP_REFUSED_TOOL_ROUTES),
])
def test_every_entry_matches_a_registered_backend_route(name, routes):
    """An entry with no registered (method, template) is a stale alias."""
    stale = sorted(routes - _registered_routes())
    assert stale == [], f"{name} entries that match no registered route: {stale}"


# ---------------------------------------------------------------------------
# The scan itself: proven against inputs it must catch.
# ---------------------------------------------------------------------------
class _Endpoint:
    def __init__(self, method, path):
        self.method = method
        self.path = path


_FAKE_REGISTRY = {"known": _Endpoint("GET", "/api/known/{item_id}")}


def _scan_text(tmp_path, source: str):
    tool = tmp_path / "tool.py"
    tool.write_text(source)
    return scan_mcp_backend_calls([tool], _FAKE_REGISTRY, root=tmp_path)


@pytest.mark.parametrize(
    "source,expected",
    [
        pytest.param('await client.get("/api/a")', {("GET", "/api/a")}, id="literal"),
        pytest.param('await client.delete(f"/api/a/{x}/b")', {("DELETE", "/api/a/{}/b")}, id="f-string"),
        pytest.param(
            'await client.post_multipart(\n    "/api/upload",\n    files=f,\n)',
            {("POST", "/api/upload")},
            id="multi-line",
        ),
        pytest.param('await c.call_endpoint(ENDPOINTS["known"])', {("GET", "/api/known/{}")}, id="registry"),
        pytest.param('helper(client, ENDPOINTS["known"])', {("GET", "/api/known/{}")}, id="registry-via-helper"),
        pytest.param('"""Docs mention GET /api/other."""\nx = {}.get("k")', set(), id="docstring-and-dict-get"),
    ],
)
def test_the_scan_attributes_calls(tmp_path, source, expected):
    calls, problems = _scan_text(tmp_path, source)
    assert problems == []
    assert calls == expected


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("ENDPOINTS[name]", id="non-literal-registry-key"),
        pytest.param('ENDPOINTS["missing"]', id="unknown-registry-key"),
        pytest.param('path = f"/api/a/{x}"\nawait client.get(path)', id="path-built-elsewhere"),
        pytest.param("await client.patch(path_for(x))", id="computed-path"),
    ],
)
def test_the_scan_fails_on_calls_it_cannot_attribute(tmp_path, source):
    _, problems = _scan_text(tmp_path, source)
    assert problems != []

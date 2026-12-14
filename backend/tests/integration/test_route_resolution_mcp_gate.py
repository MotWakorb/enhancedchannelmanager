"""The MCP capability gate's verdicts, end to end through auth_middleware.

Companion to tests/unit/test_route_resolution.py, which pins the resolver.
Here each request carries the private sidecar key, so auth_middleware takes
the service-principal branch, resolves the route template and asks the
capability matrix. Claim verification is replaced by a sentinel that refuses
with 418: a 418 proves the gate ALLOWED the request (and nothing past the
claim check ran), a 403 with the gate's own detail proves it DENIED it.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

import observability
from auth.mcp_service import MCPServiceCredentials
from tests.unit.test_route_resolution import GATE_MATRIX

BACKEND_KEY = "<Synthetic-MCP-Backend-Key-route-resolution>"
GATE_PASSED = 418
DENIED_DETAIL = (
    "The MCP service principal is not authorized for this operation; "
    "a human operator admin is required"
)


# The schema endpoint is auth-exempt; the sidecar check runs ahead of the
# exemption, but this matrix also asserts the path is not exempt.
HTTP_MATRIX = [row for row in GATE_MATRIX if row[1] != "/api/openapi.json"]


def _denied_detail(method: str, path: str) -> str:
    """The generic refusal, or the message the route's own MCP gate names."""
    from auth.dependencies import mcp_refusal_detail_for_route
    from main import app
    from route_resolution import resolve_route

    route = resolve_route(app.routes, method, path)
    return DENIED_DETAIL if route is None else mcp_refusal_detail_for_route(route)


@pytest.mark.parametrize("method,path,template,allowed", HTTP_MATRIX)
@pytest.mark.asyncio
async def test_gate_verdict_through_the_middleware(
    async_client, method, path, template, allowed
):
    from main import _is_auth_exempt_request

    assert not _is_auth_exempt_request(method, path)

    credentials = MCPServiceCredentials(BACKEND_KEY, "unused-confirmation-key")
    claim_check = AsyncMock(
        side_effect=HTTPException(status_code=GATE_PASSED, detail="gate passed")
    )
    with (
        patch("main.get_auth_settings", return_value=SimpleNamespace(
            require_auth=True, setup_complete=True)),
        patch("main.get_settings", return_value=SimpleNamespace(mcp_api_key="")),
        patch("main.load_mcp_service_credentials", return_value=credentials),
        patch("main.verify_mcp_service_claim", claim_check),
    ):
        response = await async_client.request(
            method, path, headers={"Authorization": f"Bearer {BACKEND_KEY}"}
        )

    if allowed:
        assert response.status_code == GATE_PASSED, response.text
        claim_check.assert_awaited_once()
    else:
        assert response.status_code == 403, response.text
        if method != "HEAD":  # a HEAD response carries no body
            assert response.json()["detail"] == _denied_detail(method, path)
        claim_check.assert_not_awaited()


@pytest.fixture
def fresh_metrics():
    observability.reset_for_tests()
    observability.install_metrics()
    yield
    observability.reset_for_tests()


def _request_paths(body: str) -> set[str]:
    labels = set()
    for line in body.splitlines():
        if line.startswith("ecm_http_requests_total{"):
            labels.add(line.split('path="', 1)[1].split('"', 1)[0])
    return labels


@pytest.mark.asyncio
async def test_metric_label_keeps_the_include_prefix(async_client, fresh_metrics):
    """A route mounted with include_router(prefix=...) is labelled in full.

    fastapi 0.137+ puts the router-relative route in scope["route"], whose
    ``path`` lacks the include prefix; the canonical route and its deprecated
    alias would then collapse into one ``/rules/{rule_id}`` series.
    """
    await async_client.get("/api/channel-pipeline/rules/999999")
    await async_client.get("/api/auto-creation/rules/999999")
    await async_client.get("/api/channels/logos/123")

    labels = _request_paths((await async_client.get("/metrics")).text)

    assert "/api/channel-pipeline/rules/{rule_id}" in labels
    assert "/api/auto-creation/rules/{rule_id}" in labels
    assert "/api/channels/logos/{logo_id}" in labels
    assert "/rules/{rule_id}" not in labels

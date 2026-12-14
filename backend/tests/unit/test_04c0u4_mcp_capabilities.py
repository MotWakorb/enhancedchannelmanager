"""04c0u.4: the static MCP key is a limited service principal."""

import pytest
from fastapi import HTTPException

from auth.mcp_capabilities import MCP_ALLOWED_ROUTES, is_mcp_route_allowed
from route_resolution import iter_api_routes


# Which routes the MCP server calls, and that each has a verdict, is checked
# against the MCP server's source in tests/unit/test_mcp_sidecar_allow_list.py.


def test_every_allowed_capability_matches_an_actual_registered_fastapi_route():
    """Aliases in the service contract must not silently fail closed at runtime."""
    from main import app

    registered = {
        (method, route.path)
        for route in iter_api_routes(app.routes)
        for method in route.methods
    }
    assert MCP_ALLOWED_ROUTES <= registered, sorted(MCP_ALLOWED_ROUTES - registered)


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/api/cloud-targets"),
        ("PATCH", "/api/cloud-targets/{target_id}"),
        ("DELETE", "/api/cloud-targets/{target_id}"),
        ("POST", "/api/sync-targets"),
        ("PUT", "/api/sync-targets/{target_id}"),
        ("DELETE", "/api/sync-targets/{target_id}"),
        ("POST", "/api/epg/sources"),
        ("PATCH", "/api/epg/sources/{source_id}"),
        ("DELETE", "/api/epg/sources/{source_id}"),
        ("POST", "/api/m3u/accounts"),
        ("PATCH", "/api/m3u/accounts/{account_id}"),
        ("DELETE", "/api/m3u/accounts/{account_id}"),
        ("POST", "/api/backup/restore-saved"),
        ("POST", "/api/backup/restore-dbas-saved"),
        ("GET", "/api/profile-conflict-reviews"),
        ("POST", "/api/profile-conflict-reviews/{review_id}/accept"),
    ],
)
def test_credential_identity_and_outbound_mutations_are_human_only(method, path):
    assert not is_mcp_route_allowed(method, path)


def test_unknown_backend_route_is_denied_by_default():
    assert not is_mcp_route_allowed("GET", "/api/future-admin-surface")


def test_normal_channel_automation_remains_allowed():
    assert is_mcp_route_allowed("GET", "/api/channels")
    assert is_mcp_route_allowed("PATCH", "/api/channels/{channel_id}")
    assert is_mcp_route_allowed("POST", "/api/settings")


@pytest.mark.asyncio
async def test_mcp_cannot_run_dbas_backup_directly():
    from routers.tasks import TaskRunRequest, run_task

    with pytest.raises(HTTPException) as exc:
        await run_task(
            "dbas_backup",
            TaskRunRequest(parameters={"include_credentials": False}),
            is_admin=True,
            caller_is_mcp=True,
        )
    assert exc.value.status_code == 403
    assert "MCP service principal" in exc.value.detail

"""The cloud-target write tools explain ECM's refusal (bead vphun).

``POST``, ``PATCH`` and ``DELETE /api/cloud-targets[/{id}]`` are on the
backend's ``MCP_REFUSED_TOOL_ROUTES`` (bead 04c0u.4): the MCP key always gets
403. The tools' docstrings, the MCP tool grid and docs/api.md said they
worked. They now read the refusal by its HTTP status (the shared
``tools._mcp_refusal.is_mcp_refusal``, as the sync-target and M3U account
tools do), name the target, say nothing was changed and point to the Cloud
Storage Targets card. Other failures keep the plain error.
"""
from unittest.mock import AsyncMock, patch

import httpx
import pytest

SECRET = "cloud-secret-key-value"
HUMAN_PATH = "Settings > Backup & Restore > Cloud Storage Targets"


def _cloud_mcp():
    from mcp.server.fastmcp import FastMCP
    from tools.cloud_targets import register

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def _http_failure(method: str, path: str, status: int, detail: str):
    """The error ``ECMClient`` raises: a RuntimeError chained to the httpx error."""
    from ecm_client import _http_error

    request = httpx.Request(method, f"http://ecm.test{path}")
    response = httpx.Response(status, json={"detail": detail}, request=request)
    cause = httpx.HTTPStatusError(str(status), request=request, response=response)
    error = _http_error(method, path, cause)
    error.__cause__ = cause
    return error


async def _call(tool, args, client):
    with patch("tools.cloud_targets.get_ecm_client", return_value=client):
        result = await _cloud_mcp().call_tool(tool, args)
    return result[0][0].text


def _assert_explains(text, label):
    assert label in text
    assert "Nothing was changed" in text
    assert HUMAN_PATH in text
    assert SECRET not in text


def _lists_then_fails(method, path, status=403, *, targets=None):
    """A client whose list read succeeds and whose write fails with ``status``."""
    client = AsyncMock()
    failure = _http_failure(method, path, status, "some other wording")
    listed = [{"id": 5, "name": "Offsite S3", "provider_type": "s3"}] if targets is None else targets

    async def call_endpoint(contract, **kwargs):
        if contract.method == "GET":
            return listed
        raise failure

    client.call_endpoint.side_effect = call_endpoint
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [
    "The MCP service principal is not authorized for this operation; "
    "a human operator admin is required",
    "some other wording",
])
async def test_create_refusal_names_the_target(detail):
    client = AsyncMock()
    client.call_endpoint.side_effect = _http_failure("POST", "/api/cloud-targets", 403, detail)

    text = await _call("create_cloud_target", {
        "name": "Offsite S3", "provider_type": "s3",
        "credentials": {"access_key_id": "k", "secret_access_key": SECRET},
    }, client)

    assert text.startswith("ECM refused to add cloud target 'Offsite S3'")
    _assert_explains(text, "'Offsite S3'")


@pytest.mark.asyncio
async def test_update_refusal_names_the_target_it_reads_back():
    client = _lists_then_fails("PATCH", "/api/cloud-targets/5")

    text = await _call("update_cloud_target", {
        "target_id": 5, "credentials": {"secret_access_key": SECRET},
    }, client)

    assert text.startswith("ECM refused to change cloud target 'Offsite S3'")
    _assert_explains(text, "'Offsite S3'")
    assert "target 5" not in text


@pytest.mark.asyncio
async def test_update_refusal_falls_back_to_the_id_when_the_name_is_unreadable():
    client = _lists_then_fails("PATCH", "/api/cloud-targets/5", targets=[])

    text = await _call("update_cloud_target", {"target_id": 5, "enabled": False}, client)

    _assert_explains(text, "cloud target 5")


@pytest.mark.asyncio
async def test_confirmed_delete_refusal_names_the_target():
    client = _lists_then_fails("DELETE", "/api/cloud-targets/5")

    text = await _call("delete_cloud_target", {"target_id": 5, "confirm": True}, client)

    assert text.startswith("ECM refused to delete cloud target 'Offsite S3'")
    _assert_explains(text, "'Offsite S3'")


@pytest.mark.asyncio
async def test_delete_preview_names_the_target_and_says_the_delete_will_be_refused():
    client = _lists_then_fails("DELETE", "/api/cloud-targets/5")

    text = await _call("delete_cloud_target", {"target_id": 5}, client)

    assert "'Offsite S3'" in text
    assert "refuses this delete to the MCP key" in text
    assert HUMAN_PATH in text
    assert client.call_endpoint.await_count == 1  # the list read only


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args, method, path", [
    ("create_cloud_target",
     {"name": "Offsite S3", "provider_type": "s3", "credentials": {"k": "v"}},
     "POST", "/api/cloud-targets"),
    ("update_cloud_target", {"target_id": 5, "enabled": False},
     "PATCH", "/api/cloud-targets/5"),
    ("delete_cloud_target", {"target_id": 5, "confirm": True},
     "DELETE", "/api/cloud-targets/5"),
])
async def test_other_failures_keep_the_plain_error(tool, args, method, path):
    client = _lists_then_fails(method, path, status=422)

    text = await _call(tool, args, client)

    assert text.startswith("Error ")
    assert "ECM refused" not in text


def test_the_docstrings_say_the_writes_are_refused():
    from tools import cloud_targets

    assert "REFUSED TO THE MCP KEY" in cloud_targets.__doc__
    assert "continue to work over MCP" not in cloud_targets.__doc__

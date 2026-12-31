"""bead enhancedchannelmanager-h7xxj.1: the M3U account delete confirmation
says how many auto-created channels the delete removes.

THE CHANGE
----------

Deleting an M3U account on Dispatcharr 0.35 also deletes every channel
Dispatcharr auto-created from it; channels made by hand survive. ECM also
deletes the account's channel groups that no other M3U account uses. The
read-only ``GET /api/m3u/accounts/{id}/delete-preview`` gives the delete
dialog and the MCP delete preview what they need to say so:

* ``auto_created_channels.status`` ``counted`` with the count from
  Dispatcharr's ``auto-created-channels-count`` endpoint (0.35+);
* ``unsupported`` with a reason on older Dispatcharr (no such endpoint);
* ``unavailable`` with a reason when the count could not be read. The count
  is then ``null``, never 0, and the delete itself stays allowed.

Dispatcharr responses come from the shapes recorded on a throwaway 0.35.1
(``fixtures/dispatcharr_v019_shapes_recorded.json``).
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from auth.mcp_capabilities import MCP_ALLOWED_ROUTES, MCP_REFUSED_TOOL_ROUTES
from auth.mcp_service import (
    MCP_CLAIM_HEADER,
    ensure_mcp_service_credentials,
    issue_test_claim,
)
from auth.settings import AuthSettings


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
RECORDED = json.loads(FIXTURE.read_text())["shapes"]["m3u_auto_created_channels_count"]["exchanges"]
COUNT_BODY = RECORDED["auto_created_channels_count"]["body"]

ACCOUNT_ID = 2
PATH = f"/api/m3u/accounts/{ACCOUNT_ID}/delete-preview"
ROUTE = ("GET", "/api/m3u/accounts/{account_id}/delete-preview")
ACCOUNT = {"id": ACCOUNT_ID, "name": "Synthetic Provider A", "channel_groups": []}
PUBLIC_KEY = "synthetic-inbound-client-key-h7xxj1-preview"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}


def _status_error(status, body='{"detail": "x"}'):
    request = httpx.Request("GET", f"http://disp/api/m3u/accounts/{ACCOUNT_ID}/auto-created-channels-count/")
    response = httpx.Response(status, request=request, text=body)
    return httpx.HTTPStatusError(f"{status} error", request=request, response=response)


def _dispatcharr(version="0.35.1", count=COUNT_BODY, count_error=None, version_error=None, account=ACCOUNT):
    client = MagicMock()
    if version_error is not None:
        client.get_version = AsyncMock(side_effect=version_error)
    else:
        client.get_version = AsyncMock(return_value={"version": version, "timestamp": None})
    if isinstance(account, Exception):
        client.get_m3u_account = AsyncMock(side_effect=account)
    else:
        client.get_m3u_account = AsyncMock(return_value=account)
    if count_error is not None:
        client.get_m3u_auto_created_channels_count = AsyncMock(side_effect=count_error)
    else:
        client.get_m3u_auto_created_channels_count = AsyncMock(return_value=count)
    client.delete_m3u_account = AsyncMock()
    client.delete_channel_group = AsyncMock()
    return client


async def _get(async_client, client):
    with patch("routers.m3u.get_client", return_value=client):
        return await async_client.get(PATH)


@pytest.mark.asyncio
class TestPreview:

    async def test_counted_on_035(self, async_client):
        client = _dispatcharr()
        response = await _get(async_client, client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["account_id"] == ACCOUNT_ID
        assert body["account_name"] == "Synthetic Provider A"
        assert body["deletes_orphaned_groups"] is True
        channels = body["auto_created_channels"]
        assert channels["status"] == "counted"
        assert channels["count"] == COUNT_BODY["count"]
        assert channels["sample_names"] == COUNT_BODY["sample_names"]
        assert channels["reason"] is None
        client.get_m3u_auto_created_channels_count.assert_awaited_once_with(ACCOUNT_ID)

    async def test_a_count_of_zero_is_reported_as_zero(self, async_client):
        client = _dispatcharr(count={"count": 0, "sample_names": []})
        body = (await _get(async_client, client)).json()
        assert body["auto_created_channels"]["status"] == "counted"
        assert body["auto_created_channels"]["count"] == 0

    @pytest.mark.parametrize("version", ["0.28.2", "0.34.9"])
    async def test_unsupported_before_035_with_reason(self, async_client, version):
        client = _dispatcharr(version=version)
        response = await _get(async_client, client)
        assert response.status_code == 200, response.text
        channels = response.json()["auto_created_channels"]
        assert channels["status"] == "unsupported"
        assert channels["count"] is None
        assert "0.35" in channels["reason"] and version in channels["reason"]
        client.get_m3u_auto_created_channels_count.assert_not_called()

    @pytest.mark.parametrize("error", [
        _status_error(403, '{"detail": "You do not have permission to perform this action."}'),
        _status_error(500, "boom"),
        httpx.ConnectError("refused"),
        RuntimeError("anything"),
    ])
    async def test_a_failed_count_is_unknown_never_zero(self, async_client, error):
        client = _dispatcharr(count_error=error)
        response = await _get(async_client, client)
        assert response.status_code == 200, response.text
        channels = response.json()["auto_created_channels"]
        assert channels["status"] == "unavailable"
        assert channels["count"] is None
        assert channels["reason"]
        assert "permission" not in channels["reason"]  # upstream body is not relayed

    @pytest.mark.parametrize("payload", [
        {}, {"count": None}, {"count": -1}, {"count": True}, {"count": "3"}, ["3"], None,
    ])
    async def test_a_malformed_count_is_unknown(self, async_client, payload):
        client = _dispatcharr(count=payload)
        channels = (await _get(async_client, client)).json()["auto_created_channels"]
        assert channels["status"] == "unavailable"
        assert channels["count"] is None

    async def test_malformed_sample_names_are_dropped_not_fatal(self, async_client):
        client = _dispatcharr(count={"count": 2, "sample_names": ["A", 7, None, "B"]})
        channels = (await _get(async_client, client)).json()["auto_created_channels"]
        assert channels["count"] == 2
        assert channels["sample_names"] == ["A", "B"]

    async def test_unknown_version_still_tries_the_count(self, async_client):
        client = _dispatcharr(version_error=RuntimeError("timeout"))
        channels = (await _get(async_client, client)).json()["auto_created_channels"]
        assert channels["status"] == "counted"
        assert channels["count"] == COUNT_BODY["count"]

    async def test_unknown_version_and_a_404_count_is_unavailable(self, async_client):
        client = _dispatcharr(version_error=RuntimeError("timeout"), count_error=_status_error(404))
        channels = (await _get(async_client, client)).json()["auto_created_channels"]
        assert channels["status"] == "unavailable"
        assert channels["count"] is None

    async def test_missing_account_is_404(self, async_client):
        client = _dispatcharr(account=_status_error(404, '{"detail": "No M3UAccount matches the given query."}'))
        response = await _get(async_client, client)
        assert response.status_code == 404, response.text
        client.get_m3u_auto_created_channels_count.assert_not_called()

    async def test_the_preview_changes_nothing(self, async_client):
        client = _dispatcharr()
        await _get(async_client, client)
        client.delete_m3u_account.assert_not_called()
        client.delete_channel_group.assert_not_called()


# ---------------------------------------------------------------------------
# MCP sidecar, in all three auth postures
# ---------------------------------------------------------------------------

@pytest.fixture
def sidecar(tmp_path):
    projection = tmp_path / "mcp-service.json"
    credentials = ensure_mcp_service_credentials(projection)
    state = {"settings": AuthSettings(**POSTURES["auth-enabled"])}
    runtime = SimpleNamespace(mcp_api_key=PUBLIC_KEY)

    def _current():
        return state["settings"]

    with (
        patch("main.get_auth_settings", side_effect=_current),
        patch("auth.dependencies.get_auth_settings", side_effect=_current),
        patch("main.get_settings", return_value=runtime),
        patch("auth.dependencies.get_settings", return_value=runtime),
        patch("main.MCP_SERVICE_FILE", projection),
        patch("auth.dependencies.MCP_SERVICE_FILE", projection),
    ):
        yield SimpleNamespace(
            credentials=credentials,
            set_posture=lambda name: state.__setitem__("settings", AuthSettings(**POSTURES[name])),
        )


def _sidecar_headers(credentials, method, path):
    return {
        "Authorization": f"Bearer {credentials.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(credentials, method, path, None),
    }


class TestTheMcpTable:

    def test_the_preview_is_allow_listed(self):
        assert ROUTE in MCP_ALLOWED_ROUTES

    def test_the_delete_stays_refused(self):
        assert ("DELETE", "/api/m3u/accounts/{account_id}") in MCP_REFUSED_TOOL_ROUTES
        assert ("DELETE", "/api/m3u/accounts/{account_id}") not in MCP_ALLOWED_ROUTES


@pytest.mark.asyncio
class TestTheSidecar:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_may_read_the_preview(self, async_client, sidecar, posture):
        sidecar.set_posture(posture)
        client = _dispatcharr()
        with patch("routers.m3u.get_client", return_value=client):
            response = await async_client.get(PATH, headers=_sidecar_headers(sidecar.credentials, "GET", PATH))
        assert response.status_code == 200, response.text
        assert response.json()["auto_created_channels"]["count"] == COUNT_BODY["count"]

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_may_still_not_delete(self, async_client, sidecar, posture):
        sidecar.set_posture(posture)
        client = _dispatcharr()
        path = f"/api/m3u/accounts/{ACCOUNT_ID}"
        with patch("routers.m3u.get_client", return_value=client):
            response = await async_client.delete(path, headers=_sidecar_headers(sidecar.credentials, "DELETE", path))
        assert response.status_code == 403, response.text
        client.delete_m3u_account.assert_not_called()

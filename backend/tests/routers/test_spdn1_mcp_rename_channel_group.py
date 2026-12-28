"""bead enhancedchannelmanager-spdn1 (decision bof04 (b)): MCP may rename a
channel group, and nothing else about it.

THE CHANGE
----------

``PATCH /api/channel-groups/{group_id}`` was off ``MCP_ALLOWED_ROUTES``, so
MCP could not rename a group at all, and bulk commit refused its
``renameChannelGroup`` operation (bead dfq2g derives that verdict from the
allow-list). The new ``rename_channel_group`` MCP tool calls the route, and the
route is allow-listed, so bulk ``renameChannelGroup`` is allowed with it.

THE RULE
--------

The route forwards its whole JSON body to Dispatcharr's channel group PATCH,
so it can change whatever Dispatcharr's serializer lets it change, not only the
name. The sidecar may send only the fields in
``auth.mcp_capabilities.MCP_CHANNEL_GROUP_UPDATE_FIELDS`` (``name``). A request
from it carrying any other field is refused whole with a 403 naming the fields,
before anything reaches Dispatcharr, in every auth posture. Human callers are
unaffected.

HOW THIS IS TESTED
------------------

Through the real ASGI app with the real auth middleware, a real projected
sidecar credential and a signed claim, and real JWTs for a real admin row. The
Dispatcharr client is replaced with a recorder, so a refusal is proved by the
recorder staying empty.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth.mcp_capabilities import (
    MCP_ALLOWED_ROUTES,
    MCP_CHANNEL_GROUP_UPDATE_FIELDS,
    mcp_bulk_commit_refused_operations,
)
from auth.mcp_service import (
    MCP_CLAIM_HEADER,
    ensure_mcp_service_credentials,
    issue_test_claim,
)
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import User


PUBLIC_KEY = "synthetic-inbound-client-key-spdn1-group"
PATH = "/api/channel-groups/31"
ROUTE = ("PATCH", "/api/channel-groups/{group_id}")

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


@pytest.fixture
def dispatcharr():
    """Record every channel group update sent to Dispatcharr."""
    client = MagicMock()
    client.update_channel_group = AsyncMock(
        side_effect=lambda group_id, data: {"id": group_id, **data}
    )
    with patch("routers.channel_groups.get_client", return_value=client):
        yield client


async def _patch_as_sidecar(async_client, credentials, body):
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return await async_client.patch(
        PATH,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credentials.backend_key}",
            MCP_CLAIM_HEADER: issue_test_claim(credentials, "PATCH", PATH, body),
        },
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


class TestTheTable:

    def test_the_rename_route_is_allow_listed(self):
        assert ROUTE in MCP_ALLOWED_ROUTES

    def test_mcp_may_send_only_the_name(self):
        assert set(MCP_CHANNEL_GROUP_UPDATE_FIELDS) == {"name"}

    def test_bulk_rename_follows_the_route(self):
        assert mcp_bulk_commit_refused_operations(["renameChannelGroup"]) == []


@pytest.mark.asyncio
class TestTheSidecarMayRenameAGroup:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_a_rename_reaches_dispatcharr(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _patch_as_sidecar(async_client, sidecar.credentials, {"name": "Sports"})
        assert response.status_code == 200, response.text
        dispatcharr.update_channel_group.assert_awaited_once_with(31, {"name": "Sports"})
        assert response.json() == {"id": 31, "name": "Sports"}

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_another_field_is_refused(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _patch_as_sidecar(
            async_client, sidecar.credentials, {"name": "Sports", "m3u_accounts": [], "is_custom": True},
        )
        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        assert "MCP service principal" in detail
        assert "is_custom" in detail and "m3u_accounts" in detail
        assert "name," not in detail
        dispatcharr.update_channel_group.assert_not_called()

    async def test_another_field_alone_is_refused(self, async_client, sidecar, dispatcharr):
        response = await _patch_as_sidecar(async_client, sidecar.credentials, {"channel_count": 0})
        assert response.status_code == 403, response.text
        assert "channel_count" in response.json()["detail"]
        dispatcharr.update_channel_group.assert_not_called()


@pytest.mark.asyncio
class TestHumanCallersAreUnaffected:

    async def test_admin_may_send_any_field(self, async_client, test_session, sidecar, dispatcharr):
        body = {"name": "Sports", "is_custom": True}
        response = await async_client.patch(
            PATH, json=body, headers={"Authorization": f"Bearer {_admin_token(test_session)}"},
        )
        assert response.status_code == 200, response.text
        dispatcharr.update_channel_group.assert_awaited_once_with(31, body)

    async def test_anonymous_caller_with_auth_disabled_may_send_any_field(
        self, async_client, sidecar, dispatcharr
    ):
        sidecar.set_posture("auth-disabled")
        body = {"name": "Sports", "is_custom": True}
        response = await async_client.patch(PATH, json=body)
        assert response.status_code == 200, response.text
        dispatcharr.update_channel_group.assert_awaited_once_with(31, body)

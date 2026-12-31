"""bead enhancedchannelmanager-2qhk4: create a channel profile empty or with
every channel (Dispatcharr ``start_empty``, 0.30.0+).

THE CHANGE
----------

``POST /api/channel-profiles`` takes a typed, optional ``start_empty``.
Omitted or ``false`` creates the profile exactly as before: Dispatcharr
enables every existing channel in it. ``true`` asks Dispatcharr for a profile
with no enabled channels. Dispatcharr before 0.30 ignores the field and would
enable every channel anyway, so ECM refuses ``true`` there with the reason
instead of sending a request that silently does the opposite (409, nothing
sent). ``GET /api/channel-profiles/create-options`` tells the UI whether the
choice is available and, when not, why.

MCP: the route is allow-listed for the new ``create_channel_profile`` tool.
The sidecar may send only ``name`` and ``start_empty``; any other field is
refused by name with 403 before Dispatcharr is called, in every auth posture
(``auth.mcp_capabilities.MCP_CHANNEL_PROFILE_CREATE_FIELDS``).

Dispatcharr responses come from the shapes recorded on a throwaway 0.35.1
(``fixtures/dispatcharr_v019_shapes_recorded.json``).
"""

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from auth.mcp_capabilities import (
    MCP_ALLOWED_ROUTES,
    MCP_CHANNEL_PROFILE_CREATE_FIELDS,
)
from auth.mcp_service import (
    MCP_CLAIM_HEADER,
    ensure_mcp_service_credentials,
    issue_test_claim,
)
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import User


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
RECORDED = json.loads(FIXTURE.read_text())["shapes"]["channel_profile_start_empty"]["exchanges"]
EMPTY = RECORDED["profile_create_start_empty_true"]["body"]
FULL = RECORDED["profile_create_start_empty_omitted"]["body"]

PATH = "/api/channel-profiles"
ROUTE = ("POST", "/api/channel-profiles")
PUBLIC_KEY = "synthetic-inbound-client-key-2qhk4-profile"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}


def _dispatcharr(version="0.35.1", version_error=None):
    client = MagicMock()
    if version_error is not None:
        client.get_version = AsyncMock(side_effect=version_error)
    else:
        client.get_version = AsyncMock(return_value={"version": version, "timestamp": None})

    async def _create(data):
        if data.get("start_empty") is True:
            return {**EMPTY, "name": data["name"]}
        return {**FULL, "name": data["name"]}

    client.create_channel_profile = AsyncMock(side_effect=_create)
    return client


@pytest.fixture
def dispatcharr():
    client = _dispatcharr()
    with patch("routers.profiles.get_client", return_value=client):
        yield client


@pytest.mark.asyncio
class TestCreate:

    async def test_omitted_is_todays_behaviour(self, async_client, dispatcharr):
        response = await async_client.post(PATH, json={"name": "Kids"})
        assert response.status_code == 200, response.text
        dispatcharr.create_channel_profile.assert_awaited_once_with({"name": "Kids"})
        dispatcharr.get_version.assert_not_called()
        assert response.json()["channels"] == FULL["channels"]

    async def test_false_is_todays_behaviour(self, async_client, dispatcharr):
        response = await async_client.post(PATH, json={"name": "Kids", "start_empty": False})
        assert response.status_code == 200, response.text
        # Omitting the field and sending false are the same on every
        # Dispatcharr, so false needs no version check and sends nothing new.
        dispatcharr.create_channel_profile.assert_awaited_once_with({"name": "Kids"})
        dispatcharr.get_version.assert_not_called()

    async def test_true_sends_start_empty_on_035(self, async_client, dispatcharr):
        response = await async_client.post(PATH, json={"name": "Kids", "start_empty": True})
        assert response.status_code == 200, response.text
        dispatcharr.create_channel_profile.assert_awaited_once_with({"name": "Kids", "start_empty": True})
        assert response.json()["channels"] == []

    @pytest.mark.parametrize("version", ["0.28.2", "0.29.0"])
    async def test_true_is_refused_before_030_and_nothing_is_sent(self, async_client, version):
        client = _dispatcharr(version=version)
        with patch("routers.profiles.get_client", return_value=client):
            response = await async_client.post(PATH, json={"name": "Kids", "start_empty": True})
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert "0.30" in detail and version in detail
        client.create_channel_profile.assert_not_called()

    async def test_true_is_refused_when_the_version_cannot_be_read(self, async_client):
        client = _dispatcharr(version_error=RuntimeError("timeout"))
        with patch("routers.profiles.get_client", return_value=client):
            response = await async_client.post(PATH, json={"name": "Kids", "start_empty": True})
        assert response.status_code == 409, response.text
        assert "could not read the Dispatcharr version" in response.json()["detail"]
        client.create_channel_profile.assert_not_called()

    @pytest.mark.parametrize("value", ["true", "yes", 1, None])
    async def test_start_empty_must_be_a_boolean(self, async_client, dispatcharr, value):
        response = await async_client.post(PATH, json={"name": "Kids", "start_empty": value})
        if value is None:
            # JSON null means "not given": today's behaviour.
            assert response.status_code == 200, response.text
            dispatcharr.create_channel_profile.assert_awaited_once_with({"name": "Kids"})
        else:
            assert response.status_code == 422, response.text
            dispatcharr.create_channel_profile.assert_not_called()

    async def test_a_name_is_required(self, async_client, dispatcharr):
        response = await async_client.post(PATH, json={"start_empty": True})
        assert response.status_code == 422, response.text
        dispatcharr.create_channel_profile.assert_not_called()

    async def test_openapi_declares_the_typed_field(self):
        from main import app

        schema = app.openapi()
        body = schema["paths"][PATH]["post"]["requestBody"]["content"]["application/json"]["schema"]
        ref = body["$ref"].rsplit("/", 1)[-1]
        props = schema["components"]["schemas"][ref]["properties"]
        assert "name" in props and "start_empty" in props


@pytest.mark.asyncio
class TestCreateOptions:

    async def test_supported_on_035(self, async_client, dispatcharr):
        response = await async_client.get("/api/channel-profiles/create-options")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["start_empty"]["supported"] is True
        assert body["start_empty"]["reason"] is None
        assert body["start_empty"]["dispatcharr_version"] == "0.35.1"

    async def test_unsupported_on_028_says_why(self, async_client):
        client = _dispatcharr(version="0.28.2")
        with patch("routers.profiles.get_client", return_value=client):
            response = await async_client.get("/api/channel-profiles/create-options")
        assert response.status_code == 200, response.text
        start_empty = response.json()["start_empty"]
        assert start_empty["supported"] is False
        assert "0.30" in start_empty["reason"] and "0.28.2" in start_empty["reason"]

    async def test_unknown_version_is_unsupported_with_reason(self, async_client):
        client = _dispatcharr(version_error=RuntimeError("timeout"))
        with patch("routers.profiles.get_client", return_value=client):
            response = await async_client.get("/api/channel-profiles/create-options")
        assert response.status_code == 200, response.text
        assert response.json()["start_empty"]["supported"] is False

    async def test_single_profile_read_still_works(self, async_client, dispatcharr):
        # The options route sits beside /{profile_id}; neither shadows the other.
        dispatcharr.get_channel_profile = AsyncMock(return_value=EMPTY)
        response = await async_client.get(f"/api/channel-profiles/{EMPTY['id']}")
        assert response.status_code == 200, response.text
        assert response.json() == EMPTY


# ---------------------------------------------------------------------------
# MCP sidecar, in all three auth postures (spdn1 pattern)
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


async def _post_as_sidecar(async_client, credentials, body):
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return await async_client.post(
        PATH,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credentials.backend_key}",
            MCP_CLAIM_HEADER: issue_test_claim(credentials, "POST", PATH, body),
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


class TestTheMcpTable:

    def test_the_create_route_is_allow_listed(self):
        assert ROUTE in MCP_ALLOWED_ROUTES

    def test_mcp_may_send_only_name_and_start_empty(self):
        assert set(MCP_CHANNEL_PROFILE_CREATE_FIELDS) == {"name", "start_empty"}


@pytest.mark.asyncio
class TestTheSidecar:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_may_create_an_empty_profile(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _post_as_sidecar(
            async_client, sidecar.credentials, {"name": "Kids", "start_empty": True},
        )
        assert response.status_code == 200, response.text
        dispatcharr.create_channel_profile.assert_awaited_once_with({"name": "Kids", "start_empty": True})
        assert response.json()["channels"] == []

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_may_create_a_full_profile(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _post_as_sidecar(async_client, sidecar.credentials, {"name": "Kids"})
        assert response.status_code == 200, response.text
        dispatcharr.create_channel_profile.assert_awaited_once_with({"name": "Kids"})

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_another_field_is_refused_by_name(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _post_as_sidecar(
            async_client, sidecar.credentials, {"name": "Kids", "channels": [1, 2], "id": 9},
        )
        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        assert "MCP service principal" in detail
        assert "channels" in detail and "id" in detail
        assert "start_empty" not in detail
        dispatcharr.create_channel_profile.assert_not_called()


@pytest.mark.asyncio
class TestHumanCallersAreUnaffected:

    async def test_admin_may_still_send_other_fields(self, async_client, test_session, sidecar, dispatcharr):
        body = {"name": "Kids", "channels": [1]}
        response = await async_client.post(
            PATH, json=body, headers={"Authorization": f"Bearer {_admin_token(test_session)}"},
        )
        assert response.status_code == 200, response.text
        dispatcharr.create_channel_profile.assert_awaited_once_with(body)

    async def test_anonymous_caller_with_auth_disabled(self, async_client, sidecar, dispatcharr):
        sidecar.set_posture("auth-disabled")
        response = await async_client.post(PATH, json={"name": "Kids", "start_empty": True})
        assert response.status_code == 200, response.text
        dispatcharr.create_channel_profile.assert_awaited_once_with({"name": "Kids", "start_empty": True})

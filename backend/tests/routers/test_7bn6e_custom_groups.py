"""bead enhancedchannelmanager-7bn6e: claim a channel group as custom, or release it.

THE ROUTES
----------

``POST /api/channel-groups/{group_id}/claim-custom`` and
``POST /api/channel-groups/{group_id}/release-custom`` drive Dispatcharr
0.33+'s ``POST /api/channels/groups/{id}/claim-custom/`` and
``/unclaim-custom/``. A custom group is one Dispatcharr's provider cleanup never
removes, so an M3U refresh keeps it even when it is empty.
``GET /api/channel-groups/capabilities`` says whether this Dispatcharr can.

THE RULES UNDER TEST
--------------------

* Admin-only. The MCP sidecar may call both routes in every auth posture.
* Neither route takes a body field; any field is refused by name (422), for
  every caller, before Dispatcharr is called.
* Dispatcharr before 0.33 has no such routes (0.28 answers 404, indistinguishable
  from a missing group), and a version ECM cannot read cannot promise them, so
  ECM refuses with the reason (409) and calls nothing.
* Dispatcharr refuses a release while channels remain, with a generic error
  that names no channel. ECM finds them itself and answers 409 naming the
  first few, with the total count.
* Each claim and release that lands is journaled (category ``channel``),
  attributed to MCP when the sidecar made it. A refusal writes no row.

The Dispatcharr shapes are the recorded 0.35.1 shapes in
``tests/fixtures/dispatcharr_v019_shapes_recorded.json``.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from auth.mcp_capabilities import MCP_ALLOWED_ROUTES
from auth.mcp_service import MCP_CLAIM_HEADER, ensure_mcp_service_credentials, issue_test_claim
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import JournalEntry, User

PUBLIC_KEY = "synthetic-inbound-client-key-7bn6e"
GROUP_ID = 6
CLAIM_PATH = f"/api/channel-groups/{GROUP_ID}/claim-custom"
RELEASE_PATH = f"/api/channel-groups/{GROUP_ID}/release-custom"
CLAIM_ROUTE = ("POST", "/api/channel-groups/{group_id}/claim-custom")
RELEASE_ROUTE = ("POST", "/api/channel-groups/{group_id}/release-custom")

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}


def _group(is_custom: bool, channel_count: int = 0) -> dict:
    """The recorded 0.35.1 group shape (group_claim_custom)."""
    return {
        "id": GROUP_ID,
        "name": "Synth Empty Group",
        "sort_order": None,
        "min_channel_number": None,
        "channel_count": channel_count,
        "is_custom": is_custom,
        "m3u_account_count": 0,
        "m3u_accounts": [],
    }


def _http_error(status_code: int, body: dict) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://dispatcharr.example.invalid/api/channels/groups/6/unclaim-custom/")
    response = httpx.Response(status_code, request=request, json=body)
    return httpx.HTTPStatusError("status", request=request, response=response)


class FakeDispatcharr:
    def __init__(self, version="0.35.1", members=0):
        self.version = version
        self.members = [
            {"id": 100 + i, "name": f"Synthetic Channel {i:02d}", "channel_group_id": GROUP_ID,
             "channel_number": 100 + i}
            for i in range(members)
        ]
        self.claim_error = None
        self.release_error = None
        self.client = MagicMock()
        self.client.get_version = AsyncMock(side_effect=self._version)
        self.client.get_channel_groups = AsyncMock(return_value=[_group(False)])
        self.client.claim_custom_channel_group = AsyncMock(side_effect=self._claim)
        self.client.unclaim_custom_channel_group = AsyncMock(side_effect=self._release)
        self.client.get_channels = AsyncMock(side_effect=self._channels)

    async def _version(self, **_kwargs):
        if self.version is None:
            raise httpx.ConnectError("unreachable")
        return {"version": self.version, "timestamp": None}

    async def _claim(self, group_id):
        if self.claim_error is not None:
            raise self.claim_error
        return _group(True)

    async def _release(self, group_id):
        if self.release_error is not None:
            raise self.release_error
        if self.members:
            raise _http_error(400, {"error": "Cannot unclaim group with associated channels"})
        return _group(False)

    async def _channels(self, page=1, page_size=500, **_kwargs):
        other = {"id": 999, "name": "Elsewhere", "channel_group_id": 1, "channel_number": 1}
        return {"count": len(self.members) + 1, "next": None, "results": [other, *self.members]}

    def upstream_calls(self):
        return (
            self.client.claim_custom_channel_group.await_count
            + self.client.unclaim_custom_channel_group.await_count
        )


@pytest.fixture
def dispatcharr():
    fake = FakeDispatcharr()
    with patch("routers.channel_groups.get_client", return_value=fake.client):
        yield fake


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


async def _post_as_sidecar(async_client, credentials, path, body):
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return await async_client.post(
        path,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credentials.backend_key}",
            MCP_CLAIM_HEADER: issue_test_claim(credentials, "POST", path, body),
        },
    )


def _token(test_session, *, admin: bool) -> str:
    user = User(username=f"user-{uuid.uuid4().hex[:8]}", is_admin=admin, is_active=True, auth_provider="local")
    test_session.add(user)
    test_session.commit()
    return create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)


def _journal_rows(test_session, action):
    test_session.expire_all()
    return (
        test_session.query(JournalEntry)
        .filter(JournalEntry.action_type == action)
        .order_by(JournalEntry.id)
        .all()
    )


def test_both_routes_are_allow_listed_for_mcp():
    assert CLAIM_ROUTE in MCP_ALLOWED_ROUTES
    assert RELEASE_ROUTE in MCP_ALLOWED_ROUTES


@pytest.mark.asyncio
class TestCapabilities:

    async def test_supported_on_035(self, async_client, dispatcharr):
        response = await async_client.get("/api/channel-groups/capabilities")
        assert response.status_code == 200, response.text
        custom = response.json()["custom_groups"]
        assert custom["supported"] is True
        assert custom["reason"] is None
        assert custom["min_dispatcharr_version"] == "0.33"

    async def test_unsupported_on_028_with_the_reason(self, async_client, dispatcharr):
        dispatcharr.version = "0.28.2"
        response = await async_client.get("/api/channel-groups/capabilities")
        custom = response.json()["custom_groups"]
        assert custom["supported"] is False
        assert "0.33" in custom["reason"] and "0.28.2" in custom["reason"]


@pytest.mark.asyncio
class TestClaim:

    async def test_claim_calls_dispatcharr_and_returns_the_group(self, async_client, dispatcharr):
        response = await async_client.post(CLAIM_PATH)
        assert response.status_code == 200, response.text
        assert response.json()["is_custom"] is True
        dispatcharr.client.claim_custom_channel_group.assert_awaited_once_with(GROUP_ID)

    async def test_a_claim_is_journaled(self, async_client, test_session, dispatcharr):
        await async_client.post(CLAIM_PATH)
        rows = _journal_rows(test_session, "group_claim_custom")
        assert len(rows) == 1
        row = rows[0]
        assert row.category == "channel"
        assert row.entity_id == GROUP_ID
        assert row.entity_name == "Synth Empty Group"
        assert json.loads(row.after_value) == {"is_custom": True}
        assert "Kept on M3U refresh" in row.description

    @pytest.mark.parametrize("version", ["0.28.2", "0.32.0", None])
    async def test_refused_with_the_reason_when_dispatcharr_cannot(self, async_client, test_session, dispatcharr, version):
        dispatcharr.version = version
        response = await async_client.post(CLAIM_PATH)
        assert response.status_code == 409, response.text
        assert "0.33" in response.json()["detail"]
        assert dispatcharr.upstream_calls() == 0
        assert _journal_rows(test_session, "group_claim_custom") == []

    @pytest.mark.parametrize("field", ["name", "is_custom", "m3u_accounts"])
    async def test_any_body_field_is_refused_by_name(self, async_client, dispatcharr, field):
        response = await async_client.post(CLAIM_PATH, json={field: True})
        assert response.status_code == 422, response.text
        assert field in response.json()["detail"]
        assert dispatcharr.upstream_calls() == 0

    async def test_an_unknown_group_is_404(self, async_client, test_session, dispatcharr):
        dispatcharr.claim_error = _http_error(404, {"detail": "No ChannelGroup matches the given query."})
        response = await async_client.post(CLAIM_PATH)
        assert response.status_code == 404, response.text
        assert _journal_rows(test_session, "group_claim_custom") == []


@pytest.mark.asyncio
class TestRelease:

    async def test_release_of_an_empty_group(self, async_client, test_session, dispatcharr):
        response = await async_client.post(RELEASE_PATH)
        assert response.status_code == 200, response.text
        assert response.json()["is_custom"] is False
        dispatcharr.client.unclaim_custom_channel_group.assert_awaited_once_with(GROUP_ID)
        rows = _journal_rows(test_session, "group_release_custom")
        assert len(rows) == 1
        assert json.loads(rows[0].before_value) == {"is_custom": True}
        assert json.loads(rows[0].after_value) == {"is_custom": False}

    async def test_a_refused_release_names_the_blocking_channels(self, async_client, test_session, dispatcharr):
        dispatcharr.members = FakeDispatcharr(members=2).members
        response = await async_client.post(RELEASE_PATH)
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["channel_count"] == 2
        assert detail["channels"] == [
            {"id": 100, "name": "Synthetic Channel 00", "channel_number": 100},
            {"id": 101, "name": "Synthetic Channel 01", "channel_number": 101},
        ]
        assert "Synthetic Channel 00" in detail["message"]
        assert "Synthetic Channel 01" in detail["message"]
        assert "Elsewhere" not in detail["message"]
        assert _journal_rows(test_session, "group_release_custom") == []

    async def test_the_named_channels_are_capped_with_the_total_count(self, async_client, dispatcharr):
        dispatcharr.members = FakeDispatcharr(members=14).members
        response = await async_client.post(RELEASE_PATH)
        detail = response.json()["detail"]
        assert detail["channel_count"] == 14
        assert len(detail["channels"]) == 10
        assert "and 4 more" in detail["message"]

    async def test_a_refusal_whose_channels_ecm_cannot_find_still_says_why(self, async_client, dispatcharr):
        dispatcharr.release_error = _http_error(400, {"error": "Cannot unclaim group with associated channels"})
        response = await async_client.post(RELEASE_PATH)
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["channel_count"] is None
        assert detail["channels"] == []
        assert "still has channels" in detail["message"]

    async def test_refused_with_the_reason_on_old_dispatcharr(self, async_client, dispatcharr):
        dispatcharr.version = "0.28.2"
        response = await async_client.post(RELEASE_PATH)
        assert response.status_code == 409
        assert dispatcharr.upstream_calls() == 0

    async def test_a_body_field_is_refused_by_name(self, async_client, dispatcharr):
        response = await async_client.post(RELEASE_PATH, json={"force": True})
        assert response.status_code == 422
        assert "force" in response.json()["detail"]
        assert dispatcharr.upstream_calls() == 0


@pytest.mark.asyncio
class TestAdminOnly:

    @pytest.mark.parametrize("path", [CLAIM_PATH, RELEASE_PATH])
    async def test_a_non_admin_is_refused(self, async_client, test_session, sidecar, dispatcharr, path):
        response = await async_client.post(
            path, headers={"Authorization": f"Bearer {_token(test_session, admin=False)}"},
        )
        assert response.status_code == 403, response.text
        assert "change channel groups" in response.json()["detail"]
        assert dispatcharr.upstream_calls() == 0

    async def test_an_admin_claim_is_attributed_to_the_ui(self, async_client, test_session, sidecar, dispatcharr):
        response = await async_client.post(
            CLAIM_PATH, headers={"Authorization": f"Bearer {_token(test_session, admin=True)}"},
        )
        assert response.status_code == 200, response.text
        assert _journal_rows(test_session, "group_claim_custom")[-1].mutation_source == "ui"


@pytest.mark.asyncio
class TestTheSidecar:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_claim_reaches_dispatcharr_and_is_attributed_to_mcp(
        self, async_client, test_session, sidecar, dispatcharr, posture
    ):
        sidecar.set_posture(posture)
        response = await _post_as_sidecar(async_client, sidecar.credentials, CLAIM_PATH, {})
        assert response.status_code == 200, response.text
        dispatcharr.client.claim_custom_channel_group.assert_awaited_once_with(GROUP_ID)
        assert _journal_rows(test_session, "group_claim_custom")[-1].mutation_source == "mcp_ai"

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_release_reaches_dispatcharr(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _post_as_sidecar(async_client, sidecar.credentials, RELEASE_PATH, {})
        assert response.status_code == 200, response.text
        dispatcharr.client.unclaim_custom_channel_group.assert_awaited_once_with(GROUP_ID)

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_a_field_is_refused_to_the_sidecar_by_name(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _post_as_sidecar(async_client, sidecar.credentials, CLAIM_PATH, {"name": "x"})
        assert response.status_code == 422, response.text
        assert "name" in response.json()["detail"]
        assert dispatcharr.upstream_calls() == 0

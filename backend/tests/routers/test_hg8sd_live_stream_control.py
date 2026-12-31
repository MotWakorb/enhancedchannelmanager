"""bead enhancedchannelmanager-hg8sd: switch a playing channel to its next
stream, or to a chosen stream assigned to it.

THE ROUTES
----------

``POST /api/stats/channels/{channel_id}/next-stream`` and
``POST /api/stats/channels/{channel_id}/switch-stream`` (body
``{"stream_id": <int>}``) drive Dispatcharr 0.35.1's
``POST /proxy/ts/next_stream/{uuid}`` and ``POST /proxy/ts/change_stream/{uuid}``.
``channel_id`` is the integer channel id every other ECM channel route and
MCP tool uses; ECM resolves the channel's proxy UUID and assigned streams from
Dispatcharr itself.

THE RULES UNDER TEST
--------------------

* Admin-only, like stopping a channel. The MCP sidecar may call both routes
  (PO decision 2026-12-28: full MCP access) in every auth posture.
* ECM switches only to a stream assigned to that channel. ``url`` is refused
  by name for every caller, because upstream ``change_stream`` plays any URL
  it is given (SSRF, and a way to hijack what viewers see). Every other field
  but ``stream_id`` is refused by name too. A refusal reaches no Dispatcharr
  switch route.
* The response carries a status and stream ids only. Dispatcharr's success
  bodies carry the stream URL (``url`` / ``new_url``), which can embed
  provider credentials; it never reaches ECM's response.
* The outcome is read back from the channel's live status: ``confirmed`` (200)
  when the active stream is the target, ``failed`` (502) when Dispatcharr's
  owner reported failure, ``unconfirmed`` (504) otherwise. No auto-retry: the
  switch route is called exactly once.
* Each attempt is journaled (category ``channel``, action ``stream_switch``),
  attributed to MCP when the sidecar made it.

HOW THIS IS TESTED
------------------

Through the real ASGI app with the real auth middleware. The Dispatcharr client
is a recorder with scripted answers; the shapes it returns are the recorded
0.35.1 shapes (``tests/fixtures/dispatcharr_v019_shapes_recorded.json``). The
live proof on a throwaway Dispatcharr 0.35.1 is in the bead notes.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from auth.mcp_capabilities import MCP_ALLOWED_ROUTES
from auth.mcp_service import (
    MCP_CLAIM_HEADER,
    ensure_mcp_service_credentials,
    issue_test_claim,
)
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import JournalEntry, User


PUBLIC_KEY = "synthetic-inbound-client-key-hg8sd"
CHANNEL_ID = 7
CHANNEL_UUID = "00000000-0000-4000-8000-0000000000a7"
NEXT_PATH = f"/api/stats/channels/{CHANNEL_ID}/next-stream"
SWITCH_PATH = f"/api/stats/channels/{CHANNEL_ID}/switch-stream"
NEXT_ROUTE = ("POST", "/api/stats/channels/{channel_id}/next-stream")
SWITCH_ROUTE = ("POST", "/api/stats/channels/{channel_id}/switch-stream")
SYNTHETIC_URL = "http://provider.example.invalid/live/example-user/fake-test-password/12.ts"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}


def _http_status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://dispatcharr.example.invalid/proxy/ts/status/x")
    response = httpx.Response(status_code, request=request, json={"error": "x"})
    return httpx.HTTPStatusError("status", request=request, response=response)


class FakeDispatcharr:
    """Recorder with scripted answers in the recorded 0.35.1 shapes."""

    def __init__(self, *, streams=(11, 12), active=11):
        self.channel = {
            "id": CHANNEL_ID,
            "uuid": CHANNEL_UUID,
            "name": "Synthetic One",
            "streams": list(streams),
        }
        # Successive active-stream readings; the last one repeats.
        self.readings = [active]
        self.next_answer = (200, {})
        self.change_answer = (200, {})
        self.switch_error = None
        self.client = MagicMock()
        self.client.get_channel = AsyncMock(side_effect=self._get_channel)
        self.client.get_channel_stats_detail = AsyncMock(side_effect=self._status)
        self.client.next_stream = AsyncMock(side_effect=self._next)
        self.client.change_stream = AsyncMock(side_effect=self._change)

    async def _get_channel(self, channel_id):
        if channel_id != CHANNEL_ID:
            raise _http_status_error(404)
        return dict(self.channel)

    async def _status(self, channel_uuid):
        assert channel_uuid == CHANNEL_UUID
        reading = self.readings[0] if len(self.readings) == 1 else self.readings.pop(0)
        if reading is None:
            raise _http_status_error(404)
        return {"channel_id": CHANNEL_UUID, "stream_id": reading, "url": SYNTHETIC_URL}

    async def _next(self, channel_uuid):
        assert channel_uuid == CHANNEL_UUID
        if self.switch_error is not None:
            raise self.switch_error
        return self.next_answer

    async def _change(self, channel_uuid, stream_id):
        assert channel_uuid == CHANNEL_UUID
        if self.switch_error is not None:
            raise self.switch_error
        return self.change_answer

    def switch_calls(self):
        return self.client.next_stream.await_count + self.client.change_stream.await_count


@pytest.fixture
def dispatcharr():
    fake = FakeDispatcharr()
    with (
        patch("routers.stats.get_client", return_value=fake.client),
        patch("stream_control.READBACK_INTERVAL_SECONDS", 0),
    ):
        yield fake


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
    user = User(
        username=f"user-{uuid.uuid4().hex[:8]}",
        is_admin=admin,
        is_active=True,
        auth_provider="local",
    )
    test_session.add(user)
    test_session.commit()
    return create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)


def _change_success(stream_id=12):
    return (200, {
        "message": "Stream changed successfully",
        "channel": CHANNEL_UUID,
        "url": SYNTHETIC_URL,
        "owner": True,
        "worker_id": "worker-example",
        "stream_id": stream_id,
    })


def _next_success(previous=11, new=12):
    return (200, {
        "message": "Stream switched to next available",
        "channel": CHANNEL_UUID,
        "previous_stream_id": previous,
        "new_stream_id": new,
        "new_url": SYNTHETIC_URL,
        "owner": True,
        "worker_id": "worker-example",
    })


def _journal_rows(test_session):
    test_session.expire_all()
    return (
        test_session.query(JournalEntry)
        .filter(JournalEntry.action_type == "stream_switch")
        .order_by(JournalEntry.id)
        .all()
    )


# ---------------------------------------------------------------------------
# The allow-list
# ---------------------------------------------------------------------------


class TestTheAllowList:

    def test_both_routes_are_allow_listed_for_mcp(self):
        assert NEXT_ROUTE in MCP_ALLOWED_ROUTES
        assert SWITCH_ROUTE in MCP_ALLOWED_ROUTES


# ---------------------------------------------------------------------------
# switch-stream
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestSwitchToAStream:

    async def test_confirmed_when_the_active_stream_reads_back_as_the_target(
        self, async_client, dispatcharr
    ):
        dispatcharr.change_answer = _change_success(12)
        dispatcharr.readings = [11, 12]
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 200, response.text
        assert response.json() == {
            "status": "confirmed",
            "channel_id": CHANNEL_ID,
            "stream_id": 12,
            "previous_stream_id": 11,
            "active_stream_id": 12,
            "message": "Switched to stream 12.",
        }
        dispatcharr.client.change_stream.assert_awaited_once_with(CHANNEL_UUID, 12)

    async def test_the_stream_url_never_reaches_the_response(self, async_client, dispatcharr):
        dispatcharr.change_answer = _change_success(12)
        dispatcharr.readings = [11, 12]
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 200
        assert "example.invalid" not in response.text
        assert "fake-test-password" not in response.text
        assert "url" not in response.json()

    @pytest.mark.parametrize("field", ["url", "user_agent", "m3u_profile_id"])
    async def test_any_field_but_stream_id_is_refused_by_name(
        self, async_client, dispatcharr, field
    ):
        response = await async_client.post(
            SWITCH_PATH, json={"stream_id": 12, field: SYNTHETIC_URL}
        )
        assert response.status_code == 422, response.text
        assert field in response.json()["detail"]
        assert dispatcharr.switch_calls() == 0

    async def test_url_alone_is_refused_by_name(self, async_client, dispatcharr):
        response = await async_client.post(SWITCH_PATH, json={"url": SYNTHETIC_URL})
        assert response.status_code == 422, response.text
        assert "url" in response.json()["detail"]
        assert dispatcharr.switch_calls() == 0

    async def test_a_stream_not_assigned_to_the_channel_is_refused(
        self, async_client, dispatcharr
    ):
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 99})
        assert response.status_code == 422, response.text
        assert "not assigned" in response.json()["detail"]
        assert dispatcharr.switch_calls() == 0

    @pytest.mark.parametrize("body", [{}, {"stream_id": "12"}, {"stream_id": True}, {"stream_id": None}, []])
    async def test_a_missing_or_non_integer_stream_id_is_refused(
        self, async_client, dispatcharr, body
    ):
        response = await async_client.post(SWITCH_PATH, json=body)
        assert response.status_code == 422, response.text
        assert dispatcharr.switch_calls() == 0

    async def test_a_channel_that_is_not_playing_is_refused(self, async_client, dispatcharr):
        dispatcharr.readings = [None]
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 409, response.text
        assert "not playing" in response.json()["detail"]
        assert dispatcharr.switch_calls() == 0

    async def test_the_stream_already_playing_is_refused(self, async_client, dispatcharr):
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 11})
        assert response.status_code == 409, response.text
        assert "already" in response.json()["detail"]
        assert dispatcharr.switch_calls() == 0

    async def test_an_unknown_channel_is_404(self, async_client, dispatcharr):
        response = await async_client.post(
            "/api/stats/channels/8/switch-stream", json={"stream_id": 12}
        )
        assert response.status_code == 404, response.text
        assert dispatcharr.switch_calls() == 0


@pytest.mark.asyncio
class TestTheOutcomeIsReadBack:

    async def test_owner_reported_failure_is_failed_502_and_not_retried(
        self, async_client, dispatcharr
    ):
        dispatcharr.change_answer = (502, {
            "error": "Owner worker failed to switch stream", "channel": CHANNEL_UUID,
            "url": SYNTHETIC_URL, "owner": False, "worker_id": "w", "stream_id": 12,
        })
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 502, response.text
        detail = response.json()["detail"]
        assert detail["status"] == "failed"
        assert detail["stream_id"] == 12
        assert detail["active_stream_id"] == 11
        assert "example.invalid" not in response.text
        assert dispatcharr.client.change_stream.await_count == 1

    async def test_owner_never_answered_is_unconfirmed_504_and_not_retried(
        self, async_client, dispatcharr
    ):
        dispatcharr.change_answer = (504, {"error": "timeout", "url": SYNTHETIC_URL, "stream_id": 12})
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 504, response.text
        assert response.json()["detail"]["status"] == "unconfirmed"
        assert "example.invalid" not in response.text
        assert dispatcharr.client.change_stream.await_count == 1

    async def test_a_504_whose_read_back_shows_the_target_is_confirmed(
        self, async_client, dispatcharr
    ):
        dispatcharr.change_answer = (504, {"error": "timeout", "stream_id": 12})
        dispatcharr.readings = [11, 12]
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "confirmed"

    async def test_a_200_whose_read_back_never_shows_the_target_is_unconfirmed(
        self, async_client, dispatcharr
    ):
        dispatcharr.change_answer = _change_success(12)
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 504, response.text
        detail = response.json()["detail"]
        assert detail["status"] == "unconfirmed"
        assert detail["active_stream_id"] == 11

    async def test_a_transport_timeout_is_read_back_not_a_blanket_500(
        self, async_client, dispatcharr
    ):
        dispatcharr.switch_error = httpx.ReadTimeout("timed out")
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 504, response.text
        assert response.json()["detail"]["status"] == "unconfirmed"
        assert dispatcharr.client.change_stream.await_count == 1

    async def test_a_transport_timeout_that_did_switch_is_confirmed(
        self, async_client, dispatcharr
    ):
        dispatcharr.switch_error = httpx.ReadTimeout("timed out")
        dispatcharr.readings = [11, 12]
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "confirmed"

    async def test_upstream_refusal_of_ecms_credentials_is_failed_502(
        self, async_client, dispatcharr
    ):
        dispatcharr.change_answer = (403, {"detail": "You do not have permission"})
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 502, response.text
        detail = response.json()["detail"]
        assert detail["status"] == "failed"
        assert "administrator" in detail["message"]

    async def test_an_upstream_404_is_a_409_with_a_safe_message(self, async_client, dispatcharr):
        dispatcharr.change_answer = (404, {
            "error": "No profiles available with connection capacity", "stream_id": 12,
        })
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["status"] == "failed"
        assert "No profiles available with connection capacity" in detail["message"]

    async def test_an_unrecognised_upstream_error_text_is_not_echoed(
        self, async_client, dispatcharr
    ):
        dispatcharr.change_answer = (404, {"error": f"boom {SYNTHETIC_URL}", "stream_id": 12})
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 409, response.text
        assert "example.invalid" not in response.text


# ---------------------------------------------------------------------------
# next-stream
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestNextStream:

    async def test_confirmed_next_stream(self, async_client, dispatcharr):
        dispatcharr.next_answer = _next_success(11, 12)
        dispatcharr.readings = [11, 12]
        response = await async_client.post(NEXT_PATH)
        assert response.status_code == 200, response.text
        assert response.json() == {
            "status": "confirmed",
            "channel_id": CHANNEL_ID,
            "stream_id": 12,
            "previous_stream_id": 11,
            "active_stream_id": 12,
            "message": "Switched to stream 12.",
        }
        dispatcharr.client.next_stream.assert_awaited_once_with(CHANNEL_UUID)
        assert "example.invalid" not in response.text

    async def test_a_channel_with_one_stream_is_refused(self, async_client, dispatcharr):
        dispatcharr.channel["streams"] = [11]
        response = await async_client.post(NEXT_PATH)
        assert response.status_code == 409, response.text
        assert "only one stream" in response.json()["detail"]
        assert dispatcharr.switch_calls() == 0

    async def test_a_channel_that_is_not_playing_is_refused(self, async_client, dispatcharr):
        dispatcharr.readings = [None]
        response = await async_client.post(NEXT_PATH)
        assert response.status_code == 409, response.text
        assert dispatcharr.switch_calls() == 0

    async def test_a_body_is_refused_by_name(self, async_client, dispatcharr):
        response = await async_client.post(NEXT_PATH, json={"url": SYNTHETIC_URL})
        assert response.status_code == 422, response.text
        assert "url" in response.json()["detail"]
        assert dispatcharr.switch_calls() == 0

    async def test_failed_next_is_502_with_the_target_from_upstream(
        self, async_client, dispatcharr
    ):
        dispatcharr.next_answer = (502, {
            "error": "Owner worker failed to switch stream", "current_stream_id": 11,
            "next_stream_id": 12, "owner": False, "worker_id": "w",
        })
        response = await async_client.post(NEXT_PATH)
        assert response.status_code == 502, response.text
        detail = response.json()["detail"]
        assert detail["status"] == "failed"
        assert detail["stream_id"] == 12
        assert dispatcharr.client.next_stream.await_count == 1

    async def test_unconfirmed_next_without_an_upstream_target_is_504(
        self, async_client, dispatcharr
    ):
        dispatcharr.switch_error = httpx.ReadTimeout("timed out")
        response = await async_client.post(NEXT_PATH)
        assert response.status_code == 504, response.text
        detail = response.json()["detail"]
        assert detail["status"] == "unconfirmed"
        assert detail["stream_id"] is None

    async def test_a_timeout_after_which_another_assigned_stream_plays_is_confirmed(
        self, async_client, dispatcharr
    ):
        dispatcharr.switch_error = httpx.ReadTimeout("timed out")
        dispatcharr.readings = [11, 12]
        response = await async_client.post(NEXT_PATH)
        assert response.status_code == 200, response.text
        assert response.json()["stream_id"] == 12


# ---------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestJournal:

    async def test_a_confirmed_switch_is_journaled(self, async_client, test_session, dispatcharr):
        dispatcharr.change_answer = _change_success(12)
        dispatcharr.readings = [11, 12]
        response = await async_client.post(SWITCH_PATH, json={"stream_id": 12})
        assert response.status_code == 200
        rows = _journal_rows(test_session)
        assert len(rows) == 1
        row = rows[0]
        assert row.category == "channel"
        assert row.entity_id == CHANNEL_ID
        assert row.entity_name == "Synthetic One"
        assert json.loads(row.before_value) == {"stream_id": 11}
        assert json.loads(row.after_value) == {
            "stream_id": 12, "active_stream_id": 12, "result": "confirmed", "mode": "switch",
        }
        assert "example.invalid" not in (row.description or "")

    async def test_a_failed_switch_is_journaled_as_failed(
        self, async_client, test_session, dispatcharr
    ):
        dispatcharr.next_answer = (502, {"error": "x", "current_stream_id": 11, "next_stream_id": 12})
        response = await async_client.post(NEXT_PATH)
        assert response.status_code == 502
        rows = _journal_rows(test_session)
        assert len(rows) == 1
        assert json.loads(rows[0].after_value)["result"] == "failed"
        assert json.loads(rows[0].after_value)["mode"] == "next"

    async def test_a_refused_request_is_not_journaled(self, async_client, test_session, dispatcharr):
        await async_client.post(SWITCH_PATH, json={"stream_id": 99})
        assert _journal_rows(test_session) == []


# ---------------------------------------------------------------------------
# Auth: admin-only, and MCP in every posture
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAdminOnly:

    @pytest.mark.parametrize("path,body", [(NEXT_PATH, None), (SWITCH_PATH, {"stream_id": 12})])
    async def test_a_non_admin_is_refused_by_name(
        self, async_client, test_session, sidecar, dispatcharr, path, body
    ):
        response = await async_client.post(
            path, json=body,
            headers={"Authorization": f"Bearer {_token(test_session, admin=False)}"},
        )
        assert response.status_code == 403, response.text
        assert "switch a playing channel's stream" in response.json()["detail"]
        assert dispatcharr.switch_calls() == 0

    async def test_an_admin_may_switch(self, async_client, test_session, sidecar, dispatcharr):
        dispatcharr.change_answer = _change_success(12)
        dispatcharr.readings = [11, 12]
        response = await async_client.post(
            SWITCH_PATH, json={"stream_id": 12},
            headers={"Authorization": f"Bearer {_token(test_session, admin=True)}"},
        )
        assert response.status_code == 200, response.text
        rows = _journal_rows(test_session)
        assert rows[-1].mutation_source == "ui"


@pytest.mark.asyncio
class TestTheSidecarMaySwitch:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_switch_reaches_dispatcharr_and_is_attributed_to_mcp(
        self, async_client, test_session, sidecar, dispatcharr, posture
    ):
        sidecar.set_posture(posture)
        dispatcharr.change_answer = _change_success(12)
        dispatcharr.readings = [11, 12]
        response = await _post_as_sidecar(
            async_client, sidecar.credentials, SWITCH_PATH, {"stream_id": 12}
        )
        assert response.status_code == 200, response.text
        dispatcharr.client.change_stream.assert_awaited_once_with(CHANNEL_UUID, 12)
        rows = _journal_rows(test_session)
        assert rows[-1].mutation_source == "mcp_ai"

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_next_reaches_dispatcharr(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        dispatcharr.next_answer = _next_success(11, 12)
        dispatcharr.readings = [11, 12]
        response = await _post_as_sidecar(async_client, sidecar.credentials, NEXT_PATH, {})
        assert response.status_code == 200, response.text
        dispatcharr.client.next_stream.assert_awaited_once_with(CHANNEL_UUID)

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_url_is_refused_to_the_sidecar_by_name(
        self, async_client, sidecar, dispatcharr, posture
    ):
        sidecar.set_posture(posture)
        response = await _post_as_sidecar(
            async_client, sidecar.credentials, SWITCH_PATH, {"stream_id": 12, "url": SYNTHETIC_URL}
        )
        assert response.status_code == 422, response.text
        assert "url" in response.json()["detail"]
        assert dispatcharr.switch_calls() == 0

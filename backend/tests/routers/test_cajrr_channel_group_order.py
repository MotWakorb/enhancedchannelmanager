"""bead enhancedchannelmanager-cajrr: save the channel group order to Dispatcharr.

THE ROUTES
----------

``POST /api/channel-groups/order`` with ``{"group_ids": [...]}`` and
``POST /api/channel-groups/order/reset`` drive Dispatcharr 0.35's
``POST /api/channels/groups/reorder/``. That rank is the category order IPTV
apps show. ``GET /api/channel-groups/capabilities`` reports ``group_order``.

THE RULES UNDER TEST
--------------------

PO decision 2026-12-30: every group drag saves Dispatcharr ``sort_order``; ECM
always sends the complete group list, hidden and empty groups included, and
never a partial or empty list except an explicit Reset.

* The groups named are placed into the slots they hold in the complete current
  order (Dispatcharr's own: rank, then lowest channel number, then id). Every
  other group keeps its slot and is still sent.
* An empty list, a duplicate or an unknown id is refused (422) and nothing is
  sent. Reset is its own route and sends the empty list.
* Only ``group_ids`` is accepted; any other field is refused by name, for every
  caller. Reset accepts no field.
* Dispatcharr before 0.35 has no reorder route, so ECM refuses (409) with the
  reason and sends nothing.
* Admin-only; the MCP sidecar may call both in every auth posture.
* Each save and reset is journaled with the order before and after.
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
from models import HiddenChannelGroup, JournalEntry, User

PUBLIC_KEY = "synthetic-inbound-client-key-cajrr"
ORDER_PATH = "/api/channel-groups/order"
RESET_PATH = "/api/channel-groups/order/reset"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}


def _g(gid, name, sort_order=None, min_number=None, channel_count=0):
    """The recorded 0.35.1 group shape."""
    return {
        "id": gid, "name": name, "sort_order": sort_order,
        "min_channel_number": min_number, "channel_count": channel_count,
        "is_custom": True, "m3u_account_count": 0, "m3u_accounts": [],
    }


# Current effective order: 3 (rank 0), 1 (rank 1), then unranked by number:
# 4 (100), 2 (500), then 5 and 6 (no channels; by id).
GROUPS = [
    _g(1, "Synth News", 1, 600.0, 2),
    _g(2, "Synth Sports", None, 500.0, 1),
    _g(3, "Synth Kids", 0, 700.0, 1),
    _g(4, "Synth Movies", None, 100.0, 3),
    _g(5, "Synth Hidden", None, None, 0),
    _g(6, "Synth Empty", None, None, 0),
]
CURRENT = [3, 1, 4, 2, 5, 6]


def _http_error(status_code, body):
    request = httpx.Request("POST", "http://dispatcharr.example.invalid/api/channels/groups/reorder/")
    return httpx.HTTPStatusError("status", request=request, response=httpx.Response(status_code, request=request, json=body))


class FakeDispatcharr:
    def __init__(self, version="0.35.1"):
        self.version = version
        self.reorder_error = None
        self.client = MagicMock()
        self.client.get_version = AsyncMock(side_effect=self._version)
        self.client.get_channel_groups = AsyncMock(side_effect=lambda: [dict(g) for g in GROUPS])
        self.client.reorder_channel_groups = AsyncMock(side_effect=self._reorder)

    async def _version(self, **_kwargs):
        return {"version": self.version, "timestamp": None}

    async def _reorder(self, group_ids):
        if self.reorder_error is not None:
            raise self.reorder_error
        return None

    def sent(self):
        return [c.args[0] for c in self.client.reorder_channel_groups.await_args_list]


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


def _token(test_session, *, admin):
    user = User(username=f"user-{uuid.uuid4().hex[:8]}", is_admin=admin, is_active=True, auth_provider="local")
    test_session.add(user)
    test_session.commit()
    return create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)


def _journal_rows(test_session, action):
    test_session.expire_all()
    return test_session.query(JournalEntry).filter(JournalEntry.action_type == action).order_by(JournalEntry.id).all()


def test_both_routes_are_allow_listed_for_mcp():
    assert ("POST", ORDER_PATH) in MCP_ALLOWED_ROUTES
    assert ("POST", RESET_PATH) in MCP_ALLOWED_ROUTES


@pytest.mark.asyncio
class TestCapabilities:

    async def test_group_order_needs_035(self, async_client, dispatcharr):
        dispatcharr.version = "0.34.0"
        caps = (await async_client.get("/api/channel-groups/capabilities")).json()
        assert caps["group_order"]["supported"] is False
        assert "0.35" in caps["group_order"]["reason"]
        assert caps["custom_groups"]["supported"] is True


@pytest.mark.asyncio
class TestSave:

    async def test_a_moved_subset_is_sent_as_the_complete_list(self, async_client, dispatcharr):
        # The pane shows only the groups with channels: 3, 1, 4, 2. Moving 2 to
        # the top must still send hidden/empty groups 5 and 6, in their slots.
        response = await async_client.post(ORDER_PATH, json={"group_ids": [2, 3, 1, 4]})
        assert response.status_code == 200, response.text
        assert dispatcharr.sent() == [[2, 3, 1, 4, 5, 6]]
        assert response.json()["group_ids"] == [2, 3, 1, 4, 5, 6]

    async def test_a_hidden_group_is_included(self, async_client, test_session, dispatcharr):
        test_session.add(HiddenChannelGroup(group_id=5, group_name="Synth Hidden"))
        test_session.commit()
        await async_client.post(ORDER_PATH, json={"group_ids": [4, 3]})
        sent = dispatcharr.sent()[0]
        assert sorted(sent) == [1, 2, 3, 4, 5, 6]
        assert sent == [4, 1, 3, 2, 5, 6]

    async def test_a_full_list_is_sent_as_given(self, async_client, dispatcharr):
        await async_client.post(ORDER_PATH, json={"group_ids": [6, 5, 4, 3, 2, 1]})
        assert dispatcharr.sent() == [[6, 5, 4, 3, 2, 1]]

    @pytest.mark.parametrize("ids,needle", [([], "Reset"), ([2, 2], "repeated: 2"), ([2, 99], "99")])
    async def test_a_bad_list_is_refused_and_nothing_sent(self, async_client, dispatcharr, ids, needle):
        response = await async_client.post(ORDER_PATH, json={"group_ids": ids})
        assert response.status_code == 422, response.text
        assert needle in response.json()["detail"]
        assert dispatcharr.sent() == []

    @pytest.mark.parametrize("body", [{}, {"group_ids": "1,2"}, {"group_ids": [1, "2"]}, {"group_ids": [True]}, []])
    async def test_a_malformed_body_is_refused(self, async_client, dispatcharr, body):
        response = await async_client.post(ORDER_PATH, json=body)
        assert response.status_code == 422, response.text
        assert dispatcharr.sent() == []

    @pytest.mark.parametrize("field", ["sort_order", "reset", "partial"])
    async def test_any_other_field_is_refused_by_name(self, async_client, dispatcharr, field):
        response = await async_client.post(ORDER_PATH, json={"group_ids": [1], field: 1})
        assert response.status_code == 422, response.text
        assert field in response.json()["detail"]
        assert dispatcharr.sent() == []

    @pytest.mark.parametrize("version", ["0.33.2", "0.28.2"])
    async def test_refused_with_the_reason_before_035(self, async_client, test_session, dispatcharr, version):
        dispatcharr.version = version
        response = await async_client.post(ORDER_PATH, json={"group_ids": [2, 3]})
        assert response.status_code == 409, response.text
        assert "0.35" in response.json()["detail"]
        assert dispatcharr.sent() == []
        assert _journal_rows(test_session, "group_reorder") == []

    async def test_the_save_is_journaled_with_both_orders(self, async_client, test_session, dispatcharr):
        await async_client.post(ORDER_PATH, json={"group_ids": [2, 3, 1, 4]})
        rows = _journal_rows(test_session, "group_reorder")
        assert len(rows) == 1
        assert rows[0].category == "channel"
        assert json.loads(rows[0].before_value) == {"group_ids": CURRENT}
        assert json.loads(rows[0].after_value) == {"group_ids": [2, 3, 1, 4, 5, 6]}

    async def test_an_upstream_refusal_is_reported_and_not_journaled(self, async_client, test_session, dispatcharr):
        dispatcharr.reorder_error = _http_error(400, {"detail": "One or more channel groups do not exist."})
        response = await async_client.post(ORDER_PATH, json={"group_ids": [2, 3]})
        assert response.status_code == 400, response.text
        assert _journal_rows(test_session, "group_reorder") == []


@pytest.mark.asyncio
class TestReset:

    async def test_reset_sends_the_empty_list(self, async_client, test_session, dispatcharr):
        response = await async_client.post(RESET_PATH)
        assert response.status_code == 200, response.text
        assert dispatcharr.sent() == [[]]
        rows = _journal_rows(test_session, "group_order_reset")
        assert len(rows) == 1
        assert json.loads(rows[0].before_value) == {"group_ids": CURRENT}

    async def test_reset_takes_no_field(self, async_client, dispatcharr):
        response = await async_client.post(RESET_PATH, json={"group_ids": [1]})
        assert response.status_code == 422
        assert "group_ids" in response.json()["detail"]
        assert dispatcharr.sent() == []

    async def test_reset_refused_before_035(self, async_client, dispatcharr):
        dispatcharr.version = "0.34.0"
        response = await async_client.post(RESET_PATH)
        assert response.status_code == 409
        assert dispatcharr.sent() == []


@pytest.mark.asyncio
class TestAdminAndSidecar:

    @pytest.mark.parametrize("path,body", [(ORDER_PATH, {"group_ids": [2]}), (RESET_PATH, None)])
    async def test_a_non_admin_is_refused(self, async_client, test_session, sidecar, dispatcharr, path, body):
        response = await async_client.post(
            path, json=body, headers={"Authorization": f"Bearer {_token(test_session, admin=False)}"},
        )
        assert response.status_code == 403, response.text
        assert "change channel groups" in response.json()["detail"]
        assert dispatcharr.sent() == []

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_the_sidecar_may_save(self, async_client, test_session, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _post_as_sidecar(async_client, sidecar.credentials, ORDER_PATH, {"group_ids": [2, 3]})
        assert response.status_code == 200, response.text
        assert dispatcharr.sent() == [[2, 1, 4, 3, 5, 6]]
        assert _journal_rows(test_session, "group_reorder")[-1].mutation_source == "mcp_ai"

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_the_sidecar_may_reset(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _post_as_sidecar(async_client, sidecar.credentials, RESET_PATH, {})
        assert response.status_code == 200, response.text
        assert dispatcharr.sent() == [[]]

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_a_field_is_refused_to_the_sidecar_by_name(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _post_as_sidecar(
            async_client, sidecar.credentials, ORDER_PATH, {"group_ids": [2], "sort_order": 1},
        )
        assert response.status_code == 422, response.text
        assert "sort_order" in response.json()["detail"]
        assert dispatcharr.sent() == []


@pytest.mark.asyncio
class TestMoreThan500Groups:
    """Integration check for build 0.19.0-0006: the MCP tool once capped a call
    at 500 group ids, while ECM always sends Dispatcharr the complete list. The
    UI route has no such cap: an install with 600 groups saves a full order and
    a single move, and Dispatcharr receives all 600 either way."""

    @pytest.fixture
    def many(self, dispatcharr):
        groups = [_g(gid, f"Synth Group {gid}", None, float(gid), 1) for gid in range(1, 601)]
        dispatcharr.client.get_channel_groups = AsyncMock(side_effect=lambda: [dict(g) for g in groups])
        return dispatcharr

    async def test_a_full_600_group_order_is_saved(self, async_client, many):
        reversed_ids = list(range(600, 0, -1))
        response = await async_client.post(ORDER_PATH, json={"group_ids": reversed_ids})
        assert response.status_code == 200, response.text
        assert many.sent() == [reversed_ids]

    async def test_one_move_among_600_sends_all_600(self, async_client, many):
        response = await async_client.post(ORDER_PATH, json={"group_ids": [600, 1]})
        assert response.status_code == 200, response.text
        sent = many.sent()[0]
        assert len(sent) == 600
        assert sent[0] == 600 and sent[-1] == 1

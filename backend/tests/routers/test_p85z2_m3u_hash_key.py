"""bead enhancedchannelmanager-p85z2: per-M3U-account stream identity fields.

THE CHANGE
----------

Dispatcharr 0.33 added ``hash_key`` to M3U account create and update: which of
``name``, ``url``, ``tvg_id``, ``m3u_id`` and ``group`` identify a stream of that
account. ``null`` (or no override) means the account uses Dispatcharr's global
default. Changing it makes Dispatcharr rehash that account's streams at once.

What ECM does with it:

* ``hash_key`` on ``POST /api/m3u/accounts`` and ``PUT``/``PATCH
  /api/m3u/accounts/{id}`` is validated before Dispatcharr is called: unknown
  fields are refused by name (400), an empty selection is refused (400; ``null``
  is how to ask for the global default), and the value is normalized.
* On a Dispatcharr older than 0.33 (which ignores the field) a hash key is
  refused with the reason (409), never silently dropped.
* An update that leaves the field set unchanged sends no ``hash_key`` (no
  rehash). A real change is journaled with the before and after values.
* ``PUT /api/m3u/accounts/{id}/hash-key`` changes only the hash key. It is on
  the MCP allow-list (Policy: MCP has full access to it); every other field is
  refused by name (422) for every caller, and the change is attributed to MCP
  in the journal when the sidecar made it.
* ``GET /api/m3u/account-options`` says whether this Dispatcharr supports the
  field, and what the global default is.

Dispatcharr shapes come from the recorded 0.35.1 fixture
(``fixtures/dispatcharr_v019_shapes_recorded.json``); the measured rehash
effect is in its ``m3u_account_hash_key_rehash_effect`` section.
"""

import json
import uuid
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
from auth.tokens import create_access_token
from models import JournalEntry, User


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
SHAPES = json.loads(FIXTURE.read_text())["shapes"]
RECORDED = SHAPES["m3u_account_hash_key"]["exchanges"]
CREATED = RECORDED["m3u_account_create_with_hash_key"]["body"]
INVALID_400 = RECORDED["m3u_account_patch_hash_key_invalid"]
REFRESHING_409 = RECORDED["m3u_account_patch_hash_key_clear"]

ACCOUNT_ID = CREATED["id"]
ACCOUNT_PATH = f"/api/m3u/accounts/{ACCOUNT_ID}"
HASH_KEY_PATH = f"/api/m3u/accounts/{ACCOUNT_ID}/hash-key"
HASH_KEY_ROUTE = ("PUT", "/api/m3u/accounts/{account_id}/hash-key")
OPTIONS_ROUTE = ("GET", "/api/m3u/account-options")
PUBLIC_KEY = "synthetic-inbound-client-key-p85z2"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}


def _status_error(status, body):
    request = httpx.Request("PATCH", f"http://disp/api/m3u/accounts/{ACCOUNT_ID}/")
    response = httpx.Response(status, request=request, json=body)
    return httpx.HTTPStatusError(f"{status} error", request=request, response=response)


def _account(hash_key):
    account = json.loads(json.dumps(CREATED))
    account["hash_key"] = hash_key
    custom = {k: v for k, v in account["custom_properties"].items() if k != "hash_key"}
    if hash_key:
        custom["hash_key"] = hash_key
    account["custom_properties"] = custom
    return account


class FakeDispatcharr:
    def __init__(self, *, version="0.35.1", stored="tvg_id,name", global_default="url"):
        self.stored = stored
        self.client = MagicMock()
        self.client.get_version = AsyncMock(return_value={"version": version, "timestamp": None})
        self.client.get_m3u_account = AsyncMock(side_effect=lambda _id: _account(self.stored))
        self.client.create_m3u_account = AsyncMock(side_effect=self._create)
        self.client.update_m3u_account = AsyncMock(side_effect=self._write)
        self.client.patch_m3u_account = AsyncMock(side_effect=self._write)
        self.client.get_core_settings = AsyncMock(return_value=[
            {"id": 13, "key": "stream_settings", "name": "Stream Settings",
             "value": {"m3u_hash_key": global_default, "default_user_agent": 1}},
        ])

    async def _create(self, data):
        if "hash_key" in data:
            self.stored = data["hash_key"] or None
        return _account(self.stored)

    async def _write(self, _id, data):
        if "hash_key" in data:
            self.stored = data["hash_key"] or None
        return _account(self.stored)

    def sent(self, mock):
        return mock.await_args.args[-1]


@pytest.fixture(autouse=True)
def _fresh_version_cache():
    import dispatcharr_feature_gates

    dispatcharr_feature_gates._version_cache.clear()
    yield
    dispatcharr_feature_gates._version_cache.clear()


@pytest.fixture
def dispatcharr():
    fake = FakeDispatcharr()
    with patch("routers.m3u.get_client", return_value=fake.client):
        yield fake


def _journal_rows(test_session):
    test_session.expire_all()
    return (
        test_session.query(JournalEntry)
        .filter(JournalEntry.category == "m3u")
        .order_by(JournalEntry.id)
        .all()
    )


def _hash_key_rows(test_session):
    return [
        row for row in _journal_rows(test_session)
        if "hash_key" in (row.after_value or "") or "hash_key" in (row.before_value or "")
    ]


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


# ---------------------------------------------------------------------------
# Account create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestCreate:

    async def test_a_hash_key_is_normalized_and_sent(self, async_client, dispatcharr):
        response = await async_client.post("/api/m3u/accounts", json={
            "name": "Synth", "server_url": "http://origin.invalid/playlist.m3u",
            "account_type": "STD", "hash_key": " tvg_id, name ,tvg_id",
        })
        assert response.status_code == 200, response.text
        assert dispatcharr.sent(dispatcharr.client.create_m3u_account)["hash_key"] == "tvg_id,name"
        assert response.json()["hash_key"] == "tvg_id,name"

    async def test_null_means_the_global_default_and_is_not_sent(self, async_client, dispatcharr):
        response = await async_client.post("/api/m3u/accounts", json={
            "name": "Synth", "server_url": "http://origin.invalid/playlist.m3u", "hash_key": None,
        })
        assert response.status_code == 200, response.text
        assert "hash_key" not in dispatcharr.sent(dispatcharr.client.create_m3u_account)

    async def test_unknown_fields_are_refused_by_name(self, async_client, dispatcharr):
        response = await async_client.post("/api/m3u/accounts", json={
            "name": "Synth", "server_url": "http://origin.invalid/playlist.m3u",
            "hash_key": "name,bogus_field,secretish",
        })
        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert "bogus_field" in detail and "secretish" in detail
        assert "name, url, tvg_id, m3u_id, group" in detail
        dispatcharr.client.create_m3u_account.assert_not_called()

    @pytest.mark.parametrize("empty", ["", "   ", " , ,"])
    async def test_an_empty_selection_is_refused(self, async_client, dispatcharr, empty):
        response = await async_client.post("/api/m3u/accounts", json={
            "name": "Synth", "server_url": "http://origin.invalid/playlist.m3u", "hash_key": empty,
        })
        assert response.status_code == 400, response.text
        assert "at least one" in response.json()["detail"]
        assert "null" in response.json()["detail"]
        dispatcharr.client.create_m3u_account.assert_not_called()

    async def test_older_dispatcharr_refuses_a_hash_key_with_the_reason(self, async_client):
        fake = FakeDispatcharr(version="0.32.0")
        with patch("routers.m3u.get_client", return_value=fake.client):
            response = await async_client.post("/api/m3u/accounts", json={
                "name": "Synth", "server_url": "http://origin.invalid/playlist.m3u", "hash_key": "name",
            })
        assert response.status_code == 409, response.text
        assert "0.33" in response.json()["detail"] and "0.32.0" in response.json()["detail"]
        fake.client.create_m3u_account.assert_not_called()

    async def test_older_dispatcharr_still_creates_without_a_hash_key(self, async_client):
        fake = FakeDispatcharr(version="0.28.2")
        with patch("routers.m3u.get_client", return_value=fake.client):
            response = await async_client.post("/api/m3u/accounts", json={
                "name": "Synth", "server_url": "http://origin.invalid/playlist.m3u", "hash_key": None,
            })
        assert response.status_code == 200, response.text
        assert "hash_key" not in fake.sent(fake.client.create_m3u_account)

    async def test_a_non_string_hash_key_is_422(self, async_client, dispatcharr):
        response = await async_client.post("/api/m3u/accounts", json={
            "name": "Synth", "server_url": "http://origin.invalid/playlist.m3u", "hash_key": ["name"],
        })
        assert response.status_code == 422, response.text
        dispatcharr.client.create_m3u_account.assert_not_called()


# ---------------------------------------------------------------------------
# Account update (the edit form's PUT, and PATCH)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestUpdate:

    @pytest.mark.parametrize("method", ["put", "patch"])
    async def test_a_change_is_sent_and_journaled_before_and_after(
        self, async_client, test_session, dispatcharr, method
    ):
        response = await getattr(async_client, method)(ACCOUNT_PATH, json={"name": "Synth Provider", "hash_key": "url"})
        assert response.status_code == 200, response.text
        mock = dispatcharr.client.update_m3u_account if method == "put" else dispatcharr.client.patch_m3u_account
        assert dispatcharr.sent(mock)["hash_key"] == "url"
        rows = _hash_key_rows(test_session)
        assert len(rows) == 1
        assert json.loads(rows[0].before_value) == {"hash_key": "tvg_id,name"}
        assert json.loads(rows[0].after_value) == {"hash_key": "url"}
        assert "rehash" in rows[0].description

    async def test_the_same_fields_in_another_order_are_not_a_change(self, async_client, test_session, dispatcharr):
        response = await async_client.put(ACCOUNT_PATH, json={"name": "Synth Provider", "hash_key": "name, tvg_id"})
        assert response.status_code == 200, response.text
        assert "hash_key" not in dispatcharr.sent(dispatcharr.client.update_m3u_account)
        assert _hash_key_rows(test_session) == []

    async def test_null_clears_the_override(self, async_client, test_session, dispatcharr):
        response = await async_client.patch(ACCOUNT_PATH, json={"hash_key": None})
        assert response.status_code == 200, response.text
        # Recorded: Dispatcharr clears the override on an empty string.
        assert dispatcharr.sent(dispatcharr.client.patch_m3u_account)["hash_key"] == ""
        rows = _hash_key_rows(test_session)
        assert json.loads(rows[0].after_value) == {"hash_key": None}
        assert "global default" in rows[0].description

    async def test_null_when_already_on_the_default_sends_nothing(self, async_client, dispatcharr):
        dispatcharr.stored = None
        response = await async_client.patch(ACCOUNT_PATH, json={"hash_key": None, "is_active": True})
        assert response.status_code == 200, response.text
        assert "hash_key" not in dispatcharr.sent(dispatcharr.client.patch_m3u_account)

    async def test_an_update_without_the_field_leaves_it_alone(self, async_client, test_session, dispatcharr):
        response = await async_client.patch(ACCOUNT_PATH, json={"is_active": False})
        assert response.status_code == 200, response.text
        assert "hash_key" not in dispatcharr.sent(dispatcharr.client.patch_m3u_account)
        assert _hash_key_rows(test_session) == []

    async def test_unknown_fields_are_refused_by_name_before_dispatcharr(self, async_client, dispatcharr):
        response = await async_client.put(ACCOUNT_PATH, json={"name": "x", "hash_key": "url,stream_id"})
        assert response.status_code == 400, response.text
        assert "stream_id" in response.json()["detail"]
        dispatcharr.client.update_m3u_account.assert_not_called()

    async def test_dispatcharr_busy_refreshing_is_a_409_with_a_plain_reason(self, async_client, test_session, dispatcharr):
        dispatcharr.client.patch_m3u_account = AsyncMock(
            side_effect=_status_error(409, REFRESHING_409["body"])
        )
        response = await async_client.patch(ACCOUNT_PATH, json={"hash_key": "url"})
        assert response.status_code == 409, response.text
        assert "refreshing" in response.json()["detail"]
        assert _hash_key_rows(test_session) == []

    async def test_older_dispatcharr_refuses_the_change(self, async_client, dispatcharr):
        dispatcharr.client.get_version = AsyncMock(return_value={"version": "0.29.0", "timestamp": None})
        response = await async_client.put(ACCOUNT_PATH, json={"name": "x", "hash_key": "url"})
        assert response.status_code == 409, response.text
        assert "0.33" in response.json()["detail"]
        dispatcharr.client.update_m3u_account.assert_not_called()

    async def test_the_read_shows_the_hash_key(self, async_client, dispatcharr):
        response = await async_client.get(ACCOUNT_PATH)
        assert response.status_code == 200, response.text
        assert response.json()["hash_key"] == "tvg_id,name"


# ---------------------------------------------------------------------------
# PUT /api/m3u/accounts/{id}/hash-key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestHashKeyRoute:

    async def test_changes_and_reports_the_rehash(self, async_client, test_session, dispatcharr):
        response = await async_client.put(HASH_KEY_PATH, json={"hash_key": "url, m3u_id"})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["account_id"] == ACCOUNT_ID
        assert body["account_name"] == CREATED["name"]
        assert body["hash_key"] == "url,m3u_id"
        assert body["previous_hash_key"] == "tvg_id,name"
        assert body["changed"] is True
        assert body["rehash_started"] is True
        assert "merge" in body["effect"]
        assert dispatcharr.client.patch_m3u_account.await_args.args == (ACCOUNT_ID, {"hash_key": "url,m3u_id"})
        rows = _hash_key_rows(test_session)
        assert json.loads(rows[-1].after_value) == {"hash_key": "url,m3u_id"}

    async def test_no_change_is_not_written(self, async_client, test_session, dispatcharr):
        response = await async_client.put(HASH_KEY_PATH, json={"hash_key": "name,tvg_id"})
        assert response.status_code == 200, response.text
        assert response.json()["changed"] is False
        assert response.json()["rehash_started"] is False
        dispatcharr.client.patch_m3u_account.assert_not_called()
        assert _hash_key_rows(test_session) == []

    async def test_global_default(self, async_client, dispatcharr):
        response = await async_client.put(HASH_KEY_PATH, json={"hash_key": None})
        assert response.status_code == 200, response.text
        assert response.json()["hash_key"] is None
        assert dispatcharr.client.patch_m3u_account.await_args.args == (ACCOUNT_ID, {"hash_key": ""})

    async def test_the_field_is_required(self, async_client, dispatcharr):
        response = await async_client.put(HASH_KEY_PATH, json={})
        assert response.status_code == 422, response.text
        dispatcharr.client.patch_m3u_account.assert_not_called()

    @pytest.mark.parametrize("extra", [
        {"server_url": "http://elsewhere.invalid/"},
        {"password": None},
        {"username": "fake-echo-check-user"},
        {"name": "renamed", "is_active": False},
    ])
    async def test_every_other_field_is_refused_by_name(self, async_client, dispatcharr, extra):
        response = await async_client.put(HASH_KEY_PATH, json={"hash_key": "url", **extra})
        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        for field in extra:
            assert field in detail
        assert "fake-echo-check-user" not in response.text
        dispatcharr.client.patch_m3u_account.assert_not_called()

    async def test_unknown_hash_key_fields_by_name(self, async_client, dispatcharr):
        response = await async_client.put(HASH_KEY_PATH, json={"hash_key": "name,channel_number"})
        assert response.status_code == 400, response.text
        assert "channel_number" in response.json()["detail"]

    async def test_missing_account_is_404(self, async_client, dispatcharr):
        dispatcharr.client.get_m3u_account = AsyncMock(
            side_effect=_status_error(404, {"detail": "No M3UAccount matches the given query."})
        )
        response = await async_client.put(HASH_KEY_PATH, json={"hash_key": "url"})
        assert response.status_code == 404, response.text

    async def test_upstream_400_is_relayed_as_400(self, async_client, dispatcharr):
        dispatcharr.client.patch_m3u_account = AsyncMock(
            side_effect=_status_error(400, INVALID_400["body"])
        )
        response = await async_client.put(HASH_KEY_PATH, json={"hash_key": "url"})
        assert response.status_code == 400, response.text

    async def test_a_non_admin_is_refused_by_name(self, async_client, test_session, dispatcharr, sidecar):
        response = await async_client.put(
            HASH_KEY_PATH, json={"hash_key": "url"},
            headers={"Authorization": f"Bearer {_token(test_session, admin=False)}"},
        )
        assert response.status_code == 403, response.text
        assert "fields identify" in response.json()["detail"]
        dispatcharr.client.patch_m3u_account.assert_not_called()

    async def test_an_admin_change_is_journaled_as_ui(self, async_client, test_session, dispatcharr, sidecar):
        response = await async_client.put(
            HASH_KEY_PATH, json={"hash_key": "url"},
            headers={"Authorization": f"Bearer {_token(test_session, admin=True)}"},
        )
        assert response.status_code == 200, response.text
        assert _hash_key_rows(test_session)[-1].mutation_source == "ui"


# ---------------------------------------------------------------------------
# GET /api/m3u/account-options
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestOptions:

    async def test_supported_on_035_with_the_global_default(self, async_client, dispatcharr):
        response = await async_client.get("/api/m3u/account-options")
        assert response.status_code == 200, response.text
        hash_key = response.json()["hash_key"]
        assert hash_key["supported"] is True
        assert hash_key["min_dispatcharr_version"] == "0.33"
        assert hash_key["fields"] == ["name", "url", "tvg_id", "m3u_id", "group"]
        assert hash_key["global_default"] == "url"
        assert "merge" in hash_key["effect"]

    async def test_unsupported_before_033_with_reason(self, async_client):
        fake = FakeDispatcharr(version="0.31.0")
        with patch("routers.m3u.get_client", return_value=fake.client):
            response = await async_client.get("/api/m3u/account-options")
        hash_key = response.json()["hash_key"]
        assert hash_key["supported"] is False
        assert "0.33" in hash_key["reason"] and "0.31.0" in hash_key["reason"]

    async def test_an_unreadable_global_default_is_null(self, async_client, dispatcharr):
        dispatcharr.client.get_core_settings = AsyncMock(side_effect=RuntimeError("down"))
        response = await async_client.get("/api/m3u/account-options")
        assert response.status_code == 200, response.text
        assert response.json()["hash_key"]["global_default"] is None

    async def test_an_empty_global_default_reads_null(self, async_client):
        fake = FakeDispatcharr(global_default="")
        with patch("routers.m3u.get_client", return_value=fake.client):
            response = await async_client.get("/api/m3u/account-options")
        assert response.json()["hash_key"]["global_default"] is None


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


async def _put_as_sidecar(async_client, credentials, path, body):
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return await async_client.put(
        path,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credentials.backend_key}",
            MCP_CLAIM_HEADER: issue_test_claim(credentials, "PUT", path, body),
        },
    )


class TestTheMcpTable:

    def test_the_hash_key_route_and_options_are_allow_listed(self):
        assert HASH_KEY_ROUTE in MCP_ALLOWED_ROUTES
        assert OPTIONS_ROUTE in MCP_ALLOWED_ROUTES

    def test_the_whole_account_update_stays_refused(self):
        assert ("PATCH", "/api/m3u/accounts/{account_id}") in MCP_REFUSED_TOOL_ROUTES
        assert ("PUT", "/api/m3u/accounts/{account_id}") not in MCP_ALLOWED_ROUTES


@pytest.mark.asyncio
class TestTheSidecar:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_may_change_the_hash_key_and_is_journaled_as_mcp(
        self, async_client, test_session, sidecar, dispatcharr, posture
    ):
        sidecar.set_posture(posture)
        response = await _put_as_sidecar(async_client, sidecar.credentials, HASH_KEY_PATH, {"hash_key": "url"})
        assert response.status_code == 200, response.text
        assert response.json()["changed"] is True
        rows = _hash_key_rows(test_session)
        assert rows[-1].mutation_source == "mcp_ai"

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_other_fields_are_refused_by_name(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await _put_as_sidecar(
            async_client, sidecar.credentials, HASH_KEY_PATH,
            {"hash_key": "url", "server_url": "http://elsewhere.invalid/"},
        )
        assert response.status_code == 422, response.text
        assert "server_url" in response.json()["detail"]
        dispatcharr.client.patch_m3u_account.assert_not_called()

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_may_not_patch_the_whole_account(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        body = {"hash_key": "url"}
        raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
        response = await async_client.patch(
            ACCOUNT_PATH, content=raw,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {sidecar.credentials.backend_key}",
                MCP_CLAIM_HEADER: issue_test_claim(sidecar.credentials, "PATCH", ACCOUNT_PATH, body),
            },
        )
        assert response.status_code == 403, response.text
        dispatcharr.client.patch_m3u_account.assert_not_called()

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_may_read_the_options(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        path = "/api/m3u/account-options"
        response = await async_client.get(path, headers={
            "Authorization": f"Bearer {sidecar.credentials.backend_key}",
            MCP_CLAIM_HEADER: issue_test_claim(sidecar.credentials, "GET", path, None),
        })
        assert response.status_code == 200, response.text
        assert response.json()["hash_key"]["supported"] is True

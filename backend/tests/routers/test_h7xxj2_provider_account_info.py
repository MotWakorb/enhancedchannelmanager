"""bead enhancedchannelmanager-h7xxj.2: provider account expiry and connection limits.

THE CHANGE
----------

Dispatcharr 0.35's ``POST /api/m3u/refresh-account-info/{profile_id}/`` (Xtream
Codes accounts only, keyed by M3U PROFILE id, async 202) asks the provider for
its account info and stores the reply in the profile's
``custom_properties.user_info`` / ``server_info``, ``last_refresh`` and
``exp_date``. That reply carries the provider username and password in clear
(Dispatcharr ``core/xtream_codes.py``), the provider host, and free text.

ECM:

* ``GET /api/m3u/provider-account-info`` (admin): per XC account, per profile,
  only an allow-list of fields: expiry (with a state: unknown, none, ok, soon,
  expired), max and active connections, provider status, trial flag, and when
  it was last refreshed. Unknown stays null, never 0. Read from what
  Dispatcharr already stored: the provider is not contacted.
* ``POST /api/m3u/accounts/{account_id}/profiles/{profile_id}/refresh-account-info``
  (admin): operator-triggered only. Asks Dispatcharr to refresh, then reads the
  profile back for a bounded few seconds: ``updated`` when the refresh landed,
  else ``pending``. Refused with the reason on Dispatcharr before 0.35 and for a
  non-XC account; 404 for a profile of another account.
* A synthetic username, password and host never reach the response, the logs,
  or the journal (the MCP side is in ``mcp-server/tests``).

Shapes are the ones recorded live on 0.35.1 against a real Xtream Codes server
(``fixtures/dispatcharr_v019_shapes_recorded.json``, section
``m3u_refresh_account_info``).
"""

import copy
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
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


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
SECTION = json.loads(FIXTURE.read_text())["shapes"]["m3u_refresh_account_info"]["exchanges"]
XC_ACCOUNT = SECTION["xc_account_get_after_refresh_account_info"]["body"]
STD_ACCOUNT = json.loads(FIXTURE.read_text())["shapes"]["m3u_account_hash_key"]["exchanges"][
    "m3u_account_get_after_refresh"
]["body"]
REFRESH_202 = SECTION["refresh_account_info_xc"]["body"]
NON_XC_400 = SECTION["refresh_account_info_non_xc"]["body"]

# Made-up values, planted so a leak is detectable. Never real.
CANARY_USER = "example-user-h7xxj2-leakcheck"
CANARY_CREDENTIAL = "fake-test-password-h7xxj2-leakcheck"
CANARY_HOST = "provider-h7xxj2-leakcheck.example.invalid"

ACCOUNT_ID = XC_ACCOUNT["id"]
PROFILE_ID = XC_ACCOUNT["profiles"][0]["id"]
LIST_PATH = "/api/m3u/provider-account-info"
REFRESH_PATH = f"/api/m3u/accounts/{ACCOUNT_ID}/profiles/{PROFILE_ID}/refresh-account-info"
LIST_ROUTE = ("GET", "/api/m3u/provider-account-info")
REFRESH_ROUTE = ("POST", "/api/m3u/accounts/{account_id}/profiles/{profile_id}/refresh-account-info")
PUBLIC_KEY = "synthetic-inbound-client-key-h7xxj2"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _planted(account, *, exp=None, last_refresh="2026-12-31T01:37:46.275624Z", user_info_overrides=None):
    """The recorded XC account with the synthetic secrets planted everywhere they appear."""
    account = copy.deepcopy(account)
    account["username"] = CANARY_USER
    account["password"] = CANARY_CREDENTIAL
    account["server_url"] = f"http://{CANARY_USER}:{CANARY_CREDENTIAL}@{CANARY_HOST}"
    account["last_message"] = (
        f"Failed to authenticate: {{'username': '{CANARY_USER}', 'password': '{CANARY_CREDENTIAL}'}}"
    )
    for profile in account["profiles"]:
        custom = profile["custom_properties"]
        if "user_info" in custom:
            custom["user_info"]["username"] = CANARY_USER
            custom["user_info"]["password"] = CANARY_CREDENTIAL
            custom["user_info"]["message"] = f"welcome {CANARY_USER}"
            custom["user_info"].update(user_info_overrides or {})
            custom["server_info"]["url"] = CANARY_HOST
            custom["last_refresh"] = last_refresh
        if exp is not None:
            profile["exp_date"] = exp
        profile["search_pattern"] = f"{CANARY_USER}/{CANARY_CREDENTIAL}"
        profile["replace_pattern"] = f"{CANARY_USER}/{CANARY_CREDENTIAL}"
    return account


def _status_error(status, body, method="POST"):
    request = httpx.Request(method, f"http://disp/api/m3u/refresh-account-info/{PROFILE_ID}/")
    response = httpx.Response(status, request=request, json=body)
    return httpx.HTTPStatusError(f"{status} error", request=request, response=response)


class FakeDispatcharr:
    def __init__(self, *, version="0.35.1", accounts=None, refresh_lands=True):
        self.accounts = accounts if accounts is not None else [_planted(XC_ACCOUNT), copy.deepcopy(STD_ACCOUNT)]
        self.refresh_lands = refresh_lands
        self.client = MagicMock()
        self.client.get_version = AsyncMock(return_value={"version": version, "timestamp": None})
        self.client.get_m3u_accounts = AsyncMock(side_effect=lambda: copy.deepcopy(self.accounts))
        self.client.get_m3u_account = AsyncMock(side_effect=self._get_account)
        self.client.get_m3u_profile = AsyncMock(side_effect=self._get_profile)
        self.client.refresh_m3u_account_info = AsyncMock(side_effect=self._refresh)

    def _find(self, account_id):
        for account in self.accounts:
            if account["id"] == account_id:
                return account
        raise _status_error(404, {"detail": "No M3UAccount matches the given query."}, "GET")

    async def _get_account(self, account_id):
        return copy.deepcopy(self._find(account_id))

    async def _get_profile(self, account_id, profile_id):
        for profile in self._find(account_id)["profiles"]:
            if profile["id"] == profile_id:
                return copy.deepcopy(profile)
        raise _status_error(404, {"detail": "Not found."}, "GET")

    async def _refresh(self, profile_id):
        if self.refresh_lands:
            for account in self.accounts:
                for profile in account["profiles"]:
                    if profile["id"] == profile_id:
                        custom = profile["custom_properties"]
                        custom["last_refresh"] = "2026-12-31T11:59:59.000000Z"
                        custom.setdefault("user_info", {})["active_cons"] = "1"
        return REFRESH_202


@pytest.fixture(autouse=True)
def _fresh_version_cache():
    import dispatcharr_feature_gates

    dispatcharr_feature_gates._version_cache.clear()
    yield
    dispatcharr_feature_gates._version_cache.clear()


@pytest.fixture(autouse=True)
def _fixed_clock_and_fast_poll():
    with (
        patch("services.m3u_account_info.utc_now", return_value=NOW),
        patch("routers.m3u.ACCOUNT_INFO_POLL_INTERVAL_SECONDS", 0),
    ):
        yield


@pytest.fixture
def dispatcharr():
    fake = FakeDispatcharr()
    with patch("routers.m3u.get_client", return_value=fake.client):
        yield fake


def _profile_rows(body):
    return [p for a in body["accounts"] for p in a["profiles"]]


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


def _assert_no_secret(text: str):
    for secret in (CANARY_USER, CANARY_CREDENTIAL, CANARY_HOST, "example-user", "<synthetic-xc-password>"):
        assert secret not in text, f"{secret!r} leaked"


# ---------------------------------------------------------------------------
# The read
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestRead:

    async def test_only_xc_accounts_with_the_allow_listed_fields(self, async_client, dispatcharr):
        response = await async_client.get(LIST_PATH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["refresh"]["supported"] is True
        assert body["expiry_warning_days"] == 7
        assert [a["account_id"] for a in body["accounts"]] == [ACCOUNT_ID]
        account = body["accounts"][0]
        assert set(account) == {"account_id", "account_name", "is_active", "profiles"}
        profile = account["profiles"][0]
        assert set(profile) == {
            "profile_id", "profile_name", "is_active", "is_default", "refreshed_at",
            "provider_status", "authenticated", "is_trial", "expires_at", "expiry",
            "days_until_expiry", "max_connections", "active_connections",
        }
        assert profile["profile_id"] == PROFILE_ID
        assert profile["max_connections"] == 2
        assert profile["active_connections"] == 0
        assert profile["provider_status"] == "Active"
        assert profile["authenticated"] is True
        assert profile["is_trial"] is False
        assert profile["expires_at"] == "2027-01-30T01:00:00Z"
        assert profile["expiry"] == "ok"
        assert profile["days_until_expiry"] == 29
        assert profile["refreshed_at"] == "2026-12-31T01:37:46.275624Z"
        _assert_no_secret(response.text)

    async def test_never_contacts_the_provider(self, async_client, dispatcharr):
        await async_client.get(LIST_PATH)
        dispatcharr.client.refresh_m3u_account_info.assert_not_called()

    @pytest.mark.parametrize("delta,state", [
        (timedelta(days=6, hours=23), "soon"),
        (timedelta(days=7, hours=1), "ok"),
        (timedelta(hours=-1), "expired"),
    ])
    async def test_expiry_states(self, async_client, delta, state):
        fake = FakeDispatcharr(accounts=[_planted(XC_ACCOUNT, exp=_iso(NOW + delta))])
        with patch("routers.m3u.get_client", return_value=fake.client):
            profile = _profile_rows((await async_client.get(LIST_PATH)).json())[0]
        assert profile["expiry"] == state

    async def test_never_refreshed_is_unknown_not_zero(self, async_client):
        account = copy.deepcopy(XC_ACCOUNT)
        account["profiles"][0]["custom_properties"] = {}
        account["profiles"][0]["exp_date"] = None
        fake = FakeDispatcharr(accounts=[account])
        with patch("routers.m3u.get_client", return_value=fake.client):
            profile = _profile_rows((await async_client.get(LIST_PATH)).json())[0]
        assert profile["expiry"] == "unknown"
        assert profile["expires_at"] is None
        assert profile["max_connections"] is None
        assert profile["active_connections"] is None
        assert profile["refreshed_at"] is None
        assert profile["authenticated"] is None

    async def test_provider_reporting_no_expiry_is_none_not_unknown(self, async_client):
        account = _planted(XC_ACCOUNT, user_info_overrides={"exp_date": None})
        account["profiles"][0]["exp_date"] = None
        fake = FakeDispatcharr(accounts=[account])
        with patch("routers.m3u.get_client", return_value=fake.client):
            profile = _profile_rows((await async_client.get(LIST_PATH)).json())[0]
        assert profile["expiry"] == "none"
        assert profile["expires_at"] is None

    async def test_zero_connections_stay_zero_and_junk_is_unknown(self, async_client):
        account = _planted(XC_ACCOUNT, user_info_overrides={"max_connections": "0", "active_cons": "lots"})
        fake = FakeDispatcharr(accounts=[account])
        with patch("routers.m3u.get_client", return_value=fake.client):
            profile = _profile_rows((await async_client.get(LIST_PATH)).json())[0]
        assert profile["max_connections"] == 0
        assert profile["active_connections"] is None

    async def test_unix_expiry_is_used_when_the_profile_has_none(self, async_client):
        account = _planted(XC_ACCOUNT, user_info_overrides={"exp_date": "1801270800"})
        account["profiles"][0]["exp_date"] = None
        fake = FakeDispatcharr(accounts=[account])
        with patch("routers.m3u.get_client", return_value=fake.client):
            profile = _profile_rows((await async_client.get(LIST_PATH)).json())[0]
        assert profile["expires_at"] == "2027-01-30T01:00:00Z"

    async def test_unsupported_before_035_still_lists_what_is_stored(self, async_client):
        fake = FakeDispatcharr(version="0.33.0")
        with patch("routers.m3u.get_client", return_value=fake.client):
            body = (await async_client.get(LIST_PATH)).json()
        assert body["refresh"]["supported"] is False
        assert "0.35" in body["refresh"]["reason"]
        assert body["accounts"]


# ---------------------------------------------------------------------------
# The refresh
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestRefresh:

    async def test_refresh_lands_and_reads_updated(self, async_client, test_session, dispatcharr):
        response = await async_client.post(REFRESH_PATH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "updated"
        assert body["profile"]["refreshed_at"] == "2026-12-31T11:59:59.000000Z"
        assert body["profile"]["active_connections"] == 1
        dispatcharr.client.refresh_m3u_account_info.assert_awaited_once_with(PROFILE_ID)
        _assert_no_secret(response.text)

    async def test_refresh_not_landed_yet_is_pending(self, async_client):
        fake = FakeDispatcharr(refresh_lands=False)
        with patch("routers.m3u.get_client", return_value=fake.client):
            response = await async_client.post(REFRESH_PATH)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "pending"
        assert response.json()["profile"]["refreshed_at"] == "2026-12-31T01:37:46.275624Z"

    async def test_refused_before_035_with_reason(self, async_client):
        fake = FakeDispatcharr(version="0.34.2")
        with patch("routers.m3u.get_client", return_value=fake.client):
            response = await async_client.post(REFRESH_PATH)
        assert response.status_code == 409, response.text
        assert "0.35" in response.json()["detail"] and "0.34.2" in response.json()["detail"]
        fake.client.refresh_m3u_account_info.assert_not_called()

    async def test_a_standard_account_is_refused(self, async_client, dispatcharr):
        std_profile = STD_ACCOUNT["profiles"][0]["id"]
        path = f"/api/m3u/accounts/{STD_ACCOUNT['id']}/profiles/{std_profile}/refresh-account-info"
        response = await async_client.post(path)
        assert response.status_code == 400, response.text
        assert "Xtream Codes" in response.json()["detail"]
        dispatcharr.client.refresh_m3u_account_info.assert_not_called()

    async def test_a_profile_of_another_account_is_404(self, async_client, dispatcharr):
        path = f"/api/m3u/accounts/{ACCOUNT_ID}/profiles/999999/refresh-account-info"
        response = await async_client.post(path)
        assert response.status_code == 404, response.text
        dispatcharr.client.refresh_m3u_account_info.assert_not_called()

    async def test_a_missing_account_is_404(self, async_client, dispatcharr):
        response = await async_client.post(f"/api/m3u/accounts/424242/profiles/{PROFILE_ID}/refresh-account-info")
        assert response.status_code == 404, response.text

    async def test_upstream_400_is_ours_not_relayed(self, async_client, dispatcharr):
        dispatcharr.client.refresh_m3u_account_info = AsyncMock(side_effect=_status_error(400, NON_XC_400))
        response = await async_client.post(REFRESH_PATH)
        assert response.status_code == 400, response.text
        assert "XtreamCodes" not in response.json()["detail"]

    async def test_upstream_unreachable_is_502(self, async_client, dispatcharr):
        dispatcharr.client.refresh_m3u_account_info = AsyncMock(side_effect=httpx.ConnectError("refused"))
        response = await async_client.post(REFRESH_PATH)
        assert response.status_code == 502, response.text

    async def test_the_refresh_is_journaled_without_any_secret(self, async_client, test_session, dispatcharr):
        response = await async_client.post(REFRESH_PATH)
        assert response.status_code == 200
        test_session.expire_all()
        rows = test_session.query(JournalEntry).filter(JournalEntry.category == "m3u").all()
        assert len(rows) == 1
        row = rows[0]
        assert row.action_type == "refresh"
        assert "account info" in row.description
        _assert_no_secret(json.dumps({
            "d": row.description, "b": row.before_value, "a": row.after_value, "n": row.entity_name,
        }))

    async def test_no_secret_reaches_the_logs(self, async_client, caplog):
        accounts = [_planted(XC_ACCOUNT)]
        fake = FakeDispatcharr(accounts=accounts)
        fake.client.get_m3u_profile = AsyncMock(side_effect=RuntimeError(
            f"boom {CANARY_USER} {CANARY_CREDENTIAL} http://{CANARY_HOST}/player_api.php"
        ))
        with caplog.at_level(logging.DEBUG), patch("routers.m3u.get_client", return_value=fake.client):
            await async_client.get(LIST_PATH)
            await async_client.post(REFRESH_PATH)
            fake.client.refresh_m3u_account_info = AsyncMock(side_effect=_status_error(
                400, {"error": f"bad login {CANARY_USER} {CANARY_CREDENTIAL}"},
            ))
            await async_client.post(REFRESH_PATH)
        _assert_no_secret(caplog.text)


# ---------------------------------------------------------------------------
# Admin-only, and the MCP sidecar in all three postures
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


def _sidecar_headers(credentials, method, path, body=None):
    return {
        "Authorization": f"Bearer {credentials.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(credentials, method, path, body),
    }


@pytest.mark.asyncio
class TestAdminOnly:

    @pytest.mark.parametrize("method,path", [("get", LIST_PATH), ("post", REFRESH_PATH)])
    async def test_a_non_admin_is_refused_by_name(self, async_client, test_session, sidecar, dispatcharr, method, path):
        response = await getattr(async_client, method)(
            path, headers={"Authorization": f"Bearer {_token(test_session, admin=False)}"},
        )
        assert response.status_code == 403, response.text
        assert "provider account info" in response.json()["detail"]
        dispatcharr.client.refresh_m3u_account_info.assert_not_called()

    async def test_an_admin_may_refresh(self, async_client, test_session, sidecar, dispatcharr):
        response = await async_client.post(
            REFRESH_PATH, headers={"Authorization": f"Bearer {_token(test_session, admin=True)}"},
        )
        assert response.status_code == 200, response.text


class TestTheMcpTable:

    def test_both_routes_are_allow_listed(self):
        assert LIST_ROUTE in MCP_ALLOWED_ROUTES
        assert REFRESH_ROUTE in MCP_ALLOWED_ROUTES


@pytest.mark.asyncio
class TestTheSidecar:

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_may_read(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await async_client.get(LIST_PATH, headers=_sidecar_headers(sidecar.credentials, "GET", LIST_PATH))
        assert response.status_code == 200, response.text
        _assert_no_secret(response.text)

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_may_refresh_and_is_journaled_as_mcp(self, async_client, test_session, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await async_client.post(
            REFRESH_PATH, headers=_sidecar_headers(sidecar.credentials, "POST", REFRESH_PATH),
        )
        assert response.status_code == 200, response.text
        _assert_no_secret(response.text)
        test_session.expire_all()
        row = test_session.query(JournalEntry).filter(JournalEntry.category == "m3u").order_by(JournalEntry.id).all()[-1]
        assert row.mutation_source == "mcp_ai"


# ---------------------------------------------------------------------------
# The account list read the route makes logs no provider URL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reading_the_accounts_logs_no_provider_url(caplog):
    """Found on the throwaway 0.35.1: the account list's DEBUG line printed
    every account's ``server_url``, so the provider-account-info read put the
    XC provider host in the log. It now logs id and name only."""
    from config import DispatcharrSettings
    from dispatcharr_client import DispatcharrClient

    client = DispatcharrClient(DispatcharrSettings(url="http://dispatcharr.example.invalid"))
    response = MagicMock()
    response.json.return_value = [
        {"id": ACCOUNT_ID, "name": "Synth XC", "server_url": f"http://{CANARY_HOST}:8080"},
    ]
    response.raise_for_status.return_value = None
    caplog.set_level(logging.DEBUG, logger="dispatcharr_client")
    with patch.object(client, "_request", AsyncMock(return_value=response)):
        accounts = await client.get_m3u_accounts()
    assert accounts[0]["name"] == "Synth XC"
    assert "Synth XC" in caplog.text
    _assert_no_secret(caplog.text)

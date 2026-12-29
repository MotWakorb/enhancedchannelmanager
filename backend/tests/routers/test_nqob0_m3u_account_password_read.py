"""No ECM read of an M3U account returns its stored password (bead nqob0).

``GET /api/m3u/accounts/{id}`` and the list ``GET /api/providers`` passed
Dispatcharr's account object through as it came, with the Xtream Codes
password in ``password`` and again in each profile's cached provider reply
(``profiles[].custom_properties.user_info.password``). Neither route has an
admin gate, so any signed-in user could read every provider password.

What this pins, with a sentinel password in every place Dispatcharr puts one:

* every route that returns an account or a profile (get, list, create, PUT,
  PATCH, the profile routes) never carries the sentinel; the account says
  only ``password_configured`` (true or false), the ``*_configured`` shape
  the settings read uses for its secrets;
* a caller that is not a human admin (a non-admin, or the MCP service
  principal) also gets no credential locator: the server URL is cut to
  ``scheme://host[:port]``, the username and the profile search and replace
  patterns are withheld; a human admin, or an install with auth off, gets them;
* a write that leaves the password out, or sends it empty or null, keeps the
  stored one: the key is not forwarded;
* a write that sends back a placeholder (``***REDACTED***``, or ``***`` and up
  to 4 characters) is refused and Dispatcharr is not called;
* the ekmum rule still holds: it reads the stored password from Dispatcharr,
  not from the redacted read.
"""
from __future__ import annotations

import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import pytest

from auth.mcp_service import MCP_CLAIM_HEADER, MCPServiceCredentials, issue_test_claim
from auth.tokens import create_access_token
from models import User

# Test-only values, built so no scanner reads them as a credential.
_STORED = "nqob0-" + "stored-" + "sentinel"
_TYPED = "nqob0-" + "typed-" + "value"
_USER = "nqob0-" + "subscriber"
_STD_QUERY_SECRET = "nqob0-" + "query-" + "sentinel"
_STD_URL = f"http://playlist.nqob0.test:8080/get.php?username={_USER}&password={_STD_QUERY_SECRET}"
_PATTERN = "nqob0-" + "pattern"

SIDECAR_CREDENTIALS = MCPServiceCredentials(
    "<synthetic-backend-key-nqob0>", "<synthetic-confirmation-key-nqob0>"
)


def _profile() -> dict:
    return {
        "id": 11,
        "name": "Default",
        "max_streams": 1,
        "is_active": True,
        "is_default": True,
        "current_viewers": 0,
        "search_pattern": _PATTERN,
        "replace_pattern": _PATTERN,
        "custom_properties": {
            "user_info": {
                "auth": 1,
                "status": "Active",
                "username": _USER,
                "password": _STORED,
                "max_connections": "1",
            },
            "server_info": {"url": "xc.nqob0.test", "port": "8080"},
        },
        "account": {"id": 1, "name": "Provider", "account_type": "XC", "is_xtream_codes": True},
    }


def _xc_account(**overrides) -> dict:
    account = {
        "id": 1,
        "name": "Provider",
        "account_type": "XC",
        "server_url": "http://xc.nqob0.test:8080",
        "username": _USER,
        "password": _STORED,
        "is_active": True,
        "last_message": "Refreshed",
        "profiles": [_profile()],
        "channel_groups": [],
    }
    account.update(overrides)
    return account


def _std_account(**overrides) -> dict:
    account = _xc_account(
        id=2, name="Playlist", account_type="STD", server_url=_STD_URL,
        username="", password="", profiles=[],
    )
    account.update(overrides)
    return account


def _client(account: dict | None = None) -> AsyncMock:
    account = account or _xc_account()
    client = AsyncMock()
    client.get_m3u_account.return_value = account
    client.get_m3u_accounts.return_value = [_xc_account(), _std_account()]
    client.create_m3u_account.return_value = _xc_account()
    client.update_m3u_account.return_value = _xc_account()
    client.patch_m3u_account.return_value = _xc_account()
    client.get_m3u_profiles.return_value = [_profile()]
    client.get_m3u_profile.return_value = _profile()
    client.create_m3u_profile.return_value = _profile()
    client.update_m3u_profile.return_value = _profile()
    return client


def _patches(client) -> ExitStack:
    async def no_live_rules():
        return set()

    stack = ExitStack()
    stack.enter_context(patch("routers.m3u.get_client", return_value=client))
    stack.enter_context(patch("routers.streams.get_client", return_value=client))
    stack.enter_context(patch("routers.m3u.journal"))
    stack.enter_context(patch(
        "services.profile_reconcile._resolve_live_rule_ids", no_live_rules,
    ))
    return stack


def _assert_no_sentinel(response) -> None:
    assert _STORED not in response.text


def _assert_no_sentinel_or_url_secret(response) -> None:
    """For a caller that is not a human admin: the STD URL's query goes too."""
    _assert_no_sentinel(response)
    assert _STD_QUERY_SECRET not in response.text


def _accounts_of(payload) -> list:
    return payload if isinstance(payload, list) else [payload]


# ---------------------------------------------------------------------------
# Every read shape, auth off (the admin-equivalent posture)
# ---------------------------------------------------------------------------
_ACCOUNT_READS = [
    ("GET", "/api/m3u/accounts/1", None),
    ("GET", "/api/providers", None),
    ("POST", "/api/m3u/accounts", {"name": "Provider", "account_type": "XC",
                                   "server_url": "http://xc.nqob0.test:8080",
                                   "username": _USER, "password": _TYPED}),
    ("PUT", "/api/m3u/accounts/1", {"name": "Renamed"}),
    ("PATCH", "/api/m3u/accounts/1", {"is_active": False}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body"), _ACCOUNT_READS,
                         ids=[f"{m} {p}" for m, p, _ in _ACCOUNT_READS])
async def test_no_account_response_carries_the_stored_password(async_client, method, path, body):
    client = _client()
    with _patches(client):
        response = await async_client.request(method, path, json=body)

    assert response.status_code == 200, response.text
    _assert_no_sentinel(response)
    for account in _accounts_of(response.json()):
        assert "password" not in account
        for profile in account.get("profiles") or []:
            assert "password" not in profile["custom_properties"]["user_info"]


@pytest.mark.asyncio
async def test_the_read_says_whether_a_password_is_stored(async_client):
    client = _client()
    with _patches(client):
        response = await async_client.get("/api/providers")

    by_id = {a["id"]: a for a in response.json()}
    assert by_id[1]["password_configured"] is True
    assert by_id[2]["password_configured"] is False


@pytest.mark.asyncio
async def test_a_restored_placeholder_is_not_a_stored_password(async_client):
    client = _client(_xc_account(password="***REDACTED***"))
    with _patches(client):
        response = await async_client.get("/api/m3u/accounts/1")

    assert response.json()["password_configured"] is False
    assert "REDACTED" not in response.text


@pytest.mark.asyncio
async def test_an_upstream_error_quoting_the_password_is_scrubbed(async_client):
    message = (
        "Error: 401 for url http://xc.nqob0.test:8080/player_api.php"
        f"?username={_USER}&password={_STORED}"
    )
    client = _client(_xc_account(last_message=message))
    with _patches(client):
        response = await async_client.get("/api/m3u/accounts/1")

    assert response.status_code == 200, response.text
    _assert_no_sentinel(response)
    assert "xc.nqob0.test" in response.json()["last_message"]


_PROFILE_READS = [
    ("GET", "/api/m3u/accounts/1/profiles/", None),
    ("GET", "/api/m3u/accounts/1/profiles/11/", None),
    ("POST", "/api/m3u/accounts/1/profiles/", {"name": "Second"}),
    ("PATCH", "/api/m3u/accounts/1/profiles/11/", {"is_active": False}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body"), _PROFILE_READS,
                         ids=[f"{m} {p}" for m, p, _ in _PROFILE_READS])
async def test_no_profile_response_carries_the_cached_provider_password(
    async_client, method, path, body,
):
    client = _client()
    with _patches(client):
        response = await async_client.request(method, path, json=body)

    assert response.status_code == 200, response.text
    _assert_no_sentinel(response)
    for profile in _accounts_of(response.json()):
        assert "password" not in profile["custom_properties"]["user_info"]


@pytest.mark.asyncio
async def test_auth_off_keeps_the_locators_the_edit_form_needs(async_client):
    client = _client()
    with _patches(client):
        response = await async_client.get("/api/providers")

    by_id = {a["id"]: a for a in response.json()}
    assert by_id[1]["server_url"] == "http://xc.nqob0.test:8080"
    assert by_id[1]["username"] == _USER
    assert by_id[1]["profiles"][0]["search_pattern"] == _PATTERN
    assert by_id[1]["profiles"][0]["custom_properties"]["user_info"]["username"] == _USER
    # A STD playlist URL is the admin's to edit, so its path and query stay;
    # since bead 5ke10 the credential values in it are masked.
    assert urlsplit(by_id[2]["server_url"]).query
    assert _STD_QUERY_SECRET not in by_id[2]["server_url"]


# ---------------------------------------------------------------------------
# Principals, through the real auth middleware
# ---------------------------------------------------------------------------
def _seed_user(session, username, *, is_admin):
    user = User(
        username=username,
        email=f"{username}@example.com",
        is_admin=is_admin,
        is_active=True,
        auth_provider="local",
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def _bearer(user):
    return {"Authorization": f"Bearer {create_access_token(user.id, user.username)}"}


def _auth_on(*, sidecar=False) -> ExitStack:
    posture = SimpleNamespace(require_auth=True, setup_complete=True)
    stack = ExitStack()
    enter = stack.enter_context
    enter(patch("main.get_auth_settings", return_value=posture))
    enter(patch("auth.dependencies.get_auth_settings", return_value=posture))
    if sidecar:
        enter(patch("main.load_mcp_service_credentials", return_value=SIDECAR_CREDENTIALS))
        enter(patch("auth.dependencies.load_mcp_service_credentials",
                    return_value=SIDECAR_CREDENTIALS))
        enter(patch("main.get_settings", return_value=SimpleNamespace(mcp_api_key="")))
        enter(patch("auth.dependencies.get_settings",
                    return_value=SimpleNamespace(mcp_api_key="")))
    return stack


_LOCATOR_READS = [
    "/api/m3u/accounts/1",
    "/api/m3u/accounts/2",
    "/api/providers",
    "/api/m3u/accounts/1/profiles/",
    "/api/m3u/accounts/1/profiles/11/",
]


def _assert_locators_withheld(payload) -> None:
    for item in _accounts_of(payload):
        profiles = item.get("profiles") if "account_type" in item else [item]
        if "account_type" in item:
            assert "password" not in item
            assert item["username"] is None
            parts = urlsplit(item["server_url"])
            assert parts.hostname
            assert (parts.username, parts.password, parts.query, parts.fragment) == (
                None, None, "", ""
            )
            assert parts.path in ("", "/")
        for profile in profiles or []:
            assert profile["search_pattern"] is None
            assert profile["replace_pattern"] is None
            assert "username" not in profile["custom_properties"]["user_info"]
            assert "password" not in profile["custom_properties"]["user_info"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _LOCATOR_READS)
async def test_a_non_admin_gets_no_credential_or_locator(async_client, test_session, path):
    user = _seed_user(test_session, "nqob0-regular", is_admin=False)
    client = _client(_std_account() if path.endswith("/2") else _xc_account())
    with _patches(client), _auth_on():
        response = await async_client.get(path, headers=_bearer(user))

    assert response.status_code == 200, response.text
    _assert_no_sentinel_or_url_secret(response)
    assert _USER not in response.text
    assert _PATTERN not in response.text
    _assert_locators_withheld(response.json())


@pytest.mark.asyncio
async def test_a_non_admin_still_sees_what_the_lists_show(async_client, test_session):
    """The non-admin pages list accounts by id, name, type and status."""
    user = _seed_user(test_session, "nqob0-lister", is_admin=False)
    client = _client()
    with _patches(client), _auth_on():
        response = await async_client.get("/api/providers", headers=_bearer(user))

    by_id = {a["id"]: a for a in response.json()}
    assert by_id[1]["name"] == "Provider"
    assert by_id[1]["account_type"] == "XC"
    assert by_id[1]["is_active"] is True
    assert by_id[1]["password_configured"] is True
    assert by_id[1]["server_url"] == "http://xc.nqob0.test:8080"
    assert by_id[2]["server_url"] == "http://playlist.nqob0.test:8080"


@pytest.mark.asyncio
async def test_a_human_admin_keeps_the_locators(async_client, test_session):
    user = _seed_user(test_session, "nqob0-admin", is_admin=True)
    client = _client()
    with _patches(client), _auth_on():
        response = await async_client.get("/api/providers", headers=_bearer(user))

    assert response.status_code == 200, response.text
    _assert_no_sentinel(response)
    by_id = {a["id"]: a for a in response.json()}
    assert by_id[1]["username"] == _USER
    assert by_id[1]["profiles"][0]["replace_pattern"] == _PATTERN


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/m3u/accounts/1", "/api/providers"])
async def test_the_mcp_principal_gets_no_credential_or_locator(async_client, path):
    headers = {
        "Authorization": f"Bearer {SIDECAR_CREDENTIALS.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(SIDECAR_CREDENTIALS, "GET", path, None),
    }
    client = _client()
    with _patches(client), _auth_on(sidecar=True):
        response = await async_client.get(path, headers=headers)

    assert response.status_code == 200, response.text
    _assert_no_sentinel_or_url_secret(response)
    assert _USER not in response.text
    _assert_locators_withheld(response.json())


# ---------------------------------------------------------------------------
# Writes: keep on omit, refuse a placeholder, ekmum unchanged
# ---------------------------------------------------------------------------
_WRITES = [("PUT", "update_m3u_account"), ("PATCH", "patch_m3u_account")]
_WRITE_IDS = [m for m, _ in _WRITES]


@pytest.mark.asyncio
@pytest.mark.parametrize("password_body", ["omitted", "empty", "null"])
@pytest.mark.parametrize(("method", "client_method"), _WRITES, ids=_WRITE_IDS)
async def test_a_write_without_a_password_keeps_the_stored_one(
    async_client, method, client_method, password_body,
):
    client = _client()
    body = {"name": "Renamed", "max_streams": 2}
    if password_body == "empty":
        body["password"] = ""
    elif password_body == "null":
        body["password"] = None
    with _patches(client):
        response = await async_client.request(method, "/api/m3u/accounts/1", json=body)

    assert response.status_code == 200, response.text
    getattr(client, client_method).assert_awaited_once_with(
        1, {"name": "Renamed", "max_streams": 2},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "client_method"), _WRITES, ids=_WRITE_IDS)
async def test_a_typed_password_is_forwarded(async_client, method, client_method):
    client = _client()
    body = {"name": "Renamed", "password": _TYPED}
    with _patches(client):
        response = await async_client.request(method, "/api/m3u/accounts/1", json=body)

    assert response.status_code == 200, response.text
    getattr(client, client_method).assert_awaited_once_with(1, body)
    assert _TYPED not in response.text


_PLACEHOLDERS = ["***REDACTED***", "***", "***tail"]
_ALL_WRITES = [
    ("POST", "/api/m3u/accounts", "create_m3u_account"),
    ("PUT", "/api/m3u/accounts/1", "update_m3u_account"),
    ("PATCH", "/api/m3u/accounts/1", "patch_m3u_account"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder", _PLACEHOLDERS)
@pytest.mark.parametrize(("method", "path", "client_method"), _ALL_WRITES,
                         ids=[m for m, _, _ in _ALL_WRITES])
async def test_a_placeholder_password_is_refused(
    async_client, method, path, client_method, placeholder,
):
    client = _client()
    body = {"name": "Provider", "account_type": "XC", "password": placeholder}
    with _patches(client):
        response = await async_client.request(method, path, json=body)

    assert response.status_code == 400, response.text
    assert "placeholder" in response.json()["detail"]
    getattr(client, client_method).assert_not_awaited()


@pytest.mark.asyncio
async def test_a_long_password_that_starts_with_stars_is_a_real_one(async_client):
    client = _client()
    body = {"password": "***" + "nqob0-real"}
    with _patches(client):
        response = await async_client.patch("/api/m3u/accounts/1", json=body)

    assert response.status_code == 200, response.text
    client.patch_m3u_account.assert_awaited_once_with(1, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("password_body", ["omitted", "empty", "null"])
@pytest.mark.parametrize(("method", "client_method"), _WRITES, ids=_WRITE_IDS)
async def test_ekmum_still_reads_the_stored_password_from_dispatcharr(
    async_client, method, client_method, password_body,
):
    """The redacted read must not blind the secret-destination check."""
    client = _client()
    body = {"server_url": "http://xc.other.test:8080"}
    if password_body == "empty":
        body["password"] = ""
    elif password_body == "null":
        body["password"] = None
    with _patches(client):
        response = await async_client.request(method, "/api/m3u/accounts/1", json=body)

    assert response.status_code == 400, response.text
    assert "send password with the new server_url" in response.json()["detail"]
    getattr(client, client_method).assert_not_awaited()
    client.get_m3u_account.assert_awaited_once_with(1)


@pytest.mark.asyncio
async def test_the_shape_does_not_mutate_the_upstream_object(async_client):
    """The write routes read the same object the check uses; it stays whole."""
    account = _xc_account()
    before = json.dumps(account, sort_keys=True)
    client = _client(account)
    with _patches(client):
        await async_client.get("/api/m3u/accounts/1")

    assert json.dumps(account, sort_keys=True) == before

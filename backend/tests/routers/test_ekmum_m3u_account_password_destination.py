"""An M3U account's new server URL needs its password again (bead ekmum).

``PUT`` and ``PATCH /api/m3u/accounts/{id}`` pass the body through to
Dispatcharr, which keeps the stored password when the body leaves it out. For
an Xtream Codes (``XC``) account Dispatcharr sends that password, as a query
value, to ``server_url`` on every refresh. So a body that changed only
``server_url`` sent the stored provider password to the new host: the
secret-destination rule of ivxuv/vbbhy, applied to Dispatcharr-held secrets.

What "password" means per account type (Dispatcharr's ``account_type``):

* ``XC``: ``server_url`` is the Xtream base URL, and ``username`` and
  ``password`` are sent to it on every refresh. The password is the secret.
* ``STD``: ``server_url`` is the playlist URL, fetched as is; Dispatcharr sends
  no username or password, so a stored one goes nowhere. Any credential lives
  in the URL itself, which the caller types in full.

The rule pinned here, checked by ECM against the account read from Dispatcharr
before the write, with the comparison the sync targets use
(``routers.settings.destination_changed``, path included):

* an XC account's ``server_url`` moving, with a password stored and none in
  the body, is a 400 and Dispatcharr is not called;
* so is an account becoming XC with a stored password it never sent (it
  would start sending it);
* the same body with the password is forwarded;
* the stored URL resent (trailing slash, host case), a username-only change,
  a toggle, and a STD account are forwarded as before.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

# Test-only values, built so no scanner reads them as a credential.
_STORED = "stored-" + "xc-" + "value"
_TYPED = "typed-" + "xc-" + "value"

_ROUTES = [("PUT", "update_m3u_account"), ("PATCH", "patch_m3u_account")]
_ROUTE_IDS = [method for method, _ in _ROUTES]


def _account(**overrides) -> dict:
    account = {
        "id": 1,
        "name": "Provider",
        "account_type": "XC",
        "server_url": "http://xc.stored.test:8080",
        "username": "subscriber",
        "password": _STORED,
        "is_active": True,
        "channel_groups": [],
    }
    account.update(overrides)
    return account


def _client(account: dict) -> AsyncMock:
    client = AsyncMock()
    client.get_m3u_account.return_value = account
    client.update_m3u_account.return_value = {"id": 1, "name": account["name"]}
    client.patch_m3u_account.return_value = {"id": 1, "name": account["name"]}
    return client


async def _send(async_client, method: str, client, body: dict):
    async def no_live_rules():
        return set()

    with patch("routers.m3u.get_client", return_value=client), \
         patch("routers.m3u.journal"), \
         patch("services.profile_reconcile._resolve_live_rule_ids", no_live_rules):
        return await async_client.request(method, "/api/m3u/accounts/1", json=body)


@pytest.mark.asyncio
@pytest.mark.parametrize("password_body", ["omitted", "empty", "null"])
@pytest.mark.parametrize(("method", "client_method"), _ROUTES, ids=_ROUTE_IDS)
async def test_xc_server_url_change_without_the_password_is_refused(
    async_client, method, client_method, password_body,
):
    client = _client(_account())
    body = {"server_url": "http://xc.other.test:8080"}
    if password_body == "empty":
        body["password"] = ""
    elif password_body == "null":
        body["password"] = None

    response = await _send(async_client, method, client, body)

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "send password with the new server_url" in detail
    assert _STORED not in response.text
    getattr(client, client_method).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "client_method"), _ROUTES, ids=_ROUTE_IDS)
async def test_xc_server_url_change_with_the_password_is_forwarded(async_client, method, client_method):
    client = _client(_account())
    body = {"server_url": "http://xc.other.test:8080", "password": _TYPED}

    response = await _send(async_client, method, client, body)

    assert response.status_code == 200, response.text
    getattr(client, client_method).assert_awaited_once_with(1, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("new_url", [
    "http://xc.other.test:8080",
    "http://xc.stored.test:9090",            # port
    "https://xc.stored.test:8080",           # scheme
    "http://xc.stored.test:8080/other",      # path (a path-routed proxy)
    "http://user@xc.stored.test:8080",       # userinfo
    "http://xc.stored.test:8080@evil.test",  # the stored host as userinfo
], ids=["host", "port", "scheme", "path", "userinfo", "lookalike"])
async def test_every_xc_move_is_refused(async_client, new_url):
    client = _client(_account())

    response = await _send(async_client, "PATCH", client, {"server_url": new_url})

    assert response.status_code == 400, response.text
    client.patch_m3u_account.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_url", [
    "http://xc.stored.test:8080",
    "http://xc.stored.test:8080/",
    "HTTP://XC.STORED.TEST:8080",
], ids=["exact", "trailing-slash", "case"])
@pytest.mark.parametrize(("method", "client_method"), _ROUTES, ids=_ROUTE_IDS)
async def test_resending_the_stored_url_needs_no_password(
    async_client, method, client_method, same_url,
):
    """The M3U modal's Save sends server_url on every edit."""
    client = _client(_account())
    body = {"name": "Renamed", "server_url": same_url, "account_type": "XC"}

    response = await _send(async_client, method, client, body)

    assert response.status_code == 200, response.text
    getattr(client, client_method).assert_awaited_once_with(1, body)


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "client_method"), _ROUTES, ids=_ROUTE_IDS)
async def test_username_only_change_needs_no_password(async_client, method, client_method):
    """The password still goes only to the stored server; the username is the
    identity half, not a destination (the vbbhy judgment for smtp_user)."""
    client = _client(_account())
    body = {"username": "other-subscriber"}

    response = await _send(async_client, method, client, body)

    assert response.status_code == 200, response.text
    getattr(client, client_method).assert_awaited_once_with(1, body)


@pytest.mark.asyncio
async def test_toggle_is_forwarded_unchanged(async_client):
    client = _client(_account())

    response = await _send(async_client, "PATCH", client, {"is_active": False})

    assert response.status_code == 200, response.text
    client.patch_m3u_account.assert_awaited_once_with(1, {"is_active": False})


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_password", [_STORED, None, ""], ids=["stored", "null", "empty"])
async def test_std_server_url_change_needs_no_password(async_client, stored_password):
    """A STD playlist URL is fetched as is: no stored password is sent to it."""
    client = _client(_account(
        account_type="STD", server_url="http://playlist.stored.test/list.m3u",
        username=None, password=stored_password,
    ))
    body = {"server_url": "http://playlist.other.test/list.m3u"}

    response = await _send(async_client, "PUT", client, body)

    assert response.status_code == 200, response.text
    client.update_m3u_account.assert_awaited_once_with(1, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_password", [None, ""], ids=["null", "empty"])
async def test_xc_with_no_stored_password_needs_none(async_client, stored_password):
    """A restored (redacted) account holds no password (bead tsbdq)."""
    client = _client(_account(password=stored_password))
    body = {"server_url": "http://xc.other.test:8080"}

    response = await _send(async_client, "PATCH", client, body)

    assert response.status_code == 200, response.text
    client.patch_m3u_account.assert_awaited_once_with(1, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("new_url", [
    None, "http://playlist.stored.test/list.m3u", "http://xc.other.test:8080",
], ids=["url-omitted", "same-url", "new-url"])
async def test_becoming_xc_with_a_stored_password_needs_it_again(async_client, new_url):
    """A STD account never sent its stored password; as XC it would."""
    client = _client(_account(
        account_type="STD", server_url="http://playlist.stored.test/list.m3u",
    ))
    body = {"account_type": "XC"}
    if new_url is not None:
        body["server_url"] = new_url

    refused = await _send(async_client, "PUT", client, body)
    assert refused.status_code == 400, refused.text
    assert "send password" in refused.json()["detail"]
    client.update_m3u_account.assert_not_awaited()

    allowed = await _send(async_client, "PUT", client, {**body, "password": _TYPED})
    assert allowed.status_code == 200, allowed.text


@pytest.mark.asyncio
async def test_legacy_url_field_is_checked_too(async_client):
    """The MCP ``update_m3u_account`` tool sends ``url``, not ``server_url``."""
    client = _client(_account())

    response = await _send(async_client, "PATCH", client, {"url": "http://xc.other.test:8080"})

    assert response.status_code == 400, response.text
    client.patch_m3u_account.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_refusal_logs_no_secret_or_url(async_client, caplog):
    client = _client(_account(server_url="http://subscriber:" + _STORED + "@xc.stored.test:8080"))
    caplog.set_level("DEBUG")

    response = await _send(async_client, "PATCH", client, {"server_url": "http://xc.other.test:8080"})

    assert response.status_code == 400
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "password required for a changed server URL" in logged, (
        "the refusal's warning was not captured, so the check below proves nothing"
    )
    assert _STORED not in logged
    assert "xc.other.test" not in logged

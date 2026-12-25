"""Admins see an M3U server URL without the credentials in it (bead 5ke10).

Since bead nqob0 a caller that is not a human admin gets ``server_url`` cut
to ``scheme://host[:port]``, but a human admin (or an install with auth off)
still got the whole URL, and a standard playlist URL usually carries the
subscription's username and password in its query, path or userinfo.

What this pins:

* every account read shows the admin the URL with its credential parts
  masked (:func:`obfuscate.redact_url_credentials`, plus the short ``u`` and
  ``p`` pair): the scheme, host, path and the other query values stay, so
  the row still says where it points;
* ``server_url_redacted`` says whether what is shown differs from what is
  stored, as ``password_configured`` says whether a password is;
* the edit form shows that URL and sends it back on Save. A PUT or PATCH whose
  ``server_url`` is exactly the shown URL keeps the stored one, so an edit of
  another field never overwrites the credentials with the mask, and the ekmum
  check sees no move;
* a URL that still holds ``***REDACTED***`` but is not the shown URL (the mask
  kept while another part was edited) is refused, on create too, and
  Dispatcharr is not called.
"""
from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit, urlunsplit

import pytest

from auth.tokens import create_access_token
from models import User

# Test-only values, built so no scanner reads them as a credential.
_USER = "5ke10-" + "subscriber"
_SECRET = "5ke10-" + "query-" + "sentinel"
_STORED_PASSWORD = "5ke10-" + "stored-" + "sentinel"
_STD_URL = (
    f"http://playlist.5ke10.test:8080/get.php?username={_USER}"
    f"&password={_SECRET}&type=m3u_plus"
)
_PAIR_URL = f"http://pair.5ke10.test/list.m3u?u={_USER}&p={_SECRET}"
_USERINFO_URL = f"http://{_USER}:{_SECRET}@userinfo.5ke10.test/list.m3u"
_PLAIN_URL = "http://plain.5ke10.test/list.m3u"
_XC_URL = "http://xc.5ke10.test:8080"
_SHOWN_STD_URL = (
    "http://playlist.5ke10.test:8080/get.php?username=***REDACTED***"
    "&password=***REDACTED***&type=m3u_plus"
)


def _account(account_id: int, server_url: str, **overrides) -> dict:
    account = {
        "id": account_id,
        "name": f"Account {account_id}",
        "account_type": "STD",
        "server_url": server_url,
        "username": "",
        "password": "",
        "is_active": True,
        "profiles": [],
        "channel_groups": [],
    }
    account.update(overrides)
    return account


_ACCOUNTS = [
    _account(1, _STD_URL),
    _account(2, _PAIR_URL),
    _account(3, _USERINFO_URL),
    _account(4, _PLAIN_URL),
    _account(5, _XC_URL, account_type="XC", username=_USER, password=_STORED_PASSWORD),
]


def _client(account: dict | None = None) -> AsyncMock:
    account = account or _ACCOUNTS[0]
    client = AsyncMock()
    client.get_m3u_account.return_value = account
    client.get_m3u_accounts.return_value = list(_ACCOUNTS)
    client.create_m3u_account.return_value = account
    client.update_m3u_account.return_value = account
    client.patch_m3u_account.return_value = account
    return client


def _patches(client) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(patch("routers.m3u.get_client", return_value=client))
    stack.enter_context(patch("routers.streams.get_client", return_value=client))
    stack.enter_context(patch("routers.m3u.journal"))
    return stack


def _auth_on() -> ExitStack:
    posture = SimpleNamespace(require_auth=True, setup_complete=True)
    stack = ExitStack()
    stack.enter_context(patch("main.get_auth_settings", return_value=posture))
    stack.enter_context(patch("auth.dependencies.get_auth_settings", return_value=posture))
    return stack


def _bearer(session, username: str, *, is_admin: bool) -> dict:
    user = User(
        username=username, email=f"{username}@example.com", is_admin=is_admin,
        is_active=True, auth_provider="local",
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    return {"Authorization": f"Bearer {create_access_token(user.id, user.username)}"}


def _assert_admin_view(payload: list) -> None:
    by_id = {a["id"]: a for a in payload}

    std = urlsplit(by_id[1]["server_url"])
    assert (std.scheme, std.hostname, std.port, std.path) == (
        "http", "playlist.5ke10.test", 8080, "/get.php",
    )
    query = parse_qs(std.query)
    assert query["type"] == ["m3u_plus"]
    assert set(query) == {"username", "password", "type"}
    assert by_id[1]["server_url"] == _SHOWN_STD_URL
    assert by_id[1]["server_url_redacted"] is True

    pair = urlsplit(by_id[2]["server_url"])
    assert (pair.hostname, pair.path) == ("pair.5ke10.test", "/list.m3u")
    assert set(parse_qs(pair.query)) == {"u", "p"}
    assert by_id[2]["server_url_redacted"] is True

    userinfo = urlsplit(by_id[3]["server_url"])
    assert (userinfo.hostname, userinfo.path) == ("userinfo.5ke10.test", "/list.m3u")
    assert by_id[3]["server_url_redacted"] is True

    # Nothing to hide: shown as stored, and the flag says so.
    assert by_id[4]["server_url"] == _PLAIN_URL
    assert by_id[4]["server_url_redacted"] is False
    assert by_id[5]["server_url"] == _XC_URL
    assert by_id[5]["server_url_redacted"] is False


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_auth_off_shows_the_url_without_its_credentials(async_client):
    client = _client()
    with _patches(client):
        response = await async_client.get("/api/providers")

    assert response.status_code == 200, response.text
    assert _SECRET not in response.text
    _assert_admin_view(response.json())


@pytest.mark.asyncio
async def test_a_human_admin_sees_the_url_without_its_credentials(async_client, test_session):
    headers = _bearer(test_session, "5ke10-admin", is_admin=True)
    client = _client()
    with _patches(client), _auth_on():
        response = await async_client.get("/api/providers", headers=headers)

    assert response.status_code == 200, response.text
    assert _SECRET not in response.text
    _assert_admin_view(response.json())


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH"])
async def test_every_single_account_response_redacts_the_url(async_client, method):
    client = _client()
    body = None if method == "GET" else {"name": "Renamed"}
    with _patches(client):
        response = await async_client.request(method, "/api/m3u/accounts/1", json=body)

    assert response.status_code == 200, response.text
    assert _SECRET not in response.text
    assert response.json()["server_url"] == _SHOWN_STD_URL
    assert response.json()["server_url_redacted"] is True


@pytest.mark.asyncio
async def test_a_non_admin_is_told_the_url_is_cut(async_client, test_session):
    headers = _bearer(test_session, "5ke10-regular", is_admin=False)
    client = _client()
    with _patches(client), _auth_on():
        response = await async_client.get("/api/providers", headers=headers)

    by_id = {a["id"]: a for a in response.json()}
    assert by_id[1]["server_url"] == "http://playlist.5ke10.test:8080"
    assert by_id[1]["server_url_redacted"] is True
    assert by_id[5]["server_url_redacted"] is False


# ---------------------------------------------------------------------------
# Writes: the shown URL sent back keeps the stored one
# ---------------------------------------------------------------------------
_WRITES = [("PUT", "update_m3u_account"), ("PATCH", "patch_m3u_account")]
_WRITE_IDS = [m for m, _ in _WRITES]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "client_method"), _WRITES, ids=_WRITE_IDS)
async def test_the_shown_url_sent_back_keeps_the_stored_one(async_client, method, client_method):
    client = _client()
    body = {"name": "Renamed", "server_url": _SHOWN_STD_URL}
    with _patches(client):
        response = await async_client.request(method, "/api/m3u/accounts/1", json=body)

    assert response.status_code == 200, response.text
    getattr(client, client_method).assert_awaited_once_with(
        1, {"name": "Renamed", "server_url": _STD_URL},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "client_method"), _WRITES, ids=_WRITE_IDS)
async def test_a_new_whole_url_is_forwarded_as_typed(async_client, method, client_method):
    client = _client()
    typed = f"http://playlist.5ke10.test:8080/get.php?username={_USER}&password=other"
    with _patches(client):
        response = await async_client.request(
            method, "/api/m3u/accounts/1", json={"server_url": typed},
        )

    assert response.status_code == 200, response.text
    getattr(client, client_method).assert_awaited_once_with(1, {"server_url": typed})


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "client_method"), _WRITES, ids=_WRITE_IDS)
async def test_an_xc_echo_is_not_a_move_and_needs_no_password(async_client, method, client_method):
    """The ekmum check compares the kept URL, so the echo is not a new server."""
    stored = f"http://{_USER}:{_SECRET}@xc.5ke10.test:8080"
    account = _account(6, stored, account_type="XC", username=_USER, password=_STORED_PASSWORD)
    client = _client(account)
    with _patches(client):
        shown = (await async_client.get("/api/m3u/accounts/6")).json()["server_url"]
        assert _SECRET not in shown
        response = await async_client.request(
            method, "/api/m3u/accounts/6", json={"server_url": shown},
        )

    assert response.status_code == 200, response.text
    getattr(client, client_method).assert_awaited_once_with(6, {"server_url": stored})


_EDITED_WITH_MASK = (
    "http://elsewhere.5ke10.test:8080/get.php?username=***REDACTED***"
    "&password=***REDACTED***&type=m3u_plus"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "client_method"),
    [
        ("POST", "/api/m3u/accounts", "create_m3u_account"),
        ("PUT", "/api/m3u/accounts/1", "update_m3u_account"),
        ("PATCH", "/api/m3u/accounts/1", "patch_m3u_account"),
    ],
    ids=["POST", "PUT", "PATCH"],
)
async def test_a_url_still_holding_the_mask_is_refused(async_client, method, path, client_method):
    client = _client()
    body = {"name": "Playlist", "account_type": "STD", "server_url": _EDITED_WITH_MASK}
    with _patches(client):
        response = await async_client.request(method, path, json=body)

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "server_url" in detail
    assert "***REDACTED***" in detail
    getattr(client, client_method).assert_not_awaited()


@pytest.mark.asyncio
async def test_a_stored_url_that_already_holds_the_mask_can_be_sent_back(async_client):
    """A restored row can store the mask itself; sending it back unchanged is a keep."""
    stored = "http://restored.5ke10.test/get.php?username=***REDACTED***&password=***REDACTED***"
    client = _client(_account(7, stored))
    with _patches(client):
        response = await async_client.patch(
            "/api/m3u/accounts/7", json={"server_url": stored, "is_active": False},
        )

    assert response.status_code == 200, response.text
    client.patch_m3u_account.assert_awaited_once_with(
        7, {"server_url": stored, "is_active": False},
    )


# ---------------------------------------------------------------------------
# An Xtream Codes path pair (/live/<user>/<pass>/<id>.<ext>)
# ---------------------------------------------------------------------------
# The log redaction writes the pair as the words ``user`` and ``pass``. Shown
# that way in the edit form, an edit of another part keeps literal "user" and
# "pass" as the credentials, and nothing marks the URL as masked. The read
# shows the pair with the mask instead, so the refusal rule sees it.
_XC_PATH_URL = f"http://xcpath.5ke10.test:8080/live/{_USER}/{_SECRET}/1234.ts"
_SHOWN_XC_PATH_URL = "http://xcpath.5ke10.test:8080/live/***REDACTED***/***REDACTED***/1234.ts"


@pytest.mark.asyncio
async def test_an_xc_path_pair_is_shown_with_the_mask(async_client):
    client = _client(_account(8, _XC_PATH_URL))
    with _patches(client):
        response = await async_client.get("/api/m3u/accounts/8")

    assert response.status_code == 200, response.text
    assert _SECRET not in response.text
    assert _USER not in response.text
    assert response.json()["server_url"] == _SHOWN_XC_PATH_URL
    assert response.json()["server_url_redacted"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "client_method"), _WRITES, ids=_WRITE_IDS)
async def test_an_edited_host_with_the_masked_xc_path_is_refused(
    async_client, method, client_method,
):
    """The edit form's round trip: take the URL the read shows, change the host."""
    client = _client(_account(8, _XC_PATH_URL))
    with _patches(client):
        shown = (await async_client.get("/api/m3u/accounts/8")).json()["server_url"]
        edited = urlunsplit(urlsplit(shown)._replace(netloc="moved.5ke10.test:8080"))
        response = await async_client.request(
            method, "/api/m3u/accounts/8", json={"server_url": edited},
        )

    assert response.status_code == 400, response.text
    assert "***REDACTED***" in response.json()["detail"]
    getattr(client, client_method).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "client_method"), _WRITES, ids=_WRITE_IDS)
async def test_the_masked_xc_path_sent_back_keeps_the_stored_url(
    async_client, method, client_method,
):
    client = _client(_account(8, _XC_PATH_URL))
    with _patches(client):
        response = await async_client.request(
            method, "/api/m3u/accounts/8", json={"server_url": _SHOWN_XC_PATH_URL},
        )

    assert response.status_code == 200, response.text
    getattr(client, client_method).assert_awaited_once_with(8, {"server_url": _XC_PATH_URL})


def test_the_log_redaction_still_writes_the_words():
    """The read's mask is its own: log and settings output are unchanged."""
    from obfuscate import redact_text_url_credentials, redact_url_credentials

    assert redact_url_credentials(_XC_PATH_URL).endswith("/live/user/pass/1234.ts")
    assert redact_text_url_credentials(f"GET {_XC_PATH_URL} failed").endswith(
        "/live/user/pass/1234.ts failed"
    )

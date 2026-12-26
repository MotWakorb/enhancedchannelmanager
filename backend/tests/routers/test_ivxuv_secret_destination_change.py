"""A new destination for a stored secret needs that secret again (bead ivxuv).

``POST /api/settings`` keeps a stored secret when the body leaves it out or
sends it empty, so the Settings UI can save without ever holding it. Before
this bead that also held when the body changed where the secret is sent:
``smtp_host`` for ``smtp_password``, and the Emby, Plex and Jellyfin base URL
for their API key or token. The next send, poll or test then handed the
stored secret to the new host. An admin session, or a stolen one, could
collect secrets that no response ever returns.

Bead xb9i7 closed the same hole for the Dispatcharr URL in API key mode. These
tests pin the same rule for the four pairs here:

* a changed destination with the secret omitted or empty is a 400 that names
  the field to send, and nothing is written;
* a changed destination with the secret is saved;
* resending the stored destination needs no secret;
* with no stored secret there is nothing to protect, so a change needs none;
* the UI's full-form body and the MCP read-then-post still save.

``POST /api/settings/test-smtp`` had the same hole without even saving: it
used the stored password for whatever host the request named. It now uses the
stored password only for the stored host.

They go through real settings persistence and reload, like the xb9i7 suite.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import config


@pytest.fixture
def real_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(config, "MCP_SECRETS_DIR", tmp_path / "mcp")
    monkeypatch.setattr(config, "MCP_KEY_FILE", tmp_path / "mcp" / "api-key")
    (tmp_path / "mcp").mkdir(mode=0o700)
    config.clear_settings_cache()
    yield
    config.clear_settings_cache()


def _store(**values) -> config.DispatcharrSettings:
    stored = config.DispatcharrSettings(**values)
    config.save_settings(stored)
    config.clear_settings_cache()
    return config.get_settings()


def _app(is_admin: bool):
    from fastapi import FastAPI
    from routers import settings

    app = FastAPI()
    app.include_router(settings.router)
    app.dependency_overrides[settings._resolve_settings_admin] = lambda: is_admin
    return app


async def _post(payload: dict, *, is_admin: bool = True, path: str = "/api/settings") -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(_app(is_admin)), base_url="http://test"
    ) as client:
        response = await client.post(path, json=payload)
    config.clear_settings_cache()
    return response


async def _get(*, is_admin: bool = True) -> dict:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(_app(is_admin)), base_url="http://test"
    ) as client:
        response = await client.get("/api/settings")
    assert response.status_code == 200, response.text
    return response.json()


async def _save(payload: dict, *, is_admin: bool = True) -> config.DispatcharrSettings:
    response = await _post(payload, is_admin=is_admin)
    assert response.status_code == 200, response.text
    return config.get_settings()


# (destination field, secret field, stored destination, new destination)
_PAIRS = [
    ("smtp_host", "smtp_password", "smtp.stored.test", "smtp.other.test"),
    ("emby_base_url", "emby_api_key", "http://emby.stored.test:8096", "http://emby.other.test:8096"),
    ("plex_base_url", "plex_token", "http://plex.stored.test:32400", "http://plex.other.test:32400"),
    ("jellyfin_base_url", "jellyfin_api_key", "http://jellyfin.stored.test:8096", "http://jellyfin.other.test:8096"),
]
_IDS = [pair[0] for pair in _PAIRS]

_STORED_SECRET = "<synthetic-stored-secret>"
_NEW_SECRET = "<synthetic-new-secret>"


def _install(destination: str, secret: str, stored: str, *, with_secret: bool = True):
    values = {
        "url": "http://dispatcharr.test:9191",
        "username": "admin",
        "password": "<synthetic-dispatcharr>",
        destination: stored,
    }
    if with_secret:
        values[secret] = _STORED_SECRET
    return _store(**values)


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_body", ["omitted", "empty"])
@pytest.mark.parametrize(("destination", "secret", "stored", "new"), _PAIRS, ids=_IDS)
async def test_changing_the_destination_without_the_secret_is_refused(
    real_settings, destination, secret, stored, new, secret_body,
):
    _install(destination, secret, stored)
    before = config.CONFIG_FILE.read_bytes()
    body = {destination: new}
    if secret_body == "empty":
        body[secret] = ""
    rebuild = AsyncMock()

    with patch(
        "routers.settings._rebuild_background_services_after_settings_change", rebuild,
    ):
        refused = await _post(body)

    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    assert f"send {secret} with the new {destination}" in detail
    assert config.CONFIG_FILE.read_bytes() == before, "a refused save wrote settings"
    rebuild.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("destination", "secret", "stored", "new"), _PAIRS, ids=_IDS)
async def test_changing_the_destination_with_the_secret_is_saved(
    real_settings, destination, secret, stored, new,
):
    _install(destination, secret, stored)

    reloaded = await _save({destination: new, secret: _NEW_SECRET})

    assert getattr(reloaded, destination) == new
    assert getattr(reloaded, secret) == _NEW_SECRET


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_body", ["omitted", "empty"])
@pytest.mark.parametrize(("destination", "secret", "stored", "new"), _PAIRS, ids=_IDS)
async def test_resending_the_stored_destination_needs_no_secret(
    real_settings, destination, secret, stored, new, secret_body,
):
    _install(destination, secret, stored)
    body = {destination: stored, "theme": "light"}
    if secret_body == "empty":
        body[secret] = ""

    reloaded = await _save(body)

    assert reloaded.theme == "light"
    assert getattr(reloaded, destination) == stored
    assert getattr(reloaded, secret) == _STORED_SECRET


@pytest.mark.asyncio
@pytest.mark.parametrize(("destination", "secret", "stored", "new"), _PAIRS, ids=_IDS)
async def test_with_no_stored_secret_a_new_destination_needs_none(
    real_settings, destination, secret, stored, new,
):
    """Nothing stored, nothing to send to the new host. An SMTP relay without
    auth, or a media server being set up, must stay editable."""
    _install(destination, secret, stored, with_secret=False)

    reloaded = await _save({destination: new})

    assert getattr(reloaded, destination) == new
    assert getattr(reloaded, secret) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(("destination", "secret", "stored", "new"), _PAIRS, ids=_IDS)
async def test_clearing_the_destination_needs_no_secret_and_a_later_new_one_does(
    real_settings, destination, secret, stored, new,
):
    """An empty destination sends the secret nowhere, so turning an integration
    off needs no secret. The secret stays stored, so pointing it at a host
    again is still a change that needs it."""
    _install(destination, secret, stored)

    cleared = await _save({destination: ""})
    assert getattr(cleared, destination) == ""
    assert getattr(cleared, secret) == _STORED_SECRET

    before = config.CONFIG_FILE.read_bytes()
    refused = await _post({destination: new})
    assert refused.status_code == 400, refused.text
    assert config.CONFIG_FILE.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(("destination", "secret", "stored"), [
    pair[:3] for pair in _PAIRS if pair[0] != "smtp_host"
], ids=[pair[0] for pair in _PAIRS if pair[0] != "smtp_host"])
async def test_a_base_url_that_normalizes_to_the_stored_one_is_not_a_change(
    real_settings, destination, secret, stored,
):
    """The save normalizes a base URL (path and trailing slash dropped); a
    value that lands on the stored one goes nowhere new."""
    _install(destination, secret, stored)

    reloaded = await _save({destination: stored + "/"})

    assert getattr(reloaded, destination) == stored
    assert getattr(reloaded, secret) == _STORED_SECRET


@pytest.mark.asyncio
@pytest.mark.parametrize("new_host", [
    "SMTP.STORED.TEST",
    "smtp.stored.test.",
], ids=["case", "trailing-dot"])
async def test_an_smtp_host_differing_only_in_case_or_a_trailing_dot_is_a_change(
    real_settings, new_host,
):
    """The SMTP host is compared as typed, on the page and on the server. A
    host that may resolve to the same machine still needs the password: the
    check never guesses which spellings are the same host."""
    _install("smtp_host", "smtp_password", "smtp.stored.test")
    before = config.CONFIG_FILE.read_bytes()

    refused = await _post({"smtp_host": new_host})

    assert refused.status_code == 400, refused.text
    assert "send smtp_password with the new smtp_host" in refused.json()["detail"]
    assert config.CONFIG_FILE.read_bytes() == before


# Each looks like the stored base URL to a substring or prefix check, but sends
# the request somewhere else: userinfo makes the stored host a user name, and a
# fragment hides it after the real host.
_LOOKALIKE_SUFFIXES = {
    "userinfo": lambda stored: stored + "@evil.test",
    "userinfo-no-port": lambda stored: stored.rsplit(":", 1)[0] + "@evil.test",
    "fragment": lambda stored: "http://evil.test#@" + stored.split("//", 1)[1],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", sorted(_LOOKALIKE_SUFFIXES))
@pytest.mark.parametrize(("destination", "secret", "stored"), [
    pair[:3] for pair in _PAIRS if pair[0] != "smtp_host"
], ids=[pair[0] for pair in _PAIRS if pair[0] != "smtp_host"])
async def test_a_base_url_that_only_contains_the_stored_one_is_a_change(
    real_settings, destination, secret, stored, shape,
):
    _install(destination, secret, stored)
    before = config.CONFIG_FILE.read_bytes()

    refused = await _post({destination: _LOOKALIKE_SUFFIXES[shape](stored)})

    assert refused.status_code == 400, refused.text
    assert f"send {secret} with the new {destination}" in refused.json()["detail"]
    assert config.CONFIG_FILE.read_bytes() == before


@pytest.mark.asyncio
async def test_no_refusal_or_log_line_carries_a_secret_value(real_settings, caplog):
    """The 400 and its warning name fields, never values: neither the stored
    secrets nor one the same request did send."""
    _store(**{
        "url": "http://dispatcharr.test:9191",
        **{destination: stored for destination, _, stored, _ in _PAIRS},
        **{secret: f"{_STORED_SECRET}-{secret}" for _, secret, _, _ in _PAIRS},
    })
    body = {destination: new for destination, _, _, new in _PAIRS}
    body["smtp_password"] = _NEW_SECRET  # sent, so SMTP is not refused
    caplog.set_level("DEBUG")

    refused = await _post(body)

    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    assert "emby_api_key" in detail and "smtp_password" not in detail
    assert any(
        "secret(s) required for a changed destination" in record.getMessage()
        for record in caplog.records
    ), "the refusal's warning was not captured, so the check below proves nothing"
    logged = "\n".join(record.getMessage() for record in caplog.records)
    for value in [_NEW_SECRET, *(f"{_STORED_SECRET}-{secret}" for _, secret, _, _ in _PAIRS)]:
        assert value not in detail, value
        assert value not in logged, value


@pytest.mark.asyncio
async def test_every_missing_secret_is_named_in_one_refusal(real_settings):
    _store(**{
        "url": "http://dispatcharr.test:9191",
        **{destination: stored for destination, _, stored, _ in _PAIRS},
        **{secret: _STORED_SECRET for _, secret, _, _ in _PAIRS},
    })
    before = config.CONFIG_FILE.read_bytes()

    refused = await _post({destination: new for destination, _, _, new in _PAIRS})

    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    for destination, secret, _, _ in _PAIRS:
        assert f"send {secret} with the new {destination}" in detail
    assert config.CONFIG_FILE.read_bytes() == before


@pytest.mark.asyncio
async def test_one_sent_secret_does_not_cover_another_destination(real_settings):
    _store(
        smtp_host="smtp.stored.test", smtp_password=_STORED_SECRET,
        emby_base_url="http://emby.stored.test:8096", emby_api_key=_STORED_SECRET,
    )
    before = config.CONFIG_FILE.read_bytes()

    refused = await _post({
        "smtp_host": "smtp.other.test",
        "emby_base_url": "http://emby.other.test:8096",
        "smtp_password": _NEW_SECRET,
    })

    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    assert "emby_api_key" in detail
    assert "smtp_password" not in detail
    assert config.CONFIG_FILE.read_bytes() == before


# ---------------------------------------------------------------------------
# The UI's full-form body and the MCP read-then-post.
# ---------------------------------------------------------------------------

def _install_every_pair():
    return _store(**{
        "url": "http://dispatcharr.test:9191",
        "username": "admin",
        "password": "<synthetic-dispatcharr>",
        "smtp_user": "relay@example.test",
        "smtp_from_email": "ecm@example.test",
        "emby_enabled": True,
        "plex_enabled": True,
        "jellyfin_enabled": True,
        **{destination: stored for destination, _, stored, _ in _PAIRS},
        **{secret: _STORED_SECRET for _, secret, _, _ in _PAIRS},
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("is_admin", [True, False], ids=["admin-ui", "non-admin-mcp"])
async def test_full_form_read_then_post_still_saves(real_settings, is_admin):
    """The Settings UI and the MCP ``set_m3u_account_priority`` tool GET the
    settings and POST the whole blob back with no secret in it. That resends
    every destination unchanged, so it saves and keeps every secret. The MCP
    principal reads as non-admin on this endpoint, and since bead 69z37 a
    non-admin may change no field, so its round trip echoes the blob as read."""
    before = _install_every_pair().model_dump()
    body = await _get(is_admin=is_admin)
    expected_priorities = {"7": 5} if is_admin else before["m3u_account_priorities"]
    body["m3u_account_priorities"] = expected_priorities

    reloaded = await _save(body, is_admin=is_admin)

    after = reloaded.model_dump()
    assert after["m3u_account_priorities"] == expected_priorities
    drift = {
        k: (after[k], before[k]) for k in before
        if k != "m3u_account_priorities" and after[k] != before[k]
    }
    assert drift == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("destination", "secret", "stored", "new"), _PAIRS, ids=_IDS)
async def test_full_form_body_with_a_new_destination_follows_the_rule(
    real_settings, destination, secret, stored, new,
):
    """The UI's Save sends the whole form, with the secret only when typed."""
    _install_every_pair()
    body = await _get()
    body[destination] = new

    before = config.CONFIG_FILE.read_bytes()
    refused = await _post(body)
    assert refused.status_code == 400, refused.text
    assert config.CONFIG_FILE.read_bytes() == before

    reloaded = await _save({**body, secret: _NEW_SECRET})
    assert getattr(reloaded, destination) == new
    assert getattr(reloaded, secret) == _NEW_SECRET


# ---------------------------------------------------------------------------
# POST /api/settings/test-smtp: the stored password only for the stored host.
# (``async_client`` only for its database: the outbound-test admin gate reads it.)
# ---------------------------------------------------------------------------

def _smtp_test_body(host: str, password: str = "") -> dict:
    return {
        "smtp_host": host,
        "smtp_port": 587,
        "smtp_user": "relay@example.test",
        "smtp_password": password,
        "smtp_from_email": "ecm@example.test",
        "smtp_use_tls": True,
        "smtp_use_ssl": False,
        "to_email": "recipient@example.test",
    }


def _smtp_install():
    return _store(
        smtp_host="smtp.stored.test",
        smtp_user="relay@example.test",
        smtp_password=_STORED_SECRET,
        smtp_from_email="ecm@example.test",
    )


@pytest.mark.asyncio
async def test_smtp_test_against_another_host_does_not_send_the_stored_password(real_settings, async_client):
    _smtp_install()
    server = MagicMock()

    with patch("smtplib.SMTP", return_value=server) as smtp:
        response = await _post(_smtp_test_body("smtp.other.test"), path="/api/settings/test-smtp")

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["success"] is False
    assert "Enter the SMTP password" in result["message"]
    smtp.assert_not_called()
    server.login.assert_not_called()


@pytest.mark.asyncio
async def test_smtp_test_against_another_host_uses_a_typed_password(real_settings, async_client, smtp_host_resolves):
    _smtp_install()
    server = MagicMock()

    with patch("smtplib.SMTP", return_value=server):
        response = await _post(
            _smtp_test_body("smtp.other.test", _NEW_SECRET), path="/api/settings/test-smtp",
        )

    assert response.json()["success"] is True, response.text
    server.login.assert_called_once_with("relay@example.test", _NEW_SECRET)


@pytest.mark.asyncio
async def test_smtp_test_against_the_stored_host_still_uses_the_stored_password(
    real_settings, async_client, smtp_host_resolves,
):
    """gh-380: the UI never holds the stored password, so a test of the saved
    host must still authenticate with it."""
    _smtp_install()
    server = MagicMock()

    with patch("smtplib.SMTP", return_value=server):
        response = await _post(_smtp_test_body("smtp.stored.test"), path="/api/settings/test-smtp")

    assert response.json()["success"] is True, response.text
    server.login.assert_called_once_with("relay@example.test", _STORED_SECRET)


@pytest.mark.asyncio
async def test_smtp_test_with_no_stored_password_tests_any_host(real_settings, async_client, smtp_host_resolves):
    _store(smtp_host="smtp.stored.test", smtp_from_email="ecm@example.test")
    server = MagicMock()

    with patch("smtplib.SMTP", return_value=server):
        response = await _post(_smtp_test_body("smtp.other.test"), path="/api/settings/test-smtp")

    assert response.json()["success"] is True, response.text
    server.login.assert_not_called()


def _smtp_ssl_test_body(host: str, password: str = "") -> dict:
    return {**_smtp_test_body(host, password), "smtp_port": 465, "smtp_use_tls": False, "smtp_use_ssl": True}


@pytest.mark.asyncio
async def test_smtp_ssl_test_against_another_host_does_not_send_the_stored_password(
    real_settings, async_client,
):
    _smtp_install()
    server = MagicMock()

    with patch("smtplib.SMTP_SSL", return_value=server) as smtp_ssl, \
         patch("smtplib.SMTP") as smtp:
        response = await _post(_smtp_ssl_test_body("smtp.other.test"), path="/api/settings/test-smtp")

    result = response.json()
    assert result["success"] is False, response.text
    assert "Enter the SMTP password" in result["message"]
    smtp_ssl.assert_not_called()
    smtp.assert_not_called()
    server.login.assert_not_called()


@pytest.mark.asyncio
async def test_smtp_ssl_test_against_the_stored_host_uses_the_stored_password(
    real_settings, async_client, smtp_host_resolves,
):
    # Stored on the SSL port: since bead sx6mj a new port needs the password.
    _store(
        smtp_host="smtp.stored.test",
        smtp_port=465,
        smtp_user="relay@example.test",
        smtp_password=_STORED_SECRET,
        smtp_from_email="ecm@example.test",
    )
    server = MagicMock()

    with patch("smtplib.SMTP_SSL", return_value=server) as smtp_ssl:
        response = await _post(_smtp_ssl_test_body("smtp.stored.test"), path="/api/settings/test-smtp")

    assert response.json()["success"] is True, response.text
    smtp_ssl.assert_called_once()
    server.login.assert_called_once_with("relay@example.test", _STORED_SECRET)


@pytest.mark.asyncio
async def test_smtp_ssl_test_against_another_host_uses_a_typed_password(
    real_settings, async_client, smtp_host_resolves,
):
    _smtp_install()
    server = MagicMock()

    with patch("smtplib.SMTP_SSL", return_value=server):
        response = await _post(
            _smtp_ssl_test_body("smtp.other.test", _NEW_SECRET), path="/api/settings/test-smtp",
        )

    assert response.json()["success"] is True, response.text
    server.login.assert_called_once_with("relay@example.test", _NEW_SECRET)


# ---------------------------------------------------------------------------
# GET reports whether an SMTP password is stored, so the UI can ask for it.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "expected"), [(_STORED_SECRET, True), ("", False)])
async def test_get_reports_whether_an_smtp_password_is_stored(real_settings, stored, expected):
    _store(smtp_host="smtp.stored.test", smtp_password=stored)

    body = await _get()

    assert body["smtp_password_configured"] is expected
    assert "smtp_password" not in body

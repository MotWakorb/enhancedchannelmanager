"""Test Connection with a blank API key tests the stored key (bead 3if4m).

The Dispatcharr connection dialog in API key mode says a blank key field keeps
the stored key, and the save honours that, but ``POST /api/settings/test``
refused a blank key. Save needs a passed test, so the hint was unkeepable.

The test now uses the stored key, server-side, when the request names the
same Dispatcharr destination the stored settings do and the install already
signs in with an API key. "Same destination" is :func:`destination_changed`,
the comparison the save's xb9i7 rule and every secret-destination check use,
so a URL change still needs the key typed: the stored key is never sent to a
host the operator has not given it for. The key itself never leaves the
server: it is not in the response.

These go through real settings persistence, like the xb9i7 suite.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import config

STORED_URL = "http://dispatcharr.test:9191"
STORED_KEY = "<synthetic-stored-key-3if4m>"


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


def _store(**values) -> None:
    config.save_settings(config.DispatcharrSettings(**values))
    config.clear_settings_cache()


def _api_key_install(**overrides) -> None:
    values = {"url": STORED_URL, "auth_method": "api_key", "dispatcharr_api_key": STORED_KEY}
    values.update(overrides)
    _store(**values)


def _upstream(status_code: int = 200) -> AsyncMock:
    """The patched ``httpx.AsyncClient`` the handler opens for its probe."""
    response = MagicMock()
    response.status_code = status_code
    upstream = AsyncMock()
    upstream.__aenter__ = AsyncMock(return_value=upstream)
    upstream.__aexit__ = AsyncMock(return_value=False)
    upstream.get = AsyncMock(return_value=response)
    # The version and live-status probes run through DispatcharrClient on the
    # same patched class; make them inconclusive so the verdict is the probe's.
    upstream.request = AsyncMock(side_effect=httpx.ConnectError("synthetic"))
    return upstream


async def _test(payload: dict, upstream: AsyncMock) -> httpx.Response:
    from fastapi import FastAPI
    from routers import settings

    app = FastAPI()
    app.include_router(settings.router)
    # The route's human-admin gate is pinned by the i4qrp suite.
    app.dependency_overrides[settings.RequireHumanAdminForOutboundTest.dependency] = lambda: None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        with patch("httpx.AsyncClient", return_value=upstream):
            return await client.post("/api/settings/test", json=payload)


def _sent_key(upstream: AsyncMock) -> str:
    return upstream.get.await_args.kwargs["headers"]["X-API-Key"]


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    STORED_URL,
    # Normalizes to the stored destination: not a move under destination_changed.
    STORED_URL + "/",
    "HTTP://dispatcharr.test:9191/some/path",
], ids=["as-stored", "trailing-slash", "path-and-scheme-case"])
async def test_a_blank_key_with_the_same_url_tests_the_stored_key(real_settings, url):
    _api_key_install()
    upstream = _upstream(200)

    response = await _test({"url": url, "auth_method": "api_key", "dispatcharr_api_key": ""}, upstream)

    assert response.status_code == 200, response.text
    assert response.json()["success"] is True
    assert _sent_key(upstream) == STORED_KEY
    assert upstream.get.await_args.args[0] == STORED_URL + "/api/accounts/users/me/"


@pytest.mark.asyncio
async def test_a_blank_key_tests_a_legacy_stored_key(real_settings):
    """An install whose key sits only in the legacy ``api_key`` field (bd-jmi1c)."""
    _store(url=STORED_URL, auth_method="api_key", api_key=STORED_KEY)
    upstream = _upstream(200)

    response = await _test({"url": STORED_URL, "auth_method": "api_key"}, upstream)

    assert response.json()["success"] is True
    assert _sent_key(upstream) == STORED_KEY


@pytest.mark.asyncio
async def test_a_typed_key_wins_over_the_stored_key(real_settings):
    _api_key_install()
    upstream = _upstream(200)

    await _test(
        {"url": STORED_URL, "auth_method": "api_key", "dispatcharr_api_key": "<synthetic-typed-key>"},
        upstream,
    )

    assert _sent_key(upstream) == "<synthetic-typed-key>"


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "http://other.test:9191",
    "http://dispatcharr.test:9192",
    "https://dispatcharr.test:9191",
    "http://user@dispatcharr.test:9191",
], ids=["new-host", "new-port", "new-scheme", "new-userinfo"])
async def test_a_blank_key_with_a_changed_url_is_refused(real_settings, url):
    _api_key_install()
    upstream = _upstream(200)

    response = await _test({"url": url, "auth_method": "api_key", "dispatcharr_api_key": ""}, upstream)

    body = response.json()
    assert body["success"] is False
    assert body["message"] == "API key is required when changing the Dispatcharr URL"
    upstream.get.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [
    {"url": STORED_URL, "auth_method": "api_key"},
    {"url": STORED_URL, "auth_method": "password", "username": "admin",
     "password": "<synthetic-password>", "dispatcharr_api_key": STORED_KEY},
], ids=["no-stored-key", "stored-mode-is-password"])
async def test_a_blank_key_without_a_stored_api_key_install_is_refused(real_settings, stored):
    """A password-mode install must type a key to switch (the save refuses a
    switch without one), so a stale stored key is not tested either."""
    _store(**stored)
    upstream = _upstream(200)

    response = await _test({"url": STORED_URL, "auth_method": "api_key"}, upstream)

    body = response.json()
    assert body["success"] is False
    assert body["message"] == "API key is required"
    upstream.get.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [200, 401, 403, 500])
async def test_the_stored_key_is_never_echoed(real_settings, status_code):
    _api_key_install()
    upstream = _upstream(status_code)

    response = await _test({"url": STORED_URL, "auth_method": "api_key"}, upstream)

    assert _sent_key(upstream) == STORED_KEY
    assert STORED_KEY not in response.text
    assert "synthetic-stored-key" not in response.text

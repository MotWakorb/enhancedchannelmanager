"""A media server request's debug line names the real server (bead mqxyj).

The Emby, Plex and Jellyfin clients logged ``[<SERVER>] GET %s`` through
``redact_media_diagnostic``, which goes through the debug-bundle obfuscator and
replaces every host with ``example.com:80``. A base URL of
``http://url-user:url-pass@media.example.com:8096`` was logged as
``http://example.com:80/Sessions``, so the line could not say which server was
called. The Settings test-connection debug lines did the same with the base
URL the operator typed. They now log only the server's scheme, host and port
(``media_server_origin``) plus the endpoint path the code requested; the
userinfo, path, query and fragment of the URL are dropped, so no key, token or
registered value can reach the line.

Values are synthetic (docs/pytest_conventions.md).
"""
from __future__ import annotations

import re
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import httpx
import pytest

import log_utils
from media_connection_errors import media_server_origin

USER = "mqxyjuser"
PASSWORD = "mqxyjPass7Q"
API_KEY = "mqxyj-api-key-K9"
REGISTERED = "mqxyj&Reg=Val8"
HOSTNAME = "media-mqxyj.example.test"
HOST = f"{HOSTNAME}:8096"
BASE = f"http://{USER}:{PASSWORD}@{HOST}"


@pytest.fixture(autouse=True)
def registered_value():
    log_utils._reset_sensitive_values_for_tests()
    log_utils.register_sensitive_values(REGISTERED)
    yield
    log_utils._reset_sensitive_values_for_tests()


def _logged_url(line: str):
    match = re.search(r"[a-z]+://\S+", line)
    assert match, line
    return urlsplit(match.group(0))


def _assert_clean_with_host(line: str, path: str) -> None:
    for value in (USER, PASSWORD, API_KEY, REGISTERED, "Val8"):
        assert value not in line, line
    url = _logged_url(line)
    assert (url.hostname, url.port) == (HOSTNAME, 8096), line
    assert url.path.startswith(path), line


@pytest.mark.parametrize(
    "url",
    [
        f"{BASE}/Sessions",
        f"http://{HOST}/Sessions?api_key={API_KEY}",
        f"http://{HOST}/Sessions?X-Plex-Token={API_KEY}",
        f"http://{HOST}/{REGISTERED}/Sessions",
        f"http://{USER}:{API_KEY}@{HOST}/library#{API_KEY}",
    ],
    ids=["userinfo", "api-key-query", "plex-token-query", "registered-path", "key-as-password"],
)
def test_media_server_origin_keeps_only_scheme_host_and_port(url):
    out = media_server_origin(url)
    assert out == f"http://{HOST}"
    _assert_clean_with_host(out, "")


def test_media_server_origin_keeps_a_bracketed_ipv6_host():
    out = media_server_origin(f"http://{USER}:{PASSWORD}@[fd00::5]:8096/Sessions")
    assert out == "http://[fd00::5]:8096"


@pytest.mark.parametrize("url", ["", "http://", f"http://{USER}:{PASSWORD}@bad host/x", "not a url at all"])
def test_media_server_origin_withholds_a_url_it_cannot_parse(url):
    assert media_server_origin(url) == "[URL withheld]"


def test_media_server_origin_withholds_when_the_formatter_fails():
    with patch("log_utils.journal_url_origin", side_effect=RuntimeError("boom")):
        assert media_server_origin(f"{BASE}/Sessions") == "[URL withheld]"


async def _get_lines(client, call, logger_name: str, prefix: str, caplog) -> list[str]:
    request = AsyncMock(side_effect=httpx.ConnectError("refused"))
    try:
        with patch.object(client._client, "request", request), \
                caplog.at_level("DEBUG", logger=logger_name):
            with pytest.raises(Exception):
                await call()
    finally:
        await client.close()
    lines = [r.getMessage() for r in caplog.records
             if r.name == logger_name and r.getMessage().startswith(prefix)]
    assert lines
    return lines


@pytest.mark.asyncio
async def test_jellyfin_sessions_get_names_the_real_server(caplog):
    from jellyfin_client import JellyfinClient

    client = JellyfinClient(base_url=BASE, api_key=API_KEY)
    for line in await _get_lines(client, client.get_sessions, "jellyfin_client", "[JELLYFIN] GET", caplog):
        _assert_clean_with_host(line, "/Sessions")


@pytest.mark.asyncio
async def test_emby_sessions_get_names_the_real_server(caplog):
    from emby_client import EmbyClient

    client = EmbyClient(base_url=BASE, api_key=API_KEY)
    for line in await _get_lines(client, client.get_sessions, "emby_client", "[EMBY] GET", caplog):
        _assert_clean_with_host(line, "/Sessions")


@pytest.mark.asyncio
async def test_plex_get_names_the_real_server(caplog):
    from plex_client import PlexClient

    client = PlexClient(base_url=BASE, api_key=API_KEY)
    for line in await _get_lines(client, client.get_sessions, "plex_client", "[PLEX] GET", caplog):
        _assert_clean_with_host(line, "/status/sessions")


@pytest.mark.parametrize(
    "route,body",
    [
        ("emby", {"base_url": f"{BASE}", "api_key": API_KEY}),
        ("plex", {"base_url": f"{BASE}", "token": API_KEY}),
        ("jellyfin", {"base_url": f"{BASE}", "api_key": API_KEY}),
    ],
)
def test_settings_test_connection_debug_line_names_the_real_server(route, body, caplog):
    import asyncio

    from routers import settings as settings_router

    request_model = {
        "emby": settings_router.EmbyTestConnectionRequest,
        "plex": settings_router.PlexTestConnectionRequest,
        "jellyfin": settings_router.JellyfinTestConnectionRequest,
    }[route]
    handler = getattr(settings_router, f"test_{route}_connection")
    with patch.object(settings_router, "_sanitize_base_url", return_value=(None, "stop here")), \
            caplog.at_level("DEBUG", logger="routers.settings"):
        asyncio.run(handler(request_model(**body)))
    lines = [r.getMessage() for r in caplog.records
             if r.name == "routers.settings" and "test-connection - base_url=" in r.getMessage()]
    assert lines
    for line in lines:
        _assert_clean_with_host(line, "")

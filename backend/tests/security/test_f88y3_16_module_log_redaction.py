"""Seven non-router modules log no raw exception text or credential URL
(enhancedchannelmanager-f88y3.16, slice C1).

SEC-7 (S7-5) ran the widened f88y3.13 log guard over the modules outside
``routers/`` and found raw exception logging in ``main``, ``stream_prober``,
``bandwidth_tracker``, ``channel_pipeline_executor``, the Jellyfin and Plex
clients and the Discord alert method: ``logger.exception`` (whose traceback is
the original, unscrubbed one), ``exc_info=True`` and the exception as a bare
``%s`` argument. Stream URLs reach ``stream_prober``'s logs through exception
text, and an Xtream Codes URL carries the account pair in its path. The
persistent JSON handler scrubs, but stdout (the docker log) does not.

The static guard covers all seven modules (see
``test_f88y3_13_delegated_log_redaction.GUARDED_MODULES``). The tests below
push a registered secret and an unregistered credential URL, in the exception
and its cause, through one real failing path per module, and check the URL
log lines this slice routed through the URL redactors keep the host.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import httpx
import pytest

from log_utils import register_sensitive_values
from tests.security.test_channels_router_log_redaction import SECRETS, _error
from tests.security.test_f88y3_15_router_log_redaction import (
    _str_of_exception_into_redactor,
)

C1_MODULES = sorted([
    "main.py", "stream_prober.py", "bandwidth_tracker.py", "channel_pipeline_executor.py",
    "jellyfin_client.py", "plex_client.py", "alert_methods_discord.py",
])


@pytest.mark.parametrize("module", C1_MODULES)
def test_c1_module_renders_exception_text_safely(module):
    """No ``redact_log_diagnostic(str(<caught exception>))`` (S15-3 shape):
    ``str(e)`` runs outside the redactor's ``try``."""
    from pathlib import Path

    backend = Path(__file__).resolve().parents[2]
    assert _str_of_exception_into_redactor((backend / module).read_text()) == []


def _assert_scrubbed(caplog, logger_name: str, fragment: str, *, chain: bool,
                     level: str) -> None:
    records = [r for r in caplog.records if r.name == logger_name]
    matching = [r for r in records if fragment in r.getMessage()]
    assert matching, [r.getMessage()[:160] for r in records]
    for record in records:
        message = record.getMessage()
        for secret in SECRETS:
            assert secret not in message, f"{secret!r} leaked: {message[:400]!r}"
        # No raw traceback rides alongside the scrubbed one.
        assert record.exc_info is None or record.exc_info == (None, None, None)
        assert record.exc_text is None
    record = matching[0]
    message = record.getMessage()
    # The diagnostic survives, scrubbed, at the level it had before.
    assert "outer-marker" in message
    if chain:
        assert "Traceback" in message and "cause-marker" in message
    assert record.levelname == level


# -- main -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_main_validation_handler_never_reads_the_body(caplog):
    """Beads 73cht / lz2ef: the handler logs the declared size, not a read.

    It used to read the body to log its length, which is where a read error
    (this test's former subject) could leak; it no longer reads it at all.
    """
    from fastapi.exceptions import RequestValidationError

    from main import validation_exception_handler

    request = MagicMock()
    request.url.path = "/api/channels"
    request.method = "POST"
    request.headers = {"content-type": "application/json", "content-length": "17"}
    request.body = AsyncMock(side_effect=_error())

    with caplog.at_level("DEBUG", logger="main"):
        response = await validation_exception_handler(request, RequestValidationError([]))

    assert response.status_code == 422
    request.body.assert_not_awaited()
    assert "content-length: 17" in caplog.text


# -- stream_prober ----------------------------------------------------------

@pytest.mark.asyncio
async def test_stream_prober_page_fetch_failure_hides_the_xtream_pair(caplog):
    """The exception quotes a stream URL with an unregistered Xtream pair."""
    from stream_prober import StreamProber

    client = MagicMock()
    client.get_streams = AsyncMock(side_effect=_error())
    prober = StreamProber(client)

    with caplog.at_level("DEBUG", logger="stream_prober"):
        streams = await prober._fetch_all_streams()

    assert streams == []
    _assert_scrubbed(caplog, "stream_prober", "[STREAM-PROBE] Failed to fetch streams page",
                     chain=False, level="ERROR")


# -- bandwidth_tracker ------------------------------------------------------

@pytest.mark.asyncio
async def test_bandwidth_tracker_stats_fetch_failure_is_scrubbed(caplog):
    from bandwidth_tracker import BandwidthTracker

    client = MagicMock()
    client.settings = SimpleNamespace(use_ws_channel_stats=False)
    client.get_channel_stats = AsyncMock(side_effect=_error())
    tracker = BandwidthTracker(client, poll_interval=10)

    with caplog.at_level("DEBUG", logger="bandwidth_tracker"):
        await tracker._collect_stats()

    _assert_scrubbed(caplog, "bandwidth_tracker",
                     "[BANDWIDTH] Failed to fetch stats from Dispatcharr",
                     chain=False, level="WARNING")


# -- channel_pipeline_executor ---------------------------------------------

def _executor(client):
    from channel_pipeline_executor import ActionExecutor

    return ActionExecutor(client, existing_channels=[], existing_groups=[])


@pytest.mark.asyncio
async def test_executor_channel_stream_seed_failure_is_scrubbed(caplog):
    client = MagicMock()
    client.get_channel_streams = AsyncMock(side_effect=_error())
    executor = _executor(client)

    with caplog.at_level("DEBUG", logger="channel_pipeline_executor"):
        await executor._ensure_channel_m3u_counts(42)

    _assert_scrubbed(caplog, "channel_pipeline_executor",
                     "[AUTO-CREATE-EXEC] Failed to fetch streams for channel 42",
                     chain=False, level="DEBUG")


LOGO_URL = (
    "http://lu16:lp16secret@logos-f88y316.example/l.png?username=xcu16&password=xcp16secret"
)


@pytest.mark.asyncio
async def test_executor_logo_url_logs_keep_the_host_not_the_credentials(caplog):
    """The logo cache-hit line and the create-failure host line (URL sites)."""
    client = MagicMock()
    client.find_logo_by_url = AsyncMock(return_value=None)
    client.create_logo = AsyncMock(side_effect=RuntimeError("create refused"))
    executor = _executor(client)

    with caplog.at_level("DEBUG", logger="channel_pipeline_executor"):
        await executor._resolve_logo_id(LOGO_URL, "Logo")
        executor._logo_cache[LOGO_URL] = 7
        assert await executor._resolve_logo_id(LOGO_URL, "Logo") == 7

    messages = [r.getMessage() for r in caplog.records
                if r.name == "channel_pipeline_executor"]
    assert any("Cache hit" in m for m in messages), messages
    assert any("Failed to create logo from host" in m for m in messages), messages
    for message in messages:
        for secret in ("lp16secret", "xcp16secret", "lu16:", "xcu16"):
            assert secret not in message, message
    hit = next(m for m in messages if "Cache hit" in m)
    host_line = next(m for m in messages if "Failed to create logo from host" in m)
    assert "logos-f88y316.example" in hit
    assert "logos-f88y316.example" in host_line


# Registered (process-lifetime) value placed where the structural URL rules do
# not look: an ordinary path segment and a non-credential query key (S16-2).
REGISTERED_URL_VALUE = "RegPathSeg-f88y316-77aa"
register_sensitive_values(REGISTERED_URL_VALUE)


@pytest.mark.asyncio
@pytest.mark.parametrize("logo_url", [
    "http://lg16.example/" + REGISTERED_URL_VALUE + "/l.png",
    "http://lg16.example/l?k=" + REGISTERED_URL_VALUE,
    # Protocol-relative: no scheme, so the URL rules alone never saw it (S16-4).
    "//lgu16:lgp16secret@lg16.example/x.png",
], ids=["path-segment", "query-k", "protocol-relative"])
async def test_executor_logo_cache_hit_masks_registered_and_schemeless(caplog, logo_url):
    executor = _executor(MagicMock())
    executor._logo_cache[logo_url] = 7

    with caplog.at_level("DEBUG", logger="channel_pipeline_executor"):
        assert await executor._resolve_logo_id(logo_url, "Logo") == 7

    hit = next(r.getMessage() for r in caplog.records
               if r.name == "channel_pipeline_executor" and "Cache hit" in r.getMessage())
    for secret in (REGISTERED_URL_VALUE, "lgp16secret", "lgu16:"):
        assert secret not in hit, hit
    assert "lg16.example" in hit


_UNPARSABLE = "[unparsable host]"


@pytest.mark.parametrize(("url", "expected"), [
    # A "/" inside the password ends urlsplit's netloc early (S16-4).
    ("http://user:pa/ss@host.example/x", _UNPARSABLE),
    ("//u:p@host.example/x.png", "host.example"),
    ("http://u:p@[2001:db8::1]:8443/x.png", "[2001:db8::1]:8443"),
    ("http://[::1]/x.png", "[::1]"),
    ("http://host.example/a@b/c.png", "host.example"),
    ("http://u%40x:p%40ss@host.example:81/x.png", "host.example:81"),
    ("not a url", _UNPARSABLE),
    ("http:///x.png", _UNPARSABLE),
])
def test_url_host_for_log_keeps_only_host_and_port(url, expected):
    from channel_pipeline_executor import _url_host_for_log

    assert _url_host_for_log(url) == expected


# -- main: startup URL lines (S16-1, S16-2) --------------------------------

@pytest.mark.parametrize(("url", "secrets", "host"), [
    ("http://admin:pw@dispatcharr:9191", ("pw", "admin"), "dispatcharr:9191"),
    ("http://dispatcharr:9191/" + REGISTERED_URL_VALUE + "/?k=" + REGISTERED_URL_VALUE,
     (REGISTERED_URL_VALUE,), "dispatcharr:9191"),
], ids=["userinfo", "registered"])
def test_main_logs_dispatcharr_url_without_credentials(caplog, url, secrets, host):
    from main import _log_dispatcharr_url

    with caplog.at_level("DEBUG", logger="main"):
        _log_dispatcharr_url(url)

    line = next(r.getMessage() for r in caplog.records
                if r.name == "main" and r.getMessage().startswith("[MAIN] Dispatcharr URL"))
    url_part = line.split(": ", 1)[1]
    for secret in secrets:
        assert secret not in url_part, line
    assert host in url_part


@pytest.mark.parametrize(("url", "secrets", "host"), [
    ("https://ecmuser16:ecmpw16secret@ecm16.example:6100", ("ecmpw16secret", "ecmuser16"),
     "ecm16.example:6100"),
    ("https://ecm16.example:6100/" + REGISTERED_URL_VALUE, (REGISTERED_URL_VALUE,),
     "ecm16.example:6100"),
], ids=["userinfo", "registered"])
def test_main_logs_public_base_url_without_credentials(caplog, url, secrets, host):
    from main import _log_public_base_url

    with patch("config.get_public_base_url", return_value=url), \
            caplog.at_level("DEBUG", logger="main"):
        _log_public_base_url()

    line = next(r.getMessage() for r in caplog.records
                if r.name == "main" and r.getMessage().startswith("[MAIN] Public base URL"))
    for secret in secrets:
        assert secret not in line, line
    assert host in line


# -- jellyfin_client --------------------------------------------------------

@pytest.mark.asyncio
async def test_jellyfin_item_lookup_failure_is_scrubbed(caplog):
    from jellyfin_client import JellyfinClient

    client = JellyfinClient(base_url="http://jf-f88y316.example:8096", api_key="jf-key-f88y316")
    request = AsyncMock(side_effect=httpx.ConnectError(str(_error())))
    try:
        with patch.object(client._client, "request", request), \
                caplog.at_level("DEBUG", logger="jellyfin_client"):
            assert await client.get_user_item("u1", "i1") is None
    finally:
        await client.close()

    _assert_scrubbed(caplog, "jellyfin_client", "[JELLYFIN] /Users/u1/Items/i1 request failed",
                     chain=False, level="WARNING")


@pytest.mark.asyncio
async def test_jellyfin_item_get_url_keeps_host_not_userinfo(caplog):
    from jellyfin_client import JellyfinClient

    client = JellyfinClient(
        base_url="http://jfuser16:jfpass16secret@jf-f88y316.example:8096", api_key="jf-key-f88y316",
    )
    request = AsyncMock(return_value=httpx.Response(404))
    try:
        with patch.object(client._client, "request", request), \
                caplog.at_level("DEBUG", logger="jellyfin_client"):
            assert await client.get_user_item("u1", "i1") is None
    finally:
        await client.close()

    get_lines = [r.getMessage() for r in caplog.records
                 if r.name == "jellyfin_client" and r.getMessage().startswith("[JELLYFIN] GET")]
    assert get_lines
    for line in get_lines:
        assert "jfpass16secret" not in line and "jfuser16" not in line
        assert "jf-f88y316.example:8096/Users/u1/Items/i1" in line


@pytest.mark.asyncio
async def test_jellyfin_item_get_url_masks_a_registered_path_value(caplog):
    """S16-2: a registered value in the base URL path is not a structural shape."""
    from jellyfin_client import JellyfinClient

    client = JellyfinClient(
        base_url="http://jf-f88y316.example:8096/" + REGISTERED_URL_VALUE, api_key="jf-key-f88y316",
    )
    request = AsyncMock(return_value=httpx.Response(404))
    try:
        with patch.object(client._client, "request", request), \
                caplog.at_level("DEBUG", logger="jellyfin_client"):
            assert await client.get_user_item("u1", "i1") is None
    finally:
        await client.close()

    get_lines = [r.getMessage() for r in caplog.records
                 if r.name == "jellyfin_client" and r.getMessage().startswith("[JELLYFIN] GET")]
    assert get_lines
    for line in get_lines:
        assert REGISTERED_URL_VALUE not in line
        assert "jf-f88y316.example:8096/" in line and "/Users/u1/Items/i1" in line


# -- plex_client ------------------------------------------------------------

@pytest.mark.asyncio
async def test_plex_epg_sweep_section_failure_is_scrubbed(caplog):
    from plex_client import PlexClient, PlexClientError

    client = PlexClient(base_url="http://plex-f88y316.example:32400", api_key="plex-key-f88y316")
    try:
        with patch.object(client, "get_dvr_keys", AsyncMock(return_value=["9"])), \
                patch.object(client, "get_dvr_section_keys",
                             AsyncMock(side_effect=PlexClientError(str(_error())))), \
                caplog.at_level("DEBUG", logger="plex_client"):
            assert await client.get_current_live_epg_channels() == []
    finally:
        await client.close()

    _assert_scrubbed(caplog, "plex_client", "[PLEX] EPG sweep: section list failed for dvr=9",
                     chain=False, level="WARNING")


# -- alert_methods_discord --------------------------------------------------

WEBHOOK_TOKEN = "TokF88y316-unregisteredWebhookSecret_abcdef"
WEBHOOK_URL = "https://discord.com/api/webhooks/123456789/" + WEBHOOK_TOKEN


class _Response:
    def __init__(self, status: int, text: str):
        self.status = status
        self.headers = {}
        self._text = text

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, *, response=None, error=None):
        self._response = response
        self._error = error

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, *args, **kwargs):
        if self._error is not None:
            raise self._error
        return self._response


async def _send(session, caplog) -> bool:
    from alert_methods import AlertMessage
    from alert_methods_discord import DiscordWebhookMethod

    method = DiscordWebhookMethod(1, "D16", {"webhook_url": WEBHOOK_URL})
    with patch("alert_methods_discord.aiohttp.ClientSession", session), \
            caplog.at_level("DEBUG", logger="alert_methods_discord"):
        return await method.send(AlertMessage(title="t", message="m"))


def _discord_messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "alert_methods_discord"]


@pytest.mark.asyncio
async def test_discord_failed_response_body_never_logs_the_webhook_token(caplog):
    body = '{"message": "bad webhook ' + WEBHOOK_TOKEN + '", "url": "' + WEBHOOK_URL + '"}\nline2'
    assert await _send(_Session(response=_Response(400, body)), caplog) is False

    messages = _discord_messages(caplog)
    line = next(m for m in messages if "Failed with status 400" in m)
    for message in messages:
        assert WEBHOOK_TOKEN not in message
    # The body's head survives, flattened onto one line.
    assert "bad webhook" in line and "\n" not in line


@pytest.mark.asyncio
async def test_discord_connection_error_never_logs_the_webhook_token(caplog):
    error = aiohttp.ClientError("Cannot connect to " + WEBHOOK_URL + " " + str(_error()))
    assert await _send(_Session(error=error), caplog) is False

    for message in _discord_messages(caplog):
        assert WEBHOOK_TOKEN not in message
    _assert_scrubbed(caplog, "alert_methods_discord", "Connection error",
                     chain=False, level="ERROR")


@pytest.mark.asyncio
async def test_discord_unexpected_error_logs_a_scrubbed_chain(caplog):
    assert await _send(_Session(error=_error()), caplog) is False

    _assert_scrubbed(caplog, "alert_methods_discord", "Unexpected error",
                     chain=True, level="ERROR")

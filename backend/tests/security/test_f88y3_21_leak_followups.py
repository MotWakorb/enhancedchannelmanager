"""Leak follow-ups found by f88y3.15 slice B1 (enhancedchannelmanager-f88y3.21).

Seven sites returned or logged text that can carry a credential:

1. ``GET /api/channel-groups/diagnostic`` returned ``str(e)`` in its 500.
2. The EPG-LCN lookups logged the EPG source URL as stored.
3. ``POST /api/settings`` logged the raw Dispatcharr URL and the username at
   DEBUG.
4. The Emby / Plex / Jellyfin connection tests logged the sanitized base URL
   at INFO, and ``_sanitize_base_url`` keeps ``user:pass@``.
5. Cloud and sync target create / update / delete returned ``str(e)`` in a
   500.
6. The cloud target connection tests returned and logged adapter text that
   can quote the request's own (never registered) credential values.
7. The Discord test logged the raw upstream response body.

Each test calls the handler directly where the response matters, so the
global exception handler cannot hide a raw ``detail``.
"""
from __future__ import annotations

import re
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from log_utils import register_sensitive_values
from tests.security.test_channels_router_log_redaction import SECRETS, _error

# -- 1. channel-groups diagnostic ---------------------------------------------


class _FailingClient:
    def __getattr__(self, name):
        return AsyncMock(side_effect=_error())


@pytest.mark.asyncio
async def test_channel_groups_diagnostic_500_carries_no_exception_text(caplog):
    from routers import channel_groups

    with patch("routers.channel_groups.get_client", return_value=_FailingClient()), \
            caplog.at_level("DEBUG", logger="routers.channel_groups"):
        with pytest.raises(HTTPException) as raised:
            await channel_groups.diagnose_channel_groups()

    assert raised.value.status_code == 500
    detail = raised.value.detail
    assert detail == "Diagnostic failed: RuntimeError (see the server log for details)"
    assert "outer-marker" not in detail
    for secret in SECRETS:
        assert secret not in detail
    # The scrubbed chain is still logged for the operator.
    messages = [r.getMessage() for r in caplog.records if r.name == "routers.channel_groups"]
    assert any("outer-marker" in m and "cause-marker" in m for m in messages), messages
    for message in messages:
        for secret in SECRETS:
            assert secret not in message


# -- 2. EPG-LCN source URL ----------------------------------------------------

EPG_USER = "epguserf21q"
EPG_PASS = "epgpassf21q"
EPG_TOKEN = "epgtokenf21q"
EPG_XC_USER = "epgxcuserf21"
EPG_XC_PASS = "epgxcpassf21"
EPG_URL = (
    f"http://{EPG_USER}:{EPG_PASS}@epg-f21.invalid:8080/xmltv.php"
    f"?username={EPG_XC_USER}&password={EPG_XC_PASS}&token={EPG_TOKEN}"
)
EPG_SECRETS = (EPG_USER, EPG_PASS, EPG_TOKEN, EPG_XC_USER, EPG_XC_PASS)


class _EpgClient:
    async def get_epg_sources(self):
        return [{"id": 1, "name": "Guide", "source_type": "xmltv", "url": EPG_URL}]


def _http_client_factory(head_error=None, get_error=None):
    """An ``httpx.AsyncClient`` stand-in: HEAD answers, then GET fails."""

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def head(self, url, **kwargs):
            if head_error is not None:
                raise head_error
            return SimpleNamespace(headers={"content-length": "10"})

        async def get(self, url, **kwargs):
            raise get_error

    return _Client


def _assert_epg_url_redacted(caplog, fragments):
    messages = [r.getMessage() for r in caplog.records if r.name == "routers.epg"]
    for fragment in fragments:
        hits = [m for m in messages if fragment in m]
        assert hits, (fragment, messages)
        # The host still says which source failed.
        assert all("epg-f21.invalid" in m for m in hits), hits
    for message in messages:
        for secret in EPG_SECRETS:
            assert secret not in message, f"{secret!r} leaked: {message!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("get_error", "fragment"),
    [
        (httpx.ConnectError("refused"), "[EPG-LCN] Failed to fetch EPG XML from"),
        (RuntimeError("boom"), "[EPG-LCN] Error processing EPG XML from"),
    ],
    ids=["http-error", "other-error"],
)
async def test_single_lcn_lookup_logs_no_source_credentials(caplog, get_error, fragment):
    from routers import epg

    with patch("routers.epg.get_client", return_value=_EpgClient()), \
            patch.object(epg.httpx, "AsyncClient", _http_client_factory(get_error=get_error)), \
            caplog.at_level("DEBUG", logger="routers.epg"):
        with pytest.raises(HTTPException) as raised:
            await epg.get_epg_lcn_by_tvg_id("chan.f21")

    assert raised.value.status_code == 404
    _assert_epg_url_redacted(
        caplog, ["[EPG-LCN] Checking EPG XML from", fragment]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("get_error", "fragment"),
    [
        (httpx.ConnectError("refused"), "[EPG-LCN] Batch: Failed to fetch"),
        (RuntimeError("boom"), "[EPG-LCN] Batch: Error processing"),
    ],
    ids=["http-error", "other-error"],
)
async def test_batch_lcn_lookup_logs_no_source_credentials(caplog, get_error, fragment):
    from routers import epg

    request = epg.BatchLCNRequest(items=[{"tvg_id": "chan.f21", "epg_source_id": None}])
    with patch("routers.epg.get_client", return_value=_EpgClient()), \
            patch.object(epg.httpx, "AsyncClient", _http_client_factory(get_error=get_error)), \
            caplog.at_level("DEBUG", logger="routers.epg"):
        result = await epg.get_epg_lcn_batch(request)

    assert result == {"results": {}}
    _assert_epg_url_redacted(caplog, [fragment])


# -- 3. POST /api/settings DEBUG line -----------------------------------------

DISP_USER = "dispuserf21q"
DISP_PASS = "disppassf21q"
DISP_TOKEN = "disptokenf21q"
DISP_LOGIN = "disploginf21q"


@pytest.mark.asyncio
async def test_settings_save_debug_line_logs_no_url_credentials_or_username(
    async_client, caplog
):
    body = {
        "url": f"http://{DISP_USER}:{DISP_PASS}@dispatcharr-f21.invalid:9191/?token={DISP_TOKEN}",
        "username": DISP_LOGIN,
    }
    with caplog.at_level("DEBUG", logger="routers.settings"):
        await async_client.post("/api/settings", json=body)

    messages = [r.getMessage() for r in caplog.records if r.name == "routers.settings"]
    hits = [m for m in messages if "[SETTINGS] POST /api/settings" in m]
    assert hits, messages
    assert "dispatcharr-f21.invalid" in hits[0]
    for message in messages:
        for secret in (DISP_USER, DISP_PASS, DISP_TOKEN, DISP_LOGIN):
            assert secret not in message, f"{secret!r} leaked: {message!r}"


# -- 4. media connection test success line ------------------------------------

MEDIA_USER = "mediauserf21q"
MEDIA_PASS = "mediapassf21q"
MEDIA_KEY = "mediakeyf21q0123456789"


class _OkMediaClient:
    def __init__(self, *args, **kwargs):
        pass

    async def get_sessions(self):
        return []

    async def close(self):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "model", "client_name", "key_field", "label"),
    [
        ("test_emby_connection", "EmbyTestConnectionRequest", "EmbyClient", "api_key", "Emby"),
        ("test_plex_connection", "PlexTestConnectionRequest", "PlexClient", "token", "Plex"),
        ("test_jellyfin_connection", "JellyfinTestConnectionRequest", "JellyfinClient",
         "api_key", "Jellyfin"),
    ],
    ids=["emby", "plex", "jellyfin"],
)
async def test_media_connection_success_logs_no_userinfo(
    caplog, handler, model, client_name, key_field, label
):
    from routers import settings

    request = getattr(settings, model)(**{
        "base_url": f"http://{MEDIA_USER}:{MEDIA_PASS}@media-f21.invalid:8096",
        key_field: MEDIA_KEY,
    })
    with patch(f"routers.settings.{client_name}", _OkMediaClient), \
            patch("routers.settings._host_denied_by_outbound_policy", return_value=None), \
            caplog.at_level("DEBUG", logger="routers.settings"):
        result = await getattr(settings, handler)(request, _admin=None)

    assert result == {"ok": True}
    messages = [r.getMessage() for r in caplog.records if r.name == "routers.settings"]
    hits = [m for m in messages if f"{label} connection test successful" in m]
    assert hits, messages
    assert "media-f21.invalid:8096" in hits[0]
    for message in messages:
        for secret in (MEDIA_USER, MEDIA_PASS, MEDIA_KEY):
            assert secret not in message, f"{secret!r} leaked: {message!r}"


# -- 5. cloud / sync target CRUD 500 ------------------------------------------


def _failing_session():
    session = MagicMock()
    session.query.side_effect = _error()
    return session


def _crud_calls():
    from routers import cloud_targets, sync_targets

    return [
        ("cloud create", "routers.cloud_targets.get_session", lambda: cloud_targets.create_cloud_target(
            cloud_targets.CloudTargetCreateRequest(
                name="f21", provider_type="s3",
                # A complete S3 set (bead …-ybr3u refuses an incomplete one
                # before the session is reached).
                credentials={"bucket_name": "b", "access_key_id": "<synthetic-key>",
                             "secret_access_key": "<synthetic-secret>"}),
            _admin=None),
         "Failed to create cloud target"),
        ("cloud update", "routers.cloud_targets.get_session", lambda: cloud_targets.update_cloud_target(
            7, cloud_targets.CloudTargetUpdateRequest(name="f21"), _admin=None),
         "Failed to update cloud target"),
        ("cloud delete", "routers.cloud_targets.get_session", lambda: cloud_targets.delete_cloud_target(
            7, _admin=None),
         "Failed to delete cloud target"),
        ("sync create", "routers.sync_targets.get_session", lambda: sync_targets.create_sync_target(
            sync_targets.SyncTargetCreate.model_construct(
                name="f21", base_url="https://sync-f21.example.com", credentials={},
                enabled=True, insecure=False),
            _admin=None),
         "Failed to create sync target"),
        ("sync update", "routers.sync_targets.get_session", lambda: sync_targets.update_sync_target(
            7, sync_targets.SyncTargetUpdate(name="f21"), _admin=None),
         "Failed to update sync target"),
        ("sync delete", "routers.sync_targets.get_session", lambda: sync_targets.delete_sync_target(
            7, _admin=None),
         "Failed to delete sync target"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("index", range(6), ids=[
    "cloud-create", "cloud-update", "cloud-delete",
    "sync-create", "sync-update", "sync-delete",
])
async def test_target_crud_500_detail_is_fixed_text(caplog, index):
    _, session_path, call, expected_prefix = _crud_calls()[index]
    with patch(session_path, return_value=_failing_session()), \
            caplog.at_level("DEBUG"):
        with pytest.raises(HTTPException) as raised:
            await call()

    assert raised.value.status_code == 500
    detail = raised.value.detail
    assert detail == f"{expected_prefix}: RuntimeError (see the server log for details)"
    assert "outer-marker" not in detail
    for secret in SECRETS:
        assert secret not in detail
    # The scrubbed chain reaches the log.
    messages = [r.getMessage() for r in caplog.records]
    assert any(expected_prefix in m and "cause-marker" in m for m in messages), messages
    for message in messages:
        for secret in SECRETS:
            assert secret not in message, f"{secret!r} leaked: {message!r}"


# -- 6. cloud target tests: request credential values -------------------------

CLOUD_KEY_ID = "cloudkeyidf21q"
CLOUD_SECRET = "cloudsecretf21q/+="
CLOUD_REGION = "regionf21q"
CLOUD_ENDPOINT = "https://endpointf21q.invalid"
CLOUD_BUCKET = "bucketf21q"
# S3's own key names. Neither is in credential_sentinel's canonical secret
# keys, so a sweep built from those alone would return the secret (S21-3).
CLOUD_CREDS = {
    "bucket_name": CLOUD_BUCKET,
    "access_key_id": CLOUD_KEY_ID,
    "secret_access_key": CLOUD_SECRET,
    "region": CLOUD_REGION,
    "endpoint_url": CLOUD_ENDPOINT,
    "short": "abc",
}
# Spellings an SDK can quote: raw, and percent-encoded inside a URL.
CLOUD_SECRETS = (CLOUD_KEY_ID, CLOUD_SECRET, "cloudsecretf21q%2F%2B%3D")
# Not secret: kept in the client message, swept from the log only.
CLOUD_CONTEXT = (CLOUD_REGION, CLOUD_ENDPOINT, CLOUD_BUCKET)


def _adapter(result=None, error=None):
    adapter = MagicMock()
    if error is not None:
        adapter.test_connection = AsyncMock(side_effect=error)
    else:
        adapter.test_connection = AsyncMock(return_value=result)
    return adapter


def _leaky_message():
    return (
        f"region {CLOUD_REGION} endpoint {CLOUD_ENDPOINT}/{CLOUD_BUCKET} rejected key "
        f"{CLOUD_KEY_ID}; https://s3.f21.invalid/?X-Sig=cloudsecretf21q%2F%2B%3D and {CLOUD_SECRET}"
    )


def _saved_target_session():
    target = SimpleNamespace(
        id=7, name="f21", provider_type="s3", insecure=False, credentials="enc"
    )
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = target
    return session


async def _run_cloud_test(kind, adapter):
    from routers import cloud_targets

    with patch("routers.cloud_targets.get_adapter", return_value=adapter):
        if kind == "saved":
            with patch("routers.cloud_targets.get_session", return_value=_saved_target_session()), \
                    patch("routers.cloud_targets.decrypt_credentials", return_value=dict(CLOUD_CREDS)):
                return await cloud_targets.test_cloud_target(7, _admin=None)
        request = cloud_targets.CloudTargetTestRequest(
            provider_type="s3", credentials=dict(CLOUD_CREDS)
        )
        return await cloud_targets.test_cloud_target_inline(request, _admin=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["saved", "inline"])
async def test_cloud_target_test_failure_message_drops_credential_values(kind):
    from cloud_storage.types import ConnectionTestResult

    result = await _run_cloud_test(
        kind, _adapter(result=ConnectionTestResult(success=False, message=_leaky_message()))
    )

    assert result["success"] is False
    for secret in CLOUD_SECRETS:
        assert secret not in result["message"], result["message"]
    # Non-secret context survives for the operator (S21-3).
    assert "rejected key" in result["message"]
    for value in CLOUD_CONTEXT:
        assert value in result["message"], (value, result["message"])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["saved", "inline"])
async def test_cloud_target_failure_message_drops_endpoint_userinfo(kind):
    """botocore quotes ``endpoint_url`` whole, user-info included, and the
    client sweep leaves ``endpoint_url`` readable; the user-info must still
    go (review S21-6)."""
    from cloud_storage.types import ConnectionTestResult
    from routers import cloud_targets

    endpoint = "http://alice:Pa55word@s3.example.net:9000"
    creds = dict(CLOUD_CREDS, endpoint_url=endpoint)
    message = f'Could not connect to the endpoint URL: "{endpoint}/{CLOUD_BUCKET}"'
    adapter = _adapter(result=ConnectionTestResult(success=False, message=message))
    with patch("routers.cloud_targets.get_adapter", return_value=adapter):
        if kind == "saved":
            with patch("routers.cloud_targets.get_session", return_value=_saved_target_session()), \
                    patch("routers.cloud_targets.decrypt_credentials", return_value=creds):
                result = await cloud_targets.test_cloud_target(7, _admin=None)
        else:
            result = await cloud_targets.test_cloud_target_inline(
                cloud_targets.CloudTargetTestRequest(provider_type="s3", credentials=creds),
                _admin=None,
            )

    assert "alice:Pa55word" not in result["message"], result["message"]
    assert "Pa55word" not in result["message"], result["message"]
    # The endpoint host and port stay readable. Parse the URL out of the
    # message and compare its components instead of a substring test.
    urls = re.findall(r'https?://[^\s"]+', result["message"])
    assert len(urls) == 1, result["message"]
    parsed = urlsplit(urls[0])
    assert parsed.hostname == "s3.example.net", result["message"]
    assert parsed.port == 9000, result["message"]
    # The user-info is replaced wholesale by the redaction placeholder.
    assert parsed.username == "***REDACTED***", result["message"]
    assert parsed.password is None, result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["saved", "inline"])
async def test_webdav_failure_message_masks_identity_and_password_keeps_url(kind):
    """The canonical lists cover WebDAV: the password (secret) and username
    (identity) are swept, the base URL is not (S21-3)."""
    from cloud_storage.types import ConnectionTestResult

    creds = {"base_url": "https://dav-f21.invalid/remote.php", "username": "davuserf21q",
             "password": "davpassf21q"}
    message = "user davuserf21q with davpassf21q refused by https://dav-f21.invalid/remote.php"
    from routers import cloud_targets

    with patch("routers.cloud_targets.get_adapter",
               return_value=_adapter(result=ConnectionTestResult(success=False, message=message))):
        if kind == "saved":
            target = SimpleNamespace(id=7, name="f21", provider_type="webdav",
                                     insecure=False, credentials="enc")
            session = MagicMock()
            session.query.return_value.filter.return_value.first.return_value = target
            with patch("routers.cloud_targets.get_session", return_value=session), \
                    patch("routers.cloud_targets.decrypt_credentials", return_value=dict(creds)):
                result = await cloud_targets.test_cloud_target(7, _admin=None)
        else:
            result = await cloud_targets.test_cloud_target_inline(
                cloud_targets.CloudTargetTestRequest(provider_type="webdav", credentials=creds),
                _admin=None,
            )

    assert "davpassf21q" not in result["message"]
    assert "davuserf21q" not in result["message"]
    urls = re.findall(r"https?://\S+", result["message"])
    assert len(urls) == 1, result["message"]
    parsed = urlsplit(urls[0])
    assert (parsed.scheme, parsed.hostname, parsed.path) == (
        "https", "dav-f21.invalid", "/remote.php"
    ), result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["saved", "inline"])
async def test_cloud_target_test_success_message_is_untouched(kind):
    from cloud_storage.types import ConnectionTestResult

    result = await _run_cloud_test(
        kind, _adapter(result=ConnectionTestResult(success=True, message="Connected to bucket 'bucket-f21'"))
    )

    assert result == {
        "success": True,
        "message": "Connected to bucket 'bucket-f21'",
        "provider_info": {},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["saved", "inline"])
async def test_cloud_target_test_exception_log_drops_credential_values(kind, caplog):
    with caplog.at_level("DEBUG", logger="routers.cloud_targets"):
        result = await _run_cloud_test(kind, _adapter(error=RuntimeError(_leaky_message())))

    assert result == {"success": False, "message": "Connection test failed (RuntimeError)"}
    messages = [r.getMessage() for r in caplog.records if r.name == "routers.cloud_targets"]
    assert any("test failed" in m and "rejected key" in m for m in messages), messages
    # The log keeps the sweep-everything rule: context values go too.
    for message in messages:
        for secret in CLOUD_SECRETS + CLOUD_CONTEXT:
            assert secret not in message, f"{secret!r} leaked: {message!r}"


def test_credential_value_sweep_walks_nested_values_and_skips_short_ones():
    from routers.cloud_targets import _redact_request_credentials

    text = "a deepvaluef21 b abc c 12345 d"
    out = _redact_request_credentials(
        text, {"outer": {"inner": "deepvaluef21"}, "short": "abc", "port": 12345, "flag": True}
    )
    assert "deepvaluef21" not in out
    assert " abc " in out and "12345" in out


# -- 7. Discord test upstream body --------------------------------------------

HOOK_TOKEN = "f21WebhookTokenAbc123XyZ456-_qwerty"
HOOK_URL = f"https://discord.com/api/webhooks/998877665544332211/{HOOK_TOKEN}"
BODY_REGISTERED = "f21-registered-body-secret-7c1d"
register_sensitive_values(BODY_REGISTERED)


class _Response:
    status = 400

    def __init__(self, text):
        self._text = text

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, text):
        self._text = text

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, *args, **kwargs):
        return _Response(self._text)


@pytest.mark.asyncio
async def test_discord_test_failure_logs_a_scrubbed_capped_body(caplog, monkeypatch):
    from routers import settings

    body = (
        '{"message": "Invalid Webhook Token", "token": "%s", '
        '"url": "%s", "note": "%s", "pad": "%s"}'
        % (HOOK_TOKEN, HOOK_URL, BODY_REGISTERED, "x" * 5000)
    )
    monkeypatch.setattr("aiohttp.ClientSession", _Session(body))
    request = settings.DiscordTestRequest(webhook_url=HOOK_URL)
    with caplog.at_level("DEBUG", logger="routers.settings"):
        result = await settings.test_discord_webhook(request, _admin=None)

    assert result == {"success": False, "message": "Discord returned error: 400"}
    messages = [r.getMessage() for r in caplog.records if r.name == "routers.settings"]
    hits = [m for m in messages if "[SETTINGS-TEST] Discord test failed: 400" in m]
    assert hits, messages
    assert "Invalid Webhook Token" in hits[0]
    assert len(hits[0]) < 800, len(hits[0])
    for message in messages:
        for secret in (HOOK_TOKEN, BODY_REGISTERED):
            assert secret not in message, f"{secret!r} leaked: {message[:400]!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hook_url",
    [HOOK_URL, f"{HOOK_URL}/slack", f"{HOOK_URL}/github", f"{HOOK_URL}/slack?wait=true"],
    ids=["plain", "slack", "github", "slack-query"],
)
async def test_discord_test_failure_sweeps_a_bare_token(caplog, monkeypatch, hook_url):
    """The token alone in prose, outside any URL or ``token`` key, is caught
    only by the site-local sweep (S21-1), for every webhook form the
    validator accepts (S21-2)."""
    from routers import settings

    body = '{"message": "bad token %s rejected"}' % HOOK_TOKEN
    monkeypatch.setattr("aiohttp.ClientSession", _Session(body))
    request = settings.DiscordTestRequest(webhook_url=hook_url)
    with caplog.at_level("DEBUG", logger="routers.settings"):
        result = await settings.test_discord_webhook(request, _admin=None)

    assert result == {"success": False, "message": "Discord returned error: 400"}
    hits = [r.getMessage() for r in caplog.records
            if r.name == "routers.settings" and "Discord test failed: 400" in r.getMessage()]
    assert hits
    assert "bad token" in hits[0] and "rejected" in hits[0]
    assert HOOK_TOKEN not in hits[0], hits[0]

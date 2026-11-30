"""A failed Emby clear-logos job never echoes raw exception text (bead f88y3.7).

``routers/emby.py`` stored ``f"{type(e).__name__}: {e}"`` in a failed job, and
``GET /api/emby/clear-logos/{job_id}`` returned it. ``EmbyClientError`` wraps
arbitrary httpx text ("Emby request failed: <exc>"), which can carry a
credential or bytes the upstream sent. The job error, the failure
notification and the log line now carry only an operator-safe detail (the
HTTP status where there is one) and credential-scrubbed diagnostics.
"""
import logging
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from emby_client import EmbyClient, EmbyClientError
from log_utils import register_sensitive_values
from tests.routers.test_emby_clear_logos import (  # noqa: F401 - autouse fixture
    _poll_until_terminal,
    _settings,
    notify_mocks,
)

SECRET = "f88y37-registered-secret-value"
API_KEY = "f88y37-emby-api-key-0123456789"
BODY_MARKER = "UPSTREAM-BODY-f88y37"


def _client_raising(exc):
    client = AsyncMock()
    client.get_livetv_channels = AsyncMock(side_effect=exc)
    client.delete_item_image = AsyncMock()
    client.close = AsyncMock()
    return client


async def _run_failed_job(async_client, exc):
    with patch("routers.emby.get_settings", return_value=_settings(api_key=API_KEY)), \
         patch("routers.emby.EmbyClient", return_value=_client_raising(exc)):
        response = await async_client.post("/api/emby/clear-logos", json={})
        return await _poll_until_terminal(async_client, response.json()["job_id"])


def _log_text(caplog) -> str:
    return "\n".join(
        record.getMessage() + (str(record.exc_info) if record.exc_info else "")
        for record in caplog.records
    ) + caplog.text


def _assert_clean(text: str):
    assert SECRET not in text
    assert API_KEY not in text
    assert BODY_MARKER not in text


@pytest.mark.asyncio
async def test_transport_error_text_never_reaches_poll_notification_or_log(
    async_client, notify_mocks, caplog
):
    register_sensitive_values(SECRET)
    transport = httpx.ConnectError(
        "connect failed for http://emby.local:8096/LiveTv/Channels?api_key=%s "
        "token=%s upstream said %s" % (API_KEY, SECRET, BODY_MARKER)
    )
    exc = EmbyClientError("Emby request failed: %s" % transport)
    exc.__cause__ = transport

    with caplog.at_level(logging.DEBUG):
        body = await _run_failed_job(async_client, exc)

    assert body["status"] == "failed"
    _assert_clean(body["error"])
    assert body["error"].startswith("Clear Emby logos failed")
    _assert_clean(notify_mocks.create.await_args.kwargs["message"])
    assert SECRET not in _log_text(caplog)
    assert API_KEY not in _log_text(caplog)
    # The failure is still logged, so the operator has something to go on.
    assert "clear-logos job" in caplog.text


@pytest.mark.asyncio
async def test_status_error_keeps_the_status_and_drops_the_response_body(
    async_client, notify_mocks, caplog
):
    register_sensitive_values(SECRET)
    request = httpx.Request("GET", "http://emby.local:8096/LiveTv/Channels")
    response = httpx.Response(
        502, request=request, text='{"detail": "%s %s"}' % (BODY_MARKER, SECRET)
    )
    exc = EmbyClientError("Emby /LiveTv/Channels returned 502")
    exc.__cause__ = httpx.HTTPStatusError(
        "Emby upstream status", request=request, response=response
    )

    with caplog.at_level(logging.DEBUG):
        body = await _run_failed_job(async_client, exc)

    assert body["status"] == "failed"
    assert body["error"] == "Clear Emby logos failed: Emby returned HTTP 502."
    _assert_clean(notify_mocks.create.await_args.kwargs["message"])
    _assert_clean(_log_text(caplog))


@pytest.mark.asyncio
async def test_unexpected_exception_text_is_not_returned(async_client, notify_mocks):
    exc = RuntimeError("unexpected Emby payload %s token=%s" % (BODY_MARKER, SECRET))
    body = await _run_failed_job(async_client, exc)

    assert body["status"] == "failed"
    assert body["error"] == "Clear Emby logos failed; see the server log for details."
    _assert_clean(body["error"])


@pytest.mark.asyncio
async def test_unauthorized_names_the_api_key_without_echoing_it(async_client, notify_mocks):
    body = await _run_failed_job(
        async_client,
        EmbyClientError("Emby /LiveTv/Channels returned 401 unauthorized — check API key"),
    )
    assert body["error"] == "Clear Emby logos failed: Emby rejected the API key (HTTP 401)."


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["transport", "status"])
async def test_per_channel_delete_failure_log_is_scrubbed(
    async_client, notify_mocks, caplog, shape
):
    """A per-channel delete failure is counted and logged without raw text."""
    from tests.routers.test_emby_clear_logos import _channels

    register_sensitive_values(SECRET)
    if shape == "transport":
        exc = EmbyClientError(
            "Emby image delete failed: refused http://emby.local:8096/Items/a?api_key=%s "
            "token=%s" % (API_KEY, SECRET)
        )
    else:
        request = httpx.Request("DELETE", "http://emby.local:8096/Items/a/Images/Primary")
        response = httpx.Response(
            502, request=request, text="<html>%s %s</html>" % (BODY_MARKER, SECRET)
        )
        exc = EmbyClientError("Emby image delete returned 502")
        exc.__cause__ = httpx.HTTPStatusError(
            "Emby upstream status", request=request, response=response
        )
    client = AsyncMock()
    client.get_livetv_channels = AsyncMock(return_value=_channels("a"))
    client.delete_item_image = AsyncMock(side_effect=exc)
    client.close = AsyncMock()

    with caplog.at_level(logging.DEBUG), \
         patch("routers.emby.get_settings", return_value=_settings(api_key=API_KEY)), \
         patch("routers.emby.EmbyClient", return_value=client):
        response = await async_client.post(
            "/api/emby/clear-logos", json={"logo_types": ["Primary"]}
        )
        body = await _poll_until_terminal(async_client, response.json()["job_id"])

    assert body["status"] == "completed"
    assert body["result"]["errors"] == 1
    assert "clear-logos delete failed" in caplog.text
    _assert_clean(_log_text(caplog))


@pytest.mark.asyncio
async def test_client_delete_transport_warning_is_scrubbed(caplog):
    register_sensitive_values(SECRET)

    def boom(request):
        raise httpx.ConnectError(
            "refused http://emby.local:8096/Items/a?api_key=%s token=%s" % (API_KEY, SECRET)
        )

    client = EmbyClient(base_url="http://emby.local:8096", api_key=API_KEY)
    await client._client.aclose()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    try:
        with caplog.at_level(logging.DEBUG), pytest.raises(EmbyClientError):
            await client.delete_item_image("a", "Primary")
    finally:
        await client.close()
    assert "image delete failed" in caplog.text
    assert SECRET not in caplog.text
    assert API_KEY not in caplog.text


@pytest.mark.asyncio
async def test_client_transport_warning_is_scrubbed(caplog):
    """EmbyClient's own warning for the same failure scrubs the key too."""
    register_sensitive_values(SECRET)

    def boom(request):
        raise httpx.ConnectError(
            "refused http://emby.local:8096/LiveTv/Channels?api_key=%s token=%s"
            % (API_KEY, SECRET)
        )

    client = EmbyClient(base_url="http://emby.local:8096", api_key=API_KEY)
    await client._client.aclose()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    try:
        with caplog.at_level(logging.DEBUG), pytest.raises(EmbyClientError):
            await client.get_livetv_channels()
    finally:
        await client.close()
    assert "/LiveTv/Channels request failed" in caplog.text
    assert SECRET not in caplog.text
    assert API_KEY not in caplog.text

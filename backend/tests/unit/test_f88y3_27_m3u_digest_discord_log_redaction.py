"""The M3U digest's Discord copy never writes the webhook URL to a log sink.

Bead enhancedchannelmanager-f88y3.27. The Discord webhook URL is the secret
(its last path segment is the token that lets anyone post). The digest's
``_post_digest_to_webhook`` used to log a failed answer's body raw, and the
text of a ``ClientError`` raw, while the Discord alert method sends the body
through ``discord_body_for_log`` and the exception through the shared log
redactor. A Discord (or proxy) error body, or an aiohttp exception, can echo
the request URL, so both reached the console log and the debug-bundle ring
buffer, which did not scrub then (only the persistent ``ecm.log`` did; every
sink scrubs since enhancedchannelmanager-f88y3.29).

The Discord host allowlist rules out a local test server, so the HTTP session
is faked here, as in the other digest Discord tests; every sink the app
installs is read (``_app_log_capture``), tracebacks included.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from tasks.m3u_digest import M3UDigestTask
from tests._alert_dispatch_harness import alert_dispatch  # noqa: F401 -- fixture
from tests._app_log_capture import app_log_sinks  # noqa: F401 -- fixture

METHOD_NAME = "f88y3-27-discord"
# Webhook token SHAPE, built from patterned parts (docs/pytest_conventions.md).
WEBHOOK_TOKEN = "Zq" * 17 + "-" + "Wv" * 16
WEBHOOK_URL = "https://discord.com/api/webhooks/" + "1" * 18 + "/" + WEBHOOK_TOKEN


@pytest.fixture(autouse=True)
def _discord_destination(alert_dispatch):
    alert_dispatch.add_discord(WEBHOOK_URL, name=METHOD_NAME)


def _response(status, body=""):
    response = AsyncMock()
    response.status = status
    response.headers = {}
    response.text = AsyncMock(return_value=body)
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=response)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _session(post_side_effect):
    session = MagicMock()
    session.post.side_effect = post_side_effect
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


async def _send(post_side_effect, *, is_test=False):
    session = _session(post_side_effect)
    with patch("aiohttp.ClientSession", return_value=session), \
         patch("asyncio.sleep", new=AsyncMock()):
        return await M3UDigestTask()._send_digest_discord(
            [], discord_content=None if is_test else ["chunk"], is_test=is_test,
        )


def _assert_no_webhook(sinks: dict) -> None:
    # Non-vacuous: the failure reached every sink.
    unlogged = [sink for sink, text in sinks.items() if METHOD_NAME not in text]
    assert unlogged == [], "the delivery failure was not logged to these sinks"
    leaked = [sink for sink, text in sinks.items() if WEBHOOK_TOKEN in text]
    assert leaked == [], "webhook token in the log output of these sinks"


ECHO_BODY = '{"message": "Bad gateway for ' + WEBHOOK_URL + '", "code": 0}'


@pytest.mark.parametrize("is_test", [False, True], ids=["digest", "test-message"])
async def test_error_body_echoing_the_webhook_url_is_not_logged(app_log_sinks, is_test):
    ok = await _send([_response(502, ECHO_BODY)], is_test=is_test)

    assert ok is False
    sinks = app_log_sinks.sinks()
    _assert_no_webhook(sinks)
    # The operator still sees the status.
    assert "502" in sinks["console"]


async def test_client_error_text_with_the_webhook_url_is_not_logged(app_log_sinks):
    ok = await _send(aiohttp.ClientError("Cannot reach " + WEBHOOK_URL))

    assert ok is False
    sinks = app_log_sinks.sinks()
    _assert_no_webhook(sinks)
    assert "ClientError" in sinks["console"]


async def test_unexpected_error_text_with_the_webhook_url_is_not_logged(app_log_sinks):
    """The catch-all used logger.exception, whose traceback carries the text raw."""
    ok = await _send(RuntimeError("boom at " + WEBHOOK_URL))

    assert ok is False
    _assert_no_webhook(app_log_sinks.sinks())

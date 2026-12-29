"""A failed Telegram send never writes the bot token to any log sink.

Bead enhancedchannelmanager-f88y3.28. The Bot API URL carries the bot token
in its path (``/bot<id>:<secret>/sendMessage``). When Telegram (or a proxy in
front of it) answers with a non-JSON body such as a 502 HTML error page,
``response.json()`` raises aiohttp's ``ContentTypeError``, whose text is
``502, message=..., url='.../bot<id>:<secret>/sendMessage'``. ``send`` used to
log that exception raw on its ``ClientError`` path, and through
``logger.exception`` on its catch-all.

At the time only the persistent ``ecm.log`` handler scrubbed credentials; the
console JSON handler (the container log) and the debug-bundle ring buffer
wrote what they were given. Since enhancedchannelmanager-f88y3.29 every sink
scrubs, and the call-site scrub stays as a second layer. These tests drive a real HTTP answer from a local aiohttp server
through ``send`` and read every sink the app installs (``_app_log_capture``),
tracebacks included. The method is built with ``register_secrets=False`` so
the result does not lean on the token having been registered with the scrubber.
"""
import logging

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import alert_methods_telegram  # noqa: F401 -- registers the telegram type
from alert_methods import AlertMessage, create_method
from tests._alert_dispatch_harness import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
from tests._app_log_capture import app_log_sinks  # noqa: F401 -- fixture

METHOD_NAME = "f88y3-28-telegram"
TOKEN_SECRET = TELEGRAM_BOT_TOKEN.split(":", 1)[1]


@pytest.fixture(autouse=True)
def _quiet_test_server_access_log(monkeypatch):
    """The local test server's access log prints the request path (the token).

    It is test scaffolding standing in for api.telegram.org, not an app sink,
    so it is switched off; ECM itself serves no Bot API request paths.
    """
    monkeypatch.setattr(logging.getLogger("aiohttp.access"), "disabled", True)


async def _send_against(status: int, body: str, content_type: str) -> bool:
    async def send_message(request):
        return web.Response(status=status, text=body, content_type=content_type)

    app = web.Application()
    app.router.add_post("/bot{token}/sendMessage", send_message)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    try:
        method = create_method(
            "telegram", 1, METHOD_NAME,
            {"bot_token": TELEGRAM_BOT_TOKEN, "chat_id": TELEGRAM_CHAT_ID},
            register_secrets=False,
        )
        method.TELEGRAM_API_BASE = str(server.make_url("/bot"))
        return await method.send(AlertMessage(title="t", message="m", notification_type="error"))
    finally:
        await server.close()


def _assert_no_token(sinks: dict) -> None:
    # Non-vacuous: the failure was logged to every sink.
    unlogged = [sink for sink, text in sinks.items() if METHOD_NAME not in text]
    assert unlogged == [], "the send failure was not logged to these sinks"
    # The secret half alone is the credential; its presence means a leak.
    leaked = [sink for sink, text in sinks.items() if TOKEN_SECRET in text]
    assert leaked == [], "bot token in the log output of these sinks"


async def test_502_html_answer_does_not_log_the_bot_token(app_log_sinks):
    """ContentTypeError (a ClientError) names the token URL in its text."""
    ok = await _send_against(502, "<html><body>Bad Gateway</body></html>", "text/html")

    assert ok is False
    sinks = app_log_sinks.sinks()
    _assert_no_token(sinks)
    # The operator still learns what failed.
    assert "ContentTypeError" in sinks["console"]


async def test_502_unparseable_json_answer_does_not_log_the_bot_token(app_log_sinks):
    """A JSON-typed body that does not parse goes to the catch-all, with a traceback."""
    ok = await _send_against(502, "<html>Bad Gateway</html>", "application/json")

    assert ok is False
    _assert_no_token(app_log_sinks.sinks())


@pytest.mark.parametrize("status", [500, 503])
async def test_other_html_error_answers_do_not_log_the_bot_token(app_log_sinks, status):
    ok = await _send_against(status, "<html>error</html>", "text/html")

    assert ok is False
    _assert_no_token(app_log_sinks.sinks())

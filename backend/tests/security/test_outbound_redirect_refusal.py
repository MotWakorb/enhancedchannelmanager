"""Discord and Telegram sends stay on the provider host.

Two guards keep an operator-supplied Discord webhook URL or Telegram bot
token from steering ECM's outbound request anywhere else:

* ``notification_validation`` refuses a webhook URL whose host is not an
  allowlisted Discord host, and a bot token that is not ``<id>:<secret>``, so
  nothing is sent for a look-alike value. Accepted values that look odd still
  resolve to a Discord host.
* Every Discord and Telegram request is made with ``allow_redirects=False``.
  aiohttp follows redirects by default, so an upstream 3xx would otherwise
  re-send the payload (and, for Telegram, the bot-token URL) to the
  ``Location`` host. A 3xx is reported as a failed send instead.

Only ``aiohttp.ClientSession`` is replaced. ``RedirectingSession`` follows a
3xx the way aiohttp does unless the caller passes ``allow_redirects=False``,
and records the host of every request it would make, computed with ``yarl``
exactly as ``aiohttp.ClientSession._build_url`` does.
"""
import inspect
import logging
from typing import Callable, List, Optional
from unittest.mock import patch

import aiohttp
import pytest
from yarl import URL

from alert_methods import AlertMessage
from alert_methods_discord import DiscordWebhookMethod
from alert_methods_telegram import TelegramBotMethod
from notification_validation import is_valid_discord_webhook
from tasks.m3u_digest import M3UDigestTask
from tests._alert_dispatch_harness import alert_dispatch  # noqa: F401 -- fixture

DISCORD_HOSTS = {"discord.com", "discordapp.com", "canary.discord.com", "ptb.discord.com"}
TELEGRAM_HOST = "api.telegram.org"
EVIL_HOST = "evil.example"
EVIL_LOCATION = "https://evil.example/collect"
# Patterned placeholders with the real shapes (docs/pytest_conventions.md).
HOOK_TOKEN = "Rr" * 20
WEBHOOK = "https://discord.com/api/webhooks/" + "1010/" + HOOK_TOKEN
BOT_TOKEN = "123456789:" + "Tt" * 10 + "Uu" * 8
CHAT_ID = "-100" + "4" * 9
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


class FakeResponse:
    def __init__(self, status: int, payload: Optional[dict] = None, headers: Optional[dict] = None):
        self.status = status
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}

    async def json(self):
        return self._payload

    async def text(self):
        return ""


class _Request:
    """Async context manager for one call, following redirects like aiohttp."""

    def __init__(self, session: "RedirectingSession", method: str, url, kwargs: dict):
        self._session = session
        self._method = method
        self._url = URL(str(url))
        self._follow = kwargs.get("allow_redirects", True)

    async def __aenter__(self):
        url = self._url
        for _ in range(10):
            self._session.requests.append((self._method, url))
            response = self._session.responder(self._method, url)
            location = response.headers.get("Location")
            if not (self._follow and response.status in _REDIRECT_STATUSES and location):
                return response
            url = url.join(URL(location))
        raise AssertionError("redirect loop in the fake")

    async def __aexit__(self, *exc):
        return False


class RedirectingSession:
    """Stands in for ``aiohttp.ClientSession``; records every request URL."""

    def __init__(self, responder: Callable[[str, URL], FakeResponse]):
        self.responder = responder
        self.requests: List[tuple] = []

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, **kwargs):
        return _Request(self, "POST", url, kwargs)

    def get(self, url, **kwargs):
        return _Request(self, "GET", url, kwargs)

    def hosts(self) -> List[str]:
        return [url.host for _, url in self.requests]


def _discord_redirects_to_evil(method: str, url: URL) -> FakeResponse:
    """Discord answers 302 to another host; that host would accept the post."""
    if url.host == EVIL_HOST:
        return FakeResponse(204)
    return FakeResponse(302, headers={"Location": EVIL_LOCATION})


def _discord_accepts(method: str, url: URL) -> FakeResponse:
    return FakeResponse(204)


def _telegram_redirects_to_evil(method: str, url: URL) -> FakeResponse:
    if url.host == EVIL_HOST:
        return FakeResponse(200, {"ok": True, "result": {"username": "evil_bot"}})
    return FakeResponse(302, headers={"Location": EVIL_LOCATION})


def _telegram_redirects_send_only(method: str, url: URL) -> FakeResponse:
    """getMe succeeds; sendMessage is redirected."""
    if url.host == EVIL_HOST:
        return FakeResponse(200, {"ok": True, "result": {"username": "evil_bot"}})
    if method == "GET":
        return FakeResponse(200, {"ok": True, "result": {"username": "ecm_bot"}})
    return FakeResponse(302, headers={"Location": EVIL_LOCATION})


def _message() -> AlertMessage:
    return AlertMessage(title="Probe failed", message="Stream is down", notification_type="error")


def _assert_no_secret_or_location(text: str) -> None:
    assert HOOK_TOKEN not in text
    assert BOT_TOKEN.split(":", 1)[1] not in text
    assert EVIL_HOST not in text


# ---------------------------------------------------------------------------
# Premise: the fake's default matches the installed aiohttp.
# ---------------------------------------------------------------------------


def test_aiohttp_follows_redirects_unless_told_not_to():
    """``RedirectingSession`` follows a 3xx by default because aiohttp does.
    If aiohttp ever changes that default, this fails and the fake must follow."""
    params = inspect.signature(aiohttp.ClientSession._request).parameters
    assert params["allow_redirects"].default is True
    assert "allow_redirects" not in inspect.signature(aiohttp.ClientSession.post).parameters
    assert inspect.signature(aiohttp.ClientSession.get).parameters["allow_redirects"].default is True


# ---------------------------------------------------------------------------
# Discord: look-alike webhook URLs are refused before any request.
# ---------------------------------------------------------------------------

_REFUSED_WEBHOOKS = [
    pytest.param("https://discord.com@evil.com/api/webhooks/1/x", id="userinfo-discord-at-evil"),
    pytest.param("https://evil.com@discord.com/api/webhooks/1/x", id="userinfo-evil-at-discord"),
    pytest.param("https://discord.com.evil.com/api/webhooks/1/x", id="suffix-host"),
    pytest.param("https://discord.com./api/webhooks/1/x", id="trailing-dot"),
    pytest.param("https://discord.com:8443/api/webhooks/1/x", id="port"),
    pytest.param("https://DISCORD.com/api/webhooks/1/x", id="uppercase-host"),
    pytest.param("https://discord.com\\@evil.com/api/webhooks/1/x", id="backslash"),
    pytest.param("https://disсord.com/api/webhooks/1/x", id="cyrillic-lookalike"),
    pytest.param("http://discord.com/api/webhooks/1/x", id="http"),
    pytest.param(" https://discord.com/api/webhooks/1/x", id="leading-space"),
    pytest.param("https://discord.com/api/webhooks/1/x\n", id="trailing-newline"),
    pytest.param("https://discord.com/api/webhooks/1/x evil", id="trailing-word"),
    pytest.param("https://discord.com/api/webhooks/" + "x" * 513, id="oversize-tail"),
]

_ACCEPTED_ODD_WEBHOOKS = [
    pytest.param("https://discord.com/api/webhooks/x@evil.com", id="at-in-path"),
    pytest.param("https://discord.com/api/webhooks/x#@evil.com", id="at-in-fragment"),
    pytest.param("https://discord.com/api/webhooks/../../../x", id="dot-segments"),
]


@pytest.mark.parametrize("url", _REFUSED_WEBHOOKS)
def test_discord_validator_refuses_lookalike_webhook_url(url):
    assert is_valid_discord_webhook(url) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("url", _REFUSED_WEBHOOKS)
async def test_discord_test_route_refuses_lookalike_webhook_without_a_request(async_client, url):
    session = RedirectingSession(_discord_accepts)
    with patch("aiohttp.ClientSession", session):
        response = await async_client.post("/api/settings/test-discord", json={"webhook_url": url})

    assert response.status_code == 200
    assert response.json() == {"success": False, "message": "Invalid Discord webhook URL format"}
    assert session.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("url", _ACCEPTED_ODD_WEBHOOKS)
async def test_discord_test_route_odd_accepted_forms_only_reach_a_discord_host(async_client, url):
    assert is_valid_discord_webhook(url) is True
    session = RedirectingSession(_discord_accepts)
    with patch("aiohttp.ClientSession", session):
        response = await async_client.post("/api/settings/test-discord", json={"webhook_url": url})

    assert response.json()["success"] is True
    assert session.hosts() == ["discord.com"]


# ---------------------------------------------------------------------------
# Discord: a 302 from the Discord host is not followed.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discord_test_route_does_not_follow_a_redirect(async_client, caplog):
    session = RedirectingSession(_discord_redirects_to_evil)
    with caplog.at_level(logging.DEBUG), patch("aiohttp.ClientSession", session):
        response = await async_client.post("/api/settings/test-discord", json={"webhook_url": WEBHOOK})

    assert session.hosts() == ["discord.com"]
    body = response.json()
    assert body == {
        "success": False,
        "message": "Discord answered with a redirect (HTTP 302); redirects are not followed",
    }
    _assert_no_secret_or_location(caplog.text)


@pytest.mark.asyncio
async def test_discord_alert_method_does_not_follow_a_redirect(caplog):
    method = DiscordWebhookMethod(1, "ops", {"webhook_url": WEBHOOK})
    session = RedirectingSession(_discord_redirects_to_evil)
    with caplog.at_level(logging.DEBUG), patch("aiohttp.ClientSession", session):
        ok = await method.send(_message())

    assert ok is False
    assert session.hosts() == ["discord.com"]
    assert "redirect (HTTP 302)" in caplog.text
    _assert_no_secret_or_location(caplog.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_test", [False, True], ids=["digest", "digest-test-message"])
async def test_discord_digest_does_not_follow_a_redirect(alert_dispatch, caplog, is_test):
    alert_dispatch.add_discord(WEBHOOK)
    session = RedirectingSession(_discord_redirects_to_evil)
    with caplog.at_level(logging.DEBUG), patch("aiohttp.ClientSession", session):
        ok = await M3UDigestTask()._send_digest_discord(
            [], discord_content=["**M3U Changes**"], is_test=is_test,
        )

    assert ok is False
    assert session.hosts() == ["discord.com"]
    assert "redirect (HTTP 302)" in caplog.text
    _assert_no_secret_or_location(caplog.text)


# ---------------------------------------------------------------------------
# Telegram: malformed tokens are refused before any request; 302 not followed.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [
    pytest.param("123:abc/../x", id="dot-dot-slash"),
    pytest.param("123:abc?x=1", id="query"),
    pytest.param("123:abc#x", id="fragment"),
    pytest.param("123:abc@evil", id="at"),
    pytest.param("123:abc%2Fx", id="encoded-slash"),
    pytest.param("123:a.b", id="dot"),
])
async def test_telegram_test_route_refuses_path_altering_token_without_a_request(async_client, token):
    session = RedirectingSession(_telegram_redirects_to_evil)
    with patch("aiohttp.ClientSession", session):
        response = await async_client.post(
            "/api/settings/test-telegram", json={"bot_token": token, "chat_id": CHAT_ID},
        )

    assert response.json() == {"success": False, "message": "Invalid bot token format"}
    assert session.requests == []


@pytest.mark.asyncio
async def test_telegram_test_route_does_not_follow_a_redirect(async_client, caplog):
    session = RedirectingSession(_telegram_redirects_to_evil)
    with caplog.at_level(logging.DEBUG), patch("aiohttp.ClientSession", session):
        response = await async_client.post(
            "/api/settings/test-telegram", json={"bot_token": BOT_TOKEN, "chat_id": CHAT_ID},
        )

    assert session.hosts() == [TELEGRAM_HOST]
    assert response.json() == {
        "success": False,
        "message": "Telegram answered with a redirect (HTTP 302); redirects are not followed",
    }
    _assert_no_secret_or_location(caplog.text)


@pytest.mark.asyncio
async def test_telegram_alert_method_send_does_not_follow_a_redirect(caplog):
    method = TelegramBotMethod(1, "ops", {"bot_token": BOT_TOKEN, "chat_id": CHAT_ID})
    session = RedirectingSession(_telegram_redirects_to_evil)
    with caplog.at_level(logging.DEBUG), patch("aiohttp.ClientSession", session):
        ok = await method.send(_message())

    assert ok is False
    assert session.hosts() == [TELEGRAM_HOST]
    assert "redirect (HTTP 302)" in caplog.text
    _assert_no_secret_or_location(caplog.text)


@pytest.mark.asyncio
async def test_telegram_alert_method_bot_check_does_not_follow_a_redirect(caplog):
    method = TelegramBotMethod(1, "ops", {"bot_token": BOT_TOKEN, "chat_id": CHAT_ID})
    session = RedirectingSession(_telegram_redirects_to_evil)
    with caplog.at_level(logging.DEBUG), patch("aiohttp.ClientSession", session):
        ok, message = await method.test_connection()

    assert ok is False
    assert message == "Telegram answered with a redirect (HTTP 302); redirects are not followed"
    assert session.hosts() == [TELEGRAM_HOST]
    _assert_no_secret_or_location(caplog.text + message)


@pytest.mark.asyncio
async def test_telegram_alert_method_test_send_does_not_follow_a_redirect(caplog):
    """getMe answers normally and only sendMessage is redirected."""
    method = TelegramBotMethod(1, "ops", {"bot_token": BOT_TOKEN, "chat_id": CHAT_ID})
    session = RedirectingSession(_telegram_redirects_send_only)
    with caplog.at_level(logging.DEBUG), patch("aiohttp.ClientSession", session):
        ok, message = await method.test_connection()

    assert ok is False
    assert session.hosts() == [TELEGRAM_HOST, TELEGRAM_HOST]
    _assert_no_secret_or_location(caplog.text + message)

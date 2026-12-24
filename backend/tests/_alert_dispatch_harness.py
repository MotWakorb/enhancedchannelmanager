"""Drive alerts through the real dispatcher, with only outbound HTTP faked.

Since GH #1026 every external destination (Discord, Telegram, email, ntfy) is
an ``alert_methods`` row, and every alert goes
``create_notification_internal`` -> ``_dispatch_to_alert_channels`` ->
``AlertMethodManager`` (severity and category filters, digest buffer) ->
the method class (escaping, platform limits) -> ``aiohttp``. Tests that
assert what a destination receives go through all of that here; only
``aiohttp.ClientSession`` (and the ntfy sender's httpx transport) is
replaced, by a recorder.

Import the fixture into a test module with::

    from tests._alert_dispatch_harness import alert_dispatch  # noqa: F401
"""
import asyncio
import functools
import json
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

DISCORD_WEBHOOK = "https://discord.com/api/webhooks/" + "0000/" + "x" * 12
TELEGRAM_HOST = "https://api.telegram.org/"
# Real Telegram token SHAPE (``<bot id>:<secret>``), assembled from parts so no
# token-shaped literal sits on one line (docs/pytest_conventions.md).
TELEGRAM_BOT_TOKEN = "123456789:" + "AAEabcdefghijklmno" + "pqrstuvwxyz012345"
TELEGRAM_CHAT_ID = "-1001234567890"

_ALL_SEVERITIES = {
    "notify_info": True,
    "notify_success": True,
    "notify_warning": True,
    "notify_error": True,
}

# Keyword arguments ``_dispatch_to_alert_channels`` accepts; a captured
# ``create_notification_internal`` call carries more (source_id, ...).
_DISPATCH_KWARGS = (
    "title", "message", "notification_type", "source", "metadata",
    "alert_category", "entity_id", "channel_settings",
)


class FakeResponse:
    def __init__(self, status: int, payload: Optional[dict] = None, headers: Optional[dict] = None):
        self.status = status
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}

    async def json(self):
        return self._payload

    async def text(self):
        return json.dumps(self._payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Outbox:
    """Stands in for ``aiohttp.ClientSession``; records every POST.

    A Telegram URL answers ``200 {"ok": true}`` and anything else ``204``,
    the success statuses the two senders expect.
    """

    def __init__(self):
        self.posts: List[tuple] = []

    def __call__(self, *args, **kwargs):
        return _FakeSession(self)

    def urls(self) -> List[str]:
        return [url for url, _ in self.posts]

    def payloads_to(self, url: str) -> List[dict]:
        return [payload for posted_url, payload in self.posts if posted_url == url]

    def discord_embeds(self, url: str = DISCORD_WEBHOOK) -> List[dict]:
        return [payload["embeds"][0] for payload in self.payloads_to(url)]

    def telegram_payloads(self) -> List[dict]:
        return [payload for url, payload in self.posts if url.startswith(TELEGRAM_HOST)]


class _FakeSession:
    def __init__(self, outbox: Outbox):
        self._outbox = outbox

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, json=None, **kwargs):
        self._outbox.posts.append((url, json))
        if url.startswith(TELEGRAM_HOST):
            return FakeResponse(200, {"ok": True})
        return FakeResponse(204)

    def get(self, url, **kwargs):
        return FakeResponse(200, {"ok": True, "result": {"username": "ecm_test_bot"}})


def _ntfy_transport(outbox: Outbox) -> httpx.MockTransport:
    """The ntfy sender's network: records the POST into ``outbox`` and answers 204."""
    def _answer(request: httpx.Request) -> httpx.Response:
        outbox.posts.append((str(request.url), None))
        return httpx.Response(204)

    return httpx.MockTransport(_answer)


class AlertDispatch:
    """Handle returned by the ``alert_dispatch`` fixture."""

    def __init__(self, session_factory, outbox: Outbox):
        self._session_factory = session_factory
        self.outbox = outbox

    def add_method(self, method_type: str, config: Dict[str, Any], **columns) -> int:
        """Insert an enabled alert-method row (every severity on unless overridden)."""
        from models import AlertMethod

        row_columns = {**_ALL_SEVERITIES, "enabled": True, "name": method_type, **columns}
        session = self._session_factory()
        try:
            row = AlertMethod(method_type=method_type, config=json.dumps(config), **row_columns)
            session.add(row)
            session.commit()
            row_id = row.id
        finally:
            session.close()
        import alert_methods

        if alert_methods._manager is not None:
            alert_methods._manager.reload_method(row_id)
        return row_id

    def add_discord(self, url: str = DISCORD_WEBHOOK, **columns) -> int:
        return self.add_method("discord", {"webhook_url": url}, **columns)

    def add_telegram(self, **columns) -> int:
        return self.add_method(
            "telegram",
            {"bot_token": TELEGRAM_BOT_TOKEN, "chat_id": TELEGRAM_CHAT_ID},
            **columns,
        )

    async def flush(self):
        import alert_methods

        return await alert_methods.get_alert_manager().flush_now()

    async def dispatch(self, **kwargs) -> dict:
        """``_dispatch_to_alert_channels`` with ``kwargs``, then flush the digest buffer."""
        from services.notification_service import _dispatch_to_alert_channels

        call = {key: kwargs[key] for key in _DISPATCH_KWARGS if key in kwargs}
        call.setdefault("title", None)
        call.setdefault("notification_type", "info")
        call.setdefault("source", None)
        call.setdefault("metadata", None)
        results = await _dispatch_to_alert_channels(**call)
        await self.flush()
        return results

    async def notify(self, **kwargs) -> Optional[dict]:
        """``create_notification_internal`` end to end, including its background dispatch."""
        from services import notification_service

        dispatches = []

        def _capture(coro):
            task = asyncio.ensure_future(coro)
            dispatches.append(task)
            return task

        with patch.object(notification_service.asyncio, "create_task", side_effect=_capture):
            result = await notification_service.create_notification_internal(**kwargs)
        await asyncio.gather(*dispatches)
        await self.flush()
        return result


@pytest.fixture
def alert_dispatch(monkeypatch, test_engine):
    """Real dispatcher over the in-memory test database; outbound HTTP recorded.

    Points ``database.get_session`` at ``test_engine``, registers the four
    shipped method classes (other suites clear the registry without restoring
    it), and starts from a fresh global alert manager.
    """
    import alert_methods
    import database
    from alert_methods_discord import DiscordWebhookMethod
    from alert_methods_ntfy import NtfyMethod
    from alert_methods_smtp import SMTPMethod
    from alert_methods_telegram import TelegramBotMethod

    session_factory = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False,
    )
    monkeypatch.setattr(database, "_SessionLocal", session_factory)
    for cls in (DiscordWebhookMethod, TelegramBotMethod, NtfyMethod, SMTPMethod):
        monkeypatch.setitem(alert_methods._method_registry, cls.method_type, cls)
    monkeypatch.setattr(alert_methods, "_manager", None)

    outbox = Outbox()
    # Every sender reaches aiohttp.ClientSession through the one module object.
    monkeypatch.setattr("aiohttp.ClientSession", outbox)
    # ntfy publishes through httpx on the SSRF-pinned transport (bead tr6mh);
    # its network is the same recorder, answering 204 as above.
    import alert_methods_ntfy
    monkeypatch.setattr(alert_methods_ntfy, "_transport", functools.partial(_ntfy_transport, outbox))

    yield AlertDispatch(session_factory, outbox)

    current = alert_methods._manager
    if current is not None and current._flush_task is not None:
        current._flush_task.cancel()

"""
Every Discord webhook sender that can carry third-party text must send
``allowed_mentions: {"parse": []}``.

Alert bodies interpolate provider-controlled values (stream names, group
names, M3U account names, upstream error text). Without ``allowed_mentions``
a value such as "@everyone" in message ``content`` pings the whole channel.
These tests mock the HTTP boundary and assert on the payload dict ECM posts.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from alert_methods import AlertMessage
from alert_methods_discord import DiscordWebhookMethod
from tests._alert_dispatch_harness import alert_dispatch  # noqa: F401 -- fixture

FAKE_WEBHOOK = "https://discord.com/api/webhooks/" + "0000/" + "x" * 12
HOSTILE = "@everyone <@123> <@&456> [x](http://evil)"
_ZWSP = "​"
HOSTILE_ESC = (
    f"@{_ZWSP}everyone \\<@{_ZWSP}123\\> \\<@{_ZWSP}&456\\> \\[x\\]\\(http\\://evil\\)"
)


def _mock_session(status=204):
    response = AsyncMock()
    response.status = status
    response.text = AsyncMock(return_value="")
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=response)
    ctx.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post.return_value = ctx
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


class TestDiscordAlertMethod:
    @pytest.mark.asyncio
    async def test_send_payload_suppresses_mentions(self):
        method = DiscordWebhookMethod(1, "ops", {"webhook_url": FAKE_WEBHOOK})
        session = _mock_session()
        with patch("alert_methods_discord.aiohttp.ClientSession", return_value=session):
            ok = await method.send(AlertMessage(
                title=f"Probe failed: {HOSTILE}",
                message=f"Stream {HOSTILE} is down",
                notification_type="error",
                source="stream_prober",
            ))

        assert ok is True
        session.post.assert_called_once()
        assert session.post.call_args.args[0] == FAKE_WEBHOOK
        payload = session.post.call_args.kwargs["json"]
        assert payload["allowed_mentions"] == {"parse": []}
        # The body is also markdown-escaped (bead 0ig8j); see
        # test_discord_alert_escape.py for the escaping contract.
        assert payload["embeds"][0]["description"] == f"Stream {HOSTILE_ESC} is down"


class TestNotificationDispatchDiscord:
    """``_dispatch_to_alert_channels`` used to post to the shared settings
    webhook itself. Since GH #1026 it reaches Discord only through the alert
    manager and ``DiscordWebhookMethod``, so this drives that real path: a
    migrated shared webhook must still never ping, singly or in a digest."""

    @pytest.mark.asyncio
    async def test_dispatch_payload_suppresses_mentions(self, alert_dispatch):
        alert_dispatch.add_discord(FAKE_WEBHOOK)

        results = await alert_dispatch.dispatch(
            title="M3U refresh failed",
            message=f"Account {HOSTILE} returned an error",
            notification_type="error",
            source="test",
        )

        assert results["discord"] is True
        assert alert_dispatch.outbox.urls() == [FAKE_WEBHOOK]
        [payload] = alert_dispatch.outbox.payloads_to(FAKE_WEBHOOK)
        assert payload["allowed_mentions"] == {"parse": []}
        assert payload["embeds"][0]["description"] == f"Account {HOSTILE_ESC} returned an error"

    @pytest.mark.asyncio
    async def test_batched_digest_payload_suppresses_mentions(self, alert_dispatch):
        alert_dispatch.add_discord(FAKE_WEBHOOK)
        from services.notification_service import _dispatch_to_alert_channels

        for i in range(3):
            await _dispatch_to_alert_channels(
                title=f"Refresh {i}", message=f"Account {HOSTILE}",
                notification_type="error", source="test", metadata=None,
            )
        await alert_dispatch.flush()

        [payload] = alert_dispatch.outbox.payloads_to(FAKE_WEBHOOK)
        assert payload["allowed_mentions"] == {"parse": []}
        assert "@everyone" not in payload["embeds"][0]["description"]


class TestSettingsTestDiscord:
    @pytest.mark.asyncio
    async def test_test_webhook_payload_suppresses_mentions(self, async_client):
        session = _mock_session()
        with patch("aiohttp.ClientSession", return_value=session):
            response = await async_client.post(
                "/api/settings/test-discord", json={"webhook_url": FAKE_WEBHOOK}
            )

        assert response.status_code == 200
        assert response.json()["success"] is True
        session.post.assert_called_once()
        assert session.post.call_args.args[0] == FAKE_WEBHOOK
        payload = session.post.call_args.kwargs["json"]
        assert payload["allowed_mentions"] == {"parse": []}
        assert payload["username"] == "ECM Test"

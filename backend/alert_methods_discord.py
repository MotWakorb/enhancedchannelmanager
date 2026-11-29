"""
Discord Webhook Alert Method.

Sends notifications to Discord via webhooks.
"""
import aiohttp
import logging
from typing import Dict, Any

from alert_methods import AlertMethod, AlertMessage, register_method
from discord_markdown import escape_to_fit, no_mentions

logger = logging.getLogger(__name__)

# Discord's embed limits (characters). A payload over any of them is rejected
# outright with a 400, so the alert would be lost rather than shortened.
EMBED_TITLE_LIMIT = 256
EMBED_DESCRIPTION_LIMIT = 4096
EMBED_FIELD_NAME_LIMIT = 256
EMBED_FIELD_VALUE_LIMIT = 1024
EMBED_FOOTER_LIMIT = 2048
EMBED_MAX_FIELDS = 25
EMBED_TOTAL_LIMIT = 6000


@register_method
class DiscordWebhookMethod(AlertMethod):
    """Sends alerts to Discord via webhook."""

    method_type = "discord"
    display_name = "Discord Webhook"
    required_config_fields = ["webhook_url"]
    optional_config_fields = {
        "username": "ECM Alerts",
        "avatar_url": "",
        "include_timestamp": True,
    }

    # Discord embed colors by notification type
    EMBED_COLORS = {
        "info": 0x3B82F6,     # Blue
        "success": 0x22C55E,  # Green
        "warning": 0xF59E0B,  # Amber
        "error": 0xEF4444,    # Red
    }

    def _build_embed(self, message: AlertMessage) -> Dict[str, Any]:
        """Render an alert as a Discord embed with its text escaped and bounded.

        The alert title, message and metadata values are plain text that can
        carry provider-controlled values, so each is escaped here, on the
        Discord path only (the same AlertMessage also goes to email, Telegram
        and ntfy). The emoji prefix is ECM's own. Field names come from
        metadata keys, which an authenticated caller of POST /api/notifications
        chooses, so they are escaped too. The footer is ECM's own source label,
        and Discord does not render markdown in footers.
        """
        embed: Dict[str, Any] = {
            "color": self.EMBED_COLORS.get(message.notification_type, 0x808080),
        }
        if message.title:
            prefix = f"{self.get_emoji(message.notification_type)} "
            embed["title"] = prefix + escape_to_fit(message.title, EMBED_TITLE_LIMIT - len(prefix))
        if message.message:
            embed["description"] = escape_to_fit(message.message, EMBED_DESCRIPTION_LIMIT, multiline=True)

        if self.config.get("include_timestamp", True):
            embed["timestamp"] = message.timestamp.isoformat()

        if message.source:
            embed["footer"] = {"text": f"Source: {message.source}"[:EMBED_FOOTER_LIMIT]}

        fields = []
        for key, value in (message.metadata or {}).items():
            if isinstance(value, (str, int, float, bool)):
                fields.append({
                    "name": escape_to_fit(key.replace("_", " ").title(), EMBED_FIELD_NAME_LIMIT),
                    "value": escape_to_fit(value, EMBED_FIELD_VALUE_LIMIT),
                    "inline": True,
                })
        fields = fields[:EMBED_MAX_FIELDS]

        # Discord rejects the whole embed past its total. Shed trailing fields
        # first, then shorten the description, so the alert still arrives.
        def total() -> int:
            return (
                len(embed.get("title", ""))
                + len(embed.get("description", ""))
                + len(embed.get("footer", {}).get("text", ""))
                + sum(len(f["name"]) + len(f["value"]) for f in fields)
            )

        while fields and total() > EMBED_TOTAL_LIMIT:
            fields.pop()
        if "description" in embed and total() > EMBED_TOTAL_LIMIT:
            room = EMBED_TOTAL_LIMIT - (total() - len(embed["description"]))
            embed["description"] = escape_to_fit(message.message, max(room, 0), multiline=True)
        if fields:
            embed["fields"] = fields
        return embed

    async def send(self, message: AlertMessage) -> bool:
        """Send a message to Discord via webhook."""
        webhook_url = self.config.get("webhook_url")
        logger.debug(
            "[ALERTS-DISCORD] Sending to %s: type=%s title=%r",
            self.name, message.notification_type, message.title,
        )
        if not webhook_url:
            logger.error("[ALERTS-DISCORD] Discord method %s: No webhook URL configured", self.name)
            return False

        embed = self._build_embed(message)

        # Alert text can carry provider-controlled values (stream, group and
        # account names), so the payload never allows a ping.
        payload: Dict[str, Any] = {"embeds": [embed], "allowed_mentions": no_mentions()}

        # Add optional username and avatar
        username = self.config.get("username")
        if username:
            payload["username"] = username

        avatar_url = self.config.get("avatar_url")
        if avatar_url:
            payload["avatar_url"] = avatar_url

        # Send to Discord
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    webhook_url,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    if response.status == 204:
                        logger.debug("[ALERTS-DISCORD] Message sent successfully to %s", self.name)
                        return True
                    elif response.status == 429:
                        # Rate limited
                        retry_after = response.headers.get("Retry-After", "unknown")
                        logger.warning(
                            "[ALERTS-DISCORD] Discord method %s: Rate limited, retry after %ss",
                            self.name, retry_after,
                        )
                        return False
                    else:
                        text = await response.text()
                        logger.error(
                            "[ALERTS-DISCORD] Discord method %s: Failed with status %s: %s",
                            self.name, response.status, text,
                        )
                        return False

        except aiohttp.ClientError as e:
            logger.error("[ALERTS-DISCORD] Discord method %s: Connection error: %s", self.name, e)
            return False
        except Exception as e:
            logger.exception("[ALERTS-DISCORD] Discord method %s: Unexpected error: %s", self.name, e)
            return False

    async def test_connection(self) -> tuple[bool, str]:
        """Test the Discord webhook by sending a test message."""
        logger.info("[ALERTS-DISCORD] Testing connection for method %s", self.name)
        webhook_url = self.config.get("webhook_url")
        if not webhook_url:
            logger.debug("[ALERTS-DISCORD] Test failed: no webhook_url for %s", self.name)
            return False, "No webhook URL configured"

        # Validate webhook URL format
        if not webhook_url.startswith("https://discord.com/api/webhooks/") and \
           not webhook_url.startswith("https://discordapp.com/api/webhooks/"):
            logger.debug("[ALERTS-DISCORD] Test failed: invalid webhook URL format for %s", self.name)
            return False, "Invalid Discord webhook URL format"

        # Send a test message
        test_message = AlertMessage(
            title="Connection Test",
            message="This is a test message from Enhanced Channel Manager. "
                    "If you see this, your Discord webhook is configured correctly!",
            notification_type="info",
            source="ECM Alert Test",
        )

        try:
            success = await self.send(test_message)
            if success:
                return True, "Test message sent successfully"
            else:
                return False, "Failed to send test message"
        except Exception as e:
            return False, f"Error during test: {str(e)}"

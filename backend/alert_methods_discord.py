"""
Discord Webhook Alert Method.

Sends notifications to Discord via webhooks.
"""
import aiohttp
import logging
from typing import Dict, Any

from alert_methods import AlertMethod, AlertMessage, register_method
from credential_sentinel import credential_is_present
from discord_markdown import discord_body_for_log, escape_to_fit, no_mentions
from log_utils import redact_exception, redact_exception_text
from notification_validation import (
    DISCORD_WEBHOOK_ERROR,
    is_redirect_status,
    is_valid_discord_webhook,
    redirect_refusal_message,
)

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

    @classmethod
    def validate_config(cls, config: Dict[str, Any]) -> tuple[bool, str]:
        """Require a webhook URL on an allowlisted Discord host (GH #1026).

        The URL is POSTed verbatim, so this is the same SSRF guard the shared
        settings webhook had on save. It also rejects the ``'********'`` mask.
        """
        is_valid, error = super().validate_config(config)
        if not is_valid:
            return is_valid, error
        if not is_valid_discord_webhook(config.get("webhook_url")):
            return False, DISCORD_WEBHOOK_ERROR
        return True, ""

    def _build_embed(self, message: AlertMessage) -> Dict[str, Any]:
        """Render an alert as a Discord embed with its text escaped and bounded.

        The alert title, message and metadata values are plain text that can
        carry provider-controlled values, so each is escaped here, on the
        Discord path only (the same AlertMessage also goes to email, Telegram
        and ntfy). The emoji prefix is ECM's own. Field names come from
        metadata keys, which an authenticated caller of POST /api/notifications
        chooses, so they are escaped too. The footer is ECM's own source label,
        and Discord does not render markdown in footers.

        Since GH #1026 every Discord destination, including the old shared
        webhook, is sent through here, so this is the one place the escaping
        has to hold.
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

        # Discord rejects an empty field value, so blank values are left out
        # rather than sent (GH #1026).
        fields = []
        for key, value in (message.metadata or {}).items():
            if isinstance(value, (str, int, float, bool)) and str(value):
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
        # Rows written before the allowlist existed (or restored from an old
        # backup) are re-checked here, so a non-Discord URL is never POSTed.
        if not is_valid_discord_webhook(webhook_url):
            logger.error("[ALERTS-DISCORD] Discord method %s: Webhook URL is not on an allowlisted Discord host", self.name)
            return False

        embed = self._build_embed(message)

        # Alert text can carry provider-controlled values (stream, group and
        # account names), so the payload never allows a ping.
        payload: Dict[str, Any] = {"embeds": [embed], "allowed_mentions": no_mentions()}

        # A standard backup scrubs alert-method usernames to the redaction
        # placeholder; a row restored from one posts under the webhook's own
        # name rather than as "***REDACTED***".
        username = self.config.get("username")
        if credential_is_present(username):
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
                    allow_redirects=False,
                ) as response:
                    if response.status == 204:
                        logger.debug("[ALERTS-DISCORD] Message sent successfully to %s", self.name)
                        return True
                    if is_redirect_status(response.status):
                        # Neither the body nor Location is logged: either can
                        # name the redirect target or echo the webhook URL.
                        logger.error(
                            "[ALERTS-DISCORD] Discord method %s: %s",
                            self.name, redirect_refusal_message("Discord", response.status),
                        )
                        return False
                    elif response.status == 429:
                        # Rate limited
                        retry_after = response.headers.get("Retry-After", "unknown")
                        logger.warning(
                            "[ALERTS-DISCORD] Discord method %s: Rate limited, retry after %ss",
                            self.name, retry_after,
                        )
                        return False
                    else:
                        # Upstream output: it can echo the webhook token.
                        text = await response.text()
                        logger.error(
                            "[ALERTS-DISCORD] Discord method %s: Failed with status %s: %s",
                            self.name, response.status, discord_body_for_log(text, webhook_url),
                        )
                        return False

        except aiohttp.ClientError as e:
            logger.error(
                "[ALERTS-DISCORD] Discord method %s: Connection error: %s",
                self.name, redact_exception_text(e),
            )
            return False
        except Exception as e:
            logger.error(
                "[ALERTS-DISCORD] Discord method %s: Unexpected error: %s",
                self.name, redact_exception(e),
            )
            return False

    async def test_connection(self) -> tuple[bool, str]:
        """Test the Discord webhook by sending a test message."""
        logger.info("[ALERTS-DISCORD] Testing connection for method %s", self.name)
        webhook_url = self.config.get("webhook_url")
        if not webhook_url:
            logger.debug("[ALERTS-DISCORD] Test failed: no webhook_url for %s", self.name)
            return False, "No webhook URL configured"

        # Validate webhook URL format (same allowlist as validate_config)
        if not is_valid_discord_webhook(webhook_url):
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
            # The exception text can carry the webhook URL, which is the
            # secret (security review F3): fixed message out, scrubbed log.
            logger.warning(
                "[ALERTS-DISCORD] Connection test for %s failed: %s: %s",
                self.name, type(e).__name__, redact_exception_text(e),
            )
            return False, "Unexpected error while testing Discord; see the backend log"

"""
Telegram Bot Alert Method.

Sends notifications to Telegram via Bot API.
"""
import aiohttp
import logging
from typing import Any, Dict, List, Tuple

from alert_methods import AlertMethod, AlertMessage, register_method
from log_utils import redact_exception, redact_exception_text
from notification_validation import (
    TELEGRAM_BOT_TOKEN_ERROR,
    is_redirect_status,
    is_valid_telegram_bot_token,
    redirect_refusal_message,
)

logger = logging.getLogger(__name__)

# Telegram rejects a message longer than 4096 characters (counted after the
# HTML/Markdown markup is parsed) with a 400, which would lose a whole digest.
# The title, metadata and footer are capped and the body gets what is left.
_TEXT_LIMIT = 4096
_TITLE_LIMIT = 256
_SOURCE_LIMIT = 100
_METADATA_VALUE_LIMIT = 200
# Metadata lines stop once their total reaches this, so the body always keeps
# at least _TEXT_LIMIT - _TITLE_LIMIT - _SOURCE_LIMIT - _METADATA_BUDGET
# - _FIXED_OVERHEAD characters.
_METADATA_BUDGET = 1500
# Room for the emoji, separators and the timestamp footer.
_FIXED_OVERHEAD = 64


def _log_test_failure(name: str, error: BaseException) -> None:
    """Log a connection-test failure without the secret its text may carry."""
    logger.warning(
        "[ALERTS-TELEGRAM] Connection test for %s failed: %s: %s",
        name, type(error).__name__, redact_exception_text(error),
    )


def _utf16_len(text: str) -> int:
    """Length in UTF-16 code units, the unit Telegram's message limit uses.

    Trade-off: a flag emoji is 2 code points but 4 UTF-16
    units, so a code-point count let a digest of flags overrun 4096. Counting
    UTF-16 units is safe whichever unit Telegram counts, since it is never
    smaller than the code-point count.
    """
    return len(text.encode("utf-16-le")) // 2


def _truncate_utf16(text: str, limit: int) -> str:
    """``truncate_text`` measured in UTF-16 units; the "…" counts as one."""
    if limit <= 0:
        return ""
    if _utf16_len(text) <= limit:
        return text
    budget = limit - 1
    used = 0
    for index, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if used + width > budget:
            return text[:index] + "…"
        used += width
    return text


@register_method
class TelegramBotMethod(AlertMethod):
    """Sends alerts to Telegram via Bot API."""

    method_type = "telegram"
    display_name = "Telegram Bot"
    required_config_fields = ["bot_token", "chat_id"]
    optional_config_fields = {
        "parse_mode": "HTML",
        "disable_notification": False,
        "disable_web_page_preview": True,
    }

    TELEGRAM_API_BASE = "https://api.telegram.org/bot"

    # Emoji for notification types
    TYPE_EMOJI = {
        "info": "ℹ️",
        "success": "✅",
        "warning": "⚠️",
        "error": "❌",
    }

    @classmethod
    def validate_config(cls, config: Dict[str, Any]) -> tuple[bool, str]:
        """Require a well-formed bot token (GH #1026).

        The token is interpolated into the Bot API URL path, so a malformed
        value is refused here, as the settings test endpoint always did. This
        also rejects the ``'********'`` mask.
        """
        is_valid, error = super().validate_config(config)
        if not is_valid:
            return is_valid, error
        if not is_valid_telegram_bot_token(config.get("bot_token")):
            return False, TELEGRAM_BOT_TOKEN_ERROR
        return True, ""

    @staticmethod
    def _bounded_parts(message: AlertMessage) -> Tuple[str, str, List[Tuple[str, str]], str]:
        """Plain-text title, body, metadata and source, sized to fit one message.

        Lengths are measured before escaping because Telegram counts the text
        after it parses the markup, so escapes and tags do not use the budget.
        """
        title = _truncate_utf16(message.title or "Notification", _TITLE_LIMIT)
        source = _truncate_utf16(message.source or "", _SOURCE_LIMIT)
        metadata: List[Tuple[str, str]] = []
        metadata_used = 0
        for key, value in (message.metadata or {}).items():
            if not isinstance(value, (str, int, float, bool)):
                continue
            label = _truncate_utf16(key.replace("_", " ").title(), _METADATA_VALUE_LIMIT)
            text = _truncate_utf16(str(value), _METADATA_VALUE_LIMIT)
            line_length = _utf16_len(label) + _utf16_len(text) + 3  # "label: value\n"
            if metadata_used + line_length > _METADATA_BUDGET:
                break
            metadata.append((label, text))
            metadata_used += line_length
        used = _utf16_len(title) + _utf16_len(source) + metadata_used + _FIXED_OVERHEAD
        body = _truncate_utf16(message.message, _TEXT_LIMIT - used)
        return title, body, metadata, source

    def _format_html_message(self, message: AlertMessage) -> str:
        """Format message as HTML for Telegram."""
        emoji = self.TYPE_EMOJI.get(message.notification_type, "📢")
        title, body, metadata, source = self._bounded_parts(message)
        parts = []

        # Title with emoji
        parts.append(f"{emoji} <b>{self._escape_html(title)}</b>")

        parts.append("")

        # Message body
        parts.append(self._escape_html(body))

        # Metadata. The label is built from a metadata KEY, which a caller of
        # POST /api/notifications chooses, so it is escaped like the value:
        # one raw "<" anywhere makes Telegram reject the whole message.
        if metadata:
            parts.append("")
            for label, value in metadata:
                parts.append(f"<b>{self._escape_html(label)}:</b> {self._escape_html(value)}")

        # Footer
        parts.append("")
        footer_parts = []
        if source:
            footer_parts.append(f"📍 {self._escape_html(source)}")
        footer_parts.append(f"🕐 {message.timestamp.strftime('%Y-%m-%d %H:%M:%S UTC')}")
        parts.append("<i>" + " | ".join(footer_parts) + "</i>")

        return "\n".join(parts)

    def _format_markdown_message(self, message: AlertMessage) -> str:
        """Format message as Markdown for Telegram."""
        emoji = self.TYPE_EMOJI.get(message.notification_type, "📢")
        title, body, metadata, source = self._bounded_parts(message)
        parts = []

        # Title with emoji
        parts.append(f"{emoji} *{self._escape_markdown(title)}*")

        parts.append("")

        # Message body
        parts.append(self._escape_markdown(body))

        # Metadata
        if metadata:
            parts.append("")
            for label, value in metadata:
                parts.append(f"*{self._escape_markdown(label)}:* {self._escape_markdown(value)}")

        # Footer
        parts.append("")
        footer_parts = []
        if source:
            footer_parts.append(f"📍 {self._escape_markdown(source)}")
        footer_parts.append(f"🕐 {message.timestamp.strftime('%Y-%m-%d %H:%M:%S UTC')}")
        parts.append("_" + " | ".join(footer_parts) + "_")

        return "\n".join(parts)

    @staticmethod
    def _escape_html(text: str) -> str:
        """Escape HTML special characters."""
        return (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    @staticmethod
    def _escape_markdown(text: str) -> str:
        """Escape Markdown special characters for Telegram."""
        # The backslash goes FIRST (security review F4): MarkdownV2 reads "\\"
        # as an escaped backslash, so an unescaped one in provider text turned
        # the escape added for the next character back into live markup.
        chars_to_escape = ['\\', '_', '*', '[', ']', '(', ')', '~', '`', '>', '#', '+', '-', '=', '|', '{', '}', '.', '!']
        for char in chars_to_escape:
            text = text.replace(char, f"\\{char}")
        return text

    async def send(self, message: AlertMessage) -> bool:
        """Send a message to Telegram via Bot API."""
        bot_token = self.config.get("bot_token")
        chat_id = self.config.get("chat_id")
        # The chat id is masked on every read path (GH #1026), so it is not
        # logged either; the method name identifies the destination.
        logger.debug(
            "[ALERTS-TELEGRAM] Sending to %s: type=%s title=%r",
            self.name, message.notification_type, message.title,
        )

        if not bot_token or not chat_id:
            logger.error("[ALERTS-TELEGRAM] Telegram method %s: Missing bot_token or chat_id", self.name)
            return False
        # Rows written before validate_config checked the token shape are
        # re-checked here, so a malformed token never rewrites the URL path.
        if not is_valid_telegram_bot_token(bot_token):
            logger.error("[ALERTS-TELEGRAM] Telegram method %s: Bot token is not in the <id>:<secret> format", self.name)
            return False

        parse_mode = self.config.get("parse_mode", "HTML")

        # Format message based on parse mode
        if parse_mode == "HTML":
            text = self._format_html_message(message)
        elif parse_mode == "Markdown" or parse_mode == "MarkdownV2":
            text = self._format_markdown_message(message)
        else:
            text = _truncate_utf16(self.format_message(message), _TEXT_LIMIT)

        # Build request payload
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_notification": self.config.get("disable_notification", False),
            "disable_web_page_preview": self.config.get("disable_web_page_preview", True),
        }

        url = f"{self.TELEGRAM_API_BASE}{bot_token}/sendMessage"

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    url,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=10),
                    allow_redirects=False,
                ) as response:
                    # Checked before the body is parsed: a redirect body is
                    # rarely JSON, and a decode error names the token URL.
                    if is_redirect_status(response.status):
                        logger.error(
                            "[ALERTS-TELEGRAM] Telegram method %s: %s",
                            self.name, redirect_refusal_message("Telegram", response.status),
                        )
                        return False
                    result = await response.json()

                    if response.status == 200 and result.get("ok"):
                        logger.debug("[ALERTS-TELEGRAM] Message sent successfully to %s", self.name)
                        return True
                    elif response.status == 429:
                        # Rate limited
                        retry_after = result.get("parameters", {}).get("retry_after", "unknown")
                        logger.warning(
                            "[ALERTS-TELEGRAM] Telegram method %s: Rate limited, retry after %ss",
                            self.name, retry_after,
                        )
                        return False
                    else:
                        error_desc = result.get("description", "Unknown error")
                        logger.error(
                            "[ALERTS-TELEGRAM] Telegram method %s: Failed with status %s: %s",
                            self.name, response.status, error_desc,
                        )
                        return False

        # The exception text can name the request URL, and the Bot API URL
        # holds the bot token: a non-JSON answer (a 502 HTML page) raises
        # ContentTypeError with ``url='.../bot<token>/sendMessage'``. Only the
        # persistent log file scrubs; the console and the debug-bundle ring
        # buffer do not, so the text is scrubbed here, and the catch-all
        # logs the scrubbed chain instead of a raw exc_info traceback
        # (enhancedchannelmanager-f88y3.28).
        except aiohttp.ClientError as e:
            logger.error(
                "[ALERTS-TELEGRAM] Telegram method %s: Connection error: %s: %s",
                self.name, type(e).__name__, redact_exception_text(e),
            )
            return False
        except Exception as e:
            logger.error(
                "[ALERTS-TELEGRAM] Telegram method %s: Unexpected error: %s",
                self.name, redact_exception(e),
            )
            return False

    async def test_connection(self) -> tuple[bool, str]:
        """Test the Telegram bot connection."""
        logger.info("[ALERTS-TELEGRAM] Testing connection for method %s", self.name)
        bot_token = self.config.get("bot_token")
        chat_id = self.config.get("chat_id")

        if not bot_token:
            logger.debug("[ALERTS-TELEGRAM] Test failed: no bot_token for %s", self.name)
            return False, "Bot token not configured"
        if not chat_id:
            logger.debug("[ALERTS-TELEGRAM] Test failed: no chat_id for %s", self.name)
            return False, "Chat ID not configured"
        # Same guard as send(): the token goes into the getMe URL path below.
        if not is_valid_telegram_bot_token(bot_token):
            logger.debug("[ALERTS-TELEGRAM] Test failed: malformed bot_token for %s", self.name)
            return False, TELEGRAM_BOT_TOKEN_ERROR

        # First, verify the bot token by calling getMe
        logger.debug("[ALERTS-TELEGRAM] Verifying bot token via getMe")
        url = f"{self.TELEGRAM_API_BASE}{bot_token}/getMe"

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(total=10),
                    allow_redirects=False,
                ) as response:
                    if is_redirect_status(response.status):
                        refusal = redirect_refusal_message("Telegram", response.status)
                        logger.warning("[ALERTS-TELEGRAM] Connection test for %s: %s", self.name, refusal)
                        return False, refusal
                    result = await response.json()

                    if response.status != 200 or not result.get("ok"):
                        error_desc = result.get("description", "Invalid bot token")
                        return False, f"Bot verification failed: {error_desc}"

                    bot_username = result.get("result", {}).get("username", "Unknown")
                    logger.debug("[ALERTS-TELEGRAM] Bot verified: @%s", bot_username)

            # Send test message
            test_message = AlertMessage(
                title="Connection Test",
                message="This is a test message from Enhanced Channel Manager. "
                        "If you see this, your Telegram bot is configured correctly!",
                notification_type="info",
                source="ECM Alert Test",
            )

            success = await self.send(test_message)
            if success:
                return True, f"Test message sent successfully via @{bot_username}"
            else:
                return False, (
                    f"Bot @{bot_username} verified but failed to send a message to the "
                    "configured chat. Check the chat ID and that the bot is in that chat."
                )

        # Security review F3: the exception text can carry the request URL,
        # and the Bot API URL holds the bot token. The caller gets a fixed
        # message; the detail goes to the log, scrubbed.
        except aiohttp.ClientError as e:
            _log_test_failure(self.name, e)
            return False, "Connection error while contacting Telegram; see the backend log"
        except Exception as e:
            _log_test_failure(self.name, e)
            return False, "Unexpected error while testing Telegram; see the backend log"

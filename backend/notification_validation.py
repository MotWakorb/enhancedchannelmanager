"""
Shared validators for Discord and Telegram alert destinations (GH #1026).

One place for the shape checks that the Discord / Telegram alert methods, the
settings test endpoints, the M3U digest sender and the legacy-settings
migration all apply. Before this module each caller carried its own copy, and
they had drifted: the settings save path accepted the canary/ptb Discord
hosts while the alert method and the M3U digest rejected them.
"""
import re
from typing import Any

# Discord webhook URL prefix — accepts the canonical discord.com host, the legacy
# discordapp.com host, and the canary/ptb subdomains. Anchored to the start so
# only well-formed webhook URLs are admitted. The webhook URL is POSTed
# verbatim, so this allowlist is the SSRF guard for every Discord sender.
#
# Both patterns are applied with ``fullmatch`` (security review nit): ``$``
# also matches before a trailing newline, and a prefix match accepted any
# trailing text, so "<valid>\n" or "<valid> extra" passed.
#
# Every quantifier is BOUNDED and an over-long value is refused before the
# regex runs (CodeQL py/polynomial-redos), so matching is linear in the
# capped length. The bounds are far above real shapes: a webhook path is an
# id plus a ~68-character token (plus an optional query), and a bot token is
# a ~10-digit id plus a 35-character secret.
_DISCORD_WEBHOOK_PATH_MAX = 512
_TELEGRAM_BOT_ID_MAX = 20
_TELEGRAM_SECRET_MAX = 128
DISCORD_WEBHOOK_RE = re.compile(
    r"https://(?:discord\.com|discordapp\.com|canary\.discord\.com|ptb\.discord\.com)"
    r"/api/webhooks/\S{1,%d}" % _DISCORD_WEBHOOK_PATH_MAX
)
_DISCORD_WEBHOOK_MAX_LEN = len("https://canary.discord.com/api/webhooks/") + _DISCORD_WEBHOOK_PATH_MAX

# Telegram bot tokens are ``<bot id>:<secret>``. The token is interpolated into
# the Bot API URL path, so anything outside this shape is refused rather than
# allowed to rewrite the request path.
TELEGRAM_BOT_TOKEN_RE = re.compile(
    r"[0-9]{1,%d}:[A-Za-z0-9_-]{1,%d}" % (_TELEGRAM_BOT_ID_MAX, _TELEGRAM_SECRET_MAX)
)
_TELEGRAM_BOT_TOKEN_MAX_LEN = _TELEGRAM_BOT_ID_MAX + 1 + _TELEGRAM_SECRET_MAX

DISCORD_WEBHOOK_ERROR = (
    "Invalid Discord webhook URL — must be an https webhook on "
    "discord.com / discordapp.com (e.g. https://discord.com/api/webhooks/...)."
)
TELEGRAM_BOT_TOKEN_ERROR = "Invalid bot token format"


def is_valid_discord_webhook(url: Any) -> bool:
    """Whether ``url`` is a Discord webhook URL on an allowlisted host."""
    return (
        isinstance(url, str)
        and len(url) <= _DISCORD_WEBHOOK_MAX_LEN
        and bool(DISCORD_WEBHOOK_RE.fullmatch(url))
    )


def is_valid_telegram_bot_token(token: Any) -> bool:
    """Whether ``token`` has the ``<bot id>:<secret>`` Telegram token shape."""
    return (
        isinstance(token, str)
        and len(token) <= _TELEGRAM_BOT_TOKEN_MAX_LEN
        and bool(TELEGRAM_BOT_TOKEN_RE.fullmatch(token))
    )


def is_redirect_status(status: int) -> bool:
    """Whether an HTTP status is a 3xx redirect.

    Every Discord and Telegram request is made with ``allow_redirects=False``
    (aiohttp follows redirects by default), so a 3xx reaches the caller. It is
    a failed send: following it would re-send the payload, and for Telegram
    the bot-token URL, to whatever host the ``Location`` header names.
    """
    return 300 <= status < 400


def redirect_refusal_message(service: str, status: int) -> str:
    """Operator-facing text for a refused redirect; names no URL or token."""
    return f"{service} answered with a redirect (HTTP {status}); redirects are not followed"

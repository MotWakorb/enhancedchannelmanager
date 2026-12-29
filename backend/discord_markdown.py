"""
Discord webhook safety helpers.

Third-party values (M3U group and stream names, upstream text) are placed
inside ECM's own Discord markdown. Two independent layers keep them inert:

- ``no_mentions()`` goes on every webhook payload as ``allowed_mentions``, so
  Discord pings nobody whatever the content says.
- ``escape_markdown()`` is applied to each third-party value before it is
  interpolated, so it cannot add formatting, masked or auto-linked URLs, or
  mention syntax that renders as a highlighted mention.

Alert titles and messages are built once as plain text and sent to every
destination, so they are escaped only where they are rendered for Discord
(``alert_methods_discord`` and the shared-webhook branch of
``services.notification_service``). ``escape_to_fit()`` also bounds the
escaped text to a Discord length limit.
"""
import re
from typing import Optional

# Backslash-escaped. "<" covers <@id>, <@&id>, <#id>, <t:..> and <url> forms.
_MARKDOWN_SPECIAL_RE = re.compile(r"([\\*_~`|>#\-\[\]()<])")
# A value starting "1. " renders as an ordered list item. Only that leading
# "digits." is escaped; other periods are ordinary text.
_ORDERED_LIST_RE = re.compile(r"^(\s*\d+)\.(?=\s|$)")
# Breaking "scheme:" stops Discord auto-linking an http(s) URL. No word
# boundary: a scheme glued to a word character ("xhttp://") still links.
_URL_SCHEME_RE = re.compile(r"(https?):(?=//)", re.IGNORECASE)
# A value must not start new lines (headings, quotes, fake bullets). Covers
# the Unicode line and paragraph separators and NEL as well as CR and LF.
_LINE_BREAK_RE = re.compile("[\r\n\u2028\u2029\x85]+")
# One line break at a time, so blank lines in a multi-line value survive.
_LINE_SPLIT_RE = re.compile("\r\n|[\r\n\u2028\u2029\x85]")

# Zero-width space after "@" breaks @everyone, @here and <@id> as Discord
# parses them, the same approach discord.py's escape_mentions uses.
_ZWSP = "\u200b"
_ELLIPSIS = "\u2026"


def escape_markdown(value, max_len: Optional[int] = None) -> str:
    """Render a third-party value as inert Discord text.

    Args:
        value: The value to escape. Non-strings are converted with ``str()``.
        max_len: If set, a longer value is cut to ``max_len`` characters
            (the last one an ellipsis) before escaping, so no escape sequence
            is split. Escaping at most doubles a character, so the result is
            at most ``2 * max_len`` long.

    Returns:
        The escaped text, which Discord displays as the original characters
        (bar collapsed line breaks and truncation) with no formatting, links
        or mentions.
    """
    text = _LINE_BREAK_RE.sub(" ", str(value))
    if max_len is not None and len(text) > max_len:
        text = text[:max_len - 1] + _ELLIPSIS
    text = _MARKDOWN_SPECIAL_RE.sub(r"\\\1", text)
    text = _URL_SCHEME_RE.sub(r"\1\\:", text)
    text = _ORDERED_LIST_RE.sub(r"\1\\.", text)
    return text.replace("@", "@" + _ZWSP)


def escape_markdown_lines(value, max_len: Optional[int] = None) -> str:
    """Escape a multi-line third-party value, keeping its line breaks.

    Alert messages are plain text whose lines are ECM's layout (a digest is
    one line per alert). Each line is escaped on its own with
    :func:`escape_markdown`, so a line can never start a heading, quote or
    list, and the breaks between lines survive.

    Args:
        value: The value to escape. Non-strings are converted with ``str()``.
        max_len: If set, a longer value is cut to ``max_len`` characters
            (the last one an ellipsis) before escaping.

    Returns:
        The escaped lines joined with ``"\\n"``.
    """
    text = str(value)
    if max_len is not None and len(text) > max_len:
        text = text[:max_len - 1] + _ELLIPSIS
    return "\n".join(escape_markdown(line) for line in _LINE_SPLIT_RE.split(text))


def escape_to_fit(value, limit: int, multiline: bool = False) -> str:
    """Escape a third-party value and shorten it to fit ``limit`` characters.

    Escaping grows the text, so a Discord length limit has to be met on the
    escaped form. This picks the largest pre-escape ``max_len`` whose escaped
    result fits, which keeps truncation ahead of escaping: an escape sequence
    is never split.

    Args:
        value: The value to escape.
        limit: The maximum length of the escaped result.
        multiline: Keep line breaks (:func:`escape_markdown_lines`) instead
            of collapsing them (:func:`escape_markdown`).

    Returns:
        The escaped text, at most ``limit`` characters long. A value that has
        to be shortened ends with an ellipsis.
    """
    if limit < 1:
        return ""
    escape = escape_markdown_lines if multiline else escape_markdown
    text = str(value)
    # Cut a huge value before any regex scan, so a multi-megabyte value is not
    # scanned in full on every step of the search below. This is safe because
    # escaping never makes text shorter, except where line breaks merge (a
    # run of breaks becomes one space, or "\r\n" becomes "\n"). A result of at
    # most ``limit`` characters therefore holds at most ``limit`` input
    # characters that are not line breaks. The 4 x limit cut loses some of
    # them only when more than 3 x limit of the kept characters are line
    # breaks, and then the result is merely shorter than it could be: still
    # escaped, still bounded, still never split. The ellipsis appended here
    # marks the cut even if the shortened text then fits whole.
    cut = 4 * limit
    if len(text) > cut:
        text = text[:cut - 1] + _ELLIPSIS
    escaped = escape(text)
    if len(escaped) <= limit:
        return escaped
    # The escaped length grows with max_len, so binary search for the largest
    # max_len that still fits. max_len=1 is just the ellipsis, which always fits.
    low, high, best = 1, limit, _ELLIPSIS
    while low <= high:
        middle = (low + high) // 2
        candidate = escape(text, max_len=middle)
        if len(candidate) <= limit:
            best, low = candidate, middle + 1
        else:
            high = middle - 1
    return best


def no_mentions() -> dict:
    """Return a fresh ``allowed_mentions`` value that permits no pings.

    Returns:
        ``{"parse": []}``, a new dict on every call so callers can't share
        mutable state.
    """
    return {"parse": []}


# How much of a failed Discord response body the log keeps (f88y3.21).
_DISCORD_BODY_LOG_CHARS = 300
# Input cut before the scrub, so a hostile body cannot make it expensive. Far
# past the log cap, so nothing cut here could reach the logged head.
_DISCORD_BODY_SCRUB_CHARS = 16000

# Discord's webhook suffixes (``/api/webhooks/<id>/<token>/slack``); the
# literal words are not secret and are left so prose using them stays readable.
_DISCORD_WEBHOOK_SUFFIXES = frozenset({"slack", "github"})


def _discord_webhook_secrets(webhook_url: str) -> frozenset:
    """The path segments after ``/api/webhooks/<id>/`` that may be the token.

    Every segment after the id is taken, not just the last one: the validator
    accepts ``/<token>/slack`` and ``/<token>/github``, where the token is not
    last (review S21-2). The id is not secret and is kept; segments under four
    characters are left to the structural rules by ``scrub_credential_values``.
    """
    from urllib.parse import urlsplit

    segments = [s for s in urlsplit(webhook_url).path.split("/") if s]
    try:
        start = segments.index("webhooks") + 2  # skip "webhooks" and the id
    except ValueError:
        return frozenset()
    return frozenset(
        s for s in segments[start:] if s.lower() not in _DISCORD_WEBHOOK_SUFFIXES
    )


def discord_body_for_log(text: str, webhook_url: str) -> str:
    """A failed Discord response body, safe and short enough to log.

    The body is upstream output: it can echo the webhook token (which is not
    registered when the URL is unsaved) or anything else. The token, in any
    encoding, is swept first, then the shared log scrub runs (URLs, IPs,
    registered values), line breaks are flattened, and the result is capped
    at ``_DISCORD_BODY_LOG_CHARS``. Fails closed (enhancedchannelmanager-f88y3.21).

    Shared by the settings test endpoint and the Discord alert method
    (moved here from ``routers/settings.py`` by f88y3.16).
    """
    try:
        from log_utils import redact_log_diagnostic
        from obfuscate import scrub_credential_values

        body = (text or "")[:_DISCORD_BODY_SCRUB_CHARS]
        body = scrub_credential_values(body, secrets=_discord_webhook_secrets(webhook_url))
        body = redact_log_diagnostic(body)
        body = " ".join(body.split())
        if len(body) > _DISCORD_BODY_LOG_CHARS:
            body = body[:_DISCORD_BODY_LOG_CHARS] + "..."
        return body
    except Exception:  # noqa: BLE001 - a log helper must not leak or raise
        return "(body unavailable)"

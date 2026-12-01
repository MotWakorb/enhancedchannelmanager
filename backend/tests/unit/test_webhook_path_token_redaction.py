"""Bot tokens and webhook tokens in a URL path are masked by every redactor
(enhancedchannelmanager-f88y3.15, security review finding S15-1).

Telegram puts the bot token in the path (``/bot<id>:<secret>/sendMessage``)
and Discord puts the webhook token there (``/api/webhooks/<id>/<token>``).
The URL rules kept the path whole: ``obfuscate_url`` replaced only the host,
and ``redact_url_credentials`` kept the host and the path. A token typed into
the Alert Methods dialog and tested before it is saved is never registered
with the literal sweep, so an aiohttp error quoting the request URL logged it.
Every token here is UNREGISTERED, so a pass proves the path rule caught it.
"""
import time

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from log_utils import (
    redact_exception,
    redact_exception_text,
    redact_log_diagnostic,
    redact_stored_credentials,
)
from obfuscate import (
    REDACTED,
    obfuscate_text,
    obfuscate_url,
    redact_text_url_credentials,
    redact_url_credentials,
)

TG_ID = "7123456789"
TG_SECRET = "AAHunregisteredS15secretZ9x8w7v6u5t"
TG_TOKEN = f"{TG_ID}:{TG_SECRET}"
HOOK_ID = "112233445566778899"
HOOK_TOKEN = "dWhUnregisteredS15tokenAbc123XyZ456-_q"

TELEGRAM_URLS = [
    f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
    f"https://api.telegram.org/bot{TG_TOKEN}/getMe",
    f"https://api.telegram.org/file/bot{TG_TOKEN}/photos/file_1.jpg",
    f"https://api.telegram.org/bot{TG_ID}%3A{TG_SECRET}/sendMessage",
    f"https://api.telegram.org/bot{TG_ID}%3a{TG_SECRET}/sendMessage",
]
DISCORD_URLS = [
    f"https://discord.com/api/webhooks/{HOOK_ID}/{HOOK_TOKEN}",
    f"https://discordapp.com/api/webhooks/{HOOK_ID}/{HOOK_TOKEN}",
    f"https://canary.discord.com/api/v10/webhooks/{HOOK_ID}/{HOOK_TOKEN}?wait=true",
    f"https://discord.com/api/webhooks/{HOOK_ID}/{HOOK_TOKEN}/slack",
    f"https://discord.com/API/Webhooks/{HOOK_ID}/{HOOK_TOKEN}/",
]
SECRET_URLS = TELEGRAM_URLS + DISCORD_URLS


def _leaks(text: str) -> list[str]:
    return [s for s in (TG_SECRET, TG_TOKEN, HOOK_TOKEN) if s in text]


def _content_type_error(url: str) -> aiohttp.ContentTypeError:
    url = URL(url, encoded=True)
    info = aiohttp.RequestInfo(url, "POST", CIMultiDictProxy(CIMultiDict()), url)
    return aiohttp.ContentTypeError(info, (), status=502, message="unexpected mimetype: text/html")


# ---------------------------------------------------------------------------
# Every redactor, both shapes.
# ---------------------------------------------------------------------------

REDACTORS = [
    ("redact_url_credentials", redact_url_credentials),
    ("obfuscate_url", obfuscate_url),
    ("redact_text_url_credentials", lambda u: redact_text_url_credentials(f"POST {u} failed")),
    ("obfuscate_text", lambda u: obfuscate_text(f"POST {u} failed")),
    ("redact_log_diagnostic", lambda u: redact_log_diagnostic(f"POST {u} failed")),
    ("redact_stored_credentials", lambda u: redact_stored_credentials(f"POST {u} failed")),
]


@pytest.mark.parametrize("url", SECRET_URLS)
@pytest.mark.parametrize("name, redactor", REDACTORS, ids=[n for n, _ in REDACTORS])
def test_path_token_is_masked_by_every_redactor(name, redactor, url):
    out = redactor(url)
    assert _leaks(out) == [], out
    assert REDACTED in out


@pytest.mark.parametrize("url", TELEGRAM_URLS)
def test_telegram_keeps_the_bot_prefix_and_the_method(url):
    out = redact_url_credentials(url)
    assert "/bot" + REDACTED in out
    assert TG_ID not in out
    assert out.startswith("https://api.telegram.org/")
    assert out.rsplit("/", 1)[1] == url.rsplit("/", 1)[1]


def test_discord_keeps_the_webhook_id_and_the_rest():
    url = f"https://canary.discord.com/api/v10/webhooks/{HOOK_ID}/{HOOK_TOKEN}/github?wait=true"
    assert redact_url_credentials(url) == (
        f"https://canary.discord.com/api/v10/webhooks/{HOOK_ID}/{REDACTED}/github?wait=true"
    )


@pytest.mark.parametrize("url", SECRET_URLS)
def test_masking_is_idempotent(url):
    once = redact_url_credentials(url)
    assert redact_url_credentials(once) == once
    assert redact_log_diagnostic(redact_log_diagnostic(url)) == redact_log_diagnostic(url)


# ---------------------------------------------------------------------------
# The runtime shape: an aiohttp error quoting the request URL.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [TELEGRAM_URLS[0], DISCORD_URLS[0]], ids=["telegram", "discord"])
def test_aiohttp_content_type_error_text_carries_no_token(url):
    error = _content_type_error(url)
    assert _leaks(str(error)), "precondition: the raw text quotes the token"
    assert _leaks(redact_exception_text(error)) == []
    assert _leaks(redact_exception(error)) == []


# ---------------------------------------------------------------------------
# Negatives: ordinary URLs keep their path.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/api/channels/123/streams",
        "https://example.com/robots/bot-status/ok",
        "https://example.com/botanical/garden/1234567:notatoken",
        "https://example.com/bots/7123456789/info",
        "https://example.com/bot7123456789/sendMessage",
        "https://example.com/api/webhooks",
        f"https://example.com/api/webhooks/{HOOK_ID}",
        f"https://example.com/webhooks/{HOOK_ID}/not-under-api",
        f"https://example.com/v1/api-docs/webhooks/{HOOK_ID}/page",
        "https://github.com/org/repo/settings/hooks/123456",
    ],
)
def test_ordinary_urls_keep_their_path(url):
    assert redact_url_credentials(url) == url
    assert redact_text_url_credentials(f"GET {url} ok") == f"GET {url} ok"
    out = obfuscate_url(url)
    assert out.split("://", 1)[1].split("/", 1)[1] == url.split("://", 1)[1].split("/", 1)[1]


# ---------------------------------------------------------------------------
# ReDoS: the new rule stays linear on adversarial input.
# ---------------------------------------------------------------------------

_ADVERSARIAL = [
    "https://h/bot" + "1" * 100_000,
    "https://h/bot" + "1" * 50_000 + ":" + "a" * 50_000 + "/x",
    "https://h/" + "bot1:" * 20_000,
    "https://h/api/" + "webhooks/" * 11_000,
    "https://h/api/" + "v1/" * 33_000 + "webhooks/1/2",
    "https://h/bot1%3" * 7_000,
]


@pytest.mark.parametrize("text", _ADVERSARIAL, ids=range(len(_ADVERSARIAL)))
def test_path_rule_is_linear_on_adversarial_input(text):
    start = time.perf_counter()
    redact_url_credentials(text)
    obfuscate_url(text)
    assert time.perf_counter() - start < 2.0

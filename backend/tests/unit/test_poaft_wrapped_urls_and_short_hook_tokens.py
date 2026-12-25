"""Two scrubber limits named by f88y3.40, closed (enhancedchannelmanager-poaft).

* **A URL split across a line break.** A wrapped log line or exception text
  can break a webhook URL anywhere: after a path separator, inside the
  secret, inside the host or inside the query. Each piece on its own looks
  harmless, so the secret survived. Now, where joining the run that ends a
  line with the run that starts the next one changes what the scrubber
  masks, the continuation run and the unfinished tail of the first run are
  masked. A whole webhook URL that ends a line costs the first word of the
  next line, because that shape cannot be told from a secret broken after
  its first characters (fail closed).
* **Short Mattermost and Rocket.Chat hook tokens.** A segment after
  ``/hooks/`` was masked only as a run of 16 or more letters and digits.
  A token of 8 to 15 characters, or one holding ``-`` or ``_`` (Rocket.Chat
  tokens come from a base64url alphabet), stayed. Such a segment is now
  masked when it holds a letter and either a digit or both letter cases, so
  a numeric hook id and a lower-case page name still stay.

Every secret here is unregistered, so a pass proves the structural rule
caught it. Budgets are thread CPU seconds, as in
tests/security/test_upstream_scrub_timing.py. The secrets are built from
patterned parts (docs/pytest_conventions.md).
"""
import re

import pytest

import log_utils
import obfuscate
import regex_lint
from log_utils import redact_log_diagnostic, redact_stored_credentials
from obfuscate import REDACTED, obfuscate_text, redact_text_url_credentials
from tests._cpu_cost import cpu_seconds

TEAM_ID = "T0" + "WRAP" + "7EAM"
BOT_ID = "B0" + "WRAP" + "8OOK"
SLACK_SECRET = "Wr4p" + "Sl4ck" + "S3cr3t" + "Fake" * 2
DISCORD_ID = "2" * 18
DISCORD_TOKEN = "Dw" + "r4pT0k" * 6 + "_-q"
MATTERMOST_ID = "mm" + "7wr4p" * 4 + "x"
QUERY_TOKEN = "Qy" + "W7rp" * 5

SLACK = "https://hooks.slack.com/services/" + TEAM_ID + "/" + BOT_ID + "/" + SLACK_SECRET
DISCORD = "https://discord.com/api/webhooks/" + DISCORD_ID + "/" + DISCORD_TOKEN
MATTERMOST = "https://chat.example.com/hooks/" + MATTERMOST_ID
QUERY = "https://api.example.com/notify?token=" + QUERY_TOKEN


def _split(url: str, at: str, offset: int = 0) -> tuple:
    """``url`` cut just after the first ``at`` (plus ``offset`` characters)."""
    cut = url.index(at) + len(at) + offset
    return url[:cut], url[cut:]


WRAPPED = {
    "slack, break after the bot id": (_split(SLACK, BOT_ID + "/"), "\n", SLACK_SECRET),
    "slack, break inside the secret": (_split(SLACK, BOT_ID + "/", 7), "\n", SLACK_SECRET),
    "slack, break inside the host": (_split(SLACK, "hooks.sla"), "\n", SLACK_SECRET),
    "slack, CRLF and indent": (_split(SLACK, BOT_ID + "/"), "\r\n    ", SLACK_SECRET),
    "slack, CR only": (_split(SLACK, "/services/"), "\r", SLACK_SECRET),
    "discord, break after the id": (_split(DISCORD, DISCORD_ID + "/"), "\n\t", DISCORD_TOKEN),
    "discord, break inside the token": (_split(DISCORD, DISCORD_ID + "/", 9), "\n", DISCORD_TOKEN),
    "mattermost, break after hooks": (_split(MATTERMOST, "/hooks/"), "\n", MATTERMOST_ID),
    "mattermost, break inside the id": (_split(MATTERMOST, "/hooks/", 8), "\n", MATTERMOST_ID),
    "query, break inside the name": (_split(QUERY, "?tok"), "\n", QUERY_TOKEN),
    "query, break inside the value": (_split(QUERY, "token=", 5), "\n", QUERY_TOKEN),
    "scheme-less slack": (_split(SLACK.split("://", 1)[1], BOT_ID + "/"), "\n", SLACK_SECRET),
}

REDACTORS = {
    "persistent log": log_utils._redact_persistent_string,
    "log diagnostic": redact_log_diagnostic,
    "stored text": redact_stored_credentials,
    "obfuscate_text": obfuscate_text,
}


def _windows(secret: str, width: int = 6) -> set:
    return {secret[i:i + width] for i in range(len(secret) - width + 1)}


def _leaked(secret: str, out: str) -> list:
    return sorted(w for w in _windows(secret) if w in out)


@pytest.mark.parametrize("redactor", sorted(REDACTORS))
@pytest.mark.parametrize("shape", sorted(WRAPPED))
def test_a_url_split_across_a_line_break_loses_its_secret(shape, redactor):
    (head, tail), brk, secret = WRAPPED[shape]
    text = "POST " + head + brk + tail + " failed: 404"
    out = REDACTORS[redactor](text)
    assert _leaked(secret, out) == [], out


@pytest.mark.parametrize("shape", sorted(WRAPPED))
def test_the_line_break_and_the_text_around_it_stay(shape):
    (head, tail), brk, _secret = WRAPPED[shape]
    out = log_utils._redact_persistent_string("POST " + head + brk + tail + " failed: 404")
    assert out.startswith("POST ")
    assert out.endswith(" failed: 404")
    assert brk in out


def test_each_piece_alone_used_to_pass_the_scrubber():
    """Instrument check: the cases above are wrapped, not already caught."""
    (head, tail), _brk, secret = WRAPPED["slack, break after the bot id"]
    assert log_utils._redact_persistent_string(head) == head
    assert log_utils._redact_persistent_string(tail) == tail
    assert secret == tail


@pytest.mark.parametrize("text", [
    "GET https://example.com/api/channels\n200 OK",
    "see https://example.com/docs/\nNext line of the report",
    "#EXTM3U\nhttps://cdn.example.com/stream/42.ts\n#EXTINF:-1,Channel",
    "Traceback (most recent call last):\n  File \"/app/main.py\", line 3, in f\n    g()",
    "a/\nb/\nc/\n",
])
def test_multi_line_text_with_nothing_wrapped_is_unchanged(text):
    for name, redactor in REDACTORS.items():
        if name in ("log diagnostic", "obfuscate_text"):
            continue  # these also replace hosts and IPs
        assert redactor(text) == text, name


def test_a_whole_url_ending_a_line_costs_the_next_word():
    """Fail closed, by design. ``<url>/<secret>`` followed by ``next`` on the
    next line has the same shape as a secret broken after its first
    characters, so the word is masked too. Only that one run goes."""
    text = "POST " + SLACK + "\nnext line"
    one_line = log_utils._redact_persistent_string("POST " + SLACK)
    assert log_utils._redact_persistent_string(text) == one_line + "\n" + REDACTED + " line"


def test_a_line_ending_in_a_clean_url_keeps_the_next_word():
    text = "GET https://example.com/api/channels?page=2\nnext line"
    assert log_utils._redact_persistent_string(text) == text


HOOK_TOKENS = {
    "mattermost, 12 characters": "ab12CD34ef56",
    "mattermost, 8 characters": "a1b2c3d4",
    "rocket.chat token with - and _": "Rc_7k-Tq9_xZ-4",
    "mixed case, no digit": "AbCdEfGhIj",
    "long with - and _": "Kx9_" + "Yz-8" * 5,
}


@pytest.mark.parametrize("redactor", sorted(REDACTORS))
@pytest.mark.parametrize("shape", sorted(HOOK_TOKENS))
def test_short_or_punctuated_hook_token_is_masked(shape, redactor):
    token = HOOK_TOKENS[shape]
    for url in (
        "https://chat.example.com/hooks/" + token,
        "https://rocket.example.com/hooks/" + "Id7k" * 4 + "Q/" + token,
        "chat.example.com/hooks/" + token,
    ):
        out = REDACTORS[redactor]("send to " + url + " failed")
        assert token not in out, out


def test_short_hook_token_used_to_survive():
    """Instrument check: the old 16-character letters-and-digits rule."""
    for token in HOOK_TOKENS.values():
        if len(token) < 16 or "-" in token or "_" in token:
            assert not re.fullmatch(r"[A-Za-z0-9]{16,}", token)


@pytest.mark.parametrize("url", [
    "https://api.github.com/repos/org/repo/hooks/123456789/deliveries",
    "https://github.com/org/repo/settings/hooks/123456",
    "https://docs.example.com/hooks/getting-started",
    "https://docs.example.com/hooks/pre-receive",
    "https://docs.example.com/hooks/getting-started-with-webhooks",
    "https://docs.example.com/hooks/abc12",
    "https://docs.example.com/hooks/catch",
])
def test_ordinary_hooks_paths_are_kept(url):
    assert redact_text_url_credentials(url) == url
    assert log_utils._redact_persistent_string(url) == url


def test_hook_token_rule_keeps_the_sentinel():
    url = "https://chat.example.com/hooks/" + REDACTED
    assert redact_text_url_credentials(url) == url


# ---------------------------------------------------------------------------
# Cost. The new patterns pass the write-time ReDoS lint, and the wrapped-URL
# pass stays within a CPU budget on hostile input (every line a candidate,
# very long runs, one huge line).
# ---------------------------------------------------------------------------

_NEW_PATTERNS = ("_LINE_BREAK_RE", "_RUN_HEAD_RE", "_LINE_INDENT_RE", "_HOOK_TOKEN_SHAPE_RE")


@pytest.mark.parametrize("name", _NEW_PATTERNS)
def test_new_patterns_pass_the_redos_lint(name):
    pattern = getattr(obfuscate, name)
    assert regex_lint.lint_pattern(pattern.pattern) == []


_PATHOLOGICAL = [
    "https://h/hooks/x\nab12CD34ef56/\n" * 50_000,
    "a/\nb" * 100_000,
    "https://h/x?tok\nen=" * 50_000,
    "x" * 300_000 + "/\n" + "y" * 300_000,
    "/" * 300_000 + "\n" * 300_000,
    "https://h/hooks/" + "Ab1_-" * 60_000,
    "\r\n " * 200_000,
]


def _all_entry_points(text):
    return (
        log_utils._redact_persistent_string(text),
        obfuscate_text(text),
        redact_text_url_credentials(text),
    )


# Each join attempt scrubs at most three texts (the joined run, then the head
# and the tail apart), and the result is scrubbed once more.
_SCRUBS_PER_TEXT_BOUND = 3 * obfuscate._WRAPPED_URL_MAX_JOINS + 1


def _most_scrubs_for_one_text(monkeypatch, text) -> int:
    """The most one-text scrubs a single ``_redact_wrapped_urls`` call made
    while every entry point handled ``text``."""
    real = obfuscate._redact_wrapped_urls
    most = 0

    def counting(value, redact):
        nonlocal most
        calls = 0

        def counted(piece):
            nonlocal calls
            calls += 1
            return redact(piece)

        try:
            return real(value, counted)
        finally:
            most = max(most, calls)

    monkeypatch.setattr(obfuscate, "_redact_wrapped_urls", counting)
    _all_entry_points(text)
    return most


@pytest.mark.parametrize("text", _PATHOLOGICAL, ids=range(len(_PATHOLOGICAL)))
def test_pathological_input_scrubs_each_text_a_bounded_number_of_times(text, monkeypatch):
    """The join cap is the linear-time guarantee for a long multi-line text.
    Counting the scrubs checks it exactly, where a CPU budget could only
    separate the capped cost from the uncapped one by about three times,
    which a loaded runner also produces (4.8 CPU s against a 3 s budget
    in a full parallel gate run, 1.1 s on an idle host)."""
    most = _most_scrubs_for_one_text(monkeypatch, text)
    assert most <= _SCRUBS_PER_TEXT_BOUND


@pytest.mark.parametrize("text", _PATHOLOGICAL, ids=range(len(_PATHOLOGICAL)))
def test_pathological_input_is_within_the_cpu_budget(text):
    """A catastrophic bound only: a superlinear rule on these 0.6 to 1.5 MB
    texts costs orders of magnitude more than 15 CPU s. The highest cost
    measured is 1.1 CPU s idle and 4.8 CPU s in a full parallel gate run."""
    spent = cpu_seconds(lambda: _all_entry_points(text))
    assert spent < 15.0, f"{spent:.3f} CPU s"


def test_scrub_bound_fails_when_the_join_cap_is_removed(monkeypatch):
    """Instrument check: without the per-text cap on join attempts, every line
    of a multi-line text is re-scrubbed three times and the bound is crossed,
    so the bound above can fail on the thing it guards."""
    monkeypatch.setattr(obfuscate, "_WRAPPED_URL_MAX_JOINS", 10**9)
    text = "https://h/hooks/x\nab12CD34ef56/\n" * 1_000
    most = _most_scrubs_for_one_text(monkeypatch, text)
    assert most > _SCRUBS_PER_TEXT_BOUND

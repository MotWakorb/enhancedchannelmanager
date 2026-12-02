"""
Logging utilities for safe log output.

Provides a custom LogRecord factory that sanitizes log arguments
to prevent log injection attacks (CWE-117). User-provided values
(channel names, URLs, etc.) could contain newlines or control
characters that forge log entries.

Install once at startup via install_safe_logging().
"""

import collections
import fcntl
import hashlib
import ipaddress
import json
import logging
import os
import re
import stat
import threading
import traceback
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, quote_plus, urlsplit, urlunsplit

from credential_sentinel import REDACTION_SENTINEL, collect_credential_values

_ORIGINAL_FACTORY = logging.getLogRecordFactory()


def _sanitize_value(value):
    """Strip newlines and carriage returns from a value for safe logging."""
    if isinstance(value, str):
        return value.replace('\r\n', '\\r\\n').replace('\r', '\\r').replace('\n', '\\n')
    return value


def _safe_record_factory(*args, **kwargs):
    """LogRecord factory that sanitizes args to prevent log injection."""
    record = _ORIGINAL_FACTORY(*args, **kwargs)
    if record.args:
        if isinstance(record.args, dict):
            record.args = {k: _sanitize_value(v) for k, v in record.args.items()}
        elif isinstance(record.args, tuple):
            record.args = tuple(_sanitize_value(a) for a in record.args)
    return record


def install_safe_logging():
    """
    Install a global LogRecord factory that sanitizes all log arguments.

    Call once during application startup, before any logging occurs.
    This prevents log injection (CWE-117) by escaping newlines and
    control characters in user-provided values that flow into log calls.
    """
    logging.setLogRecordFactory(_safe_record_factory)


# =========================================================================
# Ring buffer handler — captures recent log lines for debug bundles
# =========================================================================

class RingBufferHandler(logging.Handler):
    """Logging handler that keeps the last *capacity* formatted log lines."""

    def __init__(self, capacity: int = 10000):
        super().__init__()
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self._buffer: collections.deque = collections.deque(maxlen=capacity)
        self._overwrite_count = 0

    def emit(self, record):
        try:
            if len(self._buffer) == self._buffer.maxlen:
                self._overwrite_count += 1
            self._buffer.append(self.format(record))
        except Exception:
            self.handleError(record)

    def get_lines(self) -> list[str]:
        return list(self.get_snapshot().lines)

    def get_snapshot(self) -> "RingBufferSnapshot":
        """Return lines and exact capacity accounting from one locked instant."""
        self.acquire()
        try:
            return RingBufferSnapshot(
                lines=tuple(self._buffer),
                capacity=int(self._buffer.maxlen),
                saturated=len(self._buffer) == self._buffer.maxlen,
                overwrite_count=self._overwrite_count,
            )
        finally:
            self.release()


@dataclass(frozen=True)
class RingBufferSnapshot:
    lines: tuple[str, ...]
    capacity: int
    saturated: bool
    overwrite_count: int


_ring_handler: RingBufferHandler | None = None


def install_ring_buffer(capacity: int = 10000):
    """Install a ring-buffer handler on the root logger.

    Call once at startup, after :func:`install_safe_logging`.
    """
    global _ring_handler
    _ring_handler = RingBufferHandler(capacity)
    _ring_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    logging.getLogger().addHandler(_ring_handler)


def get_recent_logs() -> list[str]:
    """Return the most recent log lines captured by the ring buffer."""
    if _ring_handler is None:
        return []
    return _ring_handler.get_lines()


def get_ring_buffer_snapshot() -> RingBufferSnapshot:
    """Return the ring contents and exact overwrite state atomically."""
    if _ring_handler is None:
        return RingBufferSnapshot((), 0, False, 0)
    return _ring_handler.get_snapshot()


# =========================================================================
# Interprocess-safe rotating JSON file logging
# =========================================================================

_PERSISTENT_LOG_FILENAME = "ecm.log"
_PERSISTENT_LOG_LOCK_FILENAME = ".ecm.log.lock"
_PERSISTENT_LOG_SATURATION_FILENAME = ".ecm.log.saturated"
_PERSISTENT_LOG_EPOCH_FILENAME = ".ecm.log.scrubbed-v1"
_PERSISTENT_LOG_EPOCH_CONTENT = b"ecm-scrubbed-v1\n"
_PERSISTENT_LOG_DIAGNOSTIC = (
    b"ECM persistent logging disabled after a storage error.\n"
)
_persistent_handler: "InterProcessRotatingJsonHandler | None" = None
_diagnostic_lock = threading.Lock()
_file_diagnostic_emitted = False
_sensitive_values_lock = threading.Lock()
_sensitive_value_forms: set[str] = set()


def _sensitive_forms(value: str) -> set[str]:
    return {
        value,
        quote(value, safe=""),
        quote_plus(value),
        json.dumps(value)[1:-1],
        value.replace('"', '""'),
        value.replace("'", "''"),
    }


def register_sensitive_values(*values: str) -> None:
    """Add credential spellings to the process-lifetime persistence scrubber.

    Values are never removed during normal operation. A rotated credential can
    still occur in an exception or delayed task, so forgetting it would make a
    later log write unsafe.
    """
    forms: set[str] = set()
    for value in values:
        if isinstance(value, str) and value and value != "***REDACTED***":
            forms.update(form for form in _sensitive_forms(value) if form)
    if forms:
        with _sensitive_values_lock:
            _sensitive_value_forms.update(forms)


def register_sensitive_values_from_object(value) -> None:
    """Harvest values with the backup artifact's canonical credential rules."""
    secrets, identities = collect_credential_values(value)
    register_sensitive_values(*(secrets | identities))


def get_registered_sensitive_value_forms() -> tuple[str, ...]:
    """Return an immutable snapshot of process-lifetime sensitive spellings."""
    with _sensitive_values_lock:
        return tuple(sorted(_sensitive_value_forms, key=len, reverse=True))


def _redact_persistent_string(value: str, min_form_length: int = 0) -> str:
    """Scrub one string bound for the persistent log (and the diagnostic path).

    ``redact_secrets`` masks headers, tokens, AWS keys and secret key=value
    pairs; the URL credential rules of ``obfuscate`` then remove userinfo,
    Xtream Codes path pairs and credential-named query values from any URL,
    registered or not, keeping its host (enhancedchannelmanager-hbdsf). The
    path rules stay out of ``redact_secrets`` itself: cloud-upload messages
    call it directly, and the Xtream Codes rule would rewrite an object path
    such as ``<dir>/<dir>/<digits>.zip``. The Xtream Codes shapes those URL
    rules cannot see (no scheme, a relative redirect, a non-canonical tail, a
    percent-encoded inner URL) are masked next by :func:`_redact_xc_path_shapes`,
    which is anchored on a stream-kind segment and so leaves such object paths
    alone (enhancedchannelmanager-f88y3.24). Registered values are swept last.
    """
    try:
        import obfuscate
        from cloud_storage.upload_security import redact_secrets

        redacted = obfuscate.redact_text_url_credentials(redact_secrets(value))
        redacted = _redact_xc_path_shapes(redacted)
        for form in get_registered_sensitive_value_forms():
            if len(form) >= min_form_length:
                redacted = redacted.replace(form, "***REDACTED***")
        return redacted
    except Exception:  # noqa: BLE001 - preserve recovery without emitting the original value
        return "***REDACTED***"


def redact_log_diagnostic(value: str) -> str:
    """Scrub scoped diagnostics using existing value and URL policies.

    URL-aware obfuscation covers credential query names such as token even when
    their value is unregistered. Unlabelled unknown non-URL secrets remain out
    of scope. Persistence retains its existing policy separately.

    The literal sweep of registered values skips spellings shorter than the
    debug-bundle minimum: an unanchored replace of a one-to-three character
    value would rewrite channel numbers, ids and timestamps. Such a value is
    still removed by the structural URL rules (credential-named query
    parameter, Xtream Codes path shape, userinfo), but not elsewhere.
    """
    try:
        from obfuscate import _MIN_LITERAL_SWEEP_LENGTH, obfuscate_text

        return obfuscate_text(
            _redact_persistent_string(value, _MIN_LITERAL_SWEEP_LENGTH)
        )
    except Exception:  # noqa: BLE001 - never let diagnostic scrubbing interrupt recovery
        return "***REDACTED***"


def redact_stored_credentials(value):
    """Remove credentials from stored operator-facing text, keeping the rest.

    For a journal description or notification message that ECM wrote itself
    (not exception text): ``redact_secrets``, then the URL credential rules
    (userinfo, Xtream Codes path pair, credential-named query values), then
    the registered-value sweep for spellings of at least
    ``_MIN_LITERAL_SWEEP_LENGTH`` characters. A clean URL's host and path and
    a bare IP stay, unlike :func:`redact_log_diagnostic`
    (enhancedchannelmanager-f88y3.17, SEC-9 S9-3). Idempotent; anything that
    is not a non-empty string is returned as is; a failure withholds the text.

    The sweep is a substring replace: a registered value that is also an
    ordinary token (a numeric Xtream Codes username equal to a channel number)
    is masked there too. Whole-token matching would not avoid that case, so
    it is accepted.

    Then three shapes that carry an UNREGISTERED secret
    (enhancedchannelmanager-f88y3.20, from the SEC-9 notes); see
    :func:`_redact_unregistered_credential_shapes`.
    """
    if not isinstance(value, str) or not value:
        return value
    try:
        from obfuscate import _MIN_LITERAL_SWEEP_LENGTH

        redacted = _redact_persistent_string(value, _MIN_LITERAL_SWEEP_LENGTH)
        # A scheme-less Xtream Codes path (``host:port/series/<user>/<pass>/...``)
        # is invisible to the URL rules, which need a scheme. Here only the
        # credential pair is masked, so the host and file stay (SEC-9 S9-8).
        # A token with a scheme was already handled by the URL rules and is
        # left as it is.
        redacted = _URL_TOKEN_RE.sub(_mask_schemeless_xc_pair, redacted)
        return _redact_unregistered_credential_shapes(redacted)
    except Exception:  # noqa: BLE001 - fail closed, never return the raw text
        return "***REDACTED***"


# Unregistered credential shapes (enhancedchannelmanager-f88y3.20). The
# thresholds are DEFAULTED (PO to review); the false-positive bounds they were
# chosen against are pinned in
# tests/security/test_f88y3_20_journal_credential_snapshots.py.
#
# A URL fragment never reaches a server, so it is never part of where a URL
# points; it is how an implicit-grant token or a share key travels. One is
# masked when it carries ``=`` or a run of ``_FRAGMENT_TOKEN_RUN_MIN_LENGTH``
# or more characters mixing letters and digits (SEC-10 S10-3: ``#Ab3dE5g``);
# a words-only anchor (``#configuring-alerts``, ``#top``, ``#L10``) is kept.
_FRAGMENT_TOKEN_RUN_MIN_LENGTH = 6
# An opaque path segment is masked only at this length or longer. An 11-character
# random segment (the SEC-9 probe's ``/t/<token>/``) is NOT covered: at that
# length a random token cannot be told apart from an ordinary name such as
# ``FoxSports1HD``, and masking those would make the journal unreadable.
_OPAQUE_SEGMENT_MIN_LENGTH = 20
# The FINAL segment of an image URL is a file name, never masked (S10-3): logo
# file names are routinely long ids (TMDB poster ids, content hashes,
# ``FoxSports1HD2024Logo.png``). A token segment before it (``/t/<tok>/logo.png``)
# still is.
_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".ico"})
# A letters-only segment counts as a token from this length when it mixes
# case, and only when it is not the final segment (S10-3). Shorter mixed-case
# words are CamelCase directory names.
_LETTERS_TOKEN_MIN_LENGTH = 28
# Within such a segment, a separator-free run of at least this many characters
# that mixes letters and digits marks it as a token rather than a slug
# (``fox-sports-1-hd-logo-2024`` is words and numbers; a token is neither).
_OPAQUE_RUN_MIN_LENGTH = 8
# A pure hex segment is a digest or a key only from this length (MD5 upward);
# shorter hex runs are ids.
_HEX_SEGMENT_MIN_LENGTH = 32

_SEGMENT_EXTENSION_RE = re.compile(r"\.[A-Za-z0-9]{1,5}\Z")
_OPAQUE_SEGMENT_RE = re.compile(r"[A-Za-z0-9_\-~+=.]+")
_UUID_SEGMENT_RE = re.compile(
    r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
)
_HEX_SEGMENT_RE = re.compile(r"[0-9A-Fa-f]+")
_SEGMENT_PART_SPLIT_RE = re.compile(r"[-_.~+=]")
_LETTER_RE = re.compile(r"[A-Za-z]")
_DIGIT_RE = re.compile(r"[0-9]")
_LOWER_RE = re.compile(r"[a-z]")
_UPPER_RE = re.compile(r"[A-Z]")
_LETTERS_ONLY_RE = re.compile(r"[A-Za-z]+")
_NOT_ALNUM_RE = re.compile(r"[^A-Za-z0-9]")
# A Telegram bot token (``<bot id>:<35-character secret>``), in a Bot API URL
# path (``/bot<id>:<secret>/sendMessage``) or quoted bare (S10-3). The ``bot``
# prefix is kept; the id and secret go.
_TELEGRAM_BOT_TOKEN_RE = re.compile(r"\b(?P<prefix>bot)?\d{5,12}:[A-Za-z0-9_-]{30,}")
# A credential word with a change verb and ``to``, or ``is now``, then the
# value: ``password changed to X``, ``Password was reset to 'X'``, ``password is
# now X``, ``changed the password to X``. The ``key: value`` and ``key=value``
# forms are already masked by ``redact_secrets``. The value is masked only
# when it looks like a secret (:func:`_prose_value_looks_secret`), so ``Password
# set to expire in 90 days`` and ``Token rotated to the v2 schema`` are kept
# (S10-3).
_PROSE_CREDENTIAL_WORD = r"(?:password|passwd|passphrase|pwd|secret|token|api[ _-]?key)"
_PROSE_VALUE = r"(?P<value>'[^'\n]*'|\"[^\"\n]*\"|\S+)"
_PROSE_CREDENTIAL_RES = (
    re.compile(
        r"(?P<lead>\b" + _PROSE_CREDENTIAL_WORD + r"\s+(?:"
        r"(?:was\s+|has\s+been\s+|is\s+now\s+)?(?:changed|set|updated|reset|rotated)\s+to"
        r"|is\s+now)\s+)" + _PROSE_VALUE,
        re.IGNORECASE,
    ),
    re.compile(
        r"(?P<lead>\b(?:changed|set|updated|reset|rotated)\s+(?:the\s+|my\s+|your\s+|its\s+)?"
        + _PROSE_CREDENTIAL_WORD + r"\s+to\s+)" + _PROSE_VALUE,
        re.IGNORECASE,
    ),
)
# Mixed-case letters-only prose values are secrets from this length.
_PROSE_LETTERS_SECRET_MIN_LENGTH = 12
_PROSE_TRAILING_PUNCTUATION = ".,;:!?)"


def _prose_value_looks_secret(value: str) -> bool:
    """A quoted value always; otherwise one with a digit or a symbol, or a
    mixed-case word of ``_PROSE_LETTERS_SECRET_MIN_LENGTH`` characters or more.
    Sentence punctuation at the end does not count."""
    if value[:1] in ("'", '"'):
        return True
    word = value.rstrip(_PROSE_TRAILING_PUNCTUATION)
    if not word:
        return False
    if _DIGIT_RE.search(word) or _NOT_ALNUM_RE.search(word):
        return True
    return (
        len(word) >= _PROSE_LETTERS_SECRET_MIN_LENGTH
        and _LOWER_RE.search(word) is not None
        and _UPPER_RE.search(word) is not None
    )


def _mask_prose_value(match) -> str:
    if not _prose_value_looks_secret(match.group("value")):
        return match.group(0)
    return match.group("lead") + REDACTION_SENTINEL


def _segment_is_opaque_token(segment: str, *, final: bool) -> bool:
    extension = _SEGMENT_EXTENSION_RE.search(segment)
    if final and extension and extension.group(0).lower() in _IMAGE_EXTENSIONS:
        return False
    stem = segment[: extension.start()] if extension else segment
    if len(stem) < _OPAQUE_SEGMENT_MIN_LENGTH:
        return False
    if not _OPAQUE_SEGMENT_RE.fullmatch(stem) or _UUID_SEGMENT_RE.fullmatch(stem):
        return False
    if _HEX_SEGMENT_RE.fullmatch(stem):
        return len(stem) >= _HEX_SEGMENT_MIN_LENGTH
    if (
        not final
        and len(stem) >= _LETTERS_TOKEN_MIN_LENGTH
        and _LETTERS_ONLY_RE.fullmatch(stem)
        and _LOWER_RE.search(stem) is not None
        and _UPPER_RE.search(stem) is not None
    ):
        return True
    return any(
        len(part) >= _OPAQUE_RUN_MIN_LENGTH
        and _LETTER_RE.search(part) is not None
        and _DIGIT_RE.search(part) is not None
        for part in _SEGMENT_PART_SPLIT_RE.split(stem)
    )


def _mask_opaque_segment(segment: str, *, final: bool) -> str:
    """The sentinel in place of an opaque-token segment, keeping its file
    extension (``<token>.m3u`` becomes ``***REDACTED***.m3u``)."""
    if not _segment_is_opaque_token(segment, final=final):
        return segment
    extension = _SEGMENT_EXTENSION_RE.search(segment)
    return REDACTION_SENTINEL + (extension.group(0) if extension else "")


def _fragment_looks_secret(fragment: str) -> bool:
    if not fragment or fragment == REDACTION_SENTINEL:
        return False
    if "=" in fragment:
        return True
    return any(
        len(part) >= _FRAGMENT_TOKEN_RUN_MIN_LENGTH
        and _LETTER_RE.search(part) is not None
        and _DIGIT_RE.search(part) is not None
        for part in _SEGMENT_PART_SPLIT_RE.split(fragment)
    )


def _mask_unregistered_url_shapes(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTION_SENTINEL
    if not parts.scheme or not parts.netloc:
        return url
    segments = parts.path.split("/")
    last = len(segments) - 1
    masked_segments = [
        _mask_opaque_segment(segment, final=index == last)
        for index, segment in enumerate(segments)
    ]
    fragment = parts.fragment
    if _fragment_looks_secret(fragment):
        fragment = REDACTION_SENTINEL
    if masked_segments == segments and fragment == parts.fragment:
        return url
    return urlunsplit(
        (parts.scheme, parts.netloc, "/".join(masked_segments), parts.query, fragment)
    )


def _redact_unregistered_credential_shapes(text: str) -> str:
    """Mask secrets that no registered value or credential name identifies
    (enhancedchannelmanager-f88y3.20, tightened by SEC-10 S10-3): a Telegram
    bot token, a URL fragment that looks like a token
    (:func:`_fragment_looks_secret`), a URL path segment that looks like an
    opaque token (:func:`_segment_is_opaque_token`; never an image URL's file
    name), and a secret-looking value after a credential word and ``changed
    to`` / ``is now`` (:func:`_prose_value_looks_secret`). The host, the other
    segments, a segment's file extension and the query stay. Idempotent."""
    from obfuscate import _URL_RE

    text = _TELEGRAM_BOT_TOKEN_RE.sub(
        lambda match: (match.group("prefix") or "") + REDACTION_SENTINEL, text
    )
    if "://" in text:
        text = _URL_RE.sub(lambda match: _mask_unregistered_url_shapes(match.group(0)), text)
    for pattern in _PROSE_CREDENTIAL_RES:
        text = pattern.sub(_mask_prose_value, text)
    return text


# What a journal row records in place of a URL that does not parse.
JOURNAL_URL_UNPARSEABLE = "[URL withheld]"
_URL_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{0,31}")
_HOSTNAME_RE = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)


def journal_url_origin(url):
    """``scheme://host[:port]`` of a provider URL, for a journal row.

    An M3U or EPG source URL can carry its credentials anywhere after the
    authority: userinfo, any path segment (``/playlist/<user>/<pass>/m3u_plus``,
    ``/m3u/<pass>``, ``/api/list/<pass>.m3u``), any query name (``?k=``,
    ``?code=``, ``?id=``) or the fragment, and no rule tells those apart from
    an ordinary path (SEC-10 S10-1). The journal keeps only where the source
    points. A scheme-less ``host:port/...`` keeps ``host:port``. ``None`` and
    ``""`` come back as they are; anything that does not parse to a valid host
    becomes :data:`JOURNAL_URL_UNPARSEABLE`. The host is lower-cased.
    Idempotent.
    """
    if url is None or url == "":
        return url
    if not isinstance(url, str):
        return JOURNAL_URL_UNPARSEABLE
    candidate = url.strip()
    has_scheme = "://" in candidate
    try:
        parts = urlsplit(candidate if has_scheme else "//" + candidate)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return JOURNAL_URL_UNPARSEABLE
    if not host or (has_scheme and not _URL_SCHEME_RE.fullmatch(parts.scheme)):
        return JOURNAL_URL_UNPARSEABLE
    if ":" in host:
        # The zone id (``%25eth0``) is dropped: it is not where the URL
        # points, and it can carry any text (SEC-10 S10-5).
        address = host.split("%", 1)[0]
        try:
            ipaddress.IPv6Address(address)
        except ValueError:
            return JOURNAL_URL_UNPARSEABLE
        netloc = f"[{address}]"
    elif _HOSTNAME_RE.fullmatch(host):
        netloc = host
    else:
        return JOURNAL_URL_UNPARSEABLE
    if port is not None:
        netloc += f":{port}"
    return f"{parts.scheme.lower()}://{netloc}" if has_scheme else netloc


# Linear by construction (CodeQL py/polynomial-redos, PR #1130). The rule this
# replaces, ``dispatcharr_client._DETAIL_XC_PATH_RE``, opens with an unanchored
# ``[^\s"'<>]*`` before a literal, so every start position in a long run of
# non-delimiters rescanned the run: quadratic, about 4 s for 50,000 ``!``.
# Here the text is split into delimiter-free tokens by one greedy class that
# cannot backtrack (the character after a match is a delimiter or the end),
# and the pair rule runs inside a token only, starting at a literal ``/``
# with each segment bounded by the next ``/``.
_URL_TOKEN_RE = re.compile(r"[^\s\"'<>]+")
_XC_PAIR_RE = re.compile(
    r"/(live|movie|series|timeshift)/[^/\s\"'<>]+/[^/\s\"'<>]+", re.IGNORECASE
)


def _mask_schemeless_xc_pair(match) -> str:
    token = match.group(0)
    if "://" in token or "/" not in token:
        return token
    return _XC_PAIR_RE.sub(r"/\1/***REDACTED***/***REDACTED***", token, count=1)


# Xtream Codes credential shapes on the log path (enhancedchannelmanager-f88y3.24,
# security review S16-3). The URL rules in ``obfuscate`` only see a URL with a
# scheme and only its canonical ``/<kind>/<user>/<pass>/<id>.<ext>`` tail. This
# pass runs on every ``_URL_TOKEN_RE`` token, with or without a scheme, so a
# relative redirect target, a scheme-less ``host/live/...`` and a URL quoted
# percent-encoded inside another URL's query are covered too.
#
# Linear by construction, like ``_mask_schemeless_xc_pair``: the text is split
# into tokens first, each token is split once at a ``/`` or a once-encoded
# ``%2F`` (a two-way alternation of fixed strings), one backward pass records
# the next non-empty segment after each segment, and every other test is a set
# lookup or a ``match`` on one segment with no nested repetition. Each segment
# is visited once.
#
# Shapes, with the thresholds DEFAULTED (PO to review). A masked pair keeps its
# segments, so over-masking costs readability, never the shape of the line.
# Empty segments (``/live//<user>/<pass>/1.ts``) are skipped when locating the
# user, password and id.
#
# * ``/<kind>/<user>/<pass>/<id>...`` at any depth, where ``kind`` is a stream
#   kind (``live``, ``movie``, ``series``), ``timeshift`` or ``hls`` in any case,
#   and the segment after the pair STARTS with a numeric id: ``123``,
#   ``123.ts``, ``123-1.ts``, ``123.ts.tmp``, and a URL quoted in prose whose
#   id is followed by ``:``, ``,``, ``.``, ``)`` or ``]`` (review S24-1).
#   Anything after the id may follow (``/123/index.m3u8``). Without the id the
#   pair is kept: ``/live/<a>/<b>`` alone is too common outside Xtream Codes.
#   A ``?`` or ``#`` in the user or password ends the path, so the pair is kept;
#   ``&`` is ordinary path data and is masked with the rest (S24-2).
# * A password holding an encoded slash (``/live/<u>/PA%2FSS/123.ts``): when
#   the segment after the pair is not an id, is joined to the password by
#   ``%2F``, is followed by a literal ``/`` and an id, and the path before the
#   kind uses a literal ``/``, both pieces are the password (S24-2). In a fully
#   encoded inner URL every slash is ``%2F``, so this extension does not apply
#   there.
# * ``/playlist/<user>/<pass>[/<anything>]`` (``m3u_plus``, ``m3u8``, or no type
#   at all, or ``?output=ts`` straight after the password; the query is kept),
#   unless ``playlist`` follows ``api``, ``output`` or an API version
#   (``/api/playlist/123/items``), the same parent rule as ``m3u`` below.
# * ``/m3u/<token>[/]`` where the token is the last path segment (trailing
#   slashes and a query allowed) and ``m3u`` does not follow ``api``,
#   ``output`` or an API version: ECM's own ``/api/m3u/accounts`` and
#   Dispatcharr's ``/output/m3u/<profile>`` keep their names.
#
# Known limits, DEFAULTED (PO to review); each still falls to the
# registered-value sweep when the credential belongs to a configured account:
# a JSON-escaped ``\/`` separator; a double-encoded ``%252F``; the
# scheme-less short form with no kind (``host:port/<user>/<pass>/123``); a
# credential split by a quote or a space (the tokenizer ends there); and
# Unicode slash look-alikes (``∕``, ``／``).
_PATH_SEPARATOR_RE = re.compile(r"(/|%2[Ff])")
# A numeric id at the start of a segment: a run of digits, raw or
# percent-encoded (``%31%32%33.ts``, review S24-6), then not a letter or digit
# (``123_1.ts`` and ``123-1.ts`` are ids; ``123abc`` and ``1080p`` are not).
# The two alternatives start with different characters (a digit, ``%``), so
# there is one way to match each character, and the lookahead is one
# character: ``match`` is linear.
_XC_ID_PREFIX_RE = re.compile(r"(?:[0-9]|%3[0-9])+(?![A-Za-z0-9])")
# Where a path ends inside a segment: the query or the fragment.
_PATH_END_RE = re.compile(r"[?#]")
_API_VERSION_RE = re.compile(r"[Vv][0-9]{1,4}")
_XC_PAIR_EXTRA_KINDS = frozenset({"timeshift", "hls"})
_M3U_TOKEN_EXCLUDED_PARENTS = frozenset({"api", "output"})
_XC_SHAPE_KEYWORDS = ("live", "movie", "series", "timeshift", "hls", "playlist", "m3u")


def _is_xc_id_segment(segment: str) -> bool:
    """Whether a segment starts with a numeric stream id.

    Matched on the raw segment, with encoded digits accepted by the pattern:
    an encoded query or comma after the digits (``123%3Fx``, ``1.ts%2C``) is
    not an encoded digit, so it ends the id.
    """
    return _XC_ID_PREFIX_RE.match(segment) is not None


def _pair_already_masked(user: str, password: str) -> bool:
    """A pair the URL rules already blanked (``user``/``pass``) or masked."""
    return user in ("user", REDACTION_SENTINEL) and password in ("pass", REDACTION_SENTINEL)


def _follows_api_parent(parts: list, idx: int) -> bool:
    """Whether segment ``idx`` follows ``api``, ``output`` or an API version.

    ``/api/m3u/accounts``, ``/api/playlist/123/items`` and Dispatcharr's
    ``/output/m3u/<profile>`` are API routes, not provider credential paths.
    """
    if idx < 2:
        return False
    parent = parts[idx - 2].lower()
    return parent in _M3U_TOKEN_EXCLUDED_PARENTS or _API_VERSION_RE.fullmatch(parent) is not None


def _next_non_empty_segments(parts: list) -> list:
    """For each segment index, the index of the next non-empty segment, or None."""
    following = [None] * len(parts)
    upcoming = None
    for idx in range(len(parts) - 1, -1, -2):
        following[idx] = upcoming
        if parts[idx]:
            upcoming = idx
    return following


def _xc_pair_end(parts: list, following: list, kind_idx: int, pass_idx: int):
    """Locate the id after a stream-kind pair.

    Returns ``(last password segment index, id index)``, or ``None`` when no
    id follows. The password normally ends at ``pass_idx``; it spans one
    encoded slash under the conditions in the comment block above.
    """
    id_idx = following[pass_idx]
    if id_idx is None:
        return None
    if _is_xc_id_segment(parts[id_idx]):
        return pass_idx, id_idx
    after_idx = following[id_idx]
    if (
        after_idx is not None
        and kind_idx >= 1
        and parts[kind_idx - 1] == "/"
        and id_idx == pass_idx + 2
        and parts[pass_idx + 1] != "/"
        and after_idx == id_idx + 2
        and parts[id_idx + 1] == "/"
        and not _PATH_END_RE.search(parts[id_idx])
        and _is_xc_id_segment(parts[after_idx])
    ):
        return id_idx, after_idx
    return None


def _mask_xc_path_token(match) -> str:
    token = match.group(0)
    if "/" not in token and "%2" not in token:
        return token
    from obfuscate import _XC_KINDS

    pair_kinds = _XC_KINDS | _XC_PAIR_EXTRA_KINDS
    # Even indexes are segments, odd indexes the separators between them.
    parts = _PATH_SEPARATOR_RE.split(token)
    following = _next_non_empty_segments(parts)
    last = len(parts) - 1
    changed = False
    i = 0
    while i <= last:
        name = parts[i].lower()
        if name in pair_kinds or name == "playlist":
            user_idx = following[i]
            pass_idx = following[user_idx] if user_idx is not None else None
            if pass_idx is not None and not _PATH_END_RE.search(parts[user_idx]):
                user = parts[user_idx]
                if name == "playlist":
                    if _follows_api_parent(parts, i):
                        i += 2
                        continue
                    password = _PATH_END_RE.split(parts[pass_idx], 1)[0]
                    if password and not _pair_already_masked(user, password):
                        parts[user_idx] = REDACTION_SENTINEL
                        parts[pass_idx] = REDACTION_SENTINEL + parts[pass_idx][len(password):]
                        changed = True
                        i = pass_idx + 2
                        continue
                elif not _PATH_END_RE.search(parts[pass_idx]):
                    span = _xc_pair_end(parts, following, i, pass_idx)
                    if span is not None:
                        pass_end, id_idx = span
                        if pass_end != pass_idx or not _pair_already_masked(
                            user, parts[pass_idx]
                        ):
                            parts[user_idx] = parts[pass_idx] = REDACTION_SENTINEL
                            for idx in range(pass_idx + 1, pass_end + 1):
                                parts[idx] = ""
                            changed = True
                        i = id_idx
                        continue
        elif name == "m3u" and i >= 2:
            token_idx = following[i]
            if token_idx is not None:
                segment = parts[token_idx]
                head = _PATH_END_RE.split(segment, 1)[0]
                if (
                    head
                    and (head != segment or following[token_idx] is None)
                    and head != REDACTION_SENTINEL
                    and not _follows_api_parent(parts, i)
                ):
                    parts[token_idx] = REDACTION_SENTINEL + segment[len(head):]
                    changed = True
        i += 2
    return "".join(parts) if changed else token


def _redact_xc_path_shapes(text: str) -> str:
    """Apply :func:`_mask_xc_path_token` to every token of ``text``."""
    lowered = text.lower()
    if not any(keyword in lowered for keyword in _XC_SHAPE_KEYWORDS):
        return text
    return _URL_TOKEN_RE.sub(_mask_xc_path_token, text)


def redact_exception(error: BaseException) -> str:
    """Render and scrub the complete exception chain, without raw exc_info.

    Pass this as a normal log argument, not to logger.exception/exception info:
    those would append the original unsanitized traceback again.
    """
    try:
        return redact_log_diagnostic("".join(traceback.format_exception(error)))
    except Exception:  # noqa: BLE001 - a diagnostic must fail closed, not leak or abort recovery
        return "Exception diagnostic unavailable."


def redact_exception_text(error: BaseException) -> str:
    """Render and scrub one exception's message (``str(error)``), never raising.

    Use it where a log line wants the message without the traceback.
    ``redact_log_diagnostic(str(error))`` is not equivalent: ``str(error)`` runs
    before the redactor's own ``try``, so an exception whose ``__str__`` raises
    escapes the ``except`` block that was logging it
    (enhancedchannelmanager-f88y3.12). Here it falls back to the type name.
    """
    try:
        text = str(error)
    except Exception:  # noqa: BLE001 - an unprintable exception must not abort the log line
        try:
            name = type(error).__name__
        except Exception:  # noqa: BLE001 - fail closed
            name = "Exception"
        return "%s (message unavailable)" % name
    return redact_log_diagnostic(text)


def stored_exception_text(error: BaseException, fallback: str | None = None) -> str:
    """Operator-safe text for an exception that will be STORED, never raising.

    For a task-history row, a journal entry, a notification or a restore
    report, which outlive the process and come back through the UI and API
    (enhancedchannelmanager-f88y3.14). The raw text can quote a provider URL
    with credentials or a registered secret, and a scrub of free text is not
    enough there, so only two things are stored:

    * the ``dispatcharr_client.upstream_error_detail`` mapping when the error
      carries an upstream status (the status plus scrubbed, bounded fields of a
      JSON error body), or
    * ``fallback``, by default ``"<ExceptionType> (see the server log for
      details)"``.

    The caller logs ``redact_exception(error)`` for the full, scrubbed chain.
    """
    try:
        from dispatcharr_client import upstream_error_detail

        detail = upstream_error_detail(error) if isinstance(error, Exception) else None
    except Exception:  # noqa: BLE001 - an unprintable error or a scrub failure stores the fixed text
        detail = None
    if detail:
        return detail
    if fallback is not None:
        return fallback
    return exception_type_text(error)


def exception_type_text(error: BaseException) -> str:
    """``"<ExceptionType> (see the server log for details)"``, never raising.

    The fixed text for a response or stored field that must carry nothing
    from the exception's message (enhancedchannelmanager-f88y3.21). The caller
    logs ``redact_exception(error)`` for the scrubbed chain.
    """
    try:
        name = type(error).__name__
    except Exception:  # noqa: BLE001 - fail closed
        name = "Exception"
    return "%s (see the server log for details)" % name


def _redact_persistent_value(value):
    if isinstance(value, str):
        return _redact_persistent_string(value)
    if isinstance(value, list):
        return [_redact_persistent_value(item) for item in value]
    if isinstance(value, dict):
        return {
            _redact_persistent_string(key) if isinstance(key, str) else key:
            _redact_persistent_value(item)
            for key, item in value.items()
        }
    return value


def _safe_persistent_record(rendered: str, max_bytes: int) -> bytes:
    """Scrub one formatted JSON record and enforce the generation byte bound."""
    try:
        payload = json.loads(rendered)
        scrubbed = json.dumps(
            _redact_persistent_value(payload),
            default=str,
            separators=(",", ":"),
        ).encode("utf-8", errors="backslashreplace") + b"\n"
    except Exception:
        scrubbed = b'{"event":"persistent_log_record_dropped","reason":"scrub_failed"}\n'

    if len(scrubbed) <= max_bytes:
        return scrubbed
    marker = json.dumps(
        {
            "event": "persistent_log_record_dropped",
            "original_bytes": len(scrubbed),
            "sha256": hashlib.sha256(scrubbed).hexdigest(),
        },
        separators=(",", ":"),
    ).encode("ascii") + b"\n"
    return marker if len(marker) <= max_bytes else b""


def _open_secure_log_directory(path: Path, *, create: bool) -> int:
    if create:
        try:
            os.mkdir(path, mode=0o700)
        except FileExistsError:
            # Another process may have created the shared directory first.
            pass
    descriptor = os.open(
        path,
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
    )
    try:
        opened = os.fstat(descriptor)
        named = os.stat(path, follow_symlinks=False)
        if not stat.S_ISDIR(opened.st_mode) or (
            opened.st_dev,
            opened.st_ino,
        ) != (named.st_dev, named.st_ino):
            raise OSError("persistent log directory identity changed")
        os.fchmod(descriptor, 0o700)
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _validate_private_regular(descriptor: int, *, label: str) -> os.stat_result:
    opened = os.fstat(descriptor)
    if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
        raise OSError(f"persistent log {label} is not a private regular file")
    os.fchmod(descriptor, 0o600)
    return opened


def _epoch_marker_is_valid(directory_fd: int) -> bool:
    try:
        descriptor = os.open(
            _PERSISTENT_LOG_EPOCH_FILENAME,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )
    except FileNotFoundError:
        return False
    try:
        marker_stat = _validate_private_regular(descriptor, label="epoch marker")
        if marker_stat.st_size != len(_PERSISTENT_LOG_EPOCH_CONTENT):
            return False
        return os.pread(
            descriptor, len(_PERSISTENT_LOG_EPOCH_CONTENT) + 1, 0
        ) == (
            _PERSISTENT_LOG_EPOCH_CONTENT
        )
    finally:
        os.close(descriptor)


def _rotating_log_names(directory_fd: int) -> list[str]:
    prefix = f"{_PERSISTENT_LOG_FILENAME}."
    names = []
    for name in os.listdir(directory_fd):
        if name == _PERSISTENT_LOG_FILENAME:
            names.append(name)
            continue
        if name.startswith(prefix) and name[len(prefix):].isdigit():
            names.append(name)
    return names


@dataclass(frozen=True)
class PersistentLogSource:
    """One fixed-size file read from the rotating set."""

    name: str
    data: bytes
    expected_bytes: int
    complete: bool


@dataclass(frozen=True)
class PersistentLogPolicy:
    """Rotation policy applied by this process's live handler."""

    max_bytes: int
    backup_count: int


@dataclass(frozen=True)
class PersistentLogSnapshot:
    """Oldest-to-newest rotating-set snapshot with bounded error metadata."""

    files: tuple[PersistentLogSource, ...]
    incomplete: bool
    reason: str | None
    handler_degraded: bool
    rotation_saturated: bool
    byte_limit_reached: bool = False


@dataclass(frozen=True)
class _OpenedPersistentLogSource:
    name: str
    descriptor: int
    size: int


def _direct_stderr_diagnostic() -> None:
    """Emit one fixed process-local diagnostic without entering logging."""
    global _file_diagnostic_emitted
    with _diagnostic_lock:
        if _file_diagnostic_emitted:
            return
        _file_diagnostic_emitted = True
    try:
        os.write(2, _PERSISTENT_LOG_DIAGNOSTIC)
    except OSError:
        # Logging this failure would recurse through the handler that failed.
        pass


class InterProcessRotatingJsonHandler(logging.Handler):
    """Size-rotating handler serialized across ECM's HTTP/HTTPS processes.

    A private flock file covers active-file validation, rollover, and append as
    one critical section. Each process keeps an active descriptor for the fast
    path, but compares its inode with the path after taking the lock so a peer's
    rollover is observed before the next write.
    """

    _ecm_persistent_json_handler = True

    def __init__(self, filename: Path, *, max_bytes: int, backup_count: int):
        super().__init__()
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        if backup_count < 1:
            raise ValueError("backup_count must be positive")
        self.base_path = Path(filename)
        self.lock_path = self.base_path.with_name(_PERSISTENT_LOG_LOCK_FILENAME)
        self.saturation_path = self.base_path.with_name(
            _PERSISTENT_LOG_SATURATION_FILENAME
        )
        self.max_bytes = int(max_bytes)
        self.backup_count = int(backup_count)
        self.disabled = False
        self._directory_fd: int | None = None
        self._lock_fd: int | None = None
        self._stream_fd: int | None = None
        try:
            self._directory_fd = _open_secure_log_directory(
                self.base_path.parent, create=True
            )
            self._lock_fd = os.open(
                self.lock_path.name,
                os.O_RDWR
                | os.O_CREAT
                | os.O_CLOEXEC
                | os.O_NOFOLLOW
                | os.O_NONBLOCK,
                0o600,
                dir_fd=self._directory_fd,
            )
            _validate_private_regular(self._lock_fd, label="lock")
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
            try:
                self._validate_lock_identity_locked()
                self._ensure_safe_epoch_locked()
                self._open_stream_locked()
                self._prune_excess_backups_locked()
            finally:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        except Exception:
            self._close_descriptors()
            raise

    def _open_stream_locked(self) -> None:
        self._close_stream()
        if self._directory_fd is None:
            raise OSError("persistent log directory is unavailable")
        descriptor = os.open(
            self.base_path.name,
            os.O_WRONLY
            | os.O_APPEND
            | os.O_CREAT
            | os.O_CLOEXEC
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
            0o600,
            dir_fd=self._directory_fd,
        )
        try:
            _validate_private_regular(descriptor, label="active file")
        except Exception:
            os.close(descriptor)
            raise
        self._stream_fd = descriptor

    def _close_stream(self) -> None:
        if self._stream_fd is None:
            return
        try:
            os.close(self._stream_fd)
        except OSError:
            # Cleanup must not turn a logging failure into an app failure.
            pass
        self._stream_fd = None

    def _close_descriptors(self) -> None:
        self._close_stream()
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)
            except OSError:
                # Descriptor cleanup is best-effort after logging has degraded.
                pass
            self._lock_fd = None
        if self._directory_fd is not None:
            try:
                os.close(self._directory_fd)
            except OSError:
                # Descriptor cleanup is best-effort after logging has degraded.
                pass
            self._directory_fd = None

    def _validate_lock_identity_locked(self) -> None:
        if self._lock_fd is None or self._directory_fd is None:
            raise OSError("persistent log lock is unavailable")
        named = os.stat(
            self.lock_path.name,
            dir_fd=self._directory_fd,
            follow_symlinks=False,
        )
        opened = _validate_private_regular(self._lock_fd, label="lock")
        if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
            raise OSError("persistent log lock identity changed")

    def _ensure_safe_epoch_locked(self) -> None:
        if self._directory_fd is None:
            raise OSError("persistent log directory is unavailable")
        if _epoch_marker_is_valid(self._directory_fd):
            return

        for name in _rotating_log_names(self._directory_fd):
            descriptor = os.open(
                name,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=self._directory_fd,
            )
            try:
                _validate_private_regular(descriptor, label="pre-scrub epoch source")
            finally:
                os.close(descriptor)
            os.unlink(name, dir_fd=self._directory_fd)
        try:
            os.unlink(_PERSISTENT_LOG_SATURATION_FILENAME, dir_fd=self._directory_fd)
        except FileNotFoundError:
            # A fresh log epoch has no prior saturation marker.
            pass

        marker_fd = os.open(
            _PERSISTENT_LOG_EPOCH_FILENAME,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_TRUNC
            | os.O_CLOEXEC
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
            0o600,
            dir_fd=self._directory_fd,
        )
        try:
            _validate_private_regular(marker_fd, label="epoch marker")
            os.write(marker_fd, _PERSISTENT_LOG_EPOCH_CONTENT)
            os.fsync(marker_fd)
        finally:
            os.close(marker_fd)

    def _stream_matches_active_locked(self) -> bool:
        if self._stream_fd is None or self._directory_fd is None:
            return False
        try:
            active = os.stat(
                self.base_path.name,
                dir_fd=self._directory_fd,
                follow_symlinks=False,
            )
            opened = _validate_private_regular(
                self._stream_fd, label="active file"
            )
        except OSError:
            return False
        return (
            stat.S_ISREG(active.st_mode)
            and active.st_nlink == 1
            and (active.st_dev, active.st_ino) == (opened.st_dev, opened.st_ino)
        )

    def _ensure_active_stream_locked(self) -> None:
        if not self._stream_matches_active_locked():
            self._open_stream_locked()

    def _mark_saturated_locked(self) -> None:
        if self._directory_fd is None:
            raise OSError("persistent log directory is unavailable")
        marker_fd = os.open(
            self.saturation_path.name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_CLOEXEC
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
            0o600,
            dir_fd=self._directory_fd,
        )
        try:
            _validate_private_regular(marker_fd, label="saturation marker")
        finally:
            os.close(marker_fd)

    def _prune_excess_backups_locked(self) -> None:
        if self._directory_fd is None:
            raise OSError("persistent log directory is unavailable")
        prefix = f"{self.base_path.name}."
        discarded = False
        for name in os.listdir(self._directory_fd):
            if not name.startswith(prefix):
                continue
            suffix = name[len(prefix):]
            if not suffix.isdigit() or str(int(suffix)) != suffix:
                continue
            if int(suffix) <= self.backup_count:
                continue
            source_stat = os.stat(
                name, dir_fd=self._directory_fd, follow_symlinks=False
            )
            if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_nlink != 1:
                raise OSError("persistent log backup is not a private regular file")
            os.unlink(name, dir_fd=self._directory_fd)
            discarded = True
        if discarded:
            self._mark_saturated_locked()

    def _rollover_locked(self) -> None:
        if self._directory_fd is None:
            raise OSError("persistent log directory is unavailable")
        self._close_stream()
        oldest = f"{self.base_path.name}.{self.backup_count}"
        discarded = False
        try:
            oldest_stat = os.stat(
                oldest, dir_fd=self._directory_fd, follow_symlinks=False
            )
            if not stat.S_ISREG(oldest_stat.st_mode) or oldest_stat.st_nlink != 1:
                raise OSError("persistent log backup is not a private regular file")
            discarded = True
            os.unlink(oldest, dir_fd=self._directory_fd)
        except FileNotFoundError:
            # The oldest slot is absent until enough rollovers have occurred.
            pass

        if discarded:
            self._mark_saturated_locked()

        for index in range(self.backup_count - 1, 0, -1):
            source = f"{self.base_path.name}.{index}"
            target = f"{self.base_path.name}.{index + 1}"
            try:
                source_stat = os.stat(
                    source, dir_fd=self._directory_fd, follow_symlinks=False
                )
                if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_nlink != 1:
                    raise OSError("persistent log backup is not a private regular file")
                os.replace(
                    source,
                    target,
                    src_dir_fd=self._directory_fd,
                    dst_dir_fd=self._directory_fd,
                )
            except FileNotFoundError:
                # Sparse backup generations are valid after prior pruning.
                pass
        try:
            os.replace(
                self.base_path.name,
                f"{self.base_path.name}.1",
                src_dir_fd=self._directory_fd,
                dst_dir_fd=self._directory_fd,
            )
        except FileNotFoundError:
            # The active file is absent before the first successful write.
            pass
        self._open_stream_locked()

    def _write_all_locked(self, data: bytes) -> None:
        if self._stream_fd is None:
            raise OSError("persistent log stream is unavailable")
        view = memoryview(data)
        while view:
            written = os.write(self._stream_fd, view)
            if written <= 0:
                raise OSError("persistent log write made no progress")
            view = view[written:]

    def emit(self, record: logging.LogRecord) -> None:
        if self.disabled:
            return
        try:
            rendered = _safe_persistent_record(self.format(record), self.max_bytes)
            if not rendered:
                return
            if self._lock_fd is None:
                raise OSError("persistent log lock is unavailable")
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
            try:
                self._validate_lock_identity_locked()
                self._ensure_active_stream_locked()
                assert self._stream_fd is not None
                current_size = os.fstat(self._stream_fd).st_size
                if current_size + len(rendered) > self.max_bytes:
                    self._rollover_locked()
                self._write_all_locked(rendered)
            finally:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        except Exception:
            self._disable_after_failure()

    def _disable_after_failure(self) -> None:
        if self.disabled:
            return
        self.disabled = True
        logging.getLogger().removeHandler(self)
        self._close_descriptors()
        _direct_stderr_diagnostic()

    def close(self) -> None:
        self.disabled = True
        self._close_descriptors()
        super().close()


def install_persistent_json_logging(
    config_dir: Path,
    *,
    max_bytes: int,
    backup_count: int,
) -> InterProcessRotatingJsonHandler | None:
    """Install one persistent JSON handler, degrading silently on storage errors."""
    global _persistent_handler
    root = logging.getLogger()
    for existing in list(root.handlers):
        if not getattr(existing, "_ecm_persistent_json_handler", False):
            continue
        if not getattr(existing, "disabled", False):
            _persistent_handler = existing
            return existing
        root.removeHandler(existing)

    try:
        handler = InterProcessRotatingJsonHandler(
            Path(config_dir) / "logs" / _PERSISTENT_LOG_FILENAME,
            max_bytes=max_bytes,
            backup_count=backup_count,
        )
        from observability import JsonFormatter, _TraceIdFilter

        handler.setFormatter(JsonFormatter())
        handler.addFilter(_TraceIdFilter())
        root.addHandler(handler)
        _persistent_handler = handler
        return handler
    except Exception:
        _persistent_handler = None
        _direct_stderr_diagnostic()
        return None


def _persistent_handler_degraded() -> bool:
    root = logging.getLogger()
    return not any(
        getattr(handler, "_ecm_persistent_json_handler", False)
        and not getattr(handler, "disabled", False)
        for handler in root.handlers
    )


def get_persistent_log_policy() -> PersistentLogPolicy | None:
    """Return the live handler policy, which may differ from saved settings."""
    for handler in logging.getLogger().handlers:
        if getattr(handler, "_ecm_persistent_json_handler", False) and not getattr(
            handler, "disabled", False
        ):
            return PersistentLogPolicy(
                max_bytes=int(handler.max_bytes),
                backup_count=int(handler.backup_count),
            )
    return None


def _open_rotating_sources(
    base_path: Path,
    backup_count: int,
    directory_fd: int,
) -> tuple[list[_OpenedPersistentLogSource], bool, str | None]:
    sources: list[_OpenedPersistentLogSource] = []
    incomplete = False
    reason: str | None = None
    candidates = [
        f"{base_path.name}.{index}"
        for index in range(backup_count, 0, -1)
    ] + [base_path.name]
    for candidate_name in candidates:
        descriptor: int | None = None
        try:
            descriptor = os.open(
                candidate_name,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
        except FileNotFoundError:
            continue
        except OSError:
            incomplete = True
            reason = reason or "source_open_failed"
            continue

        try:
            file_stat = os.fstat(descriptor)
            if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
                raise OSError("persistent log source is not regular")
            sources.append(
                _OpenedPersistentLogSource(
                    name=candidate_name,
                    descriptor=descriptor,
                    size=file_stat.st_size,
                )
            )
            descriptor = None
        except OSError:
            incomplete = True
            reason = reason or "source_open_failed"
        finally:
            if descriptor is not None:
                os.close(descriptor)

    return sources, incomplete, reason


def _read_opened_sources(
    opened_sources: list[_OpenedPersistentLogSource],
    max_total_bytes: int | None,
) -> tuple[tuple[PersistentLogSource, ...], bool, str | None, bool]:
    selected: list[tuple[_OpenedPersistentLogSource, int, int]] = []
    byte_limit_reached = False
    remaining_budget = max_total_bytes

    for source in reversed(opened_sources):
        if remaining_budget is not None and remaining_budget <= 0:
            byte_limit_reached = byte_limit_reached or source.size > 0
            os.close(source.descriptor)
            continue

        requested = source.size
        if remaining_budget is not None:
            requested = min(requested, remaining_budget)
            remaining_budget -= requested
        offset = source.size - requested
        byte_limit_reached = byte_limit_reached or offset > 0
        selected.append((source, offset, requested))

    sources: list[PersistentLogSource] = []
    incomplete = False
    reason: str | None = None
    for source, offset, requested in reversed(selected):
        data = bytearray()
        complete = True
        prefix_probe = 1 if offset > 0 else 0
        bytes_to_read = requested + prefix_probe
        try:
            os.lseek(source.descriptor, offset - prefix_probe, os.SEEK_SET)
            remaining = bytes_to_read
            while remaining:
                chunk = os.read(source.descriptor, min(1024 * 1024, remaining))
                if not chunk:
                    complete = False
                    break
                data.extend(chunk)
                remaining -= len(chunk)
        except OSError:
            complete = False
        finally:
            os.close(source.descriptor)

        if complete and prefix_probe:
            if data[:1] == b"\n":
                del data[:1]
            else:
                newline = data.find(b"\n")
                if newline < 0:
                    data.clear()
                else:
                    del data[: newline + 1]

        if not complete or len(data) > requested:
            incomplete = True
            reason = reason or "source_read_incomplete"
        sources.append(
            PersistentLogSource(
                name=source.name,
                data=bytes(data),
                expected_bytes=len(data) if complete else requested,
                complete=complete,
            )
        )
    return tuple(sources), incomplete, reason, byte_limit_reached


def _rotation_has_discarded_files(directory_fd: int) -> tuple[bool, bool]:
    try:
        marker_stat = os.stat(
            _PERSISTENT_LOG_SATURATION_FILENAME,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
    except FileNotFoundError:
        return False, False
    except OSError:
        return False, True
    valid = stat.S_ISREG(marker_stat.st_mode) and marker_stat.st_nlink == 1
    return valid, not valid


def snapshot_persistent_logs(
    config_dir: Path,
    *,
    backup_count: int,
    max_total_bytes: int | None = None,
) -> PersistentLogSnapshot:
    """Read a bounded oldest-to-newest snapshot of fixed-size descriptors.

    File descriptors and sizes are captured under the rotation lock. Bulk reads
    happen after releasing it, so peer log writers are not blocked by bundle I/O.
    """
    if max_total_bytes is not None and max_total_bytes < 1:
        raise ValueError("max_total_bytes must be positive")
    base_path = Path(config_dir) / "logs" / _PERSISTENT_LOG_FILENAME
    try:
        directory_fd = _open_secure_log_directory(base_path.parent, create=False)
    except FileNotFoundError:
        return PersistentLogSnapshot(
            (), False, None, _persistent_handler_degraded(), False
        )
    except OSError:
        return PersistentLogSnapshot(
            (), True, "source_open_failed", _persistent_handler_degraded(), False
        )

    try:
        epoch_is_valid = _epoch_marker_is_valid(directory_fd)
        unsafe = not epoch_is_valid and bool(_rotating_log_names(directory_fd))
    except OSError:
        os.close(directory_fd)
        return PersistentLogSnapshot(
            (), True, "unsafe_log_epoch", _persistent_handler_degraded(), False
        )
    if not epoch_is_valid:
        os.close(directory_fd)
        return PersistentLogSnapshot(
            (), unsafe, "unsafe_log_epoch" if unsafe else None,
            _persistent_handler_degraded(), False,
        )

    lock_fd: int | None = None
    lock_failed = False
    try:
        try:
            lock_fd = os.open(
                _PERSISTENT_LOG_LOCK_FILENAME,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
        except FileNotFoundError:
            lock_fd = os.open(
                _PERSISTENT_LOG_LOCK_FILENAME,
                os.O_RDWR
                | os.O_CREAT
                | os.O_CLOEXEC
                | os.O_NOFOLLOW
                | os.O_NONBLOCK,
                0o600,
                dir_fd=directory_fd,
            )
        lock_stat = _validate_private_regular(lock_fd, label="lock")
        fcntl.flock(lock_fd, fcntl.LOCK_SH)
        named_lock = os.stat(
            _PERSISTENT_LOG_LOCK_FILENAME,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
        if (named_lock.st_dev, named_lock.st_ino) != (
            lock_stat.st_dev,
            lock_stat.st_ino,
        ):
            raise OSError("persistent log lock identity changed")
    except OSError:
        lock_failed = True
        if lock_fd is not None:
            os.close(lock_fd)
            lock_fd = None

    opened_sources: list[_OpenedPersistentLogSource] = []
    incomplete = False
    reason: str | None = None
    saturated = False
    try:
        opened_sources, incomplete, reason = _open_rotating_sources(
            base_path, backup_count, directory_fd
        )
        saturated, marker_failed = _rotation_has_discarded_files(directory_fd)
        if marker_failed:
            incomplete = True
            reason = reason or "saturation_state_unavailable"
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
        os.close(directory_fd)

    files, read_incomplete, read_reason, byte_limit_reached = _read_opened_sources(
        opened_sources,
        max_total_bytes,
    )

    return PersistentLogSnapshot(
        files=files,
        incomplete=incomplete or read_incomplete or lock_failed,
        reason="lock_unavailable" if lock_failed else reason or read_reason,
        handler_degraded=_persistent_handler_degraded(),
        rotation_saturated=saturated,
        byte_limit_reached=byte_limit_reached,
    )


def _reset_file_logging_for_tests() -> None:
    """Detach persistent handlers and re-arm the fixed diagnostic."""
    global _persistent_handler, _file_diagnostic_emitted
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_ecm_persistent_json_handler", False):
            root.removeHandler(handler)
            handler.close()
    _persistent_handler = None
    _file_diagnostic_emitted = False


def _reset_sensitive_values_for_tests() -> None:
    with _sensitive_values_lock:
        _sensitive_value_forms.clear()

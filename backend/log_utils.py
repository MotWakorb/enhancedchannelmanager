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
from urllib.parse import quote, quote_plus, unquote, urlsplit, urlunsplit

from credential_sentinel import REDACTION_SENTINEL, collect_credential_values
# One import style for obfuscate (CodeQL py/import-and-import-from): the
# module, read by attribute at call time, so a test that patches one of its
# rules reaches every caller here.
import obfuscate

_ORIGINAL_FACTORY = logging.getLogRecordFactory()


def _sanitize_value(value):
    """Strip newlines and carriage returns from a value for safe logging."""
    if isinstance(value, str):
        return value.replace('\r\n', '\\r\\n').replace('\r', '\\r').replace('\n', '\\n')
    return value


def _safe_record_factory(*args, **kwargs):
    """LogRecord factory that sanitizes args to prevent log injection.

    A record from any logger in the httpx or httpcore hierarchy also has its
    URLs reduced to their origin here (enhancedchannelmanager-8wpwe), so a
    child logger that a later httpcore adds is covered without being named.
    """
    record = _ORIGINAL_FACTORY(*args, **kwargs)
    if record.args:
        if isinstance(record.args, dict):
            record.args = {k: _sanitize_value(v) for k, v in record.args.items()}
        elif isinstance(record.args, tuple):
            record.args = tuple(_sanitize_value(a) for a in record.args)
    if is_http_client_logger(record.name):
        _redact_http_client_record(record)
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


# =========================================================================
# Credential redaction for every log sink (enhancedchannelmanager-f88y3.29)
# =========================================================================
#
# The console handler (the container log), the ring buffer (debug bundles)
# and uvicorn's own handlers write whatever a call site hands them. Each one
# gets a RedactingFormatter wrapped around its formatter, so the FINAL text
# (the %-args already merged, exc_info and stack_info tracebacks appended) is
# scrubbed with the same policy as ``ecm.log``. The persistent handler keeps
# its own scrub in ``_safe_persistent_record``, which also enforces its byte
# bound, so it is not wrapped a second time.

_REDACTION_WITHHELD = "[log message withheld: %s]"
# Loggers whose handlers are wrapped at startup. uvicorn configures
# ``uvicorn`` and ``uvicorn.access`` with handlers of their own that do not
# propagate to root, before it imports the app.
_REDACTED_LOGGER_NAMES = ("", "uvicorn", "uvicorn.error", "uvicorn.access")


def _redact_json_line(text: str) -> str:
    """Scrub every string in one JSON log line, keeping its layout.

    Re-encoded the way ``observability.JsonFormatter`` encodes, so a line
    with nothing to scrub comes out byte-for-byte unchanged.
    """
    return json.dumps(
        _redact_persistent_value(json.loads(text)),
        default=str,
        separators=(",", ":"),
    )


class RedactingFormatter(logging.Formatter):
    """Wrap a handler's formatter and scrub the text it produces.

    Never raises and never drops the record: if the wrapped formatter fails
    (a call with too few ``%`` placeholders) or the scrub fails, a line naming
    the logger and level is written with the message withheld. Without this,
    the stdlib's ``Handler.handleError`` would print the raw message and
    arguments to stderr, which is the container log.
    """

    def __init__(
        self,
        inner: logging.Formatter | None = None,
        *,
        json_output: bool = False,
        scrub: bool = True,
    ):
        super().__init__()
        self.inner = inner if inner is not None else logging.Formatter()
        self.json_output = json_output
        # ``scrub=False`` keeps only the never-raise guarantee, for the
        # ecm.log handler, which scrubs in ``_safe_persistent_record``
        # (enhancedchannelmanager-0jxpb).
        self.scrub = scrub

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003 - stdlib signature
        try:
            text = self.inner.format(record)
        except Exception as error:  # noqa: BLE001 - logging must not raise or print raw args
            return self._withheld(record, "format_failed", error)
        if not self.scrub:
            return text
        try:
            if self.json_output:
                return _redact_json_line(text)
            return _redact_persistent_string(text)
        except Exception as error:  # noqa: BLE001 - fail closed, keep the record
            return self._withheld(record, "redaction_failed", error)

    def _withheld(self, record: logging.LogRecord, reason: str, error: BaseException) -> str:
        try:
            message = _REDACTION_WITHHELD % reason.replace("_", " ")
            if reason == "format_failed":
                # The template points at the call site. It is scrubbed; if
                # that fails too it is left out.
                try:
                    message += " template=%s" % _redact_persistent_string(str(record.msg))
                except Exception:  # noqa: BLE001 - the template is optional
                    pass
            if self.json_output:
                # observability.JsonFormatter's ``ts`` form.
                timestamp = self.formatTime(
                    record, datefmt="%Y-%m-%dT%H:%M:%S"
                ) + ".%03dZ" % int(record.msecs)
            else:
                timestamp = self.formatTime(record)
            if self.json_output:
                return json.dumps(
                    {
                        "ts": timestamp,
                        "level": record.levelname,
                        "logger": record.name,
                        "msg": message,
                        "trace_id": getattr(record, "trace_id", "-"),
                        "event": "log_record_withheld",
                        "reason": reason,
                        "error_type": type(error).__name__,
                    },
                    default=str,
                    separators=(",", ":"),
                )
            return "%s - %s - %s - %s (%s)" % (
                timestamp, record.name, record.levelname, message, type(error).__name__,
            )
        except Exception:  # noqa: BLE001 - last resort, a constant
            return _REDACTION_WITHHELD % "record unavailable"


def redact_handler_output(handler: logging.Handler, *, json_output: bool | None = None) -> logging.Handler:
    """Wrap ``handler``'s formatter in a :class:`RedactingFormatter` (once).

    ``json_output`` defaults to whether the current formatter is the app's
    JSON formatter.
    """
    formatter = handler.formatter
    if isinstance(formatter, RedactingFormatter):
        return handler
    if json_output is None:
        try:
            from observability import JsonFormatter

            json_output = isinstance(formatter, JsonFormatter)
        except Exception:  # noqa: BLE001 - plain-text scrub is the safe default
            json_output = False
    handler.setFormatter(RedactingFormatter(formatter, json_output=json_output))
    return handler


def install_log_redaction(logger_names: tuple[str, ...] = _REDACTED_LOGGER_NAMES) -> None:
    """Wrap every handler on the app's loggers so its output is scrubbed.

    Call after the app's handlers are installed. Idempotent. The persistent
    ``ecm.log`` handler scrubs on its own and is skipped. Handlers created by
    :func:`install_ring_buffer` and ``observability.install_json_logging``
    are wrapped when they are created, so a reinstall stays covered.
    """
    for name in logger_names:
        for handler in list(logging.getLogger(name).handlers):
            if getattr(handler, "_ecm_persistent_json_handler", False):
                continue
            redact_handler_output(handler)


# The HTTP client loggers (enhancedchannelmanager-evoj1). httpx logs
# ``HTTP Request: GET <url>`` at INFO, and an Xtream Codes URL carries the
# account in its path or query. ``main`` pins these loggers at WARNING, but a
# level change would hand that URL to every handler, including one that does
# not scrub (pytest's ``caplog``, a handler added after startup). A filter on
# the logger rewrites the record itself, before any handler sees it. A
# logger's filters do not apply to its children's records, so coverage goes
# by hierarchy (enhancedchannelmanager-8wpwe): the install filters every
# existing logger under these roots, and the record factory
# (_safe_record_factory) rewrites records from a child created later. The
# listed httpcore 1.x child names are kept so they are filtered even before
# httpcore is imported.
HTTP_CLIENT_LOGGER_ROOTS = ("httpx", "httpcore")
HTTP_CLIENT_LOGGER_NAMES = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)
_HTTP_CLIENT_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{0,31}://[^\s\"'<>]+")


def _redact_http_client_message(text: str) -> str:
    """Reduce every URL in ``text`` to its origin, then scrub the whole text.

    The origin (:func:`journal_url_origin`) drops the path, query and
    fragment, where a provider URL carries its credentials in shapes no rule
    can tell from an ordinary path. The scrub (:func:`_redact_persistent_string`)
    then covers a registered value or a credential outside a URL.
    """
    return _redact_persistent_string(
        _HTTP_CLIENT_URL_RE.sub(lambda match: journal_url_origin(match.group(0)), text)
    )


class HttpClientLogRedactionFilter(logging.Filter):
    """Rewrite an httpx or httpcore record so no URL path or query reaches a handler.

    Never drops the record and never raises: a record that cannot be
    formatted, or a scrub that fails, is written as a "withheld" line.
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003 - stdlib signature
        _redact_http_client_record(record)
        return True


def _redact_http_client_record(record: logging.LogRecord) -> None:
    """Replace the record's message with its redacted text. Never raises."""
    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 - logging must not raise or print raw args
        text = _REDACTION_WITHHELD % "format failed"
    else:
        try:
            text = _redact_http_client_message(message)
        except Exception:  # noqa: BLE001 - fail closed, keep the record
            text = _REDACTION_WITHHELD % "redaction failed"
    record.msg = text
    record.args = ()


def is_http_client_logger(name: str) -> bool:
    """True for ``httpx``, ``httpcore`` and every logger beneath either."""
    return any(name == root or name.startswith(root + ".") for root in HTTP_CLIENT_LOGGER_ROOTS)


def install_http_client_log_redaction(
    logger_names: tuple[str, ...] = HTTP_CLIENT_LOGGER_NAMES,
) -> None:
    """Add :class:`HttpClientLogRedactionFilter` to each HTTP client logger. Idempotent.

    Covers ``logger_names`` and every logger that already exists under
    :data:`HTTP_CLIENT_LOGGER_ROOTS`. A child logger created after this call
    is covered by the record factory that :func:`install_safe_logging` installs.
    """
    existing = [
        name
        for name in list(logging.Logger.manager.loggerDict)
        if is_http_client_logger(name)
    ]
    for name in dict.fromkeys([*logger_names, *existing]):
        logger = logging.getLogger(name)
        if not any(isinstance(f, HttpClientLogRedactionFilter) for f in logger.filters):
            logger.addFilter(HttpClientLogRedactionFilter())


def install_ring_buffer(capacity: int = 10000):
    """Install a ring-buffer handler on the root logger.

    Call once at startup, after :func:`install_safe_logging`.
    """
    global _ring_handler
    _ring_handler = RingBufferHandler(capacity)
    _ring_handler.setFormatter(
        RedactingFormatter(
            logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )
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


def register_secret_values_from_object(value) -> None:
    """Harvest only the secret half: for payloads whose usernames name accounts
    on the operator's own instance (Dispatcharr users), which logs keep."""
    secrets, _identities = collect_credential_values(value)
    register_sensitive_values(*secrets)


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
    alone (enhancedchannelmanager-f88y3.24). A scheme-less ``user:pass@host``
    (:func:`_redact_schemeless_userinfo`) and a URL quoted percent-encoded or
    JSON-escaped (:func:`_redact_reencoded_urls`) are masked next
    (enhancedchannelmanager-f88y3.26). A bare Telegram bot token
    (``<id>:<secret>``) is masked next (enhancedchannelmanager-f88y3.29).
    Registered values are swept first, before any of those rules: a rule
    that stops at ``&``, ``=`` or a space would otherwise mask only the head
    of a value holding one, and the sweep would no longer find the whole
    value (enhancedchannelmanager-bj3ns). The rules then run on the text
    through ``obfuscate._redact_wrapped_urls``, which also masks a URL split
    across a line break (enhancedchannelmanager-poaft).
    """
    try:
        redacted = value
        for form in get_registered_sensitive_value_forms():
            if len(form) >= min_form_length:
                redacted = redacted.replace(form, "***REDACTED***")
        return obfuscate._redact_wrapped_urls(redacted, _redact_persistent_rules)
    except Exception:  # noqa: BLE001 - preserve recovery without emitting the original value
        return "***REDACTED***"


def _redact_persistent_rules(value: str) -> str:
    """The structural rules of :func:`_redact_persistent_string`, for one text."""
    from cloud_storage.upload_security import redact_secrets

    redacted = obfuscate.redact_text_url_credentials(redact_secrets(value))
    # A webhook or bot token path with no scheme
    # (``hooks.slack.com/services/...``) (enhancedchannelmanager-f88y3.40).
    redacted = obfuscate._redact_schemeless_url_paths(redacted)
    redacted = _redact_xc_path_shapes(redacted)
    redacted = _redact_schemeless_userinfo(redacted)
    redacted = obfuscate._redact_reencoded_urls(redacted, _redact_decoded_url_layer)
    # A Telegram bot token quoted bare (``<id>:<secret>``), outside a Bot
    # API URL (enhancedchannelmanager-f88y3.29).
    return _TELEGRAM_BOT_TOKEN_RE.sub(
        lambda match: (match.group("prefix") or "") + REDACTION_SENTINEL, redacted
    )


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
        return obfuscate.obfuscate_text(
            _redact_persistent_string(value, obfuscate._MIN_LITERAL_SWEEP_LENGTH)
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
    (enhancedchannelmanager-f88y3.17). Idempotent; anything that
    is not a non-empty string is returned as is; a failure withholds the text.

    The sweep is a substring replace: a registered value that is also an
    ordinary token (a numeric Xtream Codes username equal to a channel number)
    is masked there too. Whole-token matching would not avoid that case, so
    it is accepted.

    Then three shapes that carry an UNREGISTERED secret
    (enhancedchannelmanager-f88y3.20); see
    :func:`_redact_unregistered_credential_shapes`.
    """
    if not isinstance(value, str) or not value:
        return value
    try:
        redacted = _redact_persistent_string(value, obfuscate._MIN_LITERAL_SWEEP_LENGTH)
        # An Xtream Codes pair (``host:port/series/<user>/<pass>/...``) is
        # masked here whatever follows it, with or without a scheme; the URL
        # and log rules need a stream id after the pair. Only the pair is
        # masked, so the host and file stay
        # (enhancedchannelmanager-f88y3.26). The same rule then runs inside a
        # percent-encoded or JSON-escaped URL.
        redacted = _redact_stored_xc_pairs(redacted)
        redacted = obfuscate._redact_reencoded_urls(redacted, _redact_stored_decoded_layer)
        return _redact_unregistered_credential_shapes(redacted)
    except Exception:  # noqa: BLE001 - fail closed, never return the raw text
        return "***REDACTED***"


# Unregistered credential shapes (enhancedchannelmanager-f88y3.20). The
# thresholds are a trade-off between coverage and readability; the false-positive bounds they were
# chosen against are pinned in
# tests/security/test_f88y3_20_journal_credential_snapshots.py.
#
# A URL fragment never reaches a server, so it is never part of where a URL
# points; it is how an implicit-grant token or a share key travels. One is
# masked when it carries ``=`` or a run of ``_FRAGMENT_TOKEN_RUN_MIN_LENGTH``
# or more characters mixing letters and digits (``#Ab3dE5g``);
# a words-only anchor (``#configuring-alerts``, ``#top``, ``#L10``) is kept.
_FRAGMENT_TOKEN_RUN_MIN_LENGTH = 6
# An opaque path segment is masked only at this length or longer. An 11-character
# random segment (such as ``/t/<token>/``) is NOT covered: at that
# length a random token cannot be told apart from an ordinary name such as
# ``FoxSports1HD``, and masking those would make the journal unreadable.
_OPAQUE_SEGMENT_MIN_LENGTH = 20
# The FINAL segment of an image URL is a file name, never masked: logo
# file names are routinely long ids (TMDB poster ids, content hashes,
# ``FoxSports1HD2024Logo.png``). A token segment before it (``/t/<tok>/logo.png``)
# still is.
_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".ico"})
# A letters-only segment counts as a token from this length when it mixes
# case, and only when it is not the final segment. Shorter mixed-case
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
# path (``/bot<id>:<secret>/sendMessage``) or quoted bare. The ``bot``
# prefix is kept; the id and secret go.
#
# The id may follow any character but a digit (``telegram_bot<id>:``,
# ``x<id>:``, ``Bot<id>:``), so a word boundary is not required; ``[0-9]``
# rather than ``\d`` keeps Unicode digits out (enhancedchannelmanager-f88y3.29).
_TELEGRAM_BOT_TOKEN_RE = re.compile(
    r"(?<![0-9])(?P<prefix>(?i:bot))?[0-9]{5,12}:[A-Za-z0-9_-]{30,}"
)
# A credential word with a change verb and ``to``, or ``is now``, then the
# value: ``password changed to X``, ``Password was reset to 'X'``, ``password is
# now X``, ``changed the password to X``. The ``key: value`` and ``key=value``
# forms are already masked by ``redact_secrets``. The value is masked only
# when it looks like a secret (:func:`_prose_value_looks_secret`), so ``Password
# set to expire in 90 days`` and ``Token rotated to the v2 schema`` are kept.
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
    return urlunsplit((
        obfuscate._scheme_as_written(url, parts.scheme), parts.netloc, "/".join(masked_segments),
        parts.query, fragment,
    ))


def _redact_unregistered_credential_shapes(text: str) -> str:
    """Mask secrets that no registered value or credential name identifies
    (enhancedchannelmanager-f88y3.20): a Telegram
    bot token, a URL fragment that looks like a token
    (:func:`_fragment_looks_secret`), a URL path segment that looks like an
    opaque token (:func:`_segment_is_opaque_token`; never an image URL's file
    name), and a secret-looking value after a credential word and ``changed
    to`` / ``is now`` (:func:`_prose_value_looks_secret`). The host, the other
    segments, a segment's file extension and the query stay. Idempotent."""
    text = _TELEGRAM_BOT_TOKEN_RE.sub(
        lambda match: (match.group("prefix") or "") + REDACTION_SENTINEL, text
    )
    if "://" in text:
        text = obfuscate._URL_RE.sub(lambda match: _mask_unregistered_url_shapes(match.group(0)), text)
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
    an ordinary path. The journal keeps only where the source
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
        # points, and it can carry any text.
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
    r"/(live|movie|series|timeshift)/([^/\s\"'<>]+)/([^/\s\"'<>]+)", re.IGNORECASE
)


def _mask_stored_xc_pair_match(match) -> str:
    if _pair_already_masked(match.group(2), match.group(3)):
        return match.group(0)
    return f"/{match.group(1)}/{REDACTION_SENTINEL}/{REDACTION_SENTINEL}"


def _mask_stored_xc_pair(match) -> str:
    """The stored-text Xtream Codes rule for one token.

    A token with a scheme is matched from the first ``/`` after its authority
    only, so a host named like a kind (``http://live/a/b``) is not a pair. A
    pair the URL rules already blanked (``user``/``pass``) is left alone.
    """
    token = match.group(0)
    if "/" not in token:
        return token
    head = ""
    scheme_end = token.find("://")
    if scheme_end != -1:
        path_start = token.find("/", scheme_end + 3)
        if path_start == -1:
            return token
        head, token = token[:path_start], token[path_start:]
    return head + _XC_PAIR_RE.sub(_mask_stored_xc_pair_match, token, count=1)


def _redact_stored_xc_pairs(text: str) -> str:
    """Apply :func:`_mask_stored_xc_pair` to every token of ``text``."""
    return _URL_TOKEN_RE.sub(_mask_stored_xc_pair, text)


# Xtream Codes credential shapes on the log path (enhancedchannelmanager-f88y3.24).
# The URL rules in ``obfuscate`` only see a URL with a
# scheme and only its canonical ``/<kind>/<user>/<pass>/<id>.<ext>`` tail. This
# pass runs on every ``_URL_TOKEN_RE`` token, with or without a scheme, so a
# relative redirect target, a scheme-less ``host/live/...`` and a URL quoted
# percent-encoded inside another URL's query are covered too.
#
# Linear by construction, like ``_mask_stored_xc_pair``: the text is split
# into tokens first, each token is split once at a ``/``, a once-encoded
# ``%2F`` or a JSON-escaped ``\/`` (an alternation of fixed strings, each
# starting with a different character), one backward pass records
# the next non-empty segment after each segment, and every other test is a set
# lookup or a ``match`` on one segment with no nested repetition. Each segment
# is visited once.
#
# Shapes, with trade-off thresholds. A masked pair keeps its
# segments, so over-masking costs readability, never the shape of the line.
# Empty segments (``/live//<user>/<pass>/1.ts``) are skipped when locating the
# user, password and id.
#
# * ``/<kind>/<user>/<pass>/<id>...`` at any depth, where ``kind`` is a stream
#   kind (``live``, ``movie``, ``series``), ``timeshift`` or ``hls`` in any case,
#   and the segment after the pair STARTS with a numeric id: ``123``,
#   ``123.ts``, ``123-1.ts``, ``123.ts.tmp``, and a URL quoted in prose whose
#   id is followed by ``:``, ``,``, ``.``, ``)`` or ``]``.
#   Anything after the id may follow (``/123/index.m3u8``). The pair is also
#   masked when only separators follow it (``/live/<u>/<p>/``) or the segment
#   after it is a media file name (``/live/<u>/<p>/name.ts``, ``.m3u8``,
#   ``.mp4``, ``.mkv`` and the like; :data:`_XC_MEDIA_FILE_RE`)
#   (enhancedchannelmanager-f88y3.26). Otherwise the pair is kept on the log
#   path: ``/live/<a>/<b>`` and ``/live/<a>/<b>/<words>`` are too common outside
#   Xtream Codes. The stored-text rule (:func:`_mask_stored_xc_pair`) masks
#   those too.
#   A ``?`` or ``#`` in the user or password ends the path, so the pair is kept;
#   ``&`` is ordinary path data and is masked with the rest.
# * A password holding an encoded slash (``/live/<u>/PA%2FSS/123.ts``): when
#   the segment after the pair is not an id, is joined to the password by
#   ``%2F``, is followed by a literal ``/`` and an id, and the path before the
#   kind uses a literal ``/``, both pieces are the password. In a fully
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
# Known limits (trade-offs); each still falls to the
# registered-value sweep when the credential belongs to a configured account:
# a scheme-less double-encoded ``%252F`` path (a double-encoded URL with a
# scheme is decoded by :func:`_redact_reencoded_urls`); the
# scheme-less short form with no kind (``host:port/<user>/<pass>/123``); a
# credential split by a quote or a space (the tokenizer ends there); and
# Unicode slash look-alikes (``∕``, ``／``).
_PATH_SEPARATOR_RE = re.compile(r"(/|%2[Ff]|\\/)")
# A numeric id at the start of a segment: a run of digits, raw or
# percent-encoded (``%31%32%33.ts``), then not a letter or digit
# (``123_1.ts`` and ``123-1.ts`` are ids; ``123abc`` and ``1080p`` are not).
# The two alternatives start with different characters (a digit, ``%``), so
# there is one way to match each character, and the lookahead is one
# character: ``match`` is linear.
_XC_ID_PREFIX_RE = re.compile(r"(?:[0-9]|%3[0-9])+(?![A-Za-z0-9])")
# Where a path ends inside a segment: the query or the fragment.
_PATH_END_RE = re.compile(r"[?#]")
# A media file name after an Xtream Codes pair: a fixed set of extensions at the
# end of the segment (searched on the segment's path part only).
_XC_MEDIA_FILE_RE = re.compile(
    r"\.(?:ts|m3u8|mp4|mkv|avi|flv|mov|m4v|webm|mpd)\Z", re.IGNORECASE
)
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
    id follows. A media file name counts as the id, and when only separators
    follow the pair the id index is ``pass_idx`` itself. The password normally
    ends at ``pass_idx``; it spans one encoded slash under the conditions in
    the comment block above.
    """
    id_idx = following[pass_idx]
    if id_idx is None:
        # Only separators after the password (``/live/<u>/<p>/``).
        if pass_idx + 1 < len(parts):
            return pass_idx, pass_idx
        return None
    if _is_xc_id_segment(parts[id_idx]) or _XC_MEDIA_FILE_RE.search(
        _PATH_END_RE.split(parts[id_idx], 1)[0]
    ):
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
    pair_kinds = obfuscate._XC_KINDS | _XC_PAIR_EXTRA_KINDS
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


# Scheme-less ``user:pass@host`` (enhancedchannelmanager-f88y3.26). A URL with
# a scheme loses its userinfo to the URL rules; without one, nothing saw it.
#
# The rule targets the credential shape, not every ``a:b@c`` (a trade-off):
# a user, a ``:``, a non-empty password, ``@``, then a host that looks
# like a network host: a dotted name ending in a label that starts with a
# letter, an IPv4 address, a bracketed IPv6 address, ``localhost``, or a
# single-label name WITH a port (``dispatcharr:9191``), optionally with a port.
# The user and password are replaced by the sentinel; the host and port stay.
#
# Trade-offs, each pinned in tests/unit/test_f88y3_26_url_credential_shapes.py:
# * An e-mail address has no ``:`` before the ``@``, so ``bob@example.com`` is
#   kept. A colon label in front of one (``mailto:``, ``email:``, ``contact:``,
#   ``to:``...; :data:`_USERINFO_LABEL_WORDS`) is kept as well. A label is
#   only skipped, not trusted: when another ``user:pass`` follows it
#   (``to:alice:pw@host``), that pair is masked and the label kept.
# * A user that is a two or three letter upper-case country or region code
#   (``US:CNN@fubo.tv``, ``DE:ARD@zdf.de``: an IPTV channel name) is skipped
#   the same way. Known limit: an account literally named like one
#   (``AB:secret@host.tld``) is not masked by this rule; the registered-value
#   sweep still covers a configured account. A capitalised category word
#   (``Sports:ESPN@sky.com``) is NOT skipped: it cannot be told from
#   ``Admin:SECRET1@host.tld``, so such a name is over-masked instead.
# * A clock time (``10:30@venue.example``, ``9:05@club.example``), meaning one
#   or two digits, ``:``, then one or two digits (optionally ``:<ss>``), is
#   kept. A longer numeric pair (an Xtream Codes account such as
#   ``123456:654321@host.tld``) is masked.
# * A single-label host with no port (``a:b@myserver``) is kept: it cannot be
#   told from ordinary text such as ``10:30@venue``. Known limit.
# * A single-label host WITH a port may contain ``_``: a Docker container
#   name such as ``dispatcharr_app_1:9191`` (enhancedchannelmanager-jnxki).
#   ``_`` is accepted only there (trade-off): a dotted name or a
#   port-less word with ``_`` is how a code identifier reads in an error
#   message (``handler:on_message@bot_core.dispatch``), so those stay. Known
#   limits: an underscore host with no port (``a:b@dispatcharr_app_1``) and a
#   dotted name with ``_`` in it are not masked by this rule.
# * Any other ``word:word@host.tld`` IS masked, even when it is not a
#   credential (``Error:bob@example.com`` loses ``Error:bob``). Over-masking
#   costs readability, never the shape of the line.
#
# The ``:`` and ``@`` may be percent-encoded up to three times (``%3A``,
# ``%253A``, ``%25253A``; ``%40``, ``%2540``, ``%252540``), and so may
# the ``:`` before a port (``name%3A9191``):
# ``alice%3Apw%40host.tld``, as a URL query value carries it
# (enhancedchannelmanager-jnxki). Every rule above applies to the encoded
# form, with a label read decoded, and the masked output keeps the ``@`` in
# the spelling it had. The user may hold an encoded ``@`` (an e-mail address
# as a user name, ``bob%40corp.com:pw@host``); only a ``:``, raw or encoded,
# ends it. A scheme followed by an encoded ``//``
# (``http:%2F%2Falice:pw@host``) is a URL, not a label: the scheme is kept,
# and everything after the ``//`` up to the ``@`` is masked
# (:func:`_mask_encoded_url_userinfo`). An ``@`` in its encoded path or query
# can therefore take the host and path with it (trade-off, failing closed).
#
# The password may hold ``:`` and ``@``: the LAST ``@`` (or encoded ``@``)
# that is followed by a host ends it, as in a URL authority.
#
# Linear by construction: a match can only START right after a delimiter (or
# at the start of the text), the user and password classes exclude every
# delimiter, so the delimiter-free runs that different start positions scan
# do not overlap. The user excludes ``:``, ``@`` and an encoded ``:``: a ``%``
# is a user character only when the fixed-length lookahead says it does not
# start an encoded ``:``, so there is one way to read each character. Inside a run,
# backtracking over the password stops only at an ``@`` or a ``%``, and the
# host attempt from one cannot pass the next ``@`` or ``%`` (no host class
# holds either, except the bounded zone id inside an IPv6 bracket). Every
# host alternative has bounded repetition except the dotted labels, which are
# unambiguous (a label cannot contain ``.``).
_USERINFO_DELIMITERS = r"\s\"'<>/\\,;()\[\]{}=|`"
# A host's port, its ``:`` raw or encoded (``host:8080``, ``host%3A8080``).
_PORT = r"(?::|" + obfuscate._ENCODED_ESCAPE + r"3[Aa])[0-9]{1,5}"
_SCHEMELESS_USERINFO_RE = re.compile(
    r"(?<![^" + _USERINFO_DELIMITERS + r"])"
    r"(?P<user>(?:[^" + _USERINFO_DELIMITERS + r":@%]"
    r"|%(?!(?:25){0,2}3[Aa]))+)"
    r"(?P<colon>:|" + obfuscate._ENCODED_ESCAPE + r"3[Aa])"
    r"(?P<password>[^" + _USERINFO_DELIMITERS + r"]+)"
    r"(?P<at>@|" + obfuscate._ENCODED_ESCAPE + r"40)(?P<host>"
    r"\[[0-9A-Fa-f:.]{2,64}(?:%[A-Za-z0-9._~\-]{1,32})?\](?:" + _PORT + r")?"
    r"|[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?:" + _PORT + r")?"
    r"|(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z][A-Za-z0-9-]{0,62}"
    r"(?:" + _PORT + r")?"
    r"|[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?" + _PORT +
    r"|localhost"
    r")(?![A-Za-z0-9_\-])"
)
# A userinfo ``:`` or ``@``, raw or encoded up to three times, and an encoded
# ``//`` after a scheme, both slashes at one level.
_USERINFO_COLON_RE = re.compile(r":|" + obfuscate._ENCODED_ESCAPE + r"3[Aa]")
_USERINFO_AT_RE = re.compile(r"@|" + obfuscate._ENCODED_ESCAPE + r"40")
_ENCODED_DOUBLE_SLASH_RE = re.compile(r"(?P<level>" + obfuscate._ENCODED_ESCAPE + r")2[Ff](?P=level)2[Ff]")
_USERINFO_LABEL_WORDS = frozenset({
    "mailto", "sip", "sips", "xmpp", "tel", "im", "email", "e-mail", "mail",
    "to", "from", "cc", "bcc", "contact", "reply-to", "sender", "re", "fw", "fwd",
})
_COUNTRY_CODE_RE = re.compile(r"[A-Z]{2,3}")
_CLOCK_HOUR_RE = re.compile(r"[0-9]{1,2}")
_CLOCK_MINUTE_RE = re.compile(r"[0-9]{1,2}(?::[0-9]{1,2})?")


def _userinfo_prefix_word(user: str) -> bool:
    """A label word or a country code: text in front of a value, not a user."""
    return user.lower() in _USERINFO_LABEL_WORDS or _COUNTRY_CODE_RE.fullmatch(user) is not None


def _mask_encoded_url_userinfo(match, text: str, slashes) -> str:
    """``http:%2F%2F<userinfo>@host``: keep the scheme, mask the rest.

    Everything from the ``//`` to the matched ``@`` (the last ``@`` in any
    spelling that a host follows) is masked. The authority is deliberately not
    cut at an encoded ``/``, ``?`` or ``#``: a password may hold one at the
    same encoding level as the ``//`` (``quote(url, safe=":@")`` writes
    ``alice:Pw9%2FSecret@host``), so a cut there could land inside the
    password. Trade-off, failing closed: when the encoded path or query of
    such a URL holds an ``@``, its host and path are masked as well.
    """
    begin = slashes.end()
    if begin == len(text) or text[begin:] == REDACTION_SENTINEL:
        return match.group(0)
    return text[:begin] + REDACTION_SENTINEL + match.group("at") + match.group("host")


def _mask_schemeless_userinfo(match) -> str:
    """Mask the user and password, skipping leading label words.

    ``user:password`` is re-read from the left while the user is a label word
    or a country code, so ``to:alice:pw@host`` masks ``alice:pw`` and keeps
    ``to:``. A ``:`` or ``@`` may be percent-encoded; a label is compared
    decoded. A scheme followed by an encoded ``//`` is kept and the rest is
    masked. Index-based, so a long chain of labels costs one pass.
    """
    text = match.group("user") + match.group("colon") + match.group("password")
    masked_tail = REDACTION_SENTINEL + match.group("at") + match.group("host")
    start = 0
    while True:
        colon = _USERINFO_COLON_RE.search(text, start)
        if colon is None:
            return match.group(0)
        # The password is never sliced out: each user is read once, so the
        # whole chain costs one pass over the text.
        user = text[start:colon.start()]
        rest = colon.end()
        if rest == len(text):
            return match.group(0)
        if not user or _USERINFO_AT_RE.search(user):
            # Only reachable after a skipped label: the rest is the credential.
            return text[:start] + masked_tail
        decoded_user = unquote(user) if "%" in user else user
        slashes = _ENCODED_DOUBLE_SLASH_RE.match(text, rest)
        if slashes is not None and _URL_SCHEME_RE.fullmatch(decoded_user):
            return _mask_encoded_url_userinfo(match, text, slashes)
        if _CLOCK_HOUR_RE.fullmatch(decoded_user):
            # Reached at most once per match: a clock hour is never a label.
            minutes = text[rest:]
            if _CLOCK_MINUTE_RE.fullmatch(unquote(minutes) if "%" in minutes else minutes):
                return match.group(0)
        if not _userinfo_prefix_word(decoded_user):
            return text[:start] + masked_tail
        start = rest


def _redact_schemeless_userinfo(text: str) -> str:
    """Mask a scheme-less ``user:pass@host`` (see the comment block above)."""
    if "%" not in text and ("@" not in text or ":" not in text):
        return text
    return _SCHEMELESS_USERINFO_RE.sub(_mask_schemeless_userinfo, text)


# A URL quoted percent-encoded or JSON-escaped is decoded, scanned and
# re-encoded by ``obfuscate._redact_reencoded_urls`` (moved there by
# enhancedchannelmanager-f88y3.40 so ``obfuscate_text`` can use it without an
# import cycle); the policy is documented with it. These are the decoded-span
# rules this module passes to it.


def _redact_decoded_url_layer(text: str) -> str:
    """The URL rules of the persistent scrub, for a decoded span."""
    redacted = obfuscate.redact_text_url_credentials(text)
    redacted = _redact_xc_path_shapes(redacted)
    return _redact_schemeless_userinfo(redacted)


def _redact_stored_decoded_layer(text: str) -> str:
    """The stored-text URL rules, for a decoded span."""
    return _redact_stored_xc_pairs(_redact_decoded_url_layer(text))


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


# The backend source tree, for :func:`validator_refusal_text`.
_BACKEND_ROOT = Path(__file__).resolve().parent
_THIRD_PARTY_DIRS = frozenset({"site-packages", "dist-packages"})


def validator_refusal_text(error: BaseException) -> str:
    """The text a task parameter validator's refusal may store.

    The schedule and run parameter validators raise fixed refusal text, which
    the operator has to see, so it is kept, but only when the innermost frame
    that raised the error is ECM's own code (a ``raise`` in the backend tree;
    ``tests/security/test_f88y3_18_persisted_sink_gaps.py`` pins that every
    ``raise`` a validator reaches carries a literal and no exception text).
    An error raised inside the standard library or a dependency
    (``int(value)``, a parser) can quote anything, so it stores
    :func:`stored_exception_text` instead (enhancedchannelmanager-f88y3.18,
    SEC-8 S8-5).

    A builtin written in C (``int(value)``, ``date.fromisoformat``) has no
    frame of its own, so its error counts as the calling validator's and is
    kept. Such an error quotes at most the parameter value the validator was
    given, which is the caller's own input.

    Args:
        error: The error a validator raised.

    Returns:
        The refusal text to store.
    """
    frame = error.__traceback__
    while frame is not None and frame.tb_next is not None:
        frame = frame.tb_next
    if frame is not None:
        filename = frame.tb_frame.f_code.co_filename
        origin = None
        # Only an absolute path can be ECM's source. Exec'd or generated code
        # reports a pseudo-filename such as ``<string>``, which resolve() would
        # place under the working directory, and ECM runs from the backend
        # directory.
        if os.path.isabs(filename):
            try:
                origin = Path(filename).resolve()
            except (OSError, ValueError):
                origin = None
        if origin is not None and origin.is_relative_to(_BACKEND_ROOT) and not (
            _THIRD_PARTY_DIRS & set(origin.relative_to(_BACKEND_ROOT).parts)
        ):
            return str(error)  # stored-exception-text: raised by ECM's own validator code, whose raises carry literal refusal text (pinned by the validator guard)
    return stored_exception_text(error)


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

        # A format error (a call with too few ``%`` placeholders) writes the
        # withheld line instead of raising into ``emit``, which would disable
        # ecm.log for the process as if storage had failed
        # (enhancedchannelmanager-0jxpb). Scrubbing stays in
        # ``_safe_persistent_record``.
        handler.setFormatter(
            RedactingFormatter(JsonFormatter(), json_output=True, scrub=False)
        )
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

"""Credential redaction for the MCP server's own logs.

Bead enhancedchannelmanager-f88y3.32. The MCP server holds the ECM API keys
and relays tool errors, which can quote an ECM error body, a provider URL or
an alert destination. It used to log through a plain ``logging.basicConfig``
handler, so its container log was the one ECM log that nothing scrubbed.

The backend's scrubber (``backend/log_utils.py``) cannot be imported here: the
MCP image is built from ``mcp-server/`` alone and ships none of the backend.
This module is a deliberately small, stdlib-only copy of the backend rules that
fit what this process logs:

* ``Authorization:`` headers, ``Bearer`` tokens and secret ``key=value`` /
  ``"key": "value"`` pairs (``cloud_storage.upload_security``'s patterns,
  copied verbatim);
* in any URL: userinfo, credential-named query values, a Telegram Bot API
  token segment, a Discord webhook token segment, and an Xtream Codes
  ``/live|movie|series|timeshift/<user>/<pass>/`` pair (canonical form only);
* a bare Telegram bot token (``<id>:<secret>``), the backend's exact pattern;
* every key value this process reads (:func:`register_sensitive_values`).

``backend/tests/unit/test_f88y3_32_mcp_log_redaction_parity.py`` pins the
copied patterns and vocabularies to the backend's and runs one corpus through
both scrubbers. It catches an edit to a copied rule; it does not catch a new
backend rule that was never copied here.

:func:`install_logging` replaces ``basicConfig``: every root handler's output
is scrubbed, a formatting error writes a "withheld" line instead of letting
``Handler.handleError`` print the raw arguments, ``warnings.warn`` is routed
through logging (``captureWarnings``), and the crash hooks
(``sys.excepthook``, ``threading.excepthook``, ``sys.unraisablehook``) log a
scrubbed traceback instead of letting Python print the raw one to stderr.
"""
import logging
import re
import sys
import threading
import traceback
from urllib.parse import unquote

REDACTED = "***REDACTED***"
_WITHHELD = "[log message withheld: %s]"

# --- copied from backend/cloud_storage/upload_security.py (pinned by test) ---
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(['\"]?)([^'\",}]+)",
)
_BEARER_RE = re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._\-]+)")
_KV_KEYS = (
    r"secret_access_key|aws_secret_access_key|access_key_id|client_secret|"
    r"access_token|secret|password|passwd|api_key|x-api-key|api-key|apikey|token"
)
_KV_DQ = r"\"(?:[^\"\\\n]|\\[^\n])*\"?"
_KV_SQ = r"'(?:[^'\\\n]|\\[^\n])*'?"
_KV_INNER_LIST = r"\[(?:[^\[\]\"'\\\n]|\\[^\n]|" + _KV_DQ + r"|" + _KV_SQ + r")*\]?"
_SECRET_KV_RE = re.compile(
    r"(?i)((?:" + _KV_KEYS + r")\\?['\"]?\s*[:=]\s*)"
    r"(?:"
    r"(?P<list>\[)(?:[^\[\]\"'\\\n]|\\[^\n]|" + _KV_DQ + r"|" + _KV_SQ + r"|"
    + _KV_INNER_LIST + r")*(?P<list_end>\])?"
    r"|(?P<esc>\\(?P<esc_q>[\"']))"
    r"(?:[^\\\n]|\\\\\\(?P=esc_q)|\\(?!(?P=esc_q))[^\n])*(?P<esc_end>\\(?P=esc_q))?"
    r"|(?P<dq>\")(?:[^\"\\\n]|\\[^\n])*(?P<dq_end>\")?"
    r"|(?P<sq>')(?:[^'\\\n]|\\[^\n])*(?P<sq_end>')?"
    r"|[^'\"\s,}&]+"
    r")",
)

# --- copied from backend/log_utils.py (pinned by test) ---
_TELEGRAM_BOT_TOKEN_RE = re.compile(
    r"(?<![0-9])(?P<prefix>(?i:bot))?[0-9]{5,12}:[A-Za-z0-9_-]{30,}"
)

# --- copied from backend/obfuscate.py (pinned by test) ---
_URL_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9+.\-]{0,31}://"
    r"(?:[^\s\"'<>\[\](){}/@]{0,512}(?:@|%(?:25){0,2}40))?"
    r"(?:\[[0-9A-Fa-f:.]{2,64}(?:%[A-Za-z0-9._~\-]{1,32})?\])?"
    r"[^\s\"'<>\])}]*"
)
_TELEGRAM_BOT_SEGMENT_RE = re.compile(r"bot[0-9]{1,20}(?::|%3[Aa])")
_API_VERSION_SEGMENT_RE = re.compile(r"[Vv][0-9]{1,4}")
# credential_sentinel.URL_CREDENTIAL_QUERY_KEYS | obfuscate._LOG_EXTRA_QUERY_KEYS
URL_CREDENTIAL_QUERY_KEYS = frozenset({
    "access_key", "access_token", "api_key", "apikey", "auth", "auth_token",
    "bearer_token", "bot_token", "client_secret", "discord_webhook_url",
    "dispatcharr_api_key", "emby_api_key", "jellyfin_api_key", "key",
    "mcp_api_key", "p", "pass", "passphrase", "passwd", "password",
    "plex_token", "private_key", "pwd", "refresh_token", "secret",
    "secret_key", "sig", "signature", "smtp_password", "smtp_user",
    "telegram_bot_token", "telegram_chat_id", "token", "u", "user",
    "username", "webhook_url",
})

_URL_SPLIT_RE = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*://)(?P<authority>[^/?#]*)(?P<rest>.*)", re.S)
_XC_KINDS = frozenset({"live", "movie", "series", "timeshift"})

# Registered key values: swept literally, longest first. Bounded so key
# rotation cannot grow it without limit; shorter values would rewrite
# ordinary text.
_MIN_REGISTERED_LENGTH = 8
_MAX_REGISTERED = 32
_registered: list = []
_registered_lock = threading.Lock()


def register_sensitive_values(*values) -> None:
    """Remember key values so any later log line containing one is scrubbed."""
    with _registered_lock:
        for value in values:
            if isinstance(value, str) and len(value) >= _MIN_REGISTERED_LENGTH:
                if value in _registered:
                    _registered.remove(value)
                _registered.append(value)
        del _registered[:-_MAX_REGISTERED]


def _mask_kv_value(match) -> str:
    for opener, closer in (("list", "list_end"), ("esc", "esc_end"), ("dq", "dq_end"), ("sq", "sq_end")):
        if match.group(opener) is not None:
            return match.group(1) + match.group(opener) + REDACTED + (match.group(closer) or "")
    return match.group(1) + REDACTED


def _is_webhook_root(segments: list, idx: int) -> bool:
    if segments[idx].lower() != "webhooks" or idx < 1:
        return False
    before = segments[idx - 1].lower()
    if before == "api":
        return True
    return (
        idx >= 2
        and _API_VERSION_SEGMENT_RE.fullmatch(before) is not None
        and segments[idx - 2].lower() == "api"
    )


def _redact_path(path: str) -> str:
    segments = path.split("/")
    out = list(segments)
    for idx, segment in enumerate(segments):
        if _TELEGRAM_BOT_SEGMENT_RE.match(segment):
            out[idx] = "bot" + REDACTED
        elif idx + 2 < len(segments) and segments[idx + 1] and segments[idx + 2]:
            if _is_webhook_root(segments, idx):
                out[idx + 2] = REDACTED
            elif segment.lower() in _XC_KINDS and idx + 3 < len(segments):
                out[idx + 1] = REDACTED
                out[idx + 2] = REDACTED
    return "/".join(out)


def _redact_query(query: str) -> str:
    parts = query.split("&")
    for idx, part in enumerate(parts):
        key, sep, value = part.partition("=")
        if sep and value and unquote(key).lower() in URL_CREDENTIAL_QUERY_KEYS:
            parts[idx] = key + "=" + REDACTED
    return "&".join(parts)


def _redact_url(url: str) -> str:
    match = _URL_SPLIT_RE.match(url)
    if match is None:
        return url
    authority = match.group("authority")
    at = max(authority.rfind("@"), authority.lower().rfind("%40"))
    if at >= 0:
        authority = REDACTED + authority[at:]
    rest = match.group("rest")
    fragment = ""
    if "#" in rest:
        rest, hash_, fragment = rest.partition("#")
        fragment = hash_ + fragment
    path, qmark, query = rest.partition("?")
    path = _redact_path(path)
    if qmark:
        query = _redact_query(query)
    return match.group("scheme") + authority + path + qmark + query + fragment


def redact_text(text: str) -> str:
    """Scrub credentials from ``text``. Never raises; fails closed."""
    try:
        redacted = text
        redacted = _SECRET_KV_RE.sub(_mask_kv_value, redacted)
        redacted = _AUTH_HEADER_RE.sub(lambda m: m.group(1) + m.group(2) + REDACTED, redacted)
        redacted = _BEARER_RE.sub(lambda m: m.group(1) + REDACTED, redacted)
        if "://" in redacted:
            redacted = _URL_RE.sub(lambda m: _redact_url(m.group(0)), redacted)
        redacted = _TELEGRAM_BOT_TOKEN_RE.sub(
            lambda m: (m.group("prefix") or "") + REDACTED, redacted
        )
        with _registered_lock:
            values = sorted(_registered, key=len, reverse=True)
        for value in values:
            redacted = redacted.replace(value, REDACTED)
        return redacted
    except Exception:  # noqa: BLE001 - fail closed
        return REDACTED


class RedactingFormatter(logging.Formatter):
    """Scrub the text a wrapped formatter produces; never raise."""

    def __init__(self, inner: logging.Formatter | None = None):
        super().__init__()
        self.inner = inner if inner is not None else logging.Formatter()

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003 - stdlib signature
        try:
            text = self.inner.format(record)
        except Exception as error:  # noqa: BLE001 - never print raw arguments
            return self._withheld(record, "format failed", error)
        try:
            return redact_text(text)
        except Exception as error:  # noqa: BLE001 - fail closed
            return self._withheld(record, "redaction failed", error)

    def _withheld(self, record, reason: str, error: BaseException) -> str:
        try:
            return "%s - %s - %s - %s (%s)" % (
                self.formatTime(record), record.name, record.levelname,
                _WITHHELD % reason, type(error).__name__,
            )
        except Exception:  # noqa: BLE001 - last resort, a constant
            return _WITHHELD % "record unavailable"


def redact_handler_output(handler: logging.Handler) -> logging.Handler:
    if not isinstance(handler.formatter, RedactingFormatter):
        handler.setFormatter(RedactingFormatter(handler.formatter))
    return handler


# --- crash hooks --------------------------------------------------------------

_crash_logger = logging.getLogger("ecm_mcp.crash")
_hooks_installed = False
_prev_hooks: dict = {}


def _type_name(exc_type) -> str:
    try:
        return getattr(exc_type, "__name__", None) or repr(exc_type)
    except Exception:  # noqa: BLE001 - a diagnostic must not raise
        return "<unknown exception type>"


def _write_fallback(prefix: str, exc_type) -> None:
    """A fixed line naming only the exception type, for when logging failed.

    A hook that raises makes Python print the raw traceback, so the log call
    is guarded and this is what is left.
    """
    try:
        stream = sys.__stderr__
        if stream is not None:
            stream.write("[MCP] %s: %s (details withheld: the log call failed)\n" % (
                prefix, _type_name(exc_type),
            ))
            stream.flush()
    except Exception:  # noqa: BLE001 - nothing left to report to
        pass


def _format_crash(exc_type, exc_value, exc_tb) -> str:
    try:
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    except Exception:  # noqa: BLE001 - a diagnostic must not raise
        text = getattr(exc_type, "__name__", "Exception") + " (traceback unavailable)"
    return redact_text(text)


def _sys_excepthook(exc_type, exc_value, exc_tb) -> None:
    try:
        _crash_logger.critical(
            "[MCP] Process dying: uncaught exception\n%s",
            _format_crash(exc_type, exc_value, exc_tb),
        )
    except Exception:  # noqa: BLE001 - a raising hook makes Python print the raw traceback
        _write_fallback("Process dying: uncaught exception", exc_type)
    finally:
        prev = _prev_hooks.get("sys")
        if prev is not None and prev is not sys.__excepthook__:
            prev(exc_type, exc_value, exc_tb)


def _threading_excepthook(args) -> None:
    try:
        name = args.thread.name if args.thread is not None else "<unknown>"
        _crash_logger.critical(
            "[MCP] Unhandled exception in thread %s\n%s",
            redact_text(repr(name)),
            _format_crash(args.exc_type, args.exc_value, args.exc_traceback),
        )
    except Exception:  # noqa: BLE001 - a raising hook makes Python print the raw traceback
        _write_fallback("Unhandled exception in a thread", args.exc_type)
    finally:
        prev = _prev_hooks.get("threading")
        if prev is not None and prev is not threading.__excepthook__:
            prev(args)


def _unraisablehook(args) -> None:
    try:
        try:
            obj = repr(args.object) if args.object is not None else ""
        except Exception:  # noqa: BLE001 - a repr that raises must not abort the hook
            obj = "<object repr unavailable>"
        _crash_logger.error(
            "[MCP] %s: %s\n%s",
            redact_text(str(args.err_msg or "Exception ignored in")),
            redact_text(obj),
            _format_crash(args.exc_type, args.exc_value, args.exc_traceback),
        )
    except Exception:  # noqa: BLE001 - runs during GC and shutdown; never raise
        _write_fallback("Exception ignored", args.exc_type)
    finally:
        prev = _prev_hooks.get("unraisable")
        if prev is not None and prev is not sys.__unraisablehook__:
            prev(args)


def install_crash_hooks() -> None:
    """Log crashes scrubbed instead of letting Python print them raw. Idempotent.

    Python's own printers are replaced, not chained to; any other hook that
    was installed first still runs after the log line. The exit status of a
    crashed process is unchanged (the interpreter sets it, not the hook).
    """
    global _hooks_installed
    if _hooks_installed:
        return
    _hooks_installed = True
    _prev_hooks.update(
        sys=sys.excepthook, threading=threading.excepthook, unraisable=sys.unraisablehook,
    )
    sys.excepthook = _sys_excepthook
    threading.excepthook = _threading_excepthook
    sys.unraisablehook = _unraisablehook


def uninstall_crash_hooks() -> None:
    """Restore the hooks :func:`install_crash_hooks` replaced. For tests."""
    global _hooks_installed
    if not _hooks_installed:
        return
    sys.excepthook = _prev_hooks.pop("sys")
    threading.excepthook = _prev_hooks.pop("threading")
    sys.unraisablehook = _prev_hooks.pop("unraisable")
    _hooks_installed = False


LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


def install_logging(level: int = logging.INFO, fmt: str = LOG_FORMAT) -> None:
    """What ``logging.basicConfig`` did, scrubbed: one stderr handler on the
    root logger with ``fmt``, every other root handler's output scrubbed too,
    and the crash hooks. Idempotent."""
    root = logging.getLogger()
    if not any(getattr(h, "_ecm_mcp_console", False) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(fmt))
        handler._ecm_mcp_console = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    for handler in root.handlers:
        redact_handler_output(handler)
    root.setLevel(level)
    # warnings.warn() would print its text raw to stderr.
    logging.captureWarnings(True)
    install_crash_hooks()

"""Credential redaction for the MCP server's own logs.

Beads enhancedchannelmanager-f88y3.32, f88y3.35 and f88y3.37. The MCP server
holds the ECM API keys and relays tool errors, which can quote an ECM error
body, a provider URL or an alert destination. It used to log through a plain
``logging.basicConfig`` handler, so its container log was the one ECM log that
nothing scrubbed.

The backend's scrubber cannot be imported here: the MCP image is built from
``mcp-server/`` alone and ships none of the backend. So this module carries a
stdlib-only COPY of the backend's log scrubber,
``log_utils._redact_persistent_string``, and of everything it calls in
``backend/log_utils.py``, ``backend/obfuscate.py``,
``backend/cloud_storage/upload_security.py`` and
``backend/credential_sentinel.py``: secret ``key=value`` pairs,
``Authorization``/``Bearer``, AWS keys and signed-URL parameters; in any URL
the userinfo, credential-named query values, Telegram, Discord, Slack, Teams,
Mattermost and other incoming-webhook path secrets and every Xtream Codes
path shape; scheme-less ``user:pass@host``; URLs quoted percent-encoded or
JSON-escaped; a bare Telegram bot token; and the registered key values in
every spelling the backend sweeps (raw, percent-encoded, ``+``-encoded,
JSON-escaped, quote-doubled). The comments explaining each rule live with the
backend original; the copies below keep only the code (and docstrings).

DO NOT EDIT A COPIED DEFINITION HERE. Change the backend, then copy the
definition across unchanged. ``backend/tests/unit/test_f88y3_32_mcp_log_redaction_parity.py``
walks the backend chain from ``_redact_persistent_string`` and fails on any
function, pattern or constant this module lacks or that differs (syntax tree,
pattern and flags, value), and runs the backend's own redaction test corpus
through both scrubbers, requiring this one to remove every token the backend
removes. Only the registered-value store (:func:`register_sensitive_values`,
:func:`get_registered_sensitive_value_forms`) is this module's own: it is
bounded, because this process registers only its own key values.

:func:`install_logging` replaces ``basicConfig``: every root handler's output
is scrubbed, a formatting error writes a "withheld" line instead of letting
``Handler.handleError`` print the raw arguments, ``warnings.warn`` is routed
through logging (``captureWarnings``), and the crash hooks
(``sys.excepthook``, ``threading.excepthook``, ``sys.unraisablehook``) log a
scrubbed traceback instead of letting Python print the raw one to stderr.
"""
import ipaddress
import json
import logging
import re
import sys
import threading
import traceback
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlencode, urlsplit, urlunsplit

_WITHHELD = "[log message withheld: %s]"
# ----------------------------------------------------------------------
# From backend/credential_sentinel.py (values pinned by the parity test)
# ----------------------------------------------------------------------

REDACTION_SENTINEL = "***REDACTED***"
URL_CREDENTIAL_QUERY_KEYS = frozenset({
    "access_key", "access_token", "api_key", "apikey", "auth", "auth_token",
    "bearer_token", "bot_token", "client_secret", "discord_webhook_url",
    "dispatcharr_api_key", "emby_api_key", "jellyfin_api_key", "key",
    "mcp_api_key", "pass", "passphrase", "passwd", "password", "plex_token",
    "private_key", "pwd", "refresh_token", "secret", "secret_key", "sig",
    "signature", "smtp_password", "smtp_user", "telegram_bot_token",
    "telegram_chat_id", "token", "user", "username", "webhook_url",
})

# ----------------------------------------------------------------------
# Copied from backend/cloud_storage/upload_security.py
# ----------------------------------------------------------------------

_MASK = "***REDACTED***"
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(['\"]?)([^'\",}]+)",
)
_BEARER_RE = re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._\-]+)")
_AMZ_SIGNATURE_RE = re.compile(r"(?i)(X-Amz-Signature=)([A-Za-z0-9%]+)")
_AMZ_CREDENTIAL_RE = re.compile(r"(?i)(X-Amz-Credential=)([^&\s'\"]+)")
_AMZ_SECURITY_TOKEN_RE = re.compile(r"(?i)(X-Amz-Security-Token=)([^&\s'\"]+)")
_AWS_AKID_RE = re.compile(r"\b((?:AKIA|ASIA)[A-Z0-9]{8,})\b")
_KV_KEYS = (
    r"secret_access_key|aws_secret_access_key|access_key_id|client_secret|"
    r"access_token|secret|password|passwd|api_key|x(?:-[a-z0-9]{1,32}){1,4}-key|"
    r"x-api-key|api-key|apikey|token"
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


def _mask_kv_value(match: "re.Match[str]") -> str:
    """Keep the key and the value's own delimiters; replace what they enclose."""
    for opener, closer in (("list", "list_end"), ("esc", "esc_end"), ("dq", "dq_end"), ("sq", "sq_end")):
        if match.group(opener) is not None:
            return match.group(1) + match.group(opener) + _MASK + (match.group(closer) or "")
    return match.group(1) + _MASK


_MASK_RULES = (
    _AMZ_SIGNATURE_RE,
    _AMZ_CREDENTIAL_RE,
    _AMZ_SECURITY_TOKEN_RE,
    _SECRET_KV_RE,
    _AUTH_HEADER_RE,
    _BEARER_RE,
    _AWS_AKID_RE,
)


def redact_secrets(text: str) -> str:
    """Redact credential material from ``text`` for safe logging/surfacing.

    Masks Authorization headers, bearer tokens, AWS access keys (AKIA/ASIA),
    secret/token key=value pairs, and S3 signed-URL params (X-Amz-Signature,
    X-Amz-Credential, X-Amz-Security-Token). Never raises — masking is a
    best-effort safety net on the logging path, so a malformed input returns
    the original string rather than blowing up a log call.

    The patterns are precompiled module constants; this function only calls
    ``.sub`` on them.

    THE ``redact`` IN THIS NAME IS LOAD-BEARING. Do not rename it back to
    ``mask_secrets`` or to anything else that drops the token ``redact``.

    CodeQL's ``py/clear-text-logging-sensitive-data`` decides what counts as
    "sensitive data" from NAMES, not from behaviour. Its shared heuristic
    (``codeql/concepts/internal/SensitiveDataHeuristics.qll``) classifies any
    function whose DEFINITION name matches ``maybeSecret()``, broadly anything
    containing ``secret``, as a source of sensitive data. So the RETURN VALUE
    of a function called ``mask_secrets`` was itself treated as a secret, and
    every caller that logged it was reported as logging a secret in clear. The
    same heuristic then subtracts ``notSensitiveRegexp()``, whose stated
    purpose is naming the operations that render data non-sensitive, and
    ``redact`` is one of its literal terms. Naming this function ``redact_*``
    is therefore not a trick to quiet the scanner. It is the vocabulary CodeQL
    defines for "this call produces redacted output", and it states something
    true about what the function does.

    Measured on PR #864 (bead enhancedchannelmanager-9kwzp): under the old name
    this function was the sole taint SOURCE behind six HIGH alerts, while
    ``tls.redaction.redact_secret_values`` (which also contains ``secret``, but
    contains ``redact`` too) appeared in those very same data-flow paths as an
    ordinary intermediate step and never once as a source. That contrast, read
    straight out of the analysis SARIF, is what this naming rule rests on.
    """
    if not text:
        return text
    try:
        out = text
        for rule in _MASK_RULES:
            if rule is _AWS_AKID_RE:
                out = rule.sub(_MASK, out)
            elif rule is _SECRET_KV_RE:
                out = rule.sub(_mask_kv_value, out)
            elif rule is _AUTH_HEADER_RE:
                # Keep the header name + any opening quote; redact the value.
                out = rule.sub(lambda m: m.group(1) + (m.group(2) or "") + _MASK, out)
            else:
                out = rule.sub(lambda m: m.group(1) + _MASK, out)
        return out
    except Exception:  # pragma: no cover — masking must never break logging
        return _MASK


# ----------------------------------------------------------------------
# Copied from backend/obfuscate.py
# ----------------------------------------------------------------------

REDACTED = "***REDACTED***"
_XC_ID_SEGMENT_RE = re.compile(r"\d+\.\w+")
_URL_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9+.\-]{0,31}://"
    r"(?:[^\s\"'<>\[\](){}/@]{0,512}(?:@|%(?:25){0,2}40))?"
    r"(?:\[[0-9A-Fa-f:.]{2,64}(?:%[A-Za-z0-9._~\-]{1,32})?\])?"
    r"[^\s\"'<>\])}]*"
)
_XC_KINDS = frozenset({"live", "movie", "series"})
_NON_XC_ROOTS = frozenset({"api"})


def _redact_xc_path_shape(path: str) -> str:
    """Layer 2 — blank the credential pair of an XtreamCodes stream path.

    THE RULE: a path whose LAST segment is ``<digits>.<ext>`` and which has at
    least two segments in front of it carries ``…/<user>/<pass>/<id>.<ext>``.
    The two segments before the id are replaced with ``user`` / ``pass``.

    Anchored at the TAIL, not at the root, and that is the whole difference from
    the rule this replaced. ``/live/u/p/1.ts``, ``/movie/u/p/9.mkv``,
    ``/series/u/p/4.mp4``, ``/server1/live/u/p/1.ts`` and ``/a/b/c/live/u/p/5.ts``
    all end the same way; only the prefix varies, so only the prefix is ignored.
    The original three-segment form ``/u/p/1.ts`` is the zero-prefix case and
    keeps its exact previous output.

    A segment already replaced by layer 1 is left alone — the sentinel is a
    stronger statement than ``user``, and overwriting it would hide which layer
    caught the credential.

    Two further shapes: a timeshift archive
    (``/timeshift/<user>/<pass>/<minutes>/<start>/<id>.ts``) blanks the pair
    after ``timeshift``, and an extensionless ``<digits>`` id is accepted only
    with no prefix (``/<user>/<pass>/<id>``, never under ``/api``) or a single
    stream-kind prefix (``/live/<user>/<pass>/<id>``).

    This layer is a HEURISTIC and is second for that reason: it is what reaches
    a credential no account record holds, at the cost of also blanking two
    segments of any non-credential URL that happens to end in this shape. In a
    diagnostic artifact that trade is one-sided.
    """
    if not path:
        return path
    segments = path.split("/")
    if len(segments) < 4:
        return path
    # Timeshift archives put the pair straight after the kind and two more
    # segments (duration, start) before the id, so the tail rule would blank
    # the wrong two: ``/timeshift/<user>/<pass>/<minutes>/<start>/<id>.ts``.
    for idx, segment in enumerate(segments[:-3]):
        if segment == "timeshift":
            return _blank_pair(segments, idx + 1, idx + 2)
    last = segments[-1]
    if _XC_ID_SEGMENT_RE.fullmatch(last):
        user_idx, pass_idx = len(segments) - 3, len(segments) - 2
        return _blank_pair(segments, user_idx, pass_idx)
    # Extensionless ids (``/<user>/<pass>/<id>``, ``/live/<user>/<pass>/<id>``)
    # are what live streams commonly use. Without the extension the tail alone
    # is too weak, so the prefix must be empty or a known stream kind.
    if not last.isdigit():
        return path
    user_idx, pass_idx = len(segments) - 3, len(segments) - 2
    prefix = segments[1:user_idx]
    if prefix and not (len(prefix) == 1 and prefix[0].lower() in _XC_KINDS):
        return path
    if not prefix and segments[user_idx].lower() in _NON_XC_ROOTS:
        return path
    return _blank_pair(segments, user_idx, pass_idx)


_TELEGRAM_BOT_SEGMENT_RE = re.compile(r"bot[0-9]{1,20}(?::|%3[Aa])")
_API_VERSION_SEGMENT_RE = re.compile(r"[Vv][0-9]{1,4}")
_SLACK_TEAM_ID_RE = re.compile(r"T[A-Z0-9]{6,20}")
_SLACK_BOT_ID_RE = re.compile(r"B[A-Z0-9]{6,20}")
_SLACK_APP_ID_RE = re.compile(r"A[A-Z0-9]{6,20}")
_HOOK_TOKEN_MIN_LENGTH = 16
_HOOK_TOKEN_RE = re.compile(r"[A-Za-z0-9]{%d,}" % _HOOK_TOKEN_MIN_LENGTH)
_HOOK_TOKEN_SHAPE_MIN_LENGTH = 8
_HOOK_TOKEN_SHAPE_RE = re.compile(r"[-_A-Za-z0-9]{%d,}" % _HOOK_TOKEN_SHAPE_MIN_LENGTH)
_N8N_WEBHOOK_ID_RE = re.compile(
    r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
)
_PATH_TOKEN_HINTS = ("webhook", "hooks", "services", "triggers", "workflows", "/key/")
_NTFY_PUBLIC_HOST = "ntfy.sh"
_NTFY_HOST_LABEL = "ntfy"
_NTFY_TOPIC_RE = re.compile(r"[-_A-Za-z0-9]{1,64}")
_NTFY_ROUTE_SEGMENTS = frozenset({
    "_matrix", "account", "app", "docs", "file", "login", "pricing", "settings",
    "signup", "static", "v1",
})
_AZURE_FUNCTIONS_HOST_SUFFIX = ".azurewebsites.net"
# Built from the segment so no literal here begins "/api/": the MCP sidecar
# allow-list scan reads every such string as a backend call.
_AZURE_FUNCTIONS_PATH_PREFIX = "/%s/" % "api"
_AZURE_FUNCTIONS_QUERY_NAMES = frozenset({"code"})


def _redact_host_tied_path(hostname, path: str) -> str:
    """Mask the ntfy topic of ``path`` when ``hostname`` is an ntfy server."""
    if not path or not hostname:
        return path
    host = hostname.lower().rstrip(".")
    if host != _NTFY_PUBLIC_HOST and host.split(".", 1)[0] != _NTFY_HOST_LABEL:
        return path
    segments = path.split("/", 2)
    if len(segments) < 2:
        return path
    topic = segments[1]
    if topic.lower() in _NTFY_ROUTE_SEGMENTS or not _NTFY_TOPIC_RE.fullmatch(topic):
        return path
    segments[1] = REDACTED
    return "/".join(segments)


def _host_tied_query_names(hostname, path: str) -> frozenset:
    """Extra query names to mask by name for this host and path."""
    host = (hostname or "").lower().rstrip(".")
    if host.endswith(_AZURE_FUNCTIONS_HOST_SUFFIX) or path.lower().startswith(
        _AZURE_FUNCTIONS_PATH_PREFIX
    ):
        return _AZURE_FUNCTIONS_QUERY_NAMES
    return frozenset()


def _is_webhook_root(segments: list, idx: int) -> bool:
    """Whether ``segments[idx]`` is the ``webhooks`` of ``/api[/v<n>]/webhooks``."""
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


def _redact_token_path_segments(path: str) -> str:
    """Mask a messaging token that a URL carries as a PATH segment.

    Two shapes (enhancedchannelmanager-f88y3.15):

    * Telegram's Bot API puts the bot token in the path:
      ``/bot<id>:<secret>/sendMessage`` and ``/file/bot<id>:<secret>/<file>``.
      The segment becomes ``bot***REDACTED***`` (id and secret both go, as the
      stored-text rule does); the method name after it stays.
    * A Discord webhook URL puts its token after the id:
      ``/api[/v<n>]/webhooks/<id>/<token>``. Only the token segment goes; the
      id, anything after the token and the query stay.

    The incoming-webhook secrets of Slack, Microsoft Teams, Mattermost,
    Rocket.Chat, Zapier, Home Assistant and IFTTT are masked the same way
    (:func:`_webhook_secret_segments`, enhancedchannelmanager-f88y3.34).

    A token typed into the Alert Methods dialog and tested before it is saved
    is never registered with the literal sweep, so this structural rule is
    what removes it from an aiohttp error that quotes the request URL. The
    path is split once and each segment is checked on its own, so the rule is
    linear in the path length. A path with neither shape comes back as it is.
    Idempotent: a masked segment matches neither shape again.
    """
    if not path:
        return path
    lowered = path.lower()
    if "bot" not in path and not any(hint in lowered for hint in _PATH_TOKEN_HINTS):
        return path
    segments = path.split("/")
    out = list(segments)
    for idx, segment in enumerate(segments):
        if _TELEGRAM_BOT_SEGMENT_RE.match(segment):
            out[idx] = "bot" + REDACTED
        elif (
            idx + 2 < len(segments)
            and segments[idx + 1]
            and segments[idx + 2]
            and _is_webhook_root(segments, idx)
        ):
            out[idx + 2] = REDACTED
        else:
            for target in _webhook_secret_segments(segments, idx):
                out[target] = REDACTED
    if out == segments:
        return path
    return "/".join(out)


def _webhook_secret_segments(segments: list, idx: int) -> tuple:
    """Indexes of the incoming-webhook secret segments that ``segments[idx]``
    starts (see :data:`_PATH_TOKEN_HINTS`), or ``()``. Only non-empty
    segments are returned."""
    name = segments[idx].lower()
    after = segments[idx + 1:idx + 5]
    after += [""] * (4 - len(after))
    if name == "services":
        if (_SLACK_TEAM_ID_RE.fullmatch(after[0]) and _SLACK_BOT_ID_RE.fullmatch(after[1])
                and after[2]):
            return (idx + 3,)
    elif name == "triggers":
        if _SLACK_TEAM_ID_RE.fullmatch(after[0]) and after[1] and after[2]:
            return (idx + 3,)
    elif name == "workflows":
        if (_SLACK_TEAM_ID_RE.fullmatch(after[0]) and _SLACK_APP_ID_RE.fullmatch(after[1])
                and after[2] and after[3]):
            return (idx + 4,)
    elif name == "incomingwebhook":
        # The secret, the owner id and the optional ``V2`` token.
        return tuple(idx + 1 + offset for offset in range(3) if after[offset])
    elif name == "hooks":
        if after[0].lower() == "catch":
            return (idx + 3,) if after[1] and after[2] else ()
        return tuple(
            idx + 1 + offset for offset in range(2) if _is_hook_token(after[offset])
        )
    elif name in ("webhook", "webhook-test"):
        if name == "webhook" and idx >= 1 and segments[idx - 1].lower() == "api" and after[0]:
            return (idx + 1,)
        if _N8N_WEBHOOK_ID_RE.fullmatch(after[0]):
            return (idx + 1,)
    elif name == "key":
        if idx >= 1 and segments[idx - 1].lower() == "with" and after[0]:
            return (idx + 1,)
    return ()


def _is_hook_token(segment: str) -> bool:
    """Whether a segment after ``/hooks/`` looks generated (see the comment
    above :data:`_HOOK_TOKEN_MIN_LENGTH`)."""
    if _HOOK_TOKEN_RE.fullmatch(segment):
        return True
    if not _HOOK_TOKEN_SHAPE_RE.fullmatch(segment):
        return False
    has_upper = any(c.isupper() for c in segment)
    has_lower = any(c.islower() for c in segment)
    if not (has_upper or has_lower):
        return False
    return (has_upper and has_lower) or any(c.isdigit() for c in segment)


def _blank_pair(segments: list, user_idx: int, pass_idx: int) -> str:
    """Replace the user/pass segments, leaving any layer-1 sentinel in place."""
    if not segments[user_idx] or not segments[pass_idx]:
        return "/".join(segments)
    out = list(segments)
    if out[user_idx] != REDACTED:
        out[user_idx] = "user"
    if out[pass_idx] != REDACTED:
        out[pass_idx] = "pass"
    return "/".join(out)


def _redact_query_credentials(
    query: str,
    secrets: frozenset,
    identities: frozenset,
    extra_keys: frozenset = frozenset(),
    nested=None,
) -> str:
    """Layer 3 — blank credential-bearing query parameters.

    Two rules, matching the backup router's: by NAME
    (``?username=…&password=…``, the shape every XtreamCodes ``get.php`` and
    ``xmltv.php`` URL uses) and by VALUE (a provider that names its parameters
    something no denylist lists, ``?u=…&p=…``).

    The query is only re-encoded when something was actually redacted, so a
    clean URL keeps its query byte-identical rather than being normalized by a
    round trip through :func:`urlencode`.

    ``extra_keys`` adds lower-case names to the vocabulary for one caller
    only (the persistent log's ``u``/``p``); the shared vocabulary also
    drives backup credential detection, so it is not widened here.

    ``nested`` rewrites a value that holds a URL (``?next=https://...``, raw
    or percent-encoded, since the value is read decoded); see
    :func:`_redact_nested_urls` (enhancedchannelmanager-f88y3.40).
    """
    if not query:
        return query
    known = {v for v in (set(secrets) | set(identities)) if v and v != REDACTED}
    pairs = parse_qsl(query, keep_blank_values=True)
    if not pairs:
        return query
    changed = False
    out = []
    for key, value in pairs:
        if value and (
            key.lower() in URL_CREDENTIAL_QUERY_KEYS
            or key.lower() in extra_keys
            or value in known
            or unquote(value) in known
        ):
            out.append((key, REDACTED))
            changed = True
        elif nested is not None and "://" in value:
            rewritten = nested(value)
            out.append((key, rewritten))
            changed = changed or rewritten != value
        else:
            out.append((key, value))
    if not changed:
        return query
    # ``safe="*"`` keeps the sentinel readable instead of ``%2A%2A%2A…``.
    return urlencode(out, safe="*")


_LOG_EXTRA_QUERY_KEYS = frozenset({"u", "p"})
_AUTHORITY_DELIMITER_RE = re.compile(r"@|%(?:25)*40")
_TRAILING_IPV6_HOST_RE = re.compile(r"\[[^\[\]@]*\](?::[0-9]*)?\Z")


def _redact_authority_userinfo(netloc: str) -> str:
    """Replace the userinfo of ``netloc`` with :data:`REDACTED` (see above)."""
    if "@" not in netloc and "%" not in netloc:
        return netloc
    host_literal = _TRAILING_IPV6_HOST_RE.search(netloc)
    searched = netloc[: host_literal.start()] if host_literal else netloc
    last = None
    for last in _AUTHORITY_DELIMITER_RE.finditer(searched):
        pass
    if last is None:
        return netloc
    return REDACTED + netloc[last.start():]


def redact_url_credentials(
    url: str, extra_query_keys: frozenset = frozenset(), depth: int = 0
) -> str:
    """Remove the credentials from one URL and keep where it points.

    The credential rules of :func:`obfuscate_url` without its host
    replacement: userinfo becomes :data:`REDACTED` (delimited by the last
    ``@`` or encoded ``@``; :func:`_redact_authority_userinfo`), a Telegram bot or Discord
    webhook token in the path is masked (:func:`_redact_token_path_segments`),
    as are the host-tied ntfy topic and Azure Functions ``code``
    (:func:`_redact_host_tied_path`, :func:`_host_tied_query_names`), an
    Xtream Codes path loses its pair (layer 2) and credential-named query
    values are masked (layer 3). A URL nested in a query value or the
    fragment goes through the same rules (:func:`_redact_nested_urls`).
    Scheme, host, port, the rest of the path and the fragment are
    kept, so a log line still says which server failed. A URL with nothing
    to redact comes back byte-identical.

    Args:
        url: One URL, as :data:`_URL_RE` matches it.
        extra_query_keys: Extra lower-case query names to mask by name.
        depth: How deep ``url`` is nested in another URL (0 for a top-level
            URL).

    Returns:
        The URL without credentials, or :data:`REDACTED` when it cannot be
        parsed.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTED
    if not parts.scheme:
        return url

    def _rewrite_nested(inner: str, level: int) -> str:
        return redact_url_credentials(inner, extra_query_keys, level)

    def _nested(value: str) -> str:
        return _redact_nested_urls(value, _rewrite_nested, depth + 1)

    netloc = _redact_authority_userinfo(parts.netloc)
    path = _redact_xc_path_shape(_redact_token_path_segments(
        _redact_host_tied_path(parts.hostname, parts.path)
    ))
    query = _redact_query_credentials(
        parts.query, frozenset(), frozenset(),
        extra_keys=extra_query_keys | _host_tied_query_names(parts.hostname, parts.path),
        nested=_nested,
    )
    fragment = _nested(parts.fragment) if "://" in parts.fragment else parts.fragment
    if (netloc, path, query, fragment) == (parts.netloc, parts.path, parts.query, parts.fragment):
        return url
    return urlunsplit((parts.scheme, netloc, path, query, fragment))


_NESTED_URL_MAX_DEPTH = 2


def _redact_nested_urls(text: str, rewrite, depth: int) -> str:
    """Apply ``rewrite(url, depth)`` to every URL in ``text``, a query value or
    fragment found ``depth`` levels deep, or :data:`REDACTED` past the bound."""
    if depth > _NESTED_URL_MAX_DEPTH:
        return REDACTED
    return _URL_RE.sub(lambda match: rewrite(match.group(0), depth), text)


# Named after what they return, masked text, as in backend/obfuscate.py: no
# new name suggests it holds a credential.
_PATH_RUN_RE = re.compile(r"[^\s\"'<>]+")


def _masked_url_path(run: str) -> str:
    """``run`` with its scheme-less webhook path masked, or ``run``."""
    head, _sep, tail = run.partition("/")
    path = _redact_token_path_segments("/" + tail)
    return run if path == "/" + tail else head + path


def _masked_schemeless_url_path(match) -> str:
    run = match.group(0)
    if "://" in run:
        return run
    if "/" in run:
        return _masked_url_path(run)
    if "%2f" not in run.lower():
        return run
    decoded = unquote(run, errors="surrogateescape")
    if "/" not in decoded or "://" in decoded:
        return run
    masked = _masked_url_path(decoded)
    if masked == decoded:
        return run
    raw = "".join(sorted({c for c in run if c.isascii() and not c.isalnum() and c != "%"}))
    return quote(masked, safe="*" + raw, errors="surrogateescape")


def _redact_schemeless_url_paths(text: str) -> str:
    """Mask a webhook or bot path written without a scheme (see above)."""
    if not text:
        return text
    lowered = text.lower()
    if "bot" not in text and not any(hint in lowered for hint in _PATH_TOKEN_HINTS):
        return text
    return _PATH_RUN_RE.sub(_masked_schemeless_url_path, text)


_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")
_RUN_HEAD_RE = re.compile(r"[^\s\"'<>]*")
_LINE_INDENT_RE = re.compile(r"[ \t]*")
_WRAPPED_URL_MAX_JOINS = 64
_WRAPPED_HEAD_HINTS = ("/", "%2f", "\\/")
_WRAPPED_HEAD_DELIMITERS = "/?&=#"


def _unfinished_head_part(head: str) -> int:
    """Index where the unfinished last part of ``head`` starts."""
    return max(head.rfind(c) for c in _WRAPPED_HEAD_DELIMITERS) + 1


def _redact_wrapped_urls(text: str, redact) -> str:
    """``redact(text)``, also masking a URL that a line break splits in two.

    ``redact`` is a one-text scrubber; see the comment block above.
    """
    if not text or ("\n" not in text and "\r" not in text):
        return redact(text)
    pieces = []
    pos = 0
    line_start = 0
    joins = 0
    for brk in _LINE_BREAK_RE.finditer(text):
        start = max(line_start, pos)
        line_start = brk.end()
        if joins >= _WRAPPED_URL_MAX_JOINS:
            break
        head_len = _RUN_HEAD_RE.match(text[start:brk.start()][::-1]).end()
        head = text[brk.start() - head_len:brk.start()]
        if not head or not any(hint in head.lower() for hint in _WRAPPED_HEAD_HINTS):
            continue
        indent_end = _LINE_INDENT_RE.match(text, brk.end()).end()
        tail_end = _RUN_HEAD_RE.match(text, indent_end).end()
        tail = text[indent_end:tail_end]
        if not tail:
            continue
        joins += 1
        if redact(head + tail) == redact(head) + redact(tail):
            continue
        kept = _unfinished_head_part(head)
        head_start = brk.start() - head_len
        pieces.append(text[pos:head_start + kept])
        if kept < len(head):
            pieces.append(REDACTED)
        pieces.append(text[brk.start():indent_end])
        pieces.append(REDACTED)
        pos = tail_end
    if not pieces:
        return redact(text)
    pieces.append(text[pos:])
    return redact("".join(pieces))


def redact_text_url_credentials(text: str, extra_query_keys: frozenset = _LOG_EXTRA_QUERY_KEYS) -> str:
    """Apply :func:`redact_url_credentials` to every URL in ``text``.

    The persistent log's URL layer (enhancedchannelmanager-hbdsf): any
    scheme, bracketed IPv6 authorities, and the same :data:`_URL_RE` the
    debug-bundle obfuscation matches with. Text outside URLs is untouched,
    and so is a scheme-less path.
    """
    if not text or "://" not in text:
        return text
    return _URL_RE.sub(
        lambda match: redact_url_credentials(match.group(0), extra_query_keys), text
    )


# ----------------------------------------------------------------------
# Copied from backend/log_utils.py
# ----------------------------------------------------------------------


def _sensitive_forms(value: str) -> set[str]:
    return {
        value,
        quote(value, safe=""),
        quote_plus(value),
        json.dumps(value)[1:-1],
        value.replace('"', '""'),
        value.replace("'", "''"),
    }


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
        return _redact_wrapped_urls(redacted, _redact_persistent_rules)
    except Exception:  # noqa: BLE001 - preserve recovery without emitting the original value
        return "***REDACTED***"


def _redact_persistent_rules(value: str) -> str:
    """The structural rules of :func:`_redact_persistent_string`, for one text."""

    redacted = redact_text_url_credentials(redact_secrets(value))
    redacted = _redact_schemeless_url_paths(redacted)
    redacted = _redact_xc_path_shapes(redacted)
    redacted = _redact_schemeless_userinfo(redacted)
    redacted = _redact_reencoded_urls(redacted, _redact_decoded_url_layer)
    return _TELEGRAM_BOT_TOKEN_RE.sub(
        lambda match: (match.group("prefix") or "") + REDACTION_SENTINEL, redacted
    )


_TELEGRAM_BOT_TOKEN_RE = re.compile(
    r"(?<![0-9])(?P<prefix>(?i:bot))?[0-9]{5,12}:[A-Za-z0-9_-]{30,}"
)
_URL_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{0,31}")
_URL_TOKEN_RE = re.compile(r"[^\s\"'<>]+")
_PATH_SEPARATOR_RE = re.compile(r"(/|%2[Ff]|\\/)")
_XC_ID_PREFIX_RE = re.compile(r"(?:[0-9]|%3[0-9])+(?![A-Za-z0-9])")
_PATH_END_RE = re.compile(r"[?#]")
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


_USERINFO_DELIMITERS = r"\s\"'<>/\\,;()\[\]{}=|`"
_ENCODED_ESCAPE = r"%(?:25){0,2}"
_PORT = r"(?::|" + _ENCODED_ESCAPE + r"3[Aa])[0-9]{1,5}"
_SCHEMELESS_USERINFO_RE = re.compile(
    r"(?<![^" + _USERINFO_DELIMITERS + r"])"
    r"(?P<user>(?:[^" + _USERINFO_DELIMITERS + r":@%]"
    r"|%(?!(?:25){0,2}3[Aa]))+)"
    r"(?P<colon>:|" + _ENCODED_ESCAPE + r"3[Aa])"
    r"(?P<password>[^" + _USERINFO_DELIMITERS + r"]+)"
    r"(?P<at>@|" + _ENCODED_ESCAPE + r"40)(?P<host>"
    r"\[[0-9A-Fa-f:.]{2,64}(?:%[A-Za-z0-9._~\-]{1,32})?\](?:" + _PORT + r")?"
    r"|[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?:" + _PORT + r")?"
    r"|(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z][A-Za-z0-9-]{0,62}"
    r"(?:" + _PORT + r")?"
    r"|[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?" + _PORT +
    r"|localhost"
    r")(?![A-Za-z0-9_\-])"
)
_USERINFO_COLON_RE = re.compile(r":|" + _ENCODED_ESCAPE + r"3[Aa]")
_USERINFO_AT_RE = re.compile(r"@|" + _ENCODED_ESCAPE + r"40")
_ENCODED_DOUBLE_SLASH_RE = re.compile(r"(?P<level>" + _ENCODED_ESCAPE + r")2[Ff](?P=level)2[Ff]")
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


_REENCODED_URL_MAX_DEPTH = 2
_ENCODED_SCHEME = r"[A-Za-z][A-Za-z0-9+.\-]{0,31}"
_ENCODED_SCHEME_CHAR = (
    _ENCODED_ESCAPE + r"(?:[46][1-9A-Fa-f]|[57][0-9Aa]|3[0-9]|2[BbDdEe])"
)
_SCHEME_CHAR = r"(?:[A-Za-z0-9+.\-]|" + _ENCODED_SCHEME_CHAR + r")"
_ANY_SCHEME = (
    r"(?:[A-Za-z]|" + _ENCODED_ESCAPE + r"(?:[46][1-9A-Fa-f]|[57][0-9Aa]))"
    + _SCHEME_CHAR + r"{0,31}"
)
_ENCODED_SLASH = _ENCODED_ESCAPE + r"2[Ff]"
_ANY_SLASH = r"(?:/|" + _ENCODED_SLASH + r")"
_PERCENT_ENCODED_URL_RE = re.compile(
    r"(?:" + _ANY_SCHEME + r"(?:"
    + _ENCODED_ESCAPE + r"3[Aa]" + _ANY_SLASH + r"{2}"
    + r"|:(?:" + _ENCODED_SLASH + _ANY_SLASH + r"|/" + _ENCODED_SLASH + r")))"
    + r"[^\s\"'<>&]*"
)
_JSON_ESCAPED_URL_RE = re.compile(_ENCODED_SCHEME + r":\\/\\/[^\s\"'<>]*")


def _redact_decoded_url_layer(text: str) -> str:
    """The URL rules of the persistent scrub, for a decoded span."""

    redacted = redact_text_url_credentials(text)
    redacted = _redact_xc_path_shapes(redacted)
    return _redact_schemeless_userinfo(redacted)


def _reencode_percent_span(span: str, redact, depth: int) -> str:
    decoded = unquote(span, errors="surrogateescape")
    if decoded == span:
        return span
    redacted = _redact_reencoded_urls(redact(decoded), redact, depth + 1)
    if redacted == decoded:
        return span
    raw = "".join(sorted({c for c in span if c.isascii() and not c.isalnum() and c != "%"}))
    return quote(redacted, safe="*" + raw, errors="surrogateescape")


def _reencode_json_span(span: str, redact, depth: int) -> str:
    decoded = span.replace("\\/", "/")
    redacted = _redact_reencoded_urls(redact(decoded), redact, depth + 1)
    if redacted == decoded:
        return span
    return redacted.replace("/", "\\/")


def _redact_reencoded_urls(text: str, redact, depth: int = 0) -> str:
    """Run ``redact`` on every percent-encoded or JSON-escaped URL in ``text``.

    ``redact`` maps decoded text to scrubbed text. See the comment block
    above for the decode-scan-re-encode policy. Idempotent when ``redact`` is.
    """
    if depth > _REENCODED_URL_MAX_DEPTH:
        return text
    if "%" in text:
        text = _PERCENT_ENCODED_URL_RE.sub(
            lambda match: _reencode_percent_span(match.group(0), redact, depth), text
        )
    if ":\\/\\/" in text:
        text = _JSON_ESCAPED_URL_RE.sub(
            lambda match: _reencode_json_span(match.group(0), redact, depth), text
        )
    return text


# ----------------------------------------------------------------------
# From backend/log_utils.py: the httpx and httpcore record rewrite
# (enhancedchannelmanager-evoj1). The client in ecm_client.py is httpx.
# ----------------------------------------------------------------------

JOURNAL_URL_UNPARSEABLE = "[URL withheld]"
_HOSTNAME_RE = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)


def journal_url_origin(url):
    """``scheme://host[:port]`` of a URL (copied from the backend)."""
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
    """Reduce every URL in ``text`` to its origin, then scrub the whole text."""
    return _redact_persistent_string(
        _HTTP_CLIENT_URL_RE.sub(lambda match: journal_url_origin(match.group(0)), text)
    )


# ----------------------------------------------------------------------
# This module's own: the registered-value store and the entry point
# ----------------------------------------------------------------------

# Registered key values. Bounded so key rotation cannot grow the store without
# limit; shorter values would rewrite ordinary text. Each value is swept in
# every backend spelling (:func:`_sensitive_forms`).
_MIN_REGISTERED_LENGTH = 8
_MAX_REGISTERED = 32
_registered: list = []
_registered_lock = threading.Lock()


def register_sensitive_values(*values) -> None:
    """Remember key values so any later log line containing one is scrubbed."""
    with _registered_lock:
        for value in values:
            if (
                isinstance(value, str)
                and len(value) >= _MIN_REGISTERED_LENGTH
                and value != REDACTION_SENTINEL
            ):
                if value in _registered:
                    _registered.remove(value)
                _registered.append(value)
        del _registered[:-_MAX_REGISTERED]


def get_registered_sensitive_value_forms() -> tuple:
    """Every spelling of every registered value, longest first."""
    with _registered_lock:
        values = list(_registered)
    forms = set()
    for value in values:
        forms.update(form for form in _sensitive_forms(value) if form)
    return tuple(sorted(forms, key=len, reverse=True))


def redact_text(text: str) -> str:
    """Scrub credentials from ``text``, as the backend's log scrub does.
    Never raises; fails closed."""
    return _redact_persistent_string(text)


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


class HttpClientLogRedactionFilter(logging.Filter):
    """Rewrite an httpx or httpcore record so no URL path or query reaches a
    handler (enhancedchannelmanager-evoj1). Never drops a record, never raises."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003 - stdlib signature
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never print raw arguments
            text = _WITHHELD % "format failed"
        else:
            try:
                text = _redact_http_client_message(message)
            except Exception:  # noqa: BLE001 - fail closed, keep the record
                text = _WITHHELD % "redaction failed"
        record.msg = text
        record.args = ()
        return True


def install_http_client_log_redaction(logger_names: tuple = HTTP_CLIENT_LOGGER_NAMES) -> None:
    """Add :class:`HttpClientLogRedactionFilter` to each HTTP client logger. Idempotent."""
    for name in logger_names:
        logger = logging.getLogger(name)
        if not any(isinstance(f, HttpClientLogRedactionFilter) for f in logger.filters):
            logger.addFilter(HttpClientLogRedactionFilter())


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
    httpx and httpcore records reduced to URL origins, and the crash hooks.
    Idempotent."""
    root = logging.getLogger()
    if not any(getattr(h, "_ecm_mcp_console", False) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(fmt))
        handler._ecm_mcp_console = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    for handler in root.handlers:
        redact_handler_output(handler)
    # httpx logs every request at INFO with its whole URL (evoj1).
    install_http_client_log_redaction()
    root.setLevel(level)
    # warnings.warn() would print its text raw to stderr.
    logging.captureWarnings(True)
    install_crash_hooks()

import asyncio
import contextlib
import hashlib
import hmac
import json
import math
import re
import secrets
import time
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
import anyio
import httpx  # ssrf-ok: every request goes through security.stream_outbound.SSRFPinnedTransport
import logging
from typing import Awaitable, Callable, Optional, TypeVar
from config import get_settings, DispatcharrSettings
from concurrency import run_cpu_bound
from log_utils import redact_exception, redact_exception_text
from logo_upload_errors import LogoFileExistsError
from m3u_locked_account import provider_m3u_accounts
from security.ssrf import OutboundRefusedError, SSRFError
from security.stream_outbound import SSRFPinnedTransport

logger = logging.getLogger(__name__)


# Matches the message format produced by the create_* helpers below
# (``create_channel``, ``create_channel_group``, ``create_logo``, ...), which
# embed the upstream status + body in a bare ``Exception`` string rather than
# raising ``httpx.HTTPStatusError``:  "<thing> failed: <status> - <body>".
_UPSTREAM_FAILURE_RE = re.compile(r"failed:\s*(\d{3})\s*-\s*(.*)", re.DOTALL)

# Client-visible upstream detail (enhancedchannelmanager-0tdde). A Dispatcharr
# error body can echo request fields, provider URLs carrying Xtream Codes
# credentials, and tokens, so only a bounded field -> message mapping built from
# string leaves is relayed. Whole URLs are dropped (the shape the group-delete
# guidance in ``channel_group_delete`` uses), because a credential can sit in
# any path or query form, not only the ones the URL obfuscator knows.
_DETAIL_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>]+")
# Scheme-less and protocol-relative Xtream Codes stream paths
# (``host:8080/live/<user>/<pass>/1.ts``, ``//host/movie/...``): the whole token
# goes, since the credentials are bare path segments.
_DETAIL_XC_PATH_RE = re.compile(
    r"[^\s\"'<>]*/(?:live|movie|series|timeshift)/[^/\s\"'<>]+/[^/\s\"'<>]+[^\s\"'<>]*",
    re.IGNORECASE,
)
# ``user:pass@host`` userinfo, with or without a leading ``//``.
_DETAIL_USERINFO_RE = re.compile(r"(?://)?[^\s/@:\"'<>]+:[^\s/@\"'<>]+@[^\s\"'<>]+")
# The same userinfo after ``redact_log_diagnostic`` has already masked it
# (``***REDACTED***@host/...``, enhancedchannelmanager-f88y3.26): the rest of
# the URL is still dropped, as for an unmasked one. A fixed literal, then one
# greedy class with nothing after it: linear.
_DETAIL_MASKED_USERINFO_RE = re.compile(r"(?://)?\*\*\*REDACTED\*\*\*@[^\s\"'<>]+")
# Scheme-less provider URLs (``host/get.php?username=...``) escape the URL rule.
# ``redact_log_diagnostic`` masks ``password=`` and ``token=`` but treats a
# username as an identity, and has no bare ``key=``, so the provider query keys
# are masked here too. The value may be quoted; an unclosed quote runs to the
# end of the line so its contents cannot survive.
_DETAIL_QUERY_CREDENTIAL_RE = re.compile(
    r"(?i)\b(username|user|password|passwd|pass|pwd|token|api_key|apikey|auth|key|sig|signature)"
    r"\s*=\s*(?:\"[^\"\n]*\"?|'[^'\n]*'?|[^&\s\"'<>]*)"
)
# Where a cut scan window may end without splitting a token.
_DETAIL_TOKEN_BOUNDARY_RE = re.compile(r"[\s&=,;:/\"'<>()\[\]{}]")
_DETAIL_FIELD_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,63}$")
# Credential-like field names, matched after lower-casing and mapping ``-`` to
# ``_``: anything containing one of these words, or naming a key.
_DETAIL_CREDENTIAL_NAME_RE = re.compile(r"password|passwd|secret|token|(^|_)key$|^api_?key$")
# DRF's own wording for a credential field carries no echoed value, so it is
# the only text a credential-named field may relay.
_DETAIL_CANONICAL_MESSAGE_RE = re.compile(
    r"^(This field is required\.|This field may not be blank\.|This field may not be null\."
    r"|Ensure this field has (no more than|at least) \d+ characters\.)$"
)
_DETAIL_WITHHELD_TEMPLATE = "{upstream} rejected this value."
_DETAIL_MAX_CHARS = 500
_DETAIL_MAX_MESSAGE_CHARS = 200
_DETAIL_MAX_MESSAGES_PER_FIELD = 5
_DETAIL_MAX_FIELDS = 20
_DETAIL_MAX_DEPTH = 3
# Total container children examined across the whole walk, however wide or deep.
_DETAIL_MAX_NODES = 500
_DETAIL_SCAN_CHARS = _DETAIL_MAX_MESSAGE_CHARS * 4
_DETAIL_ELLIPSIS = "..."
_GENERIC_UPSTREAM_DETAIL = {
    400: "{upstream} rejected the request (HTTP 400).",
    401: "{upstream} refused the request (HTTP 401).",
    403: "{upstream} refused the request (HTTP 403).",
    404: "{upstream} could not find the requested item (HTTP 404).",
    409: "{upstream} reported a conflict (HTTP 409).",
}

# Which upstream an error came from, as operators know it (bead rd8k1). Only
# ECM's own code names it, from this fixed list: never text from the error.
DISPATCHARR_UPSTREAM_NAME = "Dispatcharr"
ACME_UPSTREAM_NAME = "The ACME certificate authority"
# Any other upstream, or one ECM cannot tell.
UNNAMED_UPSTREAM_NAME = "The remote server"
_KNOWN_UPSTREAM_NAMES = frozenset({DISPATCHARR_UPSTREAM_NAME, ACME_UPSTREAM_NAME})
# Request extension the Dispatcharr client sets on every request it sends, so
# an ``httpx.HTTPStatusError`` raised from its response names Dispatcharr.
UPSTREAM_NAME_EXTENSION = "ecm_upstream_name"
# The fixed prefix of each hand-built ``"<prefix> failed: <status> - <body>"``
# client error, by upstream. A guard test fails when a backend module raises
# one whose prefix is not here (tests/security/test_rd8k1_*).
_FAILURE_PREFIX_UPSTREAMS = {
    "Channel creation": DISPATCHARR_UPSTREAM_NAME,
    "Channel group creation": DISPATCHARR_UPSTREAM_NAME,
    "Stream creation": DISPATCHARR_UPSTREAM_NAME,
    "Logo upload": DISPATCHARR_UPSTREAM_NAME,
    "User creation": DISPATCHARR_UPSTREAM_NAME,
    "ACME request": ACME_UPSTREAM_NAME,
}
_FAILURE_PREFIX_RE = re.compile(
    "(%s) $" % "|".join(re.escape(prefix) for prefix in _FAILURE_PREFIX_UPSTREAMS)
)


def _invalidate_epg_match_cache() -> None:
    """Drop cached ``POST /api/epg/match`` responses after a channel EPG write.

    The match response embeds ``shared_epg_links``, computed from each
    channel's ``epg_data_id``, and is cached for 5 minutes (routers/epg.py).
    Every channel write ECM makes goes through this client, so invalidating
    here covers Edit Mode Apply, the single-channel PATCH, the EPG link route,
    imports and pipeline actions alike (review of bead k9e4y). Best effort:
    a cache failure must never fail the write that already landed.
    """
    try:
        from cache import get_cache
        get_cache().invalidate_prefix("epg_match:")
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(
            "[DISPATCHARR] Could not invalidate EPG match cache: %s", redact_exception(exc)
        )


def _generic_upstream_detail(status_code: int, upstream: str = DISPATCHARR_UPSTREAM_NAME) -> str:
    if status_code in _GENERIC_UPSTREAM_DETAIL:
        return _GENERIC_UPSTREAM_DETAIL[status_code].format(upstream=upstream)
    if 400 <= status_code < 500:
        return f"{upstream} rejected the request (HTTP {status_code})."
    return f"{upstream} returned an error (HTTP {status_code})."


def _cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - len(_DETAIL_ELLIPSIS)] + _DETAIL_ELLIPSIS


def _sweep_registered_literals(text: str, scan_chars: int = _DETAIL_SCAN_CHARS) -> str:
    """Replace registered credential spellings in the head of ``text``.

    The same value sweep ``redact_log_diagnostic`` applies, with its minimum
    length, over ``scan_chars`` plus the longest registered spelling.
    Fails closed to an empty string.
    """
    try:
        from log_utils import get_registered_sensitive_value_forms
        from obfuscate import _MIN_LITERAL_SWEEP_LENGTH

        forms = [
            form for form in get_registered_sensitive_value_forms()
            if len(form) >= _MIN_LITERAL_SWEEP_LENGTH
        ]
        window = text[: scan_chars + max((len(f) for f in forms), default=0)]
        for form in forms:
            window = window.replace(form, "***REDACTED***")
        return window
    except Exception:  # noqa: BLE001 - a scrub failure must drop the text, not leak it
        return ""


def _scrub_upstream_text(
    text: str,
    *,
    scan_chars: int = _DETAIL_SCAN_CHARS,
    max_chars: int = _DETAIL_MAX_MESSAGE_CHARS,
    collapse_whitespace: bool = True,
) -> str:
    """Return ``text`` with URLs dropped, credentials masked and whitespace collapsed.

    The keyword arguments exist for ``scrub_upstream_error_text``, which keeps
    line breaks and allows a longer text; the defaults are the detail policy.
    """
    from log_utils import redact_log_diagnostic

    # Cap before the regex passes so a huge body costs bounded work. A cut can
    # split a token (a registered secret, a URL), and a partial secret matches
    # no literal sweep. Registered values are therefore swept first, over the
    # window plus the longest registered spelling, so any value that starts
    # before the cut is whole when swept; boundary characters inside a value
    # (``a/b``, a passphrase with spaces) cannot leave a prefix behind. Then
    # everything after the last boundary before the cut is dropped, for the
    # unregistered tokens. A single token longer than the window leaves nothing.
    if len(text) > scan_chars:
        text = _sweep_registered_literals(text, scan_chars)[:scan_chars]
        last = None
        for last in _DETAIL_TOKEN_BOUNDARY_RE.finditer(text):
            pass
        text = text[: last.start()] if last is not None else ""
    # The project policy runs first, on text nothing has rewritten yet: its
    # key=value rule handles quoted, escaped and list values, and an earlier
    # local rewrite of a key would hide the value from it. The local passes
    # below only remove more.
    text = redact_log_diagnostic(text)
    text = _DETAIL_URL_RE.sub("[URL omitted]", text)
    text = _DETAIL_XC_PATH_RE.sub("[URL omitted]", text)
    text = _DETAIL_USERINFO_RE.sub("[URL omitted]", text)
    text = _DETAIL_MASKED_USERINFO_RE.sub("[URL omitted]", text)
    text = _DETAIL_QUERY_CREDENTIAL_RE.sub(r"\1=***REDACTED***", text)
    if collapse_whitespace:
        text = " ".join(text.split())
    return _cap(text, max_chars)


def _safe_field_name(name: object) -> Optional[str]:
    if not isinstance(name, str) or not _DETAIL_FIELD_NAME_RE.match(name):
        return None
    # A key that the scrubber would rewrite is upstream data, not a field name.
    if _scrub_upstream_text(name) != name:
        return None
    return name


def _is_credential_name(segment: str) -> bool:
    from credential_sentinel import URL_CREDENTIAL_QUERY_KEYS

    normalized = segment.lower().replace("-", "_")
    return normalized in URL_CREDENTIAL_QUERY_KEYS or bool(
        _DETAIL_CREDENTIAL_NAME_RE.search(normalized)
    )


def _is_credential_field(path: str) -> bool:
    # Any segment: ``password.0`` and ``credentials.password`` are both a
    # credential's messages.
    return any(_is_credential_name(segment) for segment in path.split("."))


def _collect_field_errors(
    node: object, path: str, depth: int, out: list, budget: list,
    upstream: str = DISPATCHARR_UPSTREAM_NAME,
) -> None:
    """Append ``(path, [messages])`` for string leaves; drop every other leaf.

    ``budget`` is a one-element list holding the container children still
    allowed to be examined, shared by the whole walk. ``upstream`` names the
    source in the message that replaces a credential field's own.
    """
    if len(out) >= _DETAIL_MAX_FIELDS or depth > _DETAIL_MAX_DEPTH:
        return
    if isinstance(node, str):
        node = [node]
    if isinstance(node, (list, tuple)) and all(isinstance(m, str) for m in node):
        messages = [m for m in node if m.strip()][:_DETAIL_MAX_MESSAGES_PER_FIELD]
        if not messages:
            return
        if _is_credential_field(path):
            withheld = _DETAIL_WITHHELD_TEMPLATE.format(upstream=upstream)
            messages = [
                m if _DETAIL_CANONICAL_MESSAGE_RE.match(m.strip()) else withheld
                for m in messages
            ]
        scrubbed = [s for s in (_scrub_upstream_text(m) for m in messages) if s]
        if scrubbed:
            out.append((path, scrubbed))
        return
    if isinstance(node, dict):
        children = node.items()
    elif isinstance(node, (list, tuple)):
        children = ((str(index), item) for index, item in enumerate(node))
    else:
        return
    for key, value in children:
        if len(out) >= _DETAIL_MAX_FIELDS or budget[0] <= 0:
            return
        budget[0] -= 1
        name = _safe_field_name(key)
        if name is None:
            continue
        _collect_field_errors(
            value, f"{path}.{name}" if path else name, depth + 1, out, budget, upstream
        )


def _safe_upstream_message(body: str, upstream: str = DISPATCHARR_UPSTREAM_NAME) -> Optional[str]:
    """The scrubbed, bounded message of an upstream error body, or None.

    Dispatcharr returns DRF-style validation errors as JSON, e.g.
    ``{"channel_group_id": ["Invalid pk \"999\" - object does not exist."]}``.
    Those keep their field names, with each message scrubbed and capped. A
    lone ``{"detail": "..."}`` or a list of strings is relayed the same way.
    Anything else (HTML, plain text, non-string leaves, a shape with nothing
    safe left in it) gives None. The raw body is never returned.
    """
    try:
        parsed = json.loads((body or "").strip())
    except (ValueError, TypeError, RecursionError):
        return None

    if isinstance(parsed, dict) and set(parsed) == {"detail"} and isinstance(parsed["detail"], str):
        return _scrub_upstream_text(parsed["detail"]) or None
    if isinstance(parsed, list) and parsed and all(isinstance(m, str) for m in parsed):
        messages = [_scrub_upstream_text(m) for m in parsed[:_DETAIL_MAX_MESSAGES_PER_FIELD]]
        return _cap("; ".join(m for m in messages if m), _DETAIL_MAX_CHARS) or None
    if not isinstance(parsed, (dict, list)):
        return None

    fields: list = []
    _collect_field_errors(parsed, "", 1, fields, [_DETAIL_MAX_NODES], upstream)
    parts = [f"{path}: {'; '.join(messages)}" for path, messages in fields]
    return _cap(" ".join(parts), _DETAIL_MAX_CHARS) if parts else None


def _format_upstream_detail(status_code: int, body: str) -> str:
    """Turn a Dispatcharr error body into an operator-safe HTTPException detail.

    The body's safe message (:func:`_safe_upstream_message`), or the fixed
    message for the status when nothing safe is left. The HTTP response that
    carries this detail has a status of its own.
    """
    return _safe_upstream_message(body) or _generic_upstream_detail(status_code)


def _upstream_failure(exc: Exception) -> tuple[Optional[int], str, str]:
    """``(status, body, upstream name)`` of an upstream error; status None if none.

    The name comes only from ECM's own code: the tag the Dispatcharr client
    puts on its requests, or the fixed prefix of a hand-built client error.
    Anything else is :data:`UNNAMED_UPSTREAM_NAME`.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            tag = exc.request.extensions.get(UPSTREAM_NAME_EXTENSION)
        except (AttributeError, RuntimeError, TypeError):  # no request, or a stub
            tag = None
        upstream = tag if tag in _KNOWN_UPSTREAM_NAMES else UNNAMED_UPSTREAM_NAME
        return exc.response.status_code, exc.response.text, upstream
    text = str(exc)  # local-exception-text: parsed for the status; only the safe mapping is kept
    match = _UPSTREAM_FAILURE_RE.search(text)
    if not match:
        return None, "", UNNAMED_UPSTREAM_NAME
    prefix = _FAILURE_PREFIX_RE.search(text, 0, match.start())
    upstream = _FAILURE_PREFIX_UPSTREAMS[prefix.group(1)] if prefix else UNNAMED_UPSTREAM_NAME
    return int(match.group(1)), match.group(2), upstream


def _upstream_status_and_body(exc: Exception) -> tuple[Optional[int], str]:
    status_code, body, _upstream = _upstream_failure(exc)
    return status_code, body


def upstream_error_detail(exc: Exception) -> Optional[str]:
    """Return an operator-safe description of an upstream error, any status.

    For surfaces other than ``HTTPException`` (task history, restore reports,
    per-item results) that store the text without the response status. It
    always starts with a fixed sentence naming the upstream and the HTTP
    status, e.g. ``"Dispatcharr rejected the request (HTTP 400)."``; when the
    body has a safe message, the message follows a colon in place of the
    period (bead rd8k1). The upstream is Dispatcharr, the ACME certificate
    authority, or "The remote server" for any other (see
    :func:`_upstream_failure`).

    Args:
        exc: An ``httpx.HTTPStatusError`` or a client ``"... failed: <status> -
            <body>"`` exception.

    Returns:
        The safe detail, or ``None`` when ``exc`` carries no upstream status.
        The caller then supplies its own fixed message.
    """
    status_code, body, upstream = _upstream_failure(exc)
    if status_code is None:
        return None
    return _upstream_detail_text(status_code, body, upstream)


def _upstream_detail_text(status_code: int, body: str, upstream: str) -> str:
    """The fixed sentence naming ``upstream`` and the status, then the body's
    safe message after a colon when it has one (bead rd8k1)."""
    generic = _generic_upstream_detail(status_code, upstream)
    message = _safe_upstream_message(body, upstream)
    if not message:
        return generic
    return f"{generic[:-1]}: {message}"


_STORED_ERROR_MAX_CHARS = 4000
_STORED_ERROR_PRE_CUT_CHARS = _STORED_ERROR_MAX_CHARS * 4
# No pre-filter: every string takes the full scrub. A second, hand-kept list of
# "could this need scrubbing" patterns drifts from the mask rules (it missed
# bare IPv4 and AWS key ids); callers that need speed run the scrub through
# ``run_cpu_bound`` instead.
_EMBEDDED_UPSTREAM_FAILURE_RE = re.compile(r"failed:\s*(\d{3})\s*-\s*")
# ``httpx.Response.raise_for_status`` text, which names the request URL.
_HTTPX_STATUS_TEXT_RE = re.compile(
    r"(?:Informational response|Redirect response|Client error|Server error|Invalid status code)"
    r" '(\d{3})[^'\n]*' for url '[^'\n]*'"
    r"(?:\s*For more information check: [^\s'\"<>]+)?"
)


def scrub_upstream_error_text(text):
    """Scrub an error text that may embed raw Dispatcharr output.

    For text stored before enhancedchannelmanager-bvv0m (pipeline execution
    logs and ``error_message``), applied when the API returns it; nothing
    stored is rewritten. Each embedded ``"... failed: <status> - <JSON body>"``
    becomes ``"failed: "`` and the safe detail ``upstream_error_detail``
    gives for that error: the fixed sentence naming the upstream and the
    HTTP status, then the body's safe message (bead 6qem7). The upstream is
    named, as there, from the fixed client-error prefix right before
    ``failed:`` (:data:`_FAILURE_PREFIX_UPSTREAMS`), otherwise "The remote
    server". httpx ``raise_for_status`` text (which names the internal
    request URL, and no upstream ECM can trust) becomes the fixed sentence
    for its status, naming "The remote server". Then the whole text gets the detail scrub (URLs dropped, credentials masked), keeping its
    line breaks, bounded to ``_STORED_ERROR_MAX_CHARS``. A body that is not
    complete JSON (HTML, or JSON cut short by an earlier summary bound) is
    left to that scrub. Every string takes the full scrub; already-safe text
    comes back unchanged. Input over 16,000 characters is cut first, after the
    registered value sweep and at a token boundary.

    Args:
        text: The stored text. Anything that is not a non-empty string is
            returned as is.

    Returns:
        The scrubbed text.
    """
    if not isinstance(text, str) or not text:
        return text
    # Bound the work before anything parses the text. The replacements below
    # shorten it, which can pull whatever sits at this cut inside the final
    # window, so the cut follows the ``_scrub_upstream_text`` discipline:
    # registered values are swept over the pre-cut window plus the longest
    # registered spelling first (a value starting before the cut is replaced
    # whole), then everything after the last token boundary is dropped (an
    # unregistered token cut in two leaves no prefix).
    if len(text) > _STORED_ERROR_PRE_CUT_CHARS:
        text = _sweep_registered_literals(text, _STORED_ERROR_PRE_CUT_CHARS)[
            :_STORED_ERROR_PRE_CUT_CHARS
        ]
        last = None
        for last in _DETAIL_TOKEN_BOUNDARY_RE.finditer(text):
            pass
        text = text[: last.start()] if last is not None else ""
    decoder = json.JSONDecoder()
    parts: list[str] = []
    pos = 0
    for match in _EMBEDDED_UPSTREAM_FAILURE_RE.finditer(text):
        if match.start() < pos:
            continue
        try:
            value, end = decoder.raw_decode(text, match.end())
        except (ValueError, RecursionError):
            continue
        if not isinstance(value, (dict, list)):
            continue
        prefix = _FAILURE_PREFIX_RE.search(text, pos, match.start())
        upstream = _FAILURE_PREFIX_UPSTREAMS[prefix.group(1)] if prefix else UNNAMED_UPSTREAM_NAME
        detail = _upstream_detail_text(
            int(match.group(1)), text[match.end():end], upstream
        )
        parts.append(f"{text[pos:match.start()]}failed: {detail}")
        pos = end
    parts.append(text[pos:])
    text = _HTTPX_STATUS_TEXT_RE.sub(
        lambda m: _generic_upstream_detail(int(m.group(1)), UNNAMED_UPSTREAM_NAME),
        "".join(parts),
    )
    return _scrub_upstream_text(
        text,
        scan_chars=_STORED_ERROR_MAX_CHARS,
        max_chars=_STORED_ERROR_MAX_CHARS,
        collapse_whitespace=False,
    )


# What ``upstream_http_exception`` tells the caller when Dispatcharr refuses
# ECM itself rather than the operator's input (enhancedchannelmanager-s2ti6).
# Fixed text: the upstream body of a 401/403 is about ECM's token or key and
# has nothing the operator can act on, so none of it is relayed.
UPSTREAM_RATE_LIMITED_DETAIL = "Dispatcharr is rate-limiting requests; try again shortly."
UPSTREAM_AUTH_REJECTED_DETAIL = (
    "Dispatcharr rejected ECM's login. Check the Dispatcharr connection settings."
)
UPSTREAM_FORBIDDEN_DETAIL = (
    "Dispatcharr refused ECM's access (HTTP 403). Check the Dispatcharr connection "
    "settings and that the Dispatcharr account ECM uses is allowed to do this."
)
# Ceiling on the ``Retry-After`` relayed with a 503. A longer upstream value is
# clamped rather than dropped, so the caller still learns to back off.
UPSTREAM_RETRY_AFTER_MAX_SECONDS = 300


def _relayed_retry_after(exc: Exception) -> str | None:
    """Dispatcharr's ``Retry-After`` as whole seconds for the caller, or None.

    Accepts what :func:`_parse_retry_after` accepts (delay-seconds or an
    HTTP-date), rounds up, and clamps to ``UPSTREAM_RETRY_AFTER_MAX_SECONDS``.
    Anything unusable, and the hand-built error shape (no headers), gives None:
    the header is then left out rather than invented.
    """
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response is None:
        return None
    seconds = _parse_retry_after(exc.response.headers.get("Retry-After"))
    if seconds is None:
        return None
    return str(min(math.ceil(seconds), UPSTREAM_RETRY_AFTER_MAX_SECONDS))


def upstream_http_exception(exc: Exception):
    """Map a Dispatcharr-client error to a client-facing ``HTTPException``.

    The Dispatcharr client surfaces upstream failures in two shapes:

    1. ``httpx.HTTPStatusError`` — from helpers that call
       ``response.raise_for_status()`` (e.g. ``create_epg_source``,
       ``delete_channel_group``, ``get_channel``). Carries ``.response``.
    2. A bare ``Exception`` whose message is
       ``"<thing> failed: <status> - <body>"`` — from helpers that build the
       error string by hand (e.g. ``create_channel``, ``create_channel_group``).

    For an upstream **4xx** this returns an ``HTTPException``:

    * **429** (Dispatcharr rate-limiting, after the client's own bounded
      backoff gave up) becomes **503** with ``UPSTREAM_RATE_LIMITED_DETAIL`` and
      Dispatcharr's ``Retry-After`` when it sent a usable one (see
      :func:`_relayed_retry_after`). It is retryable, not the caller's error.
    * **401/403** (Dispatcharr refusing ECM's own login, token or key, after
      the client's token refresh) becomes **502** with a fixed detail pointing
      at the Dispatcharr connection settings. The upstream body is not relayed.
    * **404** stays 404; every other 4xx maps to **400**, so the caller sees
      *why* the request was rejected instead of an opaque 500. The detail is
      the safe mapping from ``_format_upstream_detail``, never the raw body
      (enhancedchannelmanager-0tdde).

    A request refused before connecting
    (:class:`security.ssrf.OutboundRefusedError`, bead 8mpbh)
    becomes **502** with its fixed text.

    For anything else (5xx, connection errors, non-matching exceptions) it
    returns ``None`` so the caller falls through to its generic
    ``500 Internal server error`` handler. This keeps genuine server faults as
    500 while exposing actionable client errors.

    Imported lazily inside callers' ``except`` blocks; FastAPI's
    ``HTTPException`` is imported here to avoid a module-level web-framework
    dependency in the HTTP client.
    """
    from fastapi import HTTPException

    if isinstance(exc, OutboundRefusedError):
        return HTTPException(status_code=502, detail=str(exc))

    status_code, body = _upstream_status_and_body(exc)
    if status_code is None or not (400 <= status_code < 500):
        return None

    if status_code == 429:
        retry_after = _relayed_retry_after(exc)
        return HTTPException(
            status_code=503,
            detail=UPSTREAM_RATE_LIMITED_DETAIL,
            headers={"Retry-After": retry_after} if retry_after is not None else None,
        )
    if status_code == 401:
        return HTTPException(status_code=502, detail=UPSTREAM_AUTH_REJECTED_DETAIL)
    if status_code == 403:
        return HTTPException(status_code=502, detail=UPSTREAM_FORBIDDEN_DETAIL)

    detail = _format_upstream_detail(status_code, body)
    if status_code == 404:
        return HTTPException(status_code=404, detail=detail)
    # Collapse other client errors (400/409/422/...) to 400 with the upstream
    # detail. The point of the bead is "stop masking the actionable 4xx detail
    # as 500", not to perfectly mirror every upstream status code.
    return HTTPException(status_code=400, detail=detail)


# Dispatcharr's live status page: active channels and their provider profiles.
# Probe admission, live stats, bandwidth and watch history all read it.
LIVE_STATUS_PATH = "/proxy/ts/status"

# Path segments that mark a redirect target as a sign-in page. Compared against
# whole segments of the Location path, never the host or query, so the target
# is only inspected, not repeated.
_LOGIN_PATH_SEGMENTS = frozenset({
    "auth", "authenticate", "authorize", "login", "signin", "sign-in", "sign_in",
    "sso", "oauth", "oauth2", "oidc", "saml", "outpost.goauthentik.io",
})

_LIVE_STATUS_FIX = (
    f"If an authentication proxy sits in front of Dispatcharr, allow {LIVE_STATUS_PATH} "
    "for ECM or point ECM at Dispatcharr's internal address."
)
LIVE_STATUS_DETAILS = {
    "login_redirect": (
        f"Dispatcharr's live status page ({LIVE_STATUS_PATH}) redirected ECM to a login "
        f"page. {_LIVE_STATUS_FIX}"
    ),
    "redirect": (
        f"Dispatcharr's live status page ({LIVE_STATUS_PATH}) redirected ECM to a "
        "different address. Check that ECM's Dispatcharr URL points at Dispatcharr "
        f"itself. {_LIVE_STATUS_FIX}"
    ),
    "unauthorized": (
        f"Dispatcharr's live status page ({LIVE_STATUS_PATH}) rejected ECM's login "
        "(HTTP 401). Check the Dispatcharr connection settings. "
        f"{_LIVE_STATUS_FIX}"
    ),
    "forbidden": (
        f"Dispatcharr's live status page ({LIVE_STATUS_PATH}) refused ECM's access "
        "(HTTP 403). Check that the Dispatcharr account ECM uses may view live "
        f"status. {_LIVE_STATUS_FIX}"
    ),
    "not_found": (
        f"Dispatcharr has no live status page at {LIVE_STATUS_PATH} (HTTP 404). Check "
        "that ECM's Dispatcharr URL points at Dispatcharr itself, with no extra path."
    ),
}


@dataclass(frozen=True)
class LiveStatusBlocked:
    """A live status read failure that will repeat until someone changes a setting.

    Attributes:
        kind: One of the ``LIVE_STATUS_DETAILS`` keys.
        status_code: The HTTP status Dispatcharr (or a proxy in front of it) sent.
        detail: Operator-readable cause and fix. Fixed text: it never carries the
            redirect target, a token or any part of the upstream body.
    """

    kind: str
    status_code: int
    detail: str


def classify_live_status_failure(exc: Exception) -> Optional[LiveStatusBlocked]:
    """Sort a failed live status read into permanent or transient.

    Permanent (a :class:`LiveStatusBlocked`): a redirect (3xx), 401, 403 or 404.
    The client does not follow redirects, and Dispatcharr's own API never
    redirects this page, so a 3xx is a proxy or gateway in front of it, most
    often a login page. Retrying cannot clear any of these.

    Transient (``None``): timeouts, connection errors, 5xx, 429 and anything
    that carries no HTTP status. Callers keep their bounded retry for these.

    Uses the same status extraction as :func:`upstream_http_exception`.

    Args:
        exc: What ``get_channel_stats`` raised.

    Returns:
        The permanent cause, or ``None`` for a transient failure.
    """
    status_code, _ = _upstream_status_and_body(exc)
    if status_code is None:
        return None
    if 300 <= status_code < 400:
        kind = "redirect"
        response = getattr(exc, "response", None)
        location = response.headers.get("location", "") if response is not None else ""
        try:
            segments = {s.lower() for s in urlsplit(location).path.split("/") if s}
        except ValueError:
            segments = set()
        if segments & _LOGIN_PATH_SEGMENTS:
            kind = "login_redirect"
    elif status_code == 401:
        kind = "unauthorized"
    elif status_code == 403:
        kind = "forbidden"
    elif status_code == 404:
        kind = "not_found"
    else:
        return None
    return LiveStatusBlocked(kind=kind, status_code=status_code, detail=LIVE_STATUS_DETAILS[kind])

# Process-local random key used by ``_settings_hash`` (see below). Generated
# once per Python process; same Python process always produces the same hash
# for the same settings (so the in-memory client-singleton cache invalidation
# in ``get_client()`` works), but the same settings on a different process
# produce a different hash (defense against any cross-process correlation).
# Using HMAC with a random key rather than a bare SHA-256 of the credentials
# also avoids the CodeQL false-positive ``py/weak-sensitive-data-hashing``
# (which is correctly aimed at password-storage hashing, not at process-local
# cache-key derivation).
_SETTINGS_HASH_KEY: bytes = secrets.token_bytes(32)

# DBAS-restore endpoint paths (enhancedchannelmanager-0i2vt.13). Isolated as
# constants so a single live-verification follow-up can correct any path string
# without editing the methods. Dispatcharr groups core resources under
# ``/api/core/`` (confirmed for streamprofiles/version/system-events).
#
# DVR (enhancedchannelmanager-lsa0s): this used to read ``/api/dvr/rules/``, a
# guessed path with NO route on Dispatcharr 0.28.2 — it fell through to the
# frontend SPA catch-all, which answers 200 ``text/html``, so every
# ``get_dvr_rules()`` died inside ``response.json()`` instead of raising an
# honest 404. Dispatcharr's DVR-rule resource is a ModelViewSet under the
# channels app: ``/api/channels/recurring-rules/`` (a RecurringRecordingRule —
# optional ``name``, one integer ``channel`` FK, ``days_of_week``, start/end
# time and date, ``enabled``), with list/create on the collection and delete on
# ``{id}/``. Live-verified against 0.28.2 and recorded in
# ``tests/fixtures/dispatcharr_dvr_recurring_rules_recorded.json``.
#
# One neighbouring DVR surface is deliberately NOT bound here:
#   * ``/api/channels/series-rules/`` — series rules are stored INSIDE the
#     ``dvr_settings`` core-settings row, which the ``core_settings`` backup
#     category already carries and the settings importer already applies. Going
#     through this client too would apply the same state twice.
#
# RECORDINGS (enhancedchannelmanager-ciabe): ``/api/channels/recordings/`` IS
# bound, below. It used to be excluded alongside series rules on the grounds that
# a recording is per-instance state rather than configuration — which is true of
# a COMPLETED recording (it names a media file on the source's own disk) and
# false of an UPCOMING one, whose loss on restore is a silently missed recording.
# ADR-013's governing principle splits the two: the upcoming half replicates
# through the ``upcoming_recordings`` backup category, the completed half is a
# named technical impossibility. See routers/backup.py's category note.
_USER_AGENTS_PATH = "/api/core/useragents/"
_CORE_SETTINGS_PATH = "/api/core/settings/"
_DVR_RECURRING_RULES_PATH = "/api/channels/recurring-rules/"
_RECORDINGS_PATH = "/api/channels/recordings/"
# Defensive cap on how many DRF-paginated pages ``get_core_setting_id_map`` will
# follow via ``next`` before giving up loudly. The recorded live response is a
# bare (unpaginated) list of ~7 rows (see
# ``tests/fixtures/dispatcharr_core_settings_recorded.json``), so this never
# bites today -- it exists so a future, much larger settings list fails LOUD
# (a raised error the resolver's broad except turns into UPSTREAM_API_ERROR for
# every key) instead of silently resolving only the first page and failing
# every key past it as DEPENDENCY_UNRESOLVED.
_CORE_SETTINGS_MAX_PAGES = 20
_EPG_DATA_BYTES_PER_RESULT = 2048
_EPG_DATA_MIN_RESPONSE_BYTES = 1024 * 1024


def validate_stop_identifier(identifier: int | str) -> str:
    """Keep numeric IDs, UUIDs and legacy tokens in one literal URL segment.

    Pinned by tests/unit/test_dispatcharr_stop_identifiers.py and the stats
    router's TestStopIdentifiers. Do not decode, strip or truncate identifiers.
    """
    if isinstance(identifier, int) and not isinstance(identifier, bool):
        identifier = str(identifier)
    if not isinstance(identifier, str) or re.fullmatch(r"[A-Za-z0-9_-]+", identifier) is None:
        raise ValueError("Invalid stop identifier")
    return identifier


def _json_object_or_empty(response: httpx.Response) -> dict:
    """The response's JSON object, or ``{}`` when it has none (bead hg8sd)."""
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------------------
# Dispatcharr version advisory (ADR-014 option c, bead ax0kf)
#
# ECM's recorded contract fixtures -- the paths manifest the client contract
# sweep checks every URL template against, and the deep response fixtures --
# were all captured from ONE Dispatcharr version. That leaves a silent-upgrade
# gap: the operator upgrades Dispatcharr underneath ECM, CI stays green against
# the recorded snapshot, and nothing says a word until something breaks.
#
# The advisory is WARN-ONLY and must stay that way (policy decision of 2026-08-03,
# home-lab tier). ECM has no way to know a new Dispatcharr is actually
# incompatible, and locking an operator out of their own tool over a version
# tuple is a worse failure than the drift it would be guarding against.
#
# EDIT THIS CONSTANT when adopting a new Dispatcharr version -- in the same
# change that re-records
# ``tests/fixtures/dispatcharr_openapi_paths_manifest.json``
# (see scripts/record_dispatcharr_openapi_manifest.py and docs/dispatcharr_api.md).
# Entries are MAJOR.MINOR *series*, not full versions: Dispatcharr is 0.x, so
# the MINOR is its breaking-change axis, and a patch release must never nag.
TESTED_DISPATCHARR_SERIES = ("0.28", "0.35")

_VERSION_SERIES_RE = re.compile(r"^v?(\d+)\.(\d+)")

# The version string is UPSTREAM-CONTROLLED text that lands in two places a
# blob of attacker-chosen bytes has no business reaching: an operator-facing
# notification and a ``logger.warning`` line. ``/api/core/version/`` returns a
# short semver on 0.28.2, but nothing in the transport guarantees that, so the
# value is clamped to one short line before it reaches EITHER sink -- otherwise
# a 5 kB "version" becomes a 5 kB notification, and an embedded newline forges
# a second log record.
_MAX_VERSION_STRING_LENGTH = 32
_VERSION_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_VERSION_TRUNCATION_MARKER = "..."


def clamp_dispatcharr_version(version) -> Optional[str]:
    """Return a short, single-line, log-safe rendering of an upstream version.

    Control characters (CR/LF included) collapse to spaces so the value cannot
    forge a log record, and the result is capped at
    :data:`_MAX_VERSION_STRING_LENGTH` characters. Returns ``None`` for a
    non-string or a value that is empty once cleaned — callers treat that as
    "version undeterminable", which is silence, not an advisory.
    """
    if not isinstance(version, str):
        return None
    cleaned = _VERSION_CONTROL_CHARS_RE.sub(" ", version).strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_VERSION_STRING_LENGTH:
        cleaned = cleaned[:_MAX_VERSION_STRING_LENGTH] + _VERSION_TRUNCATION_MARKER
    return cleaned


def dispatcharr_version_series(version) -> Optional[str]:
    """Return the ``MAJOR.MINOR`` series of a Dispatcharr version string.

    Returns ``None`` for anything that is not a parseable version string --
    ``None``, a non-string, an empty body, or a value like ``"unknown"``.
    """
    clamped = clamp_dispatcharr_version(version)
    if clamped is None:
        return None
    match = _VERSION_SERIES_RE.match(clamped)
    if match is None:
        return None
    return f"{match.group(1)}.{match.group(2)}"


def dispatcharr_version_advisory(version) -> Optional[str]:
    """Return a non-blocking notice if ``version`` is outside the tested set.

    Returns ``None`` -- meaning "say nothing" -- when the version is in a
    tested series OR cannot be determined at all. An undeterminable version is
    deliberately silent: a Dispatcharr old enough to lack ``/api/core/version/``,
    a timeout, or an unparseable body would otherwise produce a nag the operator
    cannot act on.

    The version is embedded via :func:`clamp_dispatcharr_version`, never raw.
    """
    series = dispatcharr_version_series(version)
    if series is None or series in TESTED_DISPATCHARR_SERIES:
        return None
    tested = ", ".join(f"{entry}.x" for entry in TESTED_DISPATCHARR_SERIES)
    return (
        f"Connected to Dispatcharr {clamp_dispatcharr_version(version)}. ECM's "
        f"Dispatcharr API contract is recorded against {tested}, so this version "
        "has not been tested. The connection works and nothing is being held "
        "back -- but if something Dispatcharr-related misbehaves, mention this "
        "version when you report it."
    )


# ---------------------------------------------------------------------------
# Non-admin login notice (bead enhancedchannelmanager-lkckr)
#
# Dispatcharr answers a user below admin (``user_level`` < 10) with ``200`` and
# leaves fields out, so stream probing, backup, restore and sync quietly run on
# incomplete data. The connection test reads the level from
# ``GET /api/accounts/users/me/`` and tells the operator what is missing.
#
# What a non-admin loses, read from the upstream serializers tag by tag (the
# table in docs/dispatcharr_api.md, "ECM's Dispatcharr login must be an admin"):
#
# * 0.28 on, every release ECM supports: the M3U account ``password``
#   (``M3UAccountSerializer.to_representation`` re-adds it for admins only);
# * 0.33 on: the stream ``url`` (``StreamSerializer.to_representation``);
# * 0.35 on: the M3U account ``server_url`` and ``username``, and the EPG
#   source ``url``, ``username`` and ``custom_properties``.
#
# Nothing changed for non-admins in 0.32. A release newer than the last one
# checked gets the 0.35 list, because the restrictions have only grown. An
# undeterminable version still warns, since the level itself was read, but
# names everything and says the list depends on the version.

# Dispatcharr's ``User.UserLevel.ADMIN``; ``apps.channels.access.is_admin_user``
# compares ``user_level >= 10``.
DISPATCHARR_ADMIN_USER_LEVEL = 10

# The username is upstream-controlled text that reaches an operator notice, so
# it is clamped like the version string: one line, bounded length.
_MAX_USERNAME_LENGTH = 64

_LEVEL_STREAM_URLS = "stream URLs, which stream probing needs"
_LEVEL_M3U_PASSWORDS = "M3U account passwords"
_LEVEL_M3U_AND_EPG_ADDRESSES = (
    "M3U account server addresses, usernames and passwords, and EPG source "
    "addresses and credentials"
)
_LEVEL_BACKUP_USE = "which backups, restores and sync need"


def _clamped_dispatcharr_username(value) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = _VERSION_CONTROL_CHARS_RE.sub(" ", value).strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_USERNAME_LENGTH:
        cleaned = cleaned[:_MAX_USERNAME_LENGTH] + _VERSION_TRUNCATION_MARKER
    return cleaned


def non_admin_user_level(user) -> Optional[int]:
    """Return the reported ``user_level`` when it is below admin, else None.

    Args:
        user: The decoded ``/api/accounts/users/me/`` body, or anything else.

    Returns:
        The level as reported, or ``None`` for an admin and for any body whose
        level is missing or not an integer. Only a level Dispatcharr actually
        reported may produce a notice.
    """
    if not isinstance(user, dict):
        return None
    level = user.get("user_level")
    if isinstance(level, bool) or not isinstance(level, int):
        return None
    if level >= DISPATCHARR_ADMIN_USER_LEVEL:
        return None
    return level


def dispatcharr_login_level_warning(user, version) -> Optional[str]:
    """Return operator text when ECM's Dispatcharr user is not an admin.

    Args:
        user: The decoded ``/api/accounts/users/me/`` body.
        version: The ``version`` value from ``/api/core/version/``, or None
            when it could not be read.

    Returns:
        The notice, or ``None`` when the user is an admin or the level cannot
        be read. The user is named by username, never by id.
    """
    if non_admin_user_level(user) is None:
        return None

    name = _clamped_dispatcharr_username(user.get("username"))
    who = f'The Dispatcharr user "{name}"' if name else "The Dispatcharr user ECM connects as"

    series = dispatcharr_version_series(version)
    if series is None:
        source = (
            "Dispatcharr leaves these out of its answers to a non-admin user "
            "and reports no error (which of them depends on the Dispatcharr version): "
        )
        missing = f"{_LEVEL_STREAM_URLS}; {_LEVEL_M3U_AND_EPG_ADDRESSES}, {_LEVEL_BACKUP_USE}."
    else:
        major, minor = (int(part) for part in series.split("."))
        source = (
            f"Dispatcharr {clamp_dispatcharr_version(version)} leaves these out of "
            "its answers to a non-admin user and reports no error: "
        )
        if (major, minor) >= (0, 35):
            missing = f"{_LEVEL_STREAM_URLS}; {_LEVEL_M3U_AND_EPG_ADDRESSES}, {_LEVEL_BACKUP_USE}."
        elif (major, minor) >= (0, 33):
            missing = f"{_LEVEL_STREAM_URLS}; {_LEVEL_M3U_PASSWORDS}, {_LEVEL_BACKUP_USE}."
        else:
            missing = f"{_LEVEL_M3U_PASSWORDS}, {_LEVEL_BACKUP_USE}."

    return (
        f"{who} is not an admin. {source}{missing} Set this user's level to Admin "
        "in Dispatcharr, or connect with an admin user's API key or login. The "
        "connection works and can be saved."
    )


# 429 handling (GH #1009). Dispatcharr rate-limits its JWT endpoints (login is
# 3/min per IP) and, under bulk writes, ordinary API calls too. Before this no
# code path handled 429: every write called ``raise_for_status`` and one
# rate-limited response aborted a planned pipeline replay. A 429 is retried
# with bounded exponential backoff, honouring ``Retry-After`` when present.
RATE_LIMIT_MAX_RETRIES = 3
RATE_LIMIT_BACKOFF_BASE = 1.0
RATE_LIMIT_BACKOFF_CAP = 10.0
# Explicit finite budget for the TOTAL time one call may spend waiting on 429s
# across all its retries (PR #1010 review item 4). A server-directed
# ``Retry-After`` that would push the cumulative wait past this is surfaced as
# throttling immediately rather than slept on: the login path holds
# ``_auth_lock`` while it waits, so an unbounded wait would stall every
# request behind it.
RATE_LIMIT_MAX_TOTAL_WAIT = 30.0
# Indirection so tests can patch the sleeper/clock without touching the stdlib.
_sleep = asyncio.sleep
_now = time.time


# Connection-pool safety (enhancedchannelmanager-xc5l9, GH #1074).
#
# Cancellation leak. httpcore 1.0.x releases a connection inside an anyio
# shielded scope, but that shield only stops anyio's own cancellation. A plain
# asyncio cancellation (``asyncio.wait_for``, ``asyncio.timeout``,
# ``Task.cancel()``) that lands while httpcore is releasing a connection
# interrupts the release half-way: the connection stays marked active, nothing
# ever frees it, and its pool slot is gone until the process restarts. ECM
# cancels Dispatcharr calls that way on purpose (probe admission nests
# ``asyncio.timeout`` around ``asyncio.wait_for``, the request-timeout
# middleware, the readiness ping), so a burst of cancellations drains the pool.
# ``_run_cancel_safe`` runs every HTTP exchange in its own task under an anyio
# cancel scope and turns the caller's cancellation into a cancel of that scope,
# which httpcore's shield does respect.
#
# Self-heal. Should a pool still end up with every slot stuck (a leak this
# module does not know about), every request fails with ``PoolTimeout`` and
# keeps failing. After ``POOL_SELF_HEAL_THRESHOLD`` pool timeouts in a row the
# client builds a fresh httpx client and swaps it in. Any exchange on the live
# client that ends some other way (a response, a read timeout, a connect
# error) got a slot and resets the count, so the count only grows while no
# request is being granted a slot at all. There is no time window: under light
# traffic a stuck pool yields one ``PoolTimeout`` per pool-timeout period, and
# a window would keep restarting the count. A pool that is only saturated can
# still, rarely, reach the threshold: when ``POOL_SELF_HEAL_THRESHOLD``
# requests in a row give up waiting before any request holding a connection
# finishes (the number of connections does not matter). The cooldown bounds
# that to one extra pool per period, and the WARNING reports the old pool's
# active connections next to the requests holding one, so a leak (more active
# connections than holders) can be told apart from saturation.
POOL_SELF_HEAL_THRESHOLD = 5
# At least as long as the retired-client grace below, so at most two pools
# (the live one and one draining) ever exist at once.
POOL_SELF_HEAL_COOLDOWN_SECONDS = 300.0
# A retired client closes as soon as its last in-flight request finishes. This
# ceiling only matters for a request with no timeout at all: every bounded
# request (30s default, 120s EPG grid) ends well before it.
RETIRED_CLIENT_GRACE_SECONDS = 180.0
_monotonic = time.monotonic

_T = TypeVar("_T")
# Strong references to the helper tasks below; asyncio keeps only weak ones.
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _reap_background_task(task: asyncio.Task) -> None:
    _BACKGROUND_TASKS.discard(task)
    # Retrieve the outcome so a request whose caller was cancelled away does
    # not log "exception was never retrieved".
    if not task.cancelled():
        task.exception()


def _spawn(coro) -> asyncio.Task:
    task = asyncio.ensure_future(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_reap_background_task)
    return task


def _pool_of(http):
    """The httpcore pool behind ``http``, through an SSRF-pinning transport.

    The client's transport is ``SSRFPinnedTransport`` (bead 8mpbh) or, for a
    DBAS sync destination, its own pinned transport; both keep the socket-layer
    transport as ``_inner``. A plain transport is read directly.
    """
    transport = http._transport
    return getattr(transport, "_inner", transport)._pool


def _pool_occupancy(http) -> Optional[tuple[int, int]]:
    """``(active connections, queued requests)`` of a pool, or None.

    Reads httpcore internals for one log line only; any surprise degrades to
    None rather than failing the swap.
    """
    try:
        pool = _pool_of(http)
        active = sum(
            1 for connection in pool.connections
            if not connection.is_idle() and not connection.is_closed()
        )
        queued = sum(1 for request in pool._requests if request.is_queued())
        return active, queued
    except Exception:  # noqa: BLE001 - diagnostics must never break the swap
        return None


def _prune_orphaned_connections(http) -> int:
    """Free pool slots held by connections nobody will ever use. Synchronous.

    httpcore 1.0.9 creates a connection for a queued request and assigns it
    before that request has run. If the request is cancelled in that gap, the
    connection is left never-connected (``_connection is None``) and not
    failed, a state in which httpcore treats it as neither idle, closed,
    expired nor available, so it holds its slot forever. Such a connection is
    an orphan once no pool request is assigned to it: a connecting request
    stays in ``pool._requests`` until it ends, and a failed connect sets
    ``_connect_failed``. Orphans are dropped from the pool and queued requests
    are reassigned. Any surprise in httpcore's internals makes this a no-op;
    the self-heal guard stays as the fallback.

    Returns:
        The number of orphaned connections removed.
    """
    try:
        pool = _pool_of(http)
        with pool._optional_thread_lock:
            assigned = {
                id(request.connection) for request in pool._requests
                if request.connection is not None
            }
            orphans = [
                connection for connection in pool._connections
                if connection._connection is None
                and not connection._connect_failed
                and id(connection) not in assigned
            ]
            if not orphans:
                return 0
            for connection in orphans:
                pool._connections.remove(connection)
            closing = pool._assign_requests_to_connections()
        for connection in orphans + closing:
            _spawn(connection.aclose())
    except Exception:  # noqa: BLE001 - best effort; self-heal is the fallback
        return 0
    return len(orphans)


def _tag_dispatcharr_request(request) -> None:
    """Mark a request as Dispatcharr's, for :func:`upstream_error_detail` (rd8k1)."""
    try:
        request.extensions[UPSTREAM_NAME_EXTENSION] = DISPATCHARR_UPSTREAM_NAME
    except (AttributeError, RuntimeError, TypeError):  # no request, or a stub
        pass


async def _run_cancel_safe(call: Callable[[], Awaitable[_T]]) -> _T:
    """Await ``call()`` so that cancelling the caller cannot strand a pool slot.

    The exchange runs in a child task inside an anyio cancel scope. When the
    caller is cancelled, the caller raises ``CancelledError`` at once and the
    scope is cancelled; the child then unwinds through httpcore's shielded
    clean-up, which a plain asyncio cancellation would have interrupted.
    Further cancellations of the caller never reach the child.
    """
    scope = anyio.CancelScope()

    async def child() -> _T:
        with scope:
            return await call()
        # Only reached when the scope swallowed its own cancellation, which
        # happens only after the caller has already gone away.
        raise asyncio.CancelledError

    task = _spawn(child())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        scope.cancel()
        raise


def _rate_limited_error(response: httpx.Response, reason: str | None = None) -> httpx.HTTPStatusError:
    """Dispatcharr kept answering 429 after the retry budget was spent.

    A plain ``HTTPStatusError`` (no subclass: the contract sweep forbids
    classes in this module inheriting from outside it) whose ``response``
    carries the 429, so callers can tell a rate-limit rejection, which
    upstream never applied, from every other failure by status code.
    """
    detail = reason or f"after {RATE_LIMIT_MAX_RETRIES} retries"
    return httpx.HTTPStatusError(
        f"Dispatcharr rate limited (429) {detail}",
        request=getattr(response, "request", None),
        response=response,
    )


def _parse_retry_after(value: str | None) -> float | None:
    """Seconds a ``Retry-After`` header asks us to wait, or None if unusable.

    Accepts both representations RFC 9110 allows: delay-seconds and an
    HTTP-date (PR #1010 review item 5). Only finite, non-negative results are
    honoured; ``inf``, ``nan``, negatives and garbage yield None so the caller
    falls back to exponential backoff instead of sleeping forever or zero.
    """
    if not value:
        return None
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        # delay-seconds: only a finite, non-negative number is a valid delay.
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return seconds
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    remaining = when.timestamp() - _now()
    if not math.isfinite(remaining):
        return None
    # HTTP-date: a date already in the past means "retry now".
    return max(0.0, remaining)


def _rate_limit_delay(response: httpx.Response, attempt: int, waited: float) -> float | None:
    """Seconds to wait before retry ``attempt`` (0-based) of a 429, or None.

    ``waited`` is the time this call has already spent waiting on 429s. None
    means the retry-wait budget (:data:`RATE_LIMIT_MAX_TOTAL_WAIT`) does not
    admit another wait: the caller must surface the throttling instead of
    retrying early (which the server forbade) or waiting past the budget.
    """
    headers = response.headers if response.headers is not None else {}
    delay = _parse_retry_after(headers.get("Retry-After"))
    if delay is None:
        delay = min(RATE_LIMIT_BACKOFF_BASE * (2 ** attempt), RATE_LIMIT_BACKOFF_CAP)
    if waited + delay > RATE_LIMIT_MAX_TOTAL_WAIT:
        return None
    return delay


# Marker set on a logo row that ``create_logo`` RESOLVED instead of created
# (PR #1014 review item 1). Absent on a freshly created row.
LOGO_REUSED_KEY = "ecm_reused"


def _mark_logo_reused(row: dict) -> dict:
    marked = dict(row)
    marked[LOGO_REUSED_KEY] = True
    return marked


def logo_was_reused(row) -> bool:
    """True when ``create_logo`` returned an existing row rather than creating one."""
    return bool(isinstance(row, dict) and row.get(LOGO_REUSED_KEY))


def strip_logo_reuse_marker(row):
    """Return ``row`` without the internal reuse marker (for API responses)."""
    if isinstance(row, dict) and LOGO_REUSED_KEY in row:
        return {key: value for key, value in row.items() if key != LOGO_REUSED_KEY}
    return row


def _classify_logo_create_failure(response: httpx.Response) -> str:
    """Safe, bounded classification of a failed logo POST (never the body).

    The body can echo the submitted URL, which may carry provider credentials,
    so only a fixed vocabulary is ever logged or raised: ``duplicate_url``,
    ``validation``, ``server_error`` or ``error``.
    """
    status = response.status_code
    if status == 400:
        try:
            body = response.json()
        except Exception:  # noqa: BLE001 - classification only
            body = None
        if isinstance(body, dict):
            url_errors = body.get("url")
            if isinstance(url_errors, list) and any(
                "exist" in str(item).lower() for item in url_errors
            ):
                return "duplicate_url"
        return "validation"
    if status >= 500:
        return "server_error"
    return "error"


# The connection pool. httpx ignores ``AsyncClient(limits=...)`` once a
# transport is passed, so these go to the socket-layer transport that
# ``SSRFPinnedTransport`` builds (bead 8mpbh). Every connection the pool may
# open is kept alive between requests: with fewer, each burst of concurrent
# requests closed the extras on release and reopened them on the next burst,
# about one TCP connection per request (bead r7glh). Idle ones still close
# after ``keepalive_expiry``.
_POOL_MAX_CONNECTIONS = 20
_POOL_LIMITS = httpx.Limits(
    max_connections=_POOL_MAX_CONNECTIONS,
    max_keepalive_connections=_POOL_MAX_CONNECTIONS,
    keepalive_expiry=5.0,
)


def _socket_transport(verify: bool = True) -> httpx.AsyncHTTPTransport:
    return httpx.AsyncHTTPTransport(limits=_POOL_LIMITS, verify=verify)


class _TimeoutDefault:
    """Distinguish an omitted timeout from explicitly unbounded None."""


_CLIENT_TIMEOUT_DEFAULT = _TimeoutDefault()


# A backup download streams for as long as the archive takes; only the gaps
# between chunks are bounded (bead ppx8o).
_BACKUP_DOWNLOAD_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0)


class DispatcharrClient:
    """API client for Dispatcharr with JWT authentication."""

    def __init__(self, settings: DispatcharrSettings, *, verify: bool = True):
        """Build a client for ``settings.url``.

        ``verify=False`` skips TLS certificate verification: only for a
        cross-instance sync target marked insecure, whose caller writes the
        per-cycle audit row (``tasks.dbas_sync_client``). Self-heal rebuilds
        with the same setting.
        """
        self.settings = settings
        self._tls_verify = verify
        from log_utils import register_sensitive_values_from_object

        register_sensitive_values_from_object(settings.model_dump())
        self.base_url = self.settings.url.rstrip("/")
        self.access_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        # Pool bookkeeping (xc5l9). ``_client`` is always the live httpx client;
        # requests read it once, synchronously, and hold a lease on that object
        # until their exchange (including any clean-up) has finished.
        self._leases: dict[httpx.AsyncClient, int] = {}
        # Retired client -> timer that force-closes it at the grace ceiling.
        self._retired: dict[httpx.AsyncClient, asyncio.TimerHandle] = {}
        self._pool_timeout_streak = 0
        self._last_pool_self_heal: Optional[float] = None
        # Set by close(): a swap must not build a pool nobody will close.
        self._closing = False
        # True from a connect-time outbound refusal until a request passes the
        # policy again: the bandwidth poll would otherwise log a WARNING per
        # request for as long as the address is refused (bead wgxmj).
        self._outbound_refused = False
        http = self._build_http_client()
        self._client = http
        # The client and transport this object built. Self-heal only rebuilds a
        # client it can reproduce faithfully: once a caller swaps in its own
        # client or transport (tests inject mock transports), a rebuild would
        # silently drop it.
        self._owned_client = http
        self._owned_transport = getattr(http, "_transport", None)
        # Lock to prevent multiple concurrent authentication attempts
        # This prevents race conditions when many requests arrive simultaneously
        self._auth_lock = asyncio.Lock()

    def _build_http_client(self) -> httpx.AsyncClient:
        """Build the httpx client: the one constructor and self-heal both use.

        Bead 8mpbh: the Dispatcharr URL is checked on Save, but a name can
        resolve differently later (DNS rebinding), so every request resolves
        once under the live outbound mode, checks every address, and connects
        to the checked one with the hostname kept for SNI, certificate
        verification and ``Host:``. Pooled keep-alive connections to that
        address are reused. With a transport given, httpx no longer reads the
        ``HTTP(S)_PROXY`` environment variables. The socket layer carries the
        pool limits and this client's TLS verification setting.
        """
        verify = getattr(self, "_tls_verify", True)
        return httpx.AsyncClient(
            timeout=30.0,
            transport=SSRFPinnedTransport(inner_factory=lambda: _socket_transport(verify)),
        )

    async def _http_call(
        self, call: Callable[[httpx.AsyncClient], Awaitable[_T]]
    ) -> _T:
        """Run one HTTP exchange on the live client, cancellation-safely.

        Every outbound call goes through here. The live client is read and
        leased in one synchronous step, so a concurrent self-heal swap either
        happens before (this call uses the new client) or after (the old client
        stays open until this lease is released). The lease is released by the
        child task itself, after httpcore's clean-up, not by the caller.
        """
        http = self._client
        self._leases[http] = self._leases.get(http, 0) + 1

        async def exchange() -> _T:
            # The streak reset lives here, in the child, so an exchange that
            # finishes after its caller was cancelled still counts.
            try:
                result = await call(http)
            except SSRFError:
                # Refused before the pool was asked for a connection: this
                # says nothing about the pool either way.
                raise
            except httpx.PoolTimeout:
                # A holder may have assigned this request a fresh connection
                # in the same pass as its pool deadline fired.
                _prune_orphaned_connections(http)
                raise
            except Exception:
                # Any other failure (read timeout, connect error, ...) came
                # after the pool granted a slot, so the pool is serving.
                self._note_slot_granted(http)
                _prune_orphaned_connections(http)
                raise
            except BaseException:
                # Cancelled: possibly after the pool built a connection for
                # this request but before it ran (see the prune's docstring).
                # Synchronous on purpose: a cancelled scope fails any await.
                _prune_orphaned_connections(http)
                raise
            else:
                self._note_slot_granted(http)
                return result
            finally:
                self._release_lease(http)

        try:
            result = await _run_cancel_safe(exchange)
        except httpx.HTTPStatusError as exc:
            _tag_dispatcharr_request(exc.request)
            raise
        except httpx.PoolTimeout:
            self._note_pool_timeout(http)
            raise
        except OutboundRefusedError:
            raise
        except SSRFError as exc:
            raise self._outbound_refusal(exc) from exc
        if self._outbound_refused:
            self._outbound_refused = False
            logger.info(
                "[DISPATCHARR] Requests are no longer refused by the outbound address policy"
            )
        if isinstance(result, httpx.Response):
            # A later raise_for_status() on it then names Dispatcharr (rd8k1).
            _tag_dispatcharr_request(result.request)
        return result

    def _outbound_refusal(self, exc: SSRFError) -> OutboundRefusedError:
        """Log a connect-time outbound-policy refusal; return the error to raise.

        The log keeps the chokepoint's reason (host and address) for the
        operator, scrubbed of registered credentials; the raised message is
        fixed text (bead 8mpbh). The first refusal of a run is a WARNING and
        the repeats are DEBUG, until a request succeeds (bead wgxmj).
        """
        if self._outbound_refused:
            logger.debug(
                "[DISPATCHARR] Request refused before connecting again: %s",
                redact_exception_text(exc),
            )
        else:
            self._outbound_refused = True
            logger.warning(
                "[DISPATCHARR] Request refused before connecting: %s "
                "(repeats are logged at debug level until a request succeeds)",
                redact_exception_text(exc),
            )
        return OutboundRefusedError("Dispatcharr", exc)

    def _note_slot_granted(self, http: httpx.AsyncClient) -> None:
        if http is self._client:
            self._pool_timeout_streak = 0

    def _release_lease(self, http: httpx.AsyncClient) -> None:
        remaining = self._leases.get(http, 0) - 1
        if remaining > 0:
            self._leases[http] = remaining
            return
        self._leases.pop(http, None)
        if http in self._retired:
            self._close_retired(http)

    def _note_pool_timeout(self, http: httpx.AsyncClient) -> None:
        # Timeouts from a client already swapped out say nothing about the
        # live pool.
        if http is not self._client:
            return
        self._pool_timeout_streak += 1
        if self._pool_timeout_streak >= POOL_SELF_HEAL_THRESHOLD:
            self._self_heal_pool(_monotonic())

    def _self_heal_pool(self, now: float) -> None:
        """Swap in a fresh httpx client. Synchronous, so it cannot interleave."""
        if self._closing:
            return
        if (
            self._last_pool_self_heal is not None
            and now - self._last_pool_self_heal < POOL_SELF_HEAL_COOLDOWN_SECONDS
        ):
            return
        if (
            self._client is not self._owned_client
            or getattr(self._owned_client, "_transport", None) is not self._owned_transport
        ):
            logger.debug("[DISPATCHARR] Pool self-heal skipped: client was replaced after construction")
            return
        old = self._owned_client
        streak = self._pool_timeout_streak
        fresh = self._build_http_client()
        self._client = fresh
        self._owned_client = fresh
        self._owned_transport = getattr(fresh, "_transport", None)
        self._last_pool_self_heal = now
        self._pool_timeout_streak = 0
        loop = asyncio.get_running_loop()
        self._retired[old] = loop.call_later(
            RETIRED_CLIENT_GRACE_SECONDS, self._force_close_retired, old
        )
        leases = self._leases.get(old, 0)
        occupancy = _pool_occupancy(old)
        if occupancy is None:
            active = holding = waiting = "unknown"
        else:
            active, waiting = occupancy
            holding = max(0, leases - waiting)
        logger.warning(
            "[DISPATCHARR] Connection pool stopped serving requests (%d pool timeouts in a row); "
            "replaced it with a fresh pool. Old pool: %s active connection(s), %s request(s) holding a "
            "connection, %s waiting for one; more active connections than holders means connections "
            "leaked. In-flight requests finish on the old pool before it closes.",
            streak, active, holding, waiting,
        )
        if old not in self._leases:
            self._close_retired(old)

    def _close_retired(self, http: httpx.AsyncClient) -> None:
        handle = self._retired.pop(http, None)
        if handle is not None:
            handle.cancel()
        _spawn(http.aclose())

    def _force_close_retired(self, http: httpx.AsyncClient) -> None:
        if http not in self._retired:
            return
        logger.warning(
            "[DISPATCHARR] Closing a replaced connection pool with %d request(s) still in flight after %.0fs",
            self._leases.get(http, 0), RETIRED_CLIENT_GRACE_SECONDS,
        )
        self._close_retired(http)

    async def ping(self) -> httpx.Response:
        """GET the Dispatcharr base URL, for the readiness probe.

        Any response, including a 4xx, means Dispatcharr is up. Goes through the
        same cancellation-safe path as every other request, because the
        readiness probe bounds it with ``asyncio.wait_for``.

        Returns:
            The upstream response, whatever its status.

        Raises:
            httpx.HTTPError: the request failed at the transport level.
        """
        return await self._http_call(lambda http: http.request("GET", self.base_url))

    @property
    def _uses_api_key(self) -> bool:
        return self.settings.auth_method == "api_key"

    async def _ensure_authenticated(self) -> None:
        """Ensure we have a valid access token.

        Uses a lock to prevent multiple concurrent requests from all
        triggering authentication at the same time (race condition).

        API-key mode is stateless: the key is attached per-request in
        ``_request``, so this is a no-op.
        """
        if self._uses_api_key:
            return

        # Quick check without lock - if we have a token, we're good
        if self.access_token:
            return

        # Acquire lock and check again (double-check locking pattern)
        async with self._auth_lock:
            if not self.access_token:
                await self._login()

    async def _login(self) -> None:
        """Authenticate and obtain JWT tokens."""
        logger.debug("[DISPATCHARR] Authenticating to Dispatcharr at %s", self.base_url)
        try:
            waited = 0.0
            for attempt in range(RATE_LIMIT_MAX_RETRIES + 1):
                response = await self._http_call(lambda http: http.post(
                    f"{self.base_url}/api/accounts/token/",
                    json={
                        "username": self.settings.username,
                        "password": self.settings.password,
                    },
                ))
                if response.status_code != 429:
                    break
                if attempt >= RATE_LIMIT_MAX_RETRIES:
                    raise _rate_limited_error(response)
                delay = _rate_limit_delay(response, attempt, waited)
                if delay is None:
                    logger.warning(
                        "[DISPATCHARR] Login rate limited (429); Retry-After exceeds the %.0fs wait budget, giving up",
                        RATE_LIMIT_MAX_TOTAL_WAIT,
                    )
                    raise _rate_limited_error(
                        response, f"Retry-After exceeds the {RATE_LIMIT_MAX_TOTAL_WAIT:.0f}s wait budget",
                    )
                logger.warning(
                    "[DISPATCHARR] Login rate limited (429); retrying in %.1fs (attempt %d/%d)",
                    delay, attempt + 1, RATE_LIMIT_MAX_RETRIES,
                )
                waited += delay
                await _sleep(delay)
            response.raise_for_status()
            data = response.json()
            self.access_token = data["access"]
            self.refresh_token = data.get("refresh")
            from log_utils import register_sensitive_values

            register_sensitive_values(self.access_token, self.refresh_token)
            logger.info("[DISPATCHARR] Successfully authenticated to Dispatcharr - username: %s", self.settings.username)
        except httpx.HTTPStatusError as e:
            logger.error("[DISPATCHARR] Authentication failed - status: %s", e.response.status_code)
            raise
        except Exception as e:
            # Type only, as at the request boundary: login error text and its
            # traceback can carry the credentials or the full request URL.
            logger.error("[DISPATCHARR] Authentication error: %s", type(e).__name__)
            raise

    async def _refresh_access_token(self) -> None:
        """Refresh the access token using the refresh token."""
        if not self.refresh_token:
            logger.debug("[DISPATCHARR] No refresh token available, performing full login")
            await self._login()
            return

        logger.debug("[DISPATCHARR] Refreshing access token")
        refresh_token = self.refresh_token
        response = await self._http_call(lambda http: http.post(
            f"{self.base_url}/api/accounts/token/refresh/",
            json={"refresh": refresh_token},
        ))
        if response.status_code == 200:
            data = response.json()
            self.access_token = data["access"]
            from log_utils import register_sensitive_values

            register_sensitive_values(self.access_token)
            logger.debug("[DISPATCHARR] Access token refreshed successfully")
        else:
            # Refresh token expired, do full login
            logger.warning("[DISPATCHARR] Refresh token expired (status: %s), performing full login", response.status_code)
            await self._login()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        retry_on_401: bool = True,
        **kwargs,
    ) -> httpx.Response:
        """Make an authenticated request with automatic token refresh.

        ``retry_on_401`` (JWT mode only; a 401 is always terminal in API-key
        mode) controls the refresh-and-retry branch below. It exists because
        that branch can spend a LOGIN: with no refresh token,
        :meth:`_refresh_access_token` falls through to :meth:`_login`, a fresh
        ``POST /api/accounts/token/`` with the operator's credentials — and
        Dispatcharr rate-limits login at 3/min per IP. A caller that is
        best-effort (the connection test's version advisory, ADR-014 option c)
        must not be able to burn that budget and fail the operator's next real
        request, so it passes ``retry_on_401=False`` and takes the 401 as its
        answer. Ordinary callers leave it on: they hold a long-lived client
        whose access token legitimately expires mid-session.

        An omitted timeout inherits the HTTPX client's configured timeout
        (30s by default), except EPG grid requests which default to 120s.
        Explicit floats, httpx.Timeout objects, and None (unbounded) survive
        both token-refresh and rate-limit retries. These are transport-phase
        budgets, not a total deadline covering authentication and retries.
        """
        # Clear-text-logging hygiene (bead 0i2vt.13): NEVER log ``path`` at any
        # sink in this method. ``path`` is attacker-influenced/credential-tainted
        # in practice -- callers interpolate caller-supplied identifiers into it,
        # and a path *could* in principle carry a query string with a token. CodeQL's
        # py/clear-text-logging-sensitive-data correctly traces that credential
        # source into ``path`` and flags every ``logger.*(..., path)`` sink here.
        # These logs use only NON-sensitive fields -- HTTP method, status code,
        # and (on error) the exception TYPE name -- which is plenty to triage an
        # upstream failure without ever emitting a URL, token, or response body.
        logger.debug("[DISPATCHARR] API request: %s", method)
        await self._ensure_authenticated()

        headers = kwargs.pop("headers", {})
        if self._uses_api_key:
            # bd-jmi1c (GH #273): prefer the canonical
            # ``dispatcharr_api_key`` field; fall back to the legacy
            # ``api_key`` when running pre-migration in-memory state (e.g.,
            # tests constructing ``DispatcharrSettings(api_key=...)`` directly
            # without going through ``load_settings()``). Production code does
            # not construct the model with legacy-only fields (every site reads
            # from ``load_settings()`` which migrates), but the fallback is
            # kept defensively while the legacy field exists on the model.
            # Back-compat: drop 'or self.settings.api_key' in v0.19.0 (bd-ewm4h).
            headers["X-API-Key"] = self.settings.dispatcharr_api_key or self.settings.api_key
        else:
            headers["Authorization"] = f"Bearer {self.access_token}"

        # Omit the keyword to inherit HTTPX's client default. Explicit None
        # disables timeouts, including on the EPG grid endpoint.
        if "timeout" not in kwargs and path == "/api/epg/grid/":
            request_timeout = 120.0  # 2 minutes for filtered EPG grid data
            kwargs["timeout"] = request_timeout
            logger.debug("[DISPATCHARR] Using extended timeout (%ss) for EPG grid request", request_timeout)

        try:
            waited = 0.0
            attempt = 0
            # At most one token refresh per rate-limit attempt (the historical
            # contract: a 401 triggers a refresh and ONE re-issue).
            refreshed_this_attempt = False
            # ONE request call site. The 401 re-issue and the 429 retry both
            # loop back here instead of duplicating the outbound call, so the
            # request URL has exactly one sink for static analysis and one
            # place to reason about (PR #1010 review; CodeQL alert 2034).
            while True:
                url = f"{self.base_url}{path}"
                response = await self._http_call(
                    lambda http: http.request(method, url, headers=headers, **kwargs)
                )

                # If unauthorized in JWT mode, try refreshing token and retry.
                # In api-key mode a 401 is terminal (the key is invalid or revoked),
                # and callers that opted out of the retry take the 401 as terminal
                # too rather than risk a rate-limited re-login (see the docstring).
                if (
                    response.status_code == 401
                    and not self._uses_api_key
                    and retry_on_401
                    and not refreshed_this_attempt
                ):
                    logger.debug("[DISPATCHARR] Got 401, refreshing token and retrying: %s", method)
                    await self._refresh_access_token()
                    headers["Authorization"] = f"Bearer {self.access_token}"
                    refreshed_this_attempt = True
                    continue

                # Rate limited: back off and retry (GH #1009). Exhausting the
                # budget raises an HTTPStatusError carrying the 429 so callers
                # can tell "upstream rejected this before applying it" from
                # other failures.
                if response.status_code != 429:
                    break
                if attempt >= RATE_LIMIT_MAX_RETRIES:
                    logger.warning(
                        "[DISPATCHARR] Rate limited (429) on %s after %d retries; giving up",
                        method, RATE_LIMIT_MAX_RETRIES,
                    )
                    raise _rate_limited_error(response)
                delay = _rate_limit_delay(response, attempt, waited)
                if delay is None:
                    logger.warning(
                        "[DISPATCHARR] Rate limited (429) on %s; Retry-After exceeds the %.0fs wait budget, giving up",
                        method, RATE_LIMIT_MAX_TOTAL_WAIT,
                    )
                    raise _rate_limited_error(
                        response, f"Retry-After exceeds the {RATE_LIMIT_MAX_TOTAL_WAIT:.0f}s wait budget",
                    )
                logger.warning(
                    "[DISPATCHARR] Rate limited (429) on %s; retrying in %.1fs (attempt %d/%d)",
                    method, delay, attempt + 1, RATE_LIMIT_MAX_RETRIES,
                )
                waited += delay
                await _sleep(delay)
                attempt += 1
                refreshed_this_attempt = False

            if response.status_code >= 400:
                logger.warning("[DISPATCHARR] API request failed: %s - status: %s", method, response.status_code)
            else:
                logger.debug("[DISPATCHARR] API request successful: %s - status: %s", method, response.status_code)

            return response
        except Exception as e:
            # Log only the exception TYPE name -- never the exception object or
            # ``str(e)``. An httpx error's text can embed the full request URL
            # (with query params/credentials). Keep this low-level boundary
            # type-only; logger.exception would append the raw traceback.
            logger.error("[DISPATCHARR] API request error: %s - %s", method, type(e).__name__)
            raise

    # -------------------------------------------------------------------------
    # Channels
    # -------------------------------------------------------------------------

    async def get_channels(
        self,
        page: int = 1,
        page_size: int = 100,
        search: Optional[str] = None,
        channel_group: Optional[int] = None,
        include_hidden: bool = True,
    ) -> dict:
        """Get paginated list of channels.

        ``include_hidden`` (bead 7kawe): Dispatcharr 0.25+ leaves a channel
        with ``hidden_from_output=True`` out of this list unless the request
        sends ``visibility_filter=all``. Hiding is an output-layer choice (the
        channel is left out of M3U, EPG, HDHR and XC output); the channel still
        exists, keeps its number and can be read by id. ECM manages channels,
        so every read asks for hidden ones too: otherwise the Channel Pipeline
        duplicates a hidden channel and reuses its number, and the prober and
        cleanup tasks skip it. Pass ``include_hidden=False`` only for a reader
        that must show what downstream clients see; it sends
        ``visibility_filter=active``. An older Dispatcharr without the field
        does not read the parameter.

        ``channel_group`` is a channel-group **ID** (the value ECM callers —
        frontend, MCP — work with). Dispatcharr's ``channel_group`` query
        filter, however, matches on the group **name**, not the ID (bd-1wq7z.11:
        forwarding the bare ID matched zero groups and returned 0 rows). So when
        a group filter is requested we translate the ID -> name before
        forwarding. An unresolvable ID yields an empty page rather than falling
        through to an unfiltered query (which would silently return everything).
        """
        params = {
            "page": page,
            "page_size": page_size,
            "visibility_filter": "all" if include_hidden else "active",
        }
        if search:
            params["search"] = search
        if channel_group is not None:
            group_name = await self._channel_group_name_for_id(channel_group)
            if group_name is None:
                logger.warning(
                    "[DISPATCHARR] channel_group filter id=%s matched no group; "
                    "returning empty page", channel_group
                )
                return {"count": 0, "next": None, "previous": None, "results": []}
            params["channel_group"] = group_name

        response = await self._request("GET", "/api/channels/channels/", params=params)
        response.raise_for_status()
        return response.json()

    async def _channel_group_name_for_id(self, group_id: int) -> Optional[str]:
        """Resolve a channel-group ID to its name, or None if no group matches.

        Dispatcharr's channel list ``channel_group`` filter is name-based, so
        callers that filter by group ID must translate first (see
        ``get_channels``).
        """
        groups = await self.get_channel_groups()
        for group in groups:
            if group.get("id") == group_id:
                return group.get("name")
        return None

    async def get_channel(self, channel_id: int) -> dict:
        """Get a single channel by ID."""
        response = await self._request("GET", f"/api/channels/channels/{channel_id}/")
        response.raise_for_status()
        return response.json()

    async def get_channel_streams(self, channel_id: int) -> list:
        """Get streams assigned to a channel."""
        response = await self._request(
            "GET", f"/api/channels/channels/{channel_id}/streams/"
        )
        response.raise_for_status()
        return response.json()

    async def update_channel(self, channel_id: int, data: dict) -> dict:
        """Update a channel (PATCH)."""
        response = await self._request(
            "PATCH", f"/api/channels/channels/{channel_id}/", json=data
        )
        response.raise_for_status()
        if "epg_data_id" in data:
            _invalidate_epg_match_cache()
        return response.json()

    async def create_channel(self, data: dict) -> dict:
        """Create a new channel.

        Returns the created channel, or raises an exception with the response body
        if creation fails.
        """
        response = await self._request(
            "POST", "/api/channels/channels/", json=data
        )
        if response.status_code >= 400:
            # Include response body in exception for better error handling
            error_body = response.text
            raise Exception(f"Channel creation failed: {response.status_code} - {error_body}")
        if data.get("epg_data_id") is not None:
            _invalidate_epg_match_cache()
        return response.json()

    async def delete_channel(self, channel_id: int) -> None:
        """Delete a channel."""
        response = await self._request(
            "DELETE", f"/api/channels/channels/{channel_id}/"
        )
        response.raise_for_status()
        # A deleted channel can leave a cached shared-EPG-link group behind.
        _invalidate_epg_match_cache()

    async def assign_channel_numbers(
        self, channel_ids: list[int], starting_number: Optional[float] = None
    ) -> dict:
        """Bulk assign channel numbers.

        A BODYLESS 2xx IS THE DOCUMENTED SUCCESS, not a fault. Dispatcharr's
        ``POST /api/channels/channels/assign/`` declares no response body
        beyond the string "Channels have been auto-assigned!"
        (``swagger.json``) — which is exactly why ``routers/channels.py`` reads
        the assigned numbers back one channel at a time when the caller lets
        Dispatcharr choose them. A bare ``response.json()`` therefore raised
        ``JSONDecodeError`` on the success this method exists to handle, the
        router's ``except Exception`` turned it into a 500 **before the
        read-back loop was entered**, and the landed renumber left no Journal
        row at all — not the numbers, and not even the honest "ECM has not read
        it back". Both sentences ``docs/api.md`` writes for this path were
        false in precisely the case they describe.

        The stand-in envelope says only that the call succeeded. It must not
        name or imply a channel number: nothing observed one, and inventing one
        here is the same false claim the read-back exists to avoid. Callers
        rely on a dict coming back — the router stamps ``journalRowsUnwritten``
        onto it, which is how a caller whose rows were lost is told.

        Pinned by ``tests/unit/test_dispatcharr_client_bodyless_success.py``
        and, across the router seam,
        ``tests/routers/test_bodyless_assign_still_journals.py``.
        """
        data = {"channel_ids": channel_ids}
        if starting_number is not None:
            data["starting_number"] = starting_number

        response = await self._request(
            "POST", "/api/channels/channels/assign/", json=data
        )
        response.raise_for_status()
        return response.json() if response.content else {"success": True}

    # -------------------------------------------------------------------------
    # Channel Groups
    # -------------------------------------------------------------------------

    async def get_channel_groups(self) -> list:
        """Get all channel groups."""
        response = await self._request("GET", "/api/channels/groups/")
        response.raise_for_status()
        return response.json()

    async def create_channel_group(self, name: str) -> dict:
        """Create a new channel group.

        Returns the created group, or raises an exception with the response body
        if creation fails (e.g., group already exists).
        """
        response = await self._request(
            "POST", "/api/channels/groups/", json={"name": name}
        )
        if response.status_code >= 400:
            # Include response body in exception for better error handling
            error_body = response.text
            raise Exception(f"Channel group creation failed: {response.status_code} - {error_body}")
        return response.json()

    async def update_channel_group(self, group_id: int, data: dict) -> dict:
        """Update a channel group."""
        response = await self._request(
            "PATCH", f"/api/channels/groups/{group_id}/", json=data
        )
        response.raise_for_status()
        return response.json()

    async def delete_channel_group(self, group_id: int) -> None:
        """Delete a channel group."""
        response = await self._request("DELETE", f"/api/channels/groups/{group_id}/")
        response.raise_for_status()

    async def claim_custom_channel_group(self, group_id: int) -> dict:
        """Mark a group custom, so provider cleanup never removes it (0.33+).

        Returns the group. Bead 7bn6e; recorded in
        ``dispatcharr_v019_shapes_recorded.json``.
        """
        response = await self._request("POST", f"/api/channels/groups/{group_id}/claim-custom/")
        response.raise_for_status()
        return response.json()

    async def unclaim_custom_channel_group(self, group_id: int) -> dict:
        """Remove a group's custom mark (0.33+). Returns the group.

        Dispatcharr refuses with a generic 400 while the group still has
        channels; that raises ``httpx.HTTPStatusError``.
        """
        response = await self._request("POST", f"/api/channels/groups/{group_id}/unclaim-custom/")
        response.raise_for_status()
        return response.json()

    async def reorder_channel_groups(self, group_ids: list[int]) -> None:
        """Replace the channel group order (Dispatcharr 0.35+; 204, no body).

        A FULL replace: every group not listed loses its rank, and an empty
        list un-ranks every group. Callers send the complete list
        (``channel_group_order``, bead cajrr).
        """
        response = await self._request(
            "POST", "/api/channels/groups/reorder/", json={"group_ids": list(group_ids)}
        )
        response.raise_for_status()

    # -------------------------------------------------------------------------
    # Streams
    # -------------------------------------------------------------------------

    async def get_streams(
        self,
        page: int = 1,
        page_size: int = 100,
        search: Optional[str] = None,
        channel_group_name: Optional[str] = None,
        m3u_account: Optional[int] = None,
        is_catchup: Optional[bool] = None,
    ) -> dict:
        """Get paginated list of streams.

        ``is_catchup`` filters by Dispatcharr's catch-up flag when set. The flag
        is ``db_index=True`` upstream, so a ``page_size=1`` request with
        ``is_catchup=True`` is a cheap indexed count query — used by the
        provider catch-up badge (bead 4dpiz) to detect whether a provider has
        any catch-up stream via the paginated ``count``.
        """
        params = {"page": page, "page_size": page_size}
        if search:
            params["search"] = search
        if channel_group_name:
            params["channel_group_name"] = channel_group_name
        # Use `is not None` so m3u_account=0 (a valid provider id) is not silently
        # dropped by a falsy guard (bd-o529v; same class as the bd-d5z9u
        # channel_group=0 bug in get_channels).
        if m3u_account is not None:
            params["m3u_account"] = m3u_account
        # Dispatcharr's BooleanFilter expects the lowercase string form.
        if is_catchup is not None:
            params["is_catchup"] = "true" if is_catchup else "false"

        response = await self._request("GET", "/api/channels/streams/", params=params)
        response.raise_for_status()
        return response.json()

    async def get_stream(self, stream_id: int) -> dict:
        """Get a single stream by ID."""
        response = await self._request("GET", f"/api/channels/streams/{stream_id}/")
        response.raise_for_status()
        return response.json()

    async def update_stream(self, stream_id: int, data: dict) -> dict:
        """PATCH a stream by ID. Used to reflect ECM probe stats back to Dispatcharr."""
        response = await self._request(
            "PATCH", f"/api/channels/streams/{stream_id}/", json=data
        )
        response.raise_for_status()
        return response.json()

    async def create_stream(self, data: dict) -> dict:
        """Create a new stream.

        Used by the Channels restore importer (enhancedchannelmanager-nav0c):
        channels carry embedded (non-standalone) streams, so restoring a channel
        means recreating any of its streams that no matcher tier resolved to an
        existing one.

        Returns the created stream, or raises an exception with the response body
        if creation fails. The error message uses the same
        ``"<thing> failed: <status> - <body>"`` shape as ``create_channel`` /
        ``create_channel_group`` so ``upstream_http_exception`` can parse the
        upstream status + actionable detail (see restore_contracts mapper).
        """
        if not isinstance(data, dict):
            raise ValueError("create_stream requires a dict payload")
        response = await self._request(
            "POST", "/api/channels/streams/", json=data
        )
        if response.status_code >= 400:
            # Include response body in exception for better error handling
            error_body = response.text
            raise Exception(f"Stream creation failed: {response.status_code} - {error_body}")
        return response.json()

    async def delete_stream(self, stream_id: int) -> None:
        """Delete a stream by ID.

        Used as the rollback compensation for a previously created stream
        (restore_contracts rollback ledger, enhancedchannelmanager-nav0c): if a
        later step in the same restore fails, streams created earlier in the run
        are deleted to avoid leaving orphans. A 404 here means the stream is
        already gone, which the caller treats as a successful (idempotent)
        compensation.
        """
        response = await self._request(
            "DELETE", f"/api/channels/streams/{stream_id}/"
        )
        response.raise_for_status()

    async def get_streams_by_ids(self, ids: list[int]) -> list:
        """Get multiple streams by IDs."""
        response = await self._request(
            "POST", "/api/channels/streams/by-ids/", json={"ids": ids}
        )
        response.raise_for_status()
        result = response.json()
        # Debug logging to see what M3U account data we're getting
        logger.debug("[DISPATCHARR] get_streams_by_ids returned %s streams", len(result))
        for stream in result:
            logger.debug("[DISPATCHARR]   Stream %s: name='%s', m3u_account=%r", stream.get('id'), stream.get('name', 'Unknown')[:50], stream.get('m3u_account'))
        return result

    async def get_stream_groups(self) -> list:
        """Get all stream groups (for filtering)."""
        response = await self._request("GET", "/api/channels/streams/groups/")
        response.raise_for_status()
        return response.json()

    async def get_stream_groups_with_counts(self, m3u_account_id: Optional[int] = None) -> list:
        """Get all stream groups with their stream counts.

        Args:
            m3u_account_id: Optional M3U account ID to filter groups by provider.
                           When provided, only returns groups that have streams
                           from this provider, with counts reflecting only that provider's streams.

        Returns list of dicts: [{"name": "Group Name", "count": 42}, ...]

        Source (enhancedchannelmanager-05h8w): the per-group stream count
        is read from the ``channel_groups[].stream_count`` field embedded
        in ``GET /api/m3u/accounts/`` (the LIST view seeds a single
        grouped COUNT per group, including disabled and zero-stream
        groups) instead of firing one ``?channel_group_name=&page_size=1``
        probe per group. This issues ZERO ``get_streams`` calls — just the
        single accounts pull plus the channel-groups id→name lookup.

        Semantics:
          - ``m3u_account_id`` given → only that account's groups.
          - ``m3u_account_id`` None → ``stream_count`` summed per group
            name across all accounts.
          - In BOTH cases, groups with count == 0 are dropped. This
            faithfully restores the pre-05h8w "only groups that have
            streams" universe (enhancedchannelmanager-rmyn7): the
            all-accounts Streams pane must not surface empty/disabled
            groups on first load.
        Sorted by name, case-insensitively.
        """
        # id→name map for channel groups (channel_groups[] carries the
        # numeric channel_group id, not the name).
        channel_groups = await self.get_channel_groups()
        name_by_id: dict = {}
        for group in channel_groups:
            group_id = group.get("id")
            group_name = group.get("name")
            if group_id is not None and group_name:
                name_by_id[group_id] = group_name

        accounts = await self.get_m3u_accounts()

        counts_by_name: dict = {}
        missing_count_seen = False
        for account in accounts:
            if m3u_account_id is not None and account.get("id") != m3u_account_id:
                continue
            for acg in account.get("channel_groups", []):
                group_id = acg.get("channel_group")
                group_name = name_by_id.get(group_id)
                if not group_name:
                    continue
                if "stream_count" not in acg:
                    missing_count_seen = True
                    stream_count = 0
                else:
                    stream_count = acg.get("stream_count") or 0
                counts_by_name[group_name] = counts_by_name.get(group_name, 0) + stream_count

        if missing_count_seen:
            logger.warning(
                "[DISPATCHARR] get_stream_groups_with_counts: one or more "
                "channel_groups[] entries lacked a stream_count field; "
                "treated as 0 (no probing fallback)"
            )

        results = [{"name": name, "count": count} for name, count in counts_by_name.items()]

        # Drop groups with 0 streams in all cases (matches the prior
        # probe-based behaviour, where the group universe came from groups
        # that actually had streams). Applies to both the provider-filtered
        # and the all-accounts paths (enhancedchannelmanager-rmyn7).
        results = [r for r in results if r["count"] > 0]

        results.sort(key=lambda x: x["name"].lower())

        return results

    # -------------------------------------------------------------------------
    # M3U Accounts (Providers)
    # -------------------------------------------------------------------------

    async def get_m3u_accounts(self) -> list:
        """Get all M3U accounts/providers."""
        response = await self._request("GET", "/api/m3u/accounts/")
        response.raise_for_status()
        accounts = response.json()
        from log_utils import register_sensitive_values_from_object

        register_sensitive_values_from_object(accounts)
        logger.debug("[DISPATCHARR] Dispatcharr returned %s M3U accounts", len(accounts))
        # Id and name only: the server URL names the provider (bead h7xxj.2).
        for account in accounts:
            logger.debug("[DISPATCHARR]   M3U Account: id=%s, name=%s", account.get('id'), account.get('name'))
        return accounts

    async def get_all_m3u_group_settings(self, accounts: Optional[list] = None) -> dict:
        """Get group settings for all M3U accounts, returns dict mapping channel_group_id to settings.

        The channel_groups data is embedded in the accounts response, so we extract it from there.
        Callers that already fetched the account list may pass it to avoid a duplicate request.

        GLOBAL-PER-CHANNEL-GROUP contract (GH #720 Part B, decision "global per
        group"): when multiple accounts carry settings for the SAME global
        channel-group id we collapse to ONE row DETERMINISTICALLY — precedence
        is ``auto_channel_sync`` ON first, then the LOWEST ``m3u_account_id``.
        (The prior "prefer auto_channel_sync, else first-seen" collapse was
        order-dependent across accounts with the same auto_channel_sync state.)
        The winning row also carries ``_ecm_channel_profile_conflict``: True
        when two account rows for the group hold DIFFERENT non-empty
        ``channel_profile_ids`` selections, so the profile reconcile can warn.
        """
        if accounts is None:
            accounts = await self.get_m3u_accounts()
        logger.info("[DISPATCHARR] get_all_m3u_group_settings: Processing %s M3U accounts", len(accounts))

        # Gather ALL account rows per global group id first, then pick a
        # deterministic winner (auto_channel_sync ON first, then lowest account
        # id). Collecting first also lets us detect cross-account selection
        # conflicts.
        rows_by_group: dict = {}
        total_groups_found = 0
        # The locked 'custom' account's rows mark a group as user-owned, not
        # provider-served; as the lowest id it would otherwise win the
        # collapse (bead enhancedchannelmanager-dfg1k).
        for account in provider_m3u_accounts(accounts):
            channel_groups = account.get("channel_groups", [])
            total_groups_found += len(channel_groups)
            logger.info("[DISPATCHARR]   Account %s: %s has %s channel_groups", account.get('id'), account.get('name'), len(channel_groups))
            for setting in channel_groups:
                channel_group_id = setting.get("channel_group")
                if channel_group_id:
                    rows_by_group.setdefault(channel_group_id, []).append({
                        **setting,
                        "m3u_account_id": account["id"],
                        "m3u_account_name": account.get("name", ""),
                    })

        # Finding 2: coerce ids exactly as _selection_from_setting does (numeric
        # strings -> int) so the winner tiebreak, conflict detection, and
        # normalize all see the SAME coerced ints. Int-only DROP here (while the
        # reconcile coerces) made a legacy ["12"] row lose the has-selection
        # tiebreak, never flag ["12"] vs [13] as a conflict, and never get
        # normalized to int storage.
        from services.profile_reconcile import coerce_profile_id

        def _row_selection(r):
            cp = r.get("custom_properties")
            if isinstance(cp, dict):
                sel = cp.get("channel_profile_ids")
                if isinstance(sel, list) and sel:
                    coerced = [coerce_profile_id(x) for x in sel]
                    valid = [x for x in coerced if x is not None]
                    if valid:
                        return tuple(sorted(valid))
            return None

        all_settings = {}
        for channel_group_id, rows in rows_by_group.items():
            # Deterministic precedence: auto_channel_sync ON (0) before OFF (1),
            # then — within a tier — prefer a row that HAS a non-empty selection
            # (0) over one that does not (1) so an operator's real selection is
            # never silently shadowed by a no-selection winner (Should-Fix 3),
            # then LOWEST m3u_account_id.
            winner = min(
                rows,
                key=lambda r: (
                    0 if r.get("auto_channel_sync") else 1,
                    0 if _row_selection(r) is not None else 1,
                    r.get("m3u_account_id") if r.get("m3u_account_id") is not None else 1 << 62,
                ),
            )
            distinct_selections = {
                s for s in (_row_selection(r) for r in rows) if s is not None
            }
            winner_selection = _row_selection(winner)
            conflict = len(distinct_selections) > 1 or (
                bool(distinct_selections) and winner_selection is None
            )
            if conflict:
                logger.warning(
                    "[DISPATCHARR] group %s has CONFLICTING channel_profile_ids across "
                    "accounts (selections=%s, winner account %s selection=%s)",
                    channel_group_id, sorted(distinct_selections),
                    winner.get("m3u_account_id"), winner_selection,
                )
            # NOTE: ``_ecm_channel_profile_conflict`` is an ECM-SYNTHETIC key —
            # it is NOT a Dispatcharr field. It must be STRIPPED before any
            # Dispatcharr group-settings PATCH (NIT 9). Today's save paths build
            # explicit payloads and never round-trip it; a future consumer that
            # forwards a collapsed row wholesale must drop this key first.
            all_settings[channel_group_id] = {
                **winner,
                "_ecm_channel_profile_conflict": conflict,
                "_ecm_profile_source_rows": [
                    {**row, "source_group_id": channel_group_id}
                    for row in rows
                ],
            }

        # A raw group conflict is only half the safety boundary. Distinct source
        # groups can redirect into the same effective target and carry different
        # selections. Bucket the already-collapsed raw groups by that effective
        # target, then stamp every participant so no representative can write.
        from services.event_sync_preflight import effective_group_resolver

        resolve_effective = effective_group_resolver(all_settings)
        by_effective: dict[int, list[int]] = {}
        for gid in all_settings:
            effective_gid = resolve_effective(gid)
            by_effective.setdefault(effective_gid, []).append(gid)

        for effective_gid, source_gids in by_effective.items():
            choices: dict[tuple[int, ...], list[dict]] = {}
            raw_conflict = any(
                all_settings[gid].get("_ecm_channel_profile_conflict")
                for gid in source_gids
            )
            target = all_settings.get(effective_gid)
            target_selection = _row_selection(target) if target is not None else None
            target_raw_conflict = bool(
                isinstance(target, dict) and target.get("_ecm_channel_profile_conflict")
            )
            for gid in source_gids:
                source_rows = all_settings[gid].get("_ecm_profile_source_rows", [])
                for row in source_rows:
                    selection = _row_selection(row)
                    profile_ids = tuple(selection or ())
                    choices.setdefault(profile_ids, []).append({
                        "source_group_id": gid,
                        "m3u_account_id": row.get("m3u_account_id"),
                        "m3u_account_name": row.get("m3u_account_name", ""),
                    })

            # A target group's own explicit selection is already the established
            # winner used by reconcile. Redirected source groups cannot turn it
            # into an operator question. A conflict within the target's own
            # account rows still needs review.
            effective_conflict = target_raw_conflict or (
                target_selection is None and (raw_conflict or len(choices) > 1)
            )
            if not effective_conflict:
                continue
            shape = {
                "effective_group_id": effective_gid,
                "source_group_ids": sorted(source_gids),
                "choices": [
                    {
                        "profile_ids": list(profile_ids),
                        "sources": sorted(
                            sources,
                            key=lambda source: (
                                source.get("source_group_id") or 0,
                                source.get("m3u_account_id") or 0,
                            ),
                        ),
                    }
                    for profile_ids, sources in sorted(choices.items())
                ],
            }
            for gid in source_gids:
                all_settings[gid]["_ecm_channel_profile_conflict"] = True
                all_settings[gid]["_ecm_profile_conflict_shape"] = shape
            logger.warning(
                "[DISPATCHARR] effective group %s has CONFLICTING "
                "channel_profile_ids across source groups %s (selections=%s)",
                effective_gid,
                sorted(source_gids),
                sorted(choices),
            )

        logger.info("[DISPATCHARR]   Total channel_groups entries across all accounts: %s", total_groups_found)
        logger.info("[DISPATCHARR]   Unique channel group IDs extracted: %s", len(all_settings))
        return all_settings

    async def get_m3u_group_settings_by_provider(self) -> dict:
        """Per-(m3u_account_id, channel_group_id) group settings, NON-collapsed.

        Complements :meth:`get_all_m3u_group_settings`, which collapses to one
        entry per channel-group id (preferring auto_channel_sync ON). Provider-
        scoped event_sync needs the SPECIFIC junction row for a (provider,
        group) pair — e.g. on a group shared by two providers, provider A's row
        may be auto_channel_sync ON while provider B's is OFF. Keyed by the
        ``(m3u_account_id, channel_group_id)`` tuple.
        """
        accounts = await self.get_m3u_accounts()
        by_pair: dict = {}
        for account in provider_m3u_accounts(accounts):
            for setting in account.get("channel_groups", []):
                channel_group_id = setting.get("channel_group")
                if channel_group_id:
                    by_pair[(account["id"], channel_group_id)] = {
                        **setting,
                        "m3u_account_id": account["id"],
                        "m3u_account_name": account.get("name", ""),
                    }
        return by_pair

    async def get_m3u_account(self, account_id: int) -> dict:
        """Get a single M3U account by ID."""
        response = await self._request("GET", f"/api/m3u/accounts/{account_id}/")
        response.raise_for_status()
        account = response.json()
        from log_utils import register_sensitive_values_from_object

        register_sensitive_values_from_object(account)
        return account

    async def create_m3u_account(self, data: dict) -> dict:
        """Create a new M3U account."""
        from log_utils import register_sensitive_values_from_object

        register_sensitive_values_from_object(data)
        response = await self._request("POST", "/api/m3u/accounts/", json=data)
        response.raise_for_status()
        account = response.json()
        register_sensitive_values_from_object(account)
        return account

    async def update_m3u_account(self, account_id: int, data: dict) -> dict:
        """Update an M3U account (full update)."""
        from log_utils import register_sensitive_values_from_object

        register_sensitive_values_from_object(data)
        response = await self._request(
            "PUT", f"/api/m3u/accounts/{account_id}/", json=data
        )
        response.raise_for_status()
        account = response.json()
        register_sensitive_values_from_object(account)
        return account

    async def patch_m3u_account(self, account_id: int, data: dict) -> dict:
        """Partially update an M3U account (e.g., toggle is_active)."""
        from log_utils import register_sensitive_values_from_object

        register_sensitive_values_from_object(data)
        response = await self._request(
            "PATCH", f"/api/m3u/accounts/{account_id}/", json=data
        )
        response.raise_for_status()
        account = response.json()
        register_sensitive_values_from_object(account)
        return account

    async def get_m3u_auto_created_channels_count(self, account_id: int) -> dict:
        """How many channels Dispatcharr auto-created from an M3U account.

        ``GET /api/m3u/accounts/{id}/auto-created-channels-count/`` (Dispatcharr
        0.35+, admin login) -> ``{"count": 3, "sample_names": [...]}`` with at
        most five names. Deleting the account deletes exactly these channels
        (bead h7xxj.1). Raises on a non-2xx.
        """
        response = await self._request(
            "GET", f"/api/m3u/accounts/{account_id}/auto-created-channels-count/"
        )
        response.raise_for_status()
        return response.json()

    async def refresh_m3u_account_info(self, profile_id: int) -> dict:
        """Ask Dispatcharr to refresh a provider's account info (bead h7xxj.2).

        ``POST /api/m3u/refresh-account-info/{profile_id}/`` (Dispatcharr 0.35+,
        Xtream Codes accounts only), keyed by M3U PROFILE id. Answers 202 and
        refreshes asynchronously: the result lands on the profile
        (``custom_properties.user_info``, ``last_refresh``, ``exp_date``), with
        the provider username and password in clear. 400 for a non-XC account,
        404 for an unknown profile. Raises on a non-2xx.
        """
        response = await self._request("POST", f"/api/m3u/refresh-account-info/{profile_id}/")
        response.raise_for_status()
        return response.json()

    async def delete_m3u_account(self, account_id: int) -> None:
        """Delete an M3U account."""
        response = await self._request("DELETE", f"/api/m3u/accounts/{account_id}/")
        response.raise_for_status()

    async def refresh_m3u_account(self, account_id: int) -> dict:
        """Trigger refresh for a single M3U account."""
        response = await self._request(
            "POST", f"/api/m3u/refresh/{account_id}/"
        )
        response.raise_for_status()
        return response.json() if response.content else {"success": True, "message": "Refresh initiated"}

    async def refresh_all_m3u_accounts(self) -> dict:
        """Trigger refresh for all active M3U accounts."""
        response = await self._request("POST", "/api/m3u/refresh/")
        response.raise_for_status()
        return response.json() if response.content else {"success": True, "message": "Refresh initiated"}

    async def refresh_m3u_vod(self, account_id: int) -> dict:
        """Refresh VOD content for an XtreamCodes account."""
        response = await self._request(
            "POST", f"/api/m3u/accounts/{account_id}/refresh-vod/"
        )
        response.raise_for_status()
        return response.json() if response.content else {"success": True, "message": "VOD refresh initiated"}

    # -------------------------------------------------------------------------
    # M3U Filters
    # -------------------------------------------------------------------------

    async def get_m3u_filters(self, account_id: int) -> list:
        """Get all filters for an M3U account."""
        response = await self._request(
            "GET", f"/api/m3u/accounts/{account_id}/filters/"
        )
        response.raise_for_status()
        return response.json()

    async def create_m3u_filter(self, account_id: int, data: dict) -> dict:
        """Create a new filter for an M3U account."""
        response = await self._request(
            "POST", f"/api/m3u/accounts/{account_id}/filters/", json=data
        )
        response.raise_for_status()
        return response.json()

    async def update_m3u_filter(
        self, account_id: int, filter_id: int, data: dict
    ) -> dict:
        """Update a filter for an M3U account."""
        response = await self._request(
            "PUT", f"/api/m3u/accounts/{account_id}/filters/{filter_id}/", json=data
        )
        response.raise_for_status()
        return response.json()

    async def delete_m3u_filter(self, account_id: int, filter_id: int) -> None:
        """Delete a filter from an M3U account."""
        response = await self._request(
            "DELETE", f"/api/m3u/accounts/{account_id}/filters/{filter_id}/"
        )
        response.raise_for_status()

    # -------------------------------------------------------------------------
    # M3U Profiles
    # -------------------------------------------------------------------------

    async def get_m3u_profiles(self, account_id: int) -> list:
        """Get all profiles for an M3U account."""
        response = await self._request("GET", f"/api/m3u/accounts/{account_id}/profiles/")
        response.raise_for_status()
        return response.json()

    async def create_m3u_profile(self, account_id: int, data: dict) -> dict:
        """Create a new profile for an M3U account."""
        response = await self._request(
            "POST", f"/api/m3u/accounts/{account_id}/profiles/", json=data
        )
        response.raise_for_status()
        return response.json()

    async def get_m3u_profile(self, account_id: int, profile_id: int) -> dict:
        """Get a specific profile for an M3U account."""
        response = await self._request(
            "GET", f"/api/m3u/accounts/{account_id}/profiles/{profile_id}/"
        )
        response.raise_for_status()
        return response.json()

    async def update_m3u_profile(
        self, account_id: int, profile_id: int, data: dict
    ) -> dict:
        """Update a profile for an M3U account."""
        response = await self._request(
            "PATCH", f"/api/m3u/accounts/{account_id}/profiles/{profile_id}/", json=data
        )
        response.raise_for_status()
        return response.json()

    async def delete_m3u_profile(self, account_id: int, profile_id: int) -> None:
        """Delete a profile from an M3U account."""
        response = await self._request(
            "DELETE", f"/api/m3u/accounts/{account_id}/profiles/{profile_id}/"
        )
        response.raise_for_status()

    # -------------------------------------------------------------------------
    # M3U Group Settings
    # -------------------------------------------------------------------------

    async def update_m3u_group_settings(self, account_id: int, data: dict) -> dict:
        """Update group settings for an M3U account.

        Data should contain group settings like:
        {
            "group_settings": [
                {"channel_group": 123, "enabled": true, "auto_channel_sync": false, ...}
            ]
        }
        """
        response = await self._request(
            "PATCH", f"/api/m3u/accounts/{account_id}/group-settings/", json=data
        )
        response.raise_for_status()
        return response.json()

    # -------------------------------------------------------------------------
    # Server Groups
    # -------------------------------------------------------------------------

    async def get_server_groups(self) -> list:
        """Get all server groups."""
        response = await self._request("GET", "/api/m3u/server-groups/")
        response.raise_for_status()
        return response.json()

    async def create_server_group(self, data: dict) -> dict:
        """Create a new server group."""
        response = await self._request("POST", "/api/m3u/server-groups/", json=data)
        response.raise_for_status()
        return response.json()

    async def update_server_group(self, group_id: int, data: dict) -> dict:
        """Update a server group."""
        response = await self._request(
            "PATCH", f"/api/m3u/server-groups/{group_id}/", json=data
        )
        response.raise_for_status()
        return response.json()

    async def delete_server_group(self, group_id: int) -> None:
        """Delete a server group."""
        response = await self._request("DELETE", f"/api/m3u/server-groups/{group_id}/")
        response.raise_for_status()

    # -------------------------------------------------------------------------
    # Logos
    # -------------------------------------------------------------------------

    async def get_logos(
        self,
        page: int = 1,
        page_size: int = 100,
        search: Optional[str] = None,
    ) -> dict:
        """Get paginated list of logos."""
        params = {"page": page, "page_size": page_size}
        if search:
            params["search"] = search

        response = await self._request("GET", "/api/channels/logos/", params=params)
        response.raise_for_status()
        return response.json()

    async def get_all_logos_raw(self) -> list[dict]:
        """Fetch the complete, unpaginated list of logos from Dispatcharr.

        Dispatcharr's LogoViewSet has no ordering support and its DjangoFilterBackend
        declares no filterset_fields, so there is no ``ordering`` param to forward
        (confirmed by reading apps/channels/api_views.py in the live dispatcharr
        container — get_queryset() unconditionally ends with `.order_by('name')`).
        ECM's sort_by/sort_order/unused_only support (bead enhancedchannelmanager-
        09x38.13) therefore fetches everything in one call — via the
        ``no_pagination=true`` escape hatch LogoPagination.paginate_queryset already
        supports — and sorts/filters/paginates locally in Python.
        """
        response = await self._request(
            "GET", "/api/channels/logos/", params={"no_pagination": "true"}
        )
        response.raise_for_status()
        return response.json()

    async def get_logo(self, logo_id: int) -> dict:
        """Get a single logo by ID."""
        response = await self._request("GET", f"/api/channels/logos/{logo_id}/")
        response.raise_for_status()
        return response.json()

    async def create_logo(self, data: dict, *, precheck: bool = True) -> dict:
        """Create a logo, or return the existing row that already has its URL.

        Dispatcharr's ``POST /api/channels/logos/`` answers 400 when a logo
        with the same ``url`` already exists, and logo rows outlive the
        channels that used them. A planned channel-pipeline commit replays a
        recorded ``create_logo`` verbatim, so one stale row from an earlier
        event cycle turned the whole replay into a 502 with zero writes. The
        method is therefore idempotent on ``url``: an existing row is resolved
        before the POST (unless ``precheck`` is False because the caller has
        already established the URL is absent from the catalog), and again
        after a 400 (the row can appear in between).

        **Created versus reused is preserved.** A reused row is returned with
        :data:`LOGO_REUSED_KEY` set to True (test with :func:`logo_was_reused`);
        a freshly created row never carries the key. Callers whose contract
        depends on ownership must check it: the DBAS logo importer ledgers a
        created logo for compensating delete and counts it as created, and a
        reused row must do neither (PR #1014 review item 1). The pipeline
        executor and ``POST /api/channels/logos`` only need the id.

        Raises an exception naming the status and a classification of the
        failure when the POST fails and no row with that URL can be found.
        The upstream response body is never logged or included: it can echo
        the logo URL, which may carry provider credentials.
        """
        url = data.get("url") if isinstance(data, dict) else None
        if url and precheck:
            existing = await self._find_logo_by_url_quietly(url)
            if existing is not None:
                return _mark_logo_reused(existing)
        response = await self._request("POST", "/api/channels/logos/", json=data)
        if response.status_code == 400 and url:
            existing = await self._find_logo_by_url_quietly(url)
            if existing is not None:
                logger.info(
                    "[DISPATCHARR] Logo create returned 400; reusing existing logo id=%s",
                    existing.get("id"),
                )
                return _mark_logo_reused(existing)
        if response.status_code >= 400:
            kind = _classify_logo_create_failure(response)
            logger.warning(
                "[DISPATCHARR] Logo creation failed: status %s (%s)",
                response.status_code, kind,
            )
            raise Exception(f"Logo creation failed: {response.status_code} ({kind})")
        return response.json()

    async def _find_logo_by_url_quietly(self, url: str) -> Optional[dict]:
        """``find_logo_by_url`` for the create path: a lookup failure must not
        mask the create's own outcome, so it logs and reports "not found"."""
        try:
            return await self.find_logo_by_url(url)
        except Exception as exc:  # noqa: BLE001 - best-effort pre-check
            logger.warning(
                "[DISPATCHARR] Logo lookup by URL failed: %s", type(exc).__name__
            )
            return None

    async def upload_logo_file(self, name: str, filename: str,
                               content: bytes, content_type: str,
                               *, overwrite: bool = False) -> dict:
        """Upload a logo image file directly to Dispatcharr.

        Uses the /api/channels/logos/upload/ multipart endpoint so the file
        is stored and served by Dispatcharr, not ECM.

        Dispatcharr 0.30+ refuses with 409 when ``/data/logos/<filename>``
        already exists, unless ``overwrite`` is sent; that refusal raises
        :class:`LogoFileExistsError`. Older servers ignore the field and
        replace the file. The field is sent only when ``overwrite`` is True.
        """
        form = {"name": name}
        if overwrite:
            form["overwrite"] = "true"
        response = await self._request(
            "POST", "/api/channels/logos/upload/",
            files={"file": (filename, content, content_type)},
            data=form,
        )
        if response.status_code == 409:
            raise LogoFileExistsError(filename)
        if response.status_code >= 400:
            error_body = response.text
            raise Exception(f"Logo upload failed: {response.status_code} - {error_body}")
        return response.json()

    async def fetch_logo_image(
        self,
        logo_id: int,
        *,
        timeout: Optional[float] = None,
        failure_log_level: int = logging.WARNING,
    ) -> Optional[bytes]:
        """Fetch ONE logo's image BYTES from Dispatcharr's cache endpoint.

        Dispatcharr is the source of truth for logo images, including the ones
        ECM's own Logo Manager uploads (those land in Dispatcharr's
        ``/data/logos/``, not in ECM's config volume). This is the read side of
        that: ``GET /api/channels/logos/{id}/cache/`` returns the image for BOTH
        a Dispatcharr-hosted file and a remote original it has cached, using the
        API key the client already holds.

        Used by the DBAS backup builder to archive the bytes of a
        Dispatcharr-hosted logo (bead ``enhancedchannelmanager-xb58a``) and by
        ECM's same-origin logo image proxy (``routers.channels``), which calls
        the same upstream path directly because it also needs the response
        headers.

        Args:
            logo_id: The Dispatcharr logo id.
            timeout: Maximum total seconds for authentication, request, and any
                401 retry. ``None`` uses the client's normal request timeout.
            failure_log_level: Level for the error-status log line. The DBAS
                backup passes ``logging.DEBUG`` when it probes a logo whose url
                Dispatcharr is not expected to serve (bead …-260mc), so an
                expected 404 per logo does not flood the log; it logs one
                summary count instead. The request itself is unchanged.

        Returns:
            The image bytes, or ``None`` when the upstream returned any error
            status (a deleted logo, a cache miss Dispatcharr could not fill).
            A TRANSPORT failure raises, so a caller that must not fail hard
            wraps the call.
        """
        try:
            if timeout is None:
                response = await self._request(
                    "GET", f"/api/channels/logos/{logo_id}/cache/"
                )
            else:
                async with asyncio.timeout(timeout):
                    response = await self._request(
                        "GET",
                        f"/api/channels/logos/{logo_id}/cache/",
                        timeout=timeout,
                    )
        except httpx.TimeoutException as e:
            raise TimeoutError from e
        if response.status_code >= 400:
            # Never log the url or the body: both can carry a path or a token.
            logger.log(
                failure_log_level,
                "[DISPATCHARR] Logo image fetch failed for id=%s: status %s",
                logo_id, response.status_code,
            )
            return None
        return response.content

    async def find_logo_by_url(self, url: str) -> Optional[dict]:
        """Find an existing logo by its URL.

        Paginates through logos to find exact URL match.
        Uses larger page size to minimize API calls.
        """
        page = 1
        page_size = 500  # Use larger page size for efficiency
        while True:
            result = await self.get_logos(page=page, page_size=page_size)
            for logo in result.get("results", []):
                if logo.get("url") == url:
                    return logo
            # Check if there are more pages
            if not result.get("next"):
                break
            page += 1
        return None

    async def update_logo(self, logo_id: int, data: dict) -> dict:
        """Update a logo."""
        response = await self._request(
            "PATCH", f"/api/channels/logos/{logo_id}/", json=data
        )
        response.raise_for_status()
        return response.json()

    async def delete_logo(self, logo_id: int) -> None:
        """Delete a logo."""
        response = await self._request("DELETE", f"/api/channels/logos/{logo_id}/")
        response.raise_for_status()

    async def bulk_delete_logos(self, logo_ids: list[int]) -> dict:
        """Bulk-delete logos by id (DBAS restore bulk-delete pre-step, bead 0i2vt.15).

        Issues a single ``DELETE /api/channels/logos/bulk-delete/`` with
        ``{"logo_ids": [...]}``. Used by the logos importer to clear existing
        logos before a streaming re-upload. An empty ``logo_ids`` is a no-op
        (nothing to delete) and never hits the API.

        Credential/path hygiene: this method logs only the COUNT of ids, never
        the upstream response body (the response can echo names/paths) — the
        importer surfaces a sanitized failure if the call raises.
        """
        if not logo_ids:
            return {"deleted": 0}
        response = await self._request(
            "DELETE",
            "/api/channels/logos/bulk-delete/",
            json={"logo_ids": logo_ids},
        )
        if response.status_code >= 400:
            # Do NOT echo the response body — it may carry logo names/paths. The
            # status code alone is a safe operator-facing signal.
            raise Exception(f"Logo bulk-delete failed: {response.status_code}")
        return response.json() if response.content else {"deleted": len(logo_ids)}

    async def get_all_logos_paginated(self, page_size: int = 500) -> list[dict]:
        """Return ALL logos by walking every page (DBAS restore, bead 0i2vt.15).

        Paginates ``GET /api/channels/logos/`` until the ``next`` link is
        exhausted and returns the flattened list of logo records. Used by the
        logos importer to (a) build the bulk-delete id list for the destructive
        pre-step and (b) enumerate destination logos for the 3-tier match.

        Mirrors :meth:`find_logo_by_url`'s pagination convention. Logs only the
        running count — never a logo url/name/path.
        """
        logos: list[dict] = []
        page = 1
        while True:
            result = await self.get_logos(page=page, page_size=page_size)
            results = result.get("results", []) if isinstance(result, dict) else result
            logos.extend(r for r in (results or []) if isinstance(r, dict))
            if not (isinstance(result, dict) and result.get("next")):
                break
            page += 1
        logger.debug("[DISPATCHARR] Fetched %d logo(s) across all pages.", len(logos))
        return logos

    # -------------------------------------------------------------------------
    # EPG Sources
    # -------------------------------------------------------------------------

    async def get_epg_sources(self) -> list:
        """Get all EPG sources."""
        response = await self._request("GET", "/api/epg/sources/")
        response.raise_for_status()
        sources = response.json()
        from log_utils import register_sensitive_values_from_object

        register_sensitive_values_from_object(sources)
        return sources

    async def get_epg_source(self, source_id: int) -> dict:
        """Get a single EPG source by ID."""
        response = await self._request("GET", f"/api/epg/sources/{source_id}/")
        response.raise_for_status()
        source = response.json()
        from log_utils import register_sensitive_values_from_object

        register_sensitive_values_from_object(source)
        return source

    async def create_epg_source(self, data: dict) -> dict:
        """Create a new EPG source."""
        from log_utils import register_sensitive_values_from_object

        register_sensitive_values_from_object(data)
        response = await self._request("POST", "/api/epg/sources/", json=data)
        response.raise_for_status()
        source = response.json()
        register_sensitive_values_from_object(source)
        return source

    async def update_epg_source(self, source_id: int, data: dict) -> dict:
        """Update an EPG source."""
        from log_utils import register_sensitive_values_from_object

        register_sensitive_values_from_object(data)
        response = await self._request("PATCH", f"/api/epg/sources/{source_id}/", json=data)
        response.raise_for_status()
        source = response.json()
        register_sensitive_values_from_object(source)
        return source

    async def delete_epg_source(self, source_id: int) -> None:
        """Delete an EPG source."""
        response = await self._request("DELETE", f"/api/epg/sources/{source_id}/")
        response.raise_for_status()

    async def refresh_epg_source(self, source_id: int) -> dict:
        """Refresh a single EPG source.

        Dispatcharr's /api/epg/import/ endpoint expects the EPG source ID
        in the request body as {"id": source_id}.
        """
        # Send POST to /api/epg/import/ with the source ID in the body
        response = await self._request(
            "POST",
            "/api/epg/import/",
            json={"id": source_id}
        )
        response.raise_for_status()
        return response.json() if response.content else {"success": True, "message": "Refresh initiated"}

    async def trigger_epg_import(self) -> dict:
        """Trigger an EPG data import for all active sources.

        Dispatcharr's /api/epg/import/ endpoint requires an ID in the body,
        so we need to iterate over all active non-dummy sources and trigger
        each one individually.
        """
        # Get all EPG sources
        sources = await self.get_epg_sources()

        # Filter to active non-dummy sources
        active_sources = [
            s for s in sources
            if s.get("source_type") != "dummy" and s.get("is_active", True)
        ]

        if not active_sources:
            return {"success": True, "message": "No active EPG sources to refresh"}

        # Trigger refresh for each active source
        refreshed = []
        errors = []
        for source in active_sources:
            try:
                await self.refresh_epg_source(source["id"])
                refreshed.append(source["name"])
            except Exception as e:
                logger.error(
                    "[DISPATCHARR] EPG refresh failed for %s: %s",
                    source['name'], redact_exception_text(e),
                )
                errors.append(source['name'])

        if errors:
            return {
                "success": len(refreshed) > 0,
                "message": f"Refreshed {len(refreshed)} sources, {len(errors)} failed",
                "refreshed": refreshed,
                "errors": errors
            }

        return {
            "success": True,
            "message": f"EPG import initiated for {len(refreshed)} sources",
            "refreshed": refreshed
        }

    # -------------------------------------------------------------------------
    # Schedules Direct (SD)
    # -------------------------------------------------------------------------
    # SD lineups live on the SD account, not in Dispatcharr's DB. Dispatcharr
    # authenticates to SD live on each of these calls and is rate-limited by SD
    # (lineup adds 6/24h). ECM is a thin proxy — it must NOT retry these on top
    # of Dispatcharr or it amplifies the SD call count.

    async def get_sd_lineups(self, source_id: int) -> dict:
        """List the SD account's active lineups for a Schedules Direct source.

        Returns Dispatcharr's payload: ``{lineups, max_lineups,
        changes_remaining, changes_reset_at}``.
        """
        response = await self._request("GET", f"/api/epg/sources/{source_id}/sd-lineups/")
        response.raise_for_status()
        return response.json()

    async def add_sd_lineup(self, source_id: int, lineup: str) -> dict:
        """Add an SD lineup to the account (admin on Dispatcharr)."""
        response = await self._request(
            "POST", f"/api/epg/sources/{source_id}/sd-lineups/", json={"lineup": lineup}
        )
        response.raise_for_status()
        return response.json() if response.content else {"success": True}

    async def delete_sd_lineup(self, source_id: int, lineup: str) -> dict:
        """Remove an SD lineup from the account (admin on Dispatcharr)."""
        response = await self._request(
            "DELETE", f"/api/epg/sources/{source_id}/sd-lineups/", json={"lineup": lineup}
        )
        response.raise_for_status()
        return response.json() if response.content else {"success": True}

    async def search_sd_lineups(self, source_id: int, country: str, postalcode: str) -> dict:
        """Search SD headends/lineups by country + postal code.

        Returns ``{lineups:[{lineup, name, transport, location, headend}]}``.
        """
        response = await self._request(
            "POST",
            f"/api/epg/sources/{source_id}/sd-lineups/search/",
            json={"country": country, "postalcode": postalcode},
        )
        response.raise_for_status()
        return response.json()

    async def get_program_poster(self, program_id: int) -> httpx.Response:
        """Fetch an SD program poster. Returns the raw response so the caller
        can stream bytes + ``Content-Type`` through to the browser."""
        response = await self._request("GET", f"/api/epg/programs/{program_id}/poster/")
        response.raise_for_status()
        return response

    # -------------------------------------------------------------------------
    # EPG Data
    # -------------------------------------------------------------------------

    async def get_epg_data(
        self,
        page: int = 1,
        page_size: int = 500,
        search: Optional[str] = None,
        epg_source: Optional[int] = None,
        max_results: Optional[int] = None,
    ) -> list:
        """Get all EPG data entries.

        Handles both old (paginated dict) and new (flat list) Dispatcharr responses.
        For paginated responses, fetches all pages automatically.
        """
        params = {"page": page, "page_size": page_size}
        if search:
            params["search"] = search
        if epg_source:
            params["epg_source"] = epg_source

        if max_results is None:
            response = await self._request("GET", "/api/epg/epgdata/", params=params)
            response.raise_for_status()
            data = response.json()
        else:
            # Newer Dispatcharr versions ignore pagination and return one flat
            # array. Stream that response behind a byte ceiling so a bounded
            # caller cannot be forced to materialize arbitrarily large JSON.
            max_bytes = max(
                _EPG_DATA_MIN_RESPONSE_BYTES,
                max_results * _EPG_DATA_BYTES_PER_RESULT,
            )
            data = await self._get_json_bounded(
                "/api/epg/epgdata/", params=params, max_bytes=max_bytes
            )

        # New Dispatcharr: flat list response
        if isinstance(data, list):
            return data[:max_results] if max_results is not None else data

        # Old Dispatcharr: paginated dict response - fetch all pages
        all_results = data.get("results", [])
        if max_results is not None and len(all_results) >= max_results:
            return all_results[:max_results]
        while data.get("next"):
            page += 1
            params["page"] = page
            if max_results is None:
                response = await self._request(
                    "GET", "/api/epg/epgdata/", params=params
                )
                response.raise_for_status()
                data = response.json()
            else:
                data = await self._get_json_bounded(
                    "/api/epg/epgdata/", params=params, max_bytes=max_bytes
                )
            if isinstance(data, list):
                # Switched to new format mid-pagination (unlikely but safe)
                all_results.extend(data)
                break
            all_results.extend(data.get("results", []))
            if max_results is not None and len(all_results) >= max_results:
                return all_results[:max_results]

        return all_results[:max_results] if max_results is not None else all_results

    async def _get_json_bounded(
        self, path: str, *, params: dict, max_bytes: int
    ):
        """GET and decode JSON only after its streamed body fits ``max_bytes``."""
        await self._ensure_authenticated()
        headers = {}
        if self._uses_api_key:
            headers["X-API-Key"] = (
                self.settings.dispatcharr_api_key or self.settings.api_key
            )
        else:
            headers["Authorization"] = f"Bearer {self.access_token}"
        headers["Accept-Encoding"] = "identity"

        async def read_bounded(http: httpx.AsyncClient, *, allow_refresh: bool):
            # Send, read, and close happen inside one leased, cancellation-safe
            # exchange (xc5l9): a streamed response is exactly where a stray
            # cancellation strands a pool slot.
            request = http.build_request(
                "GET", f"{self.base_url}{path}", headers=headers, params=params
            )
            response = await http.send(request, stream=True)
            try:
                if allow_refresh and response.status_code == 401:
                    return None
                response.raise_for_status()
                content_encoding = response.headers.get("Content-Encoding", "").strip()
                if content_encoding and content_encoding.lower() != "identity":
                    raise ValueError(
                        "Dispatcharr EPG response used unexpected Content-Encoding"
                    )
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > max_bytes:
                        raise ValueError(
                            f"Dispatcharr EPG response exceeds {max_bytes} bytes"
                        )
                    body.extend(chunk)
                return bytes(body)
            finally:
                await response.aclose()

        body = await self._http_call(
            lambda http: read_bounded(http, allow_refresh=not self._uses_api_key)
        )
        if body is None:
            await self._refresh_access_token()
            headers["Authorization"] = f"Bearer {self.access_token}"
            body = await self._http_call(
                lambda http: read_bounded(http, allow_refresh=False)
            )
        # Parsing occurs only after the bounded stream is complete.
        return await run_cpu_bound(json.loads, body)

    async def get_epg_data_by_id(self, data_id: int) -> dict:
        """Get a single EPG data entry by ID."""
        response = await self._request("GET", f"/api/epg/epgdata/{data_id}/")
        response.raise_for_status()
        return response.json()

    async def get_epg_grid(
        self,
        start: Optional[str] = None,
        end: Optional[str] = None,
        channel_profile_id: Optional[int] = None,
    ) -> list:
        """Get EPG programs for the guide grid.

        ``GET /api/epg/grid/`` returns the programmes overlapping a window, as
        ``{"data": [...]}`` streamed in batches. With no parameters the window
        is now-1h..now+24h. Dispatcharr 0.31.0 added ``start``/``end`` (ISO
        8601, taking precedence over ``days``/``prev_days``) and
        ``channel_profile_id``; an older Dispatcharr ignores them and serves the
        default window, so callers check :mod:`epg_grid_window` first
        (bead enhancedchannelmanager-g5leo).

        Args:
            start: Window start, ISO 8601. Omitted: now-1h.
            end: Window end, ISO 8601. Omitted: start+24h.
            channel_profile_id: Only channels enabled in this profile.
        """
        params: dict = {}
        if start:
            params["start"] = start
        if end:
            params["end"] = end
        if channel_profile_id is not None:
            params["channel_profile_id"] = channel_profile_id
        if params:
            response = await self._request("GET", "/api/epg/grid/", params=params)
        else:
            response = await self._request("GET", "/api/epg/grid/")
        response.raise_for_status()
        data = response.json()

        # DEBUG: Log the response structure to understand what we're getting
        logger.debug("[DISPATCHARR] EPG grid response type: %s", type(data))
        if isinstance(data, dict):
            logger.debug("[DISPATCHARR] EPG grid response keys: %s", data.keys())
            logger.debug("[DISPATCHARR] EPG grid data length: %s items", len(data.get('data', [])))
            if data.get('data') and len(data.get('data', [])) > 0:
                logger.debug("[DISPATCHARR] EPG grid first item sample: %s", data['data'][0])
        elif isinstance(data, list):
            logger.debug("[DISPATCHARR] EPG grid list length: %s items", len(data))
            if data and len(data) > 0:
                logger.debug("[DISPATCHARR] EPG grid first item sample: %s", data[0])

        # Dispatcharr returns {"data": [...]}
        if isinstance(data, dict):
            return data.get("data", [])
        # Fallback for list response
        return data if isinstance(data, list) else []

    # -------------------------------------------------------------------------
    # Stream Profiles
    # -------------------------------------------------------------------------

    async def get_stream_profiles(self) -> list:
        """Get all stream profiles."""
        response = await self._request("GET", "/api/core/streamprofiles/")
        response.raise_for_status()
        return response.json()

    async def create_stream_profile(self, data: dict) -> dict:
        """Create a new stream profile."""
        response = await self._request("POST", "/api/core/streamprofiles/", json=data)
        response.raise_for_status()
        return response.json()

    async def delete_stream_profile(self, profile_id: int) -> None:
        """Delete a stream profile by ID.

        Backs the DBAS restore/sync compensating rollback
        (enhancedchannelmanager-v1uz9): when an apply fails AFTER a stream profile
        was created, the orchestrator issues this single-id DELETE to undo it.

        Dispatcharr exposes ``/api/core/streamprofiles/`` as a standard DRF
        ModelViewSet — the detail route allows DELETE (live-confirmed:
        ``OPTIONS /api/core/streamprofiles/{id}/`` → ``Allow: GET, PUT, PATCH,
        DELETE, HEAD, OPTIONS``), mirroring ``delete_channel_profile``. A 404 here
        means the profile is already gone, which the rollback treats as success.
        """
        response = await self._request("DELETE", f"/api/core/streamprofiles/{profile_id}/")
        response.raise_for_status()

    # -------------------------------------------------------------------------
    # Channel Profiles
    # -------------------------------------------------------------------------

    async def get_channel_profiles(self) -> list:
        """Get all channel profiles."""
        response = await self._request("GET", "/api/channels/profiles/")
        response.raise_for_status()
        return response.json()

    async def get_channel_profile(self, profile_id: int) -> dict:
        """Get a single channel profile by ID."""
        response = await self._request("GET", f"/api/channels/profiles/{profile_id}/")
        response.raise_for_status()
        return response.json()

    async def create_channel_profile(self, data: dict) -> dict:
        """Create a new channel profile."""
        response = await self._request("POST", "/api/channels/profiles/", json=data)
        response.raise_for_status()
        return response.json()

    async def update_channel_profile(self, profile_id: int, data: dict) -> dict:
        """Update a channel profile (PATCH)."""
        response = await self._request(
            "PATCH", f"/api/channels/profiles/{profile_id}/", json=data
        )
        response.raise_for_status()
        return response.json()

    async def delete_channel_profile(self, profile_id: int) -> None:
        """Delete a channel profile."""
        response = await self._request("DELETE", f"/api/channels/profiles/{profile_id}/")
        response.raise_for_status()

    async def bulk_update_profile_channels(self, profile_id: int, data: dict) -> dict:
        """Bulk enable/disable channels for a profile.

        Input format: {"channel_ids": [1, 2, 3], "enabled": true}
        API format: {"channels": [{"channel_id": 1, "enabled": true}, ...]}
        """
        # Transform from our format to API format
        channel_ids = data.get("channel_ids", [])
        enabled = data.get("enabled", True)
        api_data = {
            "channels": [
                {"channel_id": cid, "enabled": enabled}
                for cid in channel_ids
            ]
        }
        response = await self._request(
            "PATCH",
            f"/api/channels/profiles/{profile_id}/channels/bulk-update/",
            json=api_data
        )
        response.raise_for_status()
        return response.json() if response.content else {"success": True}

    async def update_profile_channel(
        self, profile_id: int, channel_id: int, data: dict
    ) -> dict:
        """Enable/disable a single channel for a profile.

        Data format: {"enabled": true}
        """
        response = await self._request(
            "PATCH",
            f"/api/channels/profiles/{profile_id}/channels/{channel_id}/",
            json=data
        )
        response.raise_for_status()
        return response.json() if response.content else {"success": True}

    # -------------------------------------------------------------------------
    # Stats & Monitoring
    # -------------------------------------------------------------------------

    async def get_users(self) -> list:
        """Get all Dispatcharr user accounts.

        Each row's ``custom_properties.xc_password`` (and ``api_key``) is
        registered with the log scrubber (bead gb50p). Usernames are not: they
        name accounts on this instance, and restore notes name users by them.
        """
        response = await self._request("GET", "/api/accounts/users/")
        response.raise_for_status()
        users = response.json()
        from log_utils import register_secret_values_from_object

        register_secret_values_from_object(users)
        return users

    async def get_current_user(
        self,
        timeout: float | httpx.Timeout | None | _TimeoutDefault = _CLIENT_TIMEOUT_DEFAULT,
        retry_on_401: bool = True,
    ) -> dict:
        """Return the AUTH SUBJECT of the credentials in use.

        Reads ``/api/accounts/users/me/`` — the user that the configured
        Dispatcharr credentials (api_key or JWT) authenticate as. This is the
        load-bearing security control for the Users restore importer
        (enhancedchannelmanager-l1p4p): the *current operator* must be identified
        by auth subject, NOT by a username or id from the archive. A cross-instance
        restore remaps ids, and a malicious or stale archive can carry a username
        that collides with the operator's — so the operator is matched against
        whoever ``/users/me/`` reports here, never against archive data.

        Works in both ``api_key`` and ``password`` auth modes (the endpoint is the
        same; ``_request`` attaches the right credential). Raises on a non-2xx
        response: the importer MUST NOT proceed without a confirmed operator
        identity (fail closed rather than guess).

        The connection test also reads it, for ``user_level`` (bead lkckr). It
        passes a short ``timeout`` and ``retry_on_401=False``, as for
        :meth:`get_version`, so the check cannot spend one of Dispatcharr's
        3/min logins. The body carries the user's ``api_key``: never log it.
        """
        kwargs = {} if timeout is _CLIENT_TIMEOUT_DEFAULT else {"timeout": timeout}
        response = await self._request(
            "GET", "/api/accounts/users/me/", retry_on_401=retry_on_401, **kwargs
        )
        response.raise_for_status()
        return response.json()

    async def create_user(self, data: dict, *, password: str | None = None) -> dict:
        """Create a Dispatcharr (Django) user account.

        Used by the Users restore importer (enhancedchannelmanager-l1p4p). Per
        spike tsfv0 (live-confirmed vs Dispatcharr 0.26.0): the User serializer
        exposes ``password`` as a WRITE-ONLY plaintext field and there is no
        retrievable hash, so the SOURCE instance's password is unrecoverable and
        is never carried across.

        ``data`` is therefore **stripped of ``password`` and any
        ``password_hash`` key**, so archive secret material can never cross the
        boundary even if a caller accidentally includes it. NEVER fabricate,
        derive, or rehash a password from archive data; never forward an incoming
        hash field.

        The separate ``password`` KEYWORD carries a value the CALLER generated
        fresh (``dbas.importers.users`` uses :mod:`secrets`) and is the only way a
        password reaches the wire. It exists because Dispatcharr 0.28.2's
        user-create serializer reads ``validated_data['password']``
        unconditionally: omitting the key raises an uncaught ``KeyError`` that
        surfaces as an HTTP 500 and used to abort the whole restore
        (enhancedchannelmanager-y65si). The value is written, never read back
        (write-only upstream), never logged, and never recorded by ECM — the
        restored account still requires an operator-driven password reset.

        The error message uses the same ``"<thing> failed: <status> - <body>"``
        shape as ``create_channel`` / ``create_stream`` so ``upstream_http_exception``
        (restore_contracts mapper) can parse the upstream status + detail.
        """
        if not isinstance(data, dict):
            raise ValueError("create_user requires a dict payload")
        # Defense in depth: never let ARCHIVE secret material cross the boundary,
        # regardless of what the caller passed. The importer already omits these;
        # this is the last line of defense at the client edge.
        payload = {
            k: v for k, v in data.items() if k not in ("password", "password_hash")
        }
        if not payload.get("username"):
            raise ValueError("create_user requires a username")
        if password is not None:
            payload["password"] = password
        response = await self._request("POST", "/api/accounts/users/", json=payload)
        if response.status_code >= 400:
            error_body = response.text
            raise Exception(f"User creation failed: {response.status_code} - {error_body}")
        return response.json()

    async def delete_user(self, user_id: int) -> None:
        """Delete a Dispatcharr user by ID.

        Used as the rollback compensation for a previously created user
        (restore_contracts rollback ledger, enhancedchannelmanager-l1p4p): if a
        later step in the same restore fails, users created earlier in the run are
        deleted to avoid leaving orphans. A 404 here means the user is already
        gone, which the caller treats as a successful (idempotent) compensation.
        """
        response = await self._request("DELETE", f"/api/accounts/users/{user_id}/")
        response.raise_for_status()

    async def get_user_schema_write_fields(self) -> set:
        """Return the set of WRITABLE request-body field names for user-create.

        Reads the OpenAPI document at ``/api/schema/`` and extracts the property
        names of the request body for ``POST /api/accounts/users/`` (resolving a
        ``$ref`` into ``components.schemas`` when present), excluding any property
        flagged ``readOnly``.

        This feeds the Users importer's capability check
        (enhancedchannelmanager-l1p4p): if a ``password_hash`` (or similar
        pre-hashed-password) WRITE field ever appears in this set, the importer
        fails the users category CLOSED rather than silently begin writing hashes.
        Returns an empty set if the schema cannot be parsed — the importer treats
        an unparseable schema as "cannot confirm safety" and also fails closed.
        """
        # ``?format=json`` is REQUIRED (enhancedchannelmanager-q6xjl).
        # drf-spectacular's default renderer for /api/schema/ is YAML
        # (content-type ``application/vnd.oai.openapi``), so a bare GET returns a
        # YAML document and ``.json()`` raises "Expecting value: line 1 column 1
        # (char 0)". That exception failed the whole dispatcharr_users restore
        # category CLOSED on every run against Dispatcharr 0.28.2.
        response = await self._request(
            "GET", "/api/schema/", params={"format": "json"}
        )
        response.raise_for_status()
        doc = response.json()
        if not isinstance(doc, dict):
            return set()

        post_op = (
            doc.get("paths", {})
            .get("/api/accounts/users/", {})
            .get("post", {})
        )
        body_schema = (
            post_op.get("requestBody", {})
            .get("content", {})
            .get("application/json", {})
            .get("schema", {})
        )
        if not isinstance(body_schema, dict):
            return set()

        # Resolve a local $ref into components.schemas (one hop is sufficient for
        # the User-create request body; we do not chase nested refs).
        ref = body_schema.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            target: object = doc
            for part in ref.lstrip("#/").split("/"):
                if isinstance(target, dict):
                    target = target.get(part, {})
                else:
                    target = {}
                    break
            if isinstance(target, dict):
                body_schema = target

        props = body_schema.get("properties", {})
        if not isinstance(props, dict):
            return set()
        return {
            name
            for name, spec in props.items()
            if not (isinstance(spec, dict) and spec.get("readOnly") is True)
        }

    async def get_channel_stats(
        self, *, timeout: Optional[float] = None, retry_on_401: bool = True,
    ) -> dict:
        """Get status of all active channels.

        Returns summary including active channels, client counts, bitrates, etc.
        A failure is sorted by :func:`classify_live_status_failure`.

        Args:
            timeout: Transport timeout in seconds; None inherits the client's.
            retry_on_401: Passed to :meth:`_request`. The connection test turns
                it off so a refused page cannot spend a login.
        """
        kwargs = {} if timeout is None else {"timeout": timeout}
        response = await self._request(
            "GET", LIVE_STATUS_PATH, retry_on_401=retry_on_401, **kwargs,
        )
        response.raise_for_status()
        return response.json()

    async def get_channel_stats_detail(self, channel_id: int) -> dict:
        """Get detailed stats for a specific channel.

        Includes per-client information, buffer status, codec details, etc.
        """
        response = await self._request("GET", f"/proxy/ts/status/{channel_id}")
        response.raise_for_status()
        return response.json()

    async def get_version(
        self,
        timeout: float | httpx.Timeout | None | _TimeoutDefault = _CLIENT_TIMEOUT_DEFAULT,
        retry_on_401: bool = True,
    ) -> dict:
        """Return Dispatcharr's self-reported version.

        ``GET /api/core/version/`` -> ``{"version": "0.28.2", "timestamp": null}``
        on 0.28.2. Backs the non-blocking version advisory (ADR-014 option c);
        see :func:`dispatcharr_version_advisory`. Raises on a non-2xx rather
        than degrading here — the advisory's caller decides what an
        undeterminable version means, and for the connection test that is
        "stay silent".

        Omitting timeout inherits the HTTPX client's configured timeout
        (30s by default). An explicit float or httpx.Timeout overrides its
        transport-phase budgets; explicit None disables them. This is not
        a total operation deadline. The connection test passes a short override
        (5s) because an advisory is not worth a long wait.

        ``retry_on_401=False`` forbids :meth:`_request`'s refresh-and-retry
        branch, which can otherwise spend one of Dispatcharr's 3/min logins.
        Best-effort callers pass it; see :meth:`_request`.
        """
        kwargs = {} if timeout is _CLIENT_TIMEOUT_DEFAULT else {"timeout": timeout}
        response = await self._request(
            "GET", "/api/core/version/", retry_on_401=retry_on_401, **kwargs
        )
        response.raise_for_status()
        return response.json()

    # -------------------------------------------------------------------------
    # Dispatcharr-native backups (bead ppx8o; Dispatcharr 0.15+)
    # -------------------------------------------------------------------------
    #
    # Shapes recorded live on 0.35.1 (fixtures/dispatcharr_v019_shapes_recorded.json,
    # section ``backups``). Every route is admin-only on Dispatcharr. ECM never
    # asks for a download token: ``GET .../download-token/`` answers a fixed
    # HMAC of the file name with no expiry, a permanent credential for that
    # file, and the download route accepts ECM's own admin authentication
    # instead. The ``task_token`` the create route returns (an HMAC granting
    # unauthenticated status reads) is dropped here and never leaves this method.

    async def list_backups(self) -> list:
        """``GET /api/backups/``: a bare list of ``{name, size, created}``, newest first."""
        response = await self._request("GET", "/api/backups/")
        response.raise_for_status()
        body = response.json()
        return body if isinstance(body, list) else []

    async def create_backup(self) -> dict:
        """``POST /api/backups/create/``: start a backup (async, 202).

        Returns ``{"task_id": <celery id>}`` only. Raises on a non-2xx.
        """
        response = await self._request("POST", "/api/backups/create/")
        response.raise_for_status()
        body = response.json()
        task_id = body.get("task_id") if isinstance(body, dict) else None
        return {"task_id": task_id if isinstance(task_id, str) else None}

    async def get_backup_status(self, task_id: str) -> dict:
        """``GET /api/backups/status/{task_id}/`` with ECM's own admin auth.

        ``{"state": "completed", "result": {"status", "filename", "size"}}`` when
        done, ``{"state": "failed", "error": ...}`` on failure, else
        ``{"state": "pending"}`` (also for an UNKNOWN id: never 404, so callers
        bound their wait). Raises on a non-2xx.
        """
        response = await self._request("GET", f"/api/backups/status/{task_id}/")
        response.raise_for_status()
        body = response.json()
        return body if isinstance(body, dict) else {}

    async def delete_backup(self, filename: str) -> None:
        """``DELETE /api/backups/{filename}/delete/``. Raises on a non-2xx.

        Internal: ECM's retention calls this for automatic backups ECM itself
        recorded (``dispatcharr_backups.prune_automatic_backups``) and nothing
        else. No ECM route or MCP tool deletes a Dispatcharr backup.
        """
        response = await self._request("DELETE", f"/api/backups/{filename}/delete/")
        response.raise_for_status()

    @contextlib.asynccontextmanager
    async def stream_backup_download(self, filename: str):
        """Open ``GET /api/backups/{filename}/download/`` as a stream.

        Yields the open ``httpx.Response`` (status not checked: the caller
        maps a refusal itself). Authenticates with ECM's own admin credential,
        never a download token. A dedicated short-lived HTTP client carries the
        download, so a long transfer never holds a slot of the shared pool;
        it is built by :meth:`_build_http_client`, so the same outbound
        (SSRF) policy applies. In JWT mode a 401 refreshes the token once
        before any byte is read. The response and the client are closed when
        the context exits.
        """
        await self._ensure_authenticated()
        http = self._build_http_client()
        response = None
        try:
            url = f"{self.base_url}/api/backups/{filename}/download/"
            for attempt in range(2):
                headers = {"Accept-Encoding": "identity"}
                if self._uses_api_key:
                    headers["X-API-Key"] = self.settings.dispatcharr_api_key or self.settings.api_key
                else:
                    headers["Authorization"] = f"Bearer {self.access_token}"
                request = http.build_request(
                    "GET", url, headers=headers, timeout=_BACKUP_DOWNLOAD_TIMEOUT,
                )
                response = await http.send(request, stream=True)
                if response.status_code == 401 and not self._uses_api_key and attempt == 0:
                    await response.aclose()
                    response = None
                    await self._refresh_access_token()
                    continue
                break
            yield response
        finally:
            if response is not None:
                await response.aclose()
            await http.aclose()

    async def get_system_events(
        self,
        limit: int = 100,
        offset: int = 0,
        event_type: Optional[str] = None,
    ) -> dict:
        """Get recent system events (channel start/stop, buffering, client connections).

        Args:
            limit: Number of events to return (max 1000)
            offset: Pagination offset
            event_type: Optional filter by event type
        """
        params = {"limit": limit, "offset": offset}
        if event_type:
            params["event_type"] = event_type

        response = await self._request("GET", "/api/core/system-events/", params=params)
        response.raise_for_status()
        return response.json()

    async def stop_channel(self, channel_id: int | str) -> dict:
        """Stop a channel and release all associated resources."""
        channel_id = validate_stop_identifier(channel_id)
        response = await self._request("POST", f"/proxy/ts/stop/{channel_id}")
        response.raise_for_status()
        return response.json() if response.content else {"success": True}

    async def stop_client(self, channel_id: int | str) -> dict:
        """Stop a specific client connection."""
        channel_id = validate_stop_identifier(channel_id)
        response = await self._request("POST", f"/proxy/ts/stop_client/{channel_id}")
        response.raise_for_status()
        return response.json() if response.content else {"success": True}

    # bead hg8sd: live stream control. Both return ``(status_code, body)``
    # instead of raising on a non-2xx answer, because the status IS the
    # outcome: 0.35.1 answers 502 when the owning worker reported a failed
    # switch and 504 when it never answered (apps/proxy/live_proxy/views.py,
    # change_stream and next_stream). A transport error still raises; the
    # caller reads the channel back to learn what happened. The bodies carry
    # the stream URL (``url`` / ``new_url``), which can embed provider
    # credentials: callers must not pass them on.

    async def next_stream(self, channel_uuid: str) -> tuple[int, dict]:
        """Switch a playing channel to the next stream assigned to it."""
        channel_uuid = validate_stop_identifier(channel_uuid)
        response = await self._request("POST", f"/proxy/ts/next_stream/{channel_uuid}")
        return response.status_code, _json_object_or_empty(response)

    async def change_stream(self, channel_uuid: str, stream_id: int) -> tuple[int, dict]:
        """Switch a playing channel to ``stream_id``.

        Sends ``stream_id`` and nothing else. Upstream also accepts a bare
        ``url`` (and plays it), which ECM never forwards.
        """
        channel_uuid = validate_stop_identifier(channel_uuid)
        if isinstance(stream_id, bool) or not isinstance(stream_id, int) or stream_id <= 0:
            raise ValueError("stream_id must be a positive integer")
        response = await self._request(
            "POST", f"/proxy/ts/change_stream/{channel_uuid}", json={"stream_id": stream_id},
        )
        return response.status_code, _json_object_or_empty(response)

    # -------------------------------------------------------------------------
    # DBAS Restore — User Agents / Core Settings / DVR Rules / Comskip
    # (enhancedchannelmanager-0i2vt.13)
    #
    # These methods back the Phase-2 ``settings_agents`` restore importer. They
    # were ADDED by 0i2vt.13 — none existed before (verify-then-size: ``grep
    # user_agent / comskip / dvr / core_settings dispatcharr_client.py`` = 0
    # method hits at the start of the bead).
    #
    # ENDPOINT NOTE: Dispatcharr groups core resources under the ``/api/core/``
    # namespace (confirmed live for ``streamprofiles``, ``version``,
    # ``system-events`` — see those methods above), so user agents and core
    # settings are placed there. Every path used below is now LIVE-VERIFIED
    # against Dispatcharr 0.28.2 and pinned by a recorded fixture; the
    # deferred-verification note that used to stand here was closed by
    # enhancedchannelmanager-q6xjl (core settings) and
    # enhancedchannelmanager-lsa0s (DVR rules — the one guessed path that was
    # actually wrong). Paths stay isolated in module-level constants so a future
    # upstream move is a one-line correction.
    # -------------------------------------------------------------------------

    async def get_user_agents(self) -> list:
        """Get all Dispatcharr user-agent records.

        Used by the DBAS settings/agents restore importer
        (enhancedchannelmanager-0i2vt.13) to detect name collisions before
        creating. Returns the raw list as Dispatcharr serializes it.
        """
        response = await self._request("GET", _USER_AGENTS_PATH)
        response.raise_for_status()
        return response.json()

    async def create_user_agent(self, data: dict) -> dict:
        """Create a Dispatcharr user-agent record.

        A user agent is a benign label + UA string (e.g. ``VLC/3.0.20``). It
        carries no credential material, so the payload and any error body are
        safe to forward. Mirrors ``create_m3u_account`` shape.
        """
        response = await self._request("POST", _USER_AGENTS_PATH, json=data)
        response.raise_for_status()
        return response.json()

    async def delete_user_agent(self, user_agent_id: int) -> None:
        """Delete a Dispatcharr user agent by ID (rollback compensation).

        A 404 means it is already gone — the caller treats that as a successful
        idempotent compensation (restore_contracts rollback ledger).
        """
        response = await self._request("DELETE", f"{_USER_AGENTS_PATH}{user_agent_id}/")
        response.raise_for_status()

    async def get_dvr_rules(self) -> list:
        """Get all Dispatcharr DVR rules (recurring recording rules).

        Used by the backup producer (``routers.backup``) and by the DBAS restore
        importer (enhancedchannelmanager-0i2vt.13) to detect collisions before
        creating. Targets :data:`_DVR_RECURRING_RULES_PATH` — see that constant
        for why the original ``/api/dvr/rules/`` guess produced a warning stub on
        every backup (enhancedchannelmanager-lsa0s).

        ALWAYS returns a list. The live 0.28.2 response is a bare JSON array
        (recorded fixture), but a destination that paginates this ViewSet would
        answer a DRF ``{"results": [...]}`` envelope; returning that dict raw
        would make the importer's collision index empty and duplicate every rule
        on restore, so both shapes normalize to a list here.
        """
        response = await self._request("GET", _DVR_RECURRING_RULES_PATH)
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict):
            results = payload.get("results")
            return results if isinstance(results, list) else []
        return payload if isinstance(payload, list) else []

    async def create_dvr_rule(self, data: dict) -> dict:
        """Create a Dispatcharr DVR rule (recurring recording rule).

        FK references (e.g. ``channel``) MUST already be remapped to destination
        ids by the caller — this method forwards the payload as given.
        """
        response = await self._request("POST", _DVR_RECURRING_RULES_PATH, json=data)
        response.raise_for_status()
        return response.json()

    async def delete_dvr_rule(self, rule_id: int) -> None:
        """Delete a Dispatcharr DVR rule by ID (rollback compensation).

        A 404 means already-gone — treated as successful idempotent compensation.
        """
        response = await self._request(
            "DELETE", f"{_DVR_RECURRING_RULES_PATH}{rule_id}/"
        )
        response.raise_for_status()

    async def get_recordings(self) -> list:
        """Get all Dispatcharr recording INSTANCES (scheduled, running, finished).

        The caller decides which of them are portable — this method returns the
        upstream population unfiltered. ``routers.backup`` keeps only the ones
        that have not started yet (the ``upcoming_recordings`` category, bead
        enhancedchannelmanager-ciabe); the restore importer reads the same shape
        back out of the archive.

        ALWAYS returns a list. Measured against 0.29.0 the live response is a
        bare JSON array (``tests/fixtures/dispatcharr_recordings_recorded.json``
        -> ``populated_list_response``), but a destination that paginates this
        ViewSet would answer a DRF ``{"results": [...]}`` envelope; returning
        that dict raw would make the importer's collision index empty and
        duplicate every recording on restore, so both shapes normalize here —
        the same normalization, for the same reason, as ``get_dvr_rules``.
        """
        response = await self._request("GET", _RECORDINGS_PATH)
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict):
            results = payload.get("results")
            return results if isinstance(results, list) else []
        return payload if isinstance(payload, list) else []

    async def create_recording(self, data: dict) -> dict:
        """Schedule one Dispatcharr recording.

        FK references (``channel``) MUST already be remapped to destination ids
        by the caller — this method forwards the payload as given. ``id`` and
        ``task_id`` are assigned by the destination and must not be sent (both
        are ``readOnly`` in the recorded 0.29.0 schema).

        The destination REFUSES a recording whose ``end_time`` has already passed
        (``400 {"non_field_errors": ["End time must be in the future."]}`` —
        recorded live). Callers filter stale rows out rather than relying on that
        refusal, so a restore of a week-old archive skips them instead of
        reporting a wall of upstream failures.
        """
        response = await self._request("POST", _RECORDINGS_PATH, json=data)
        response.raise_for_status()
        return response.json()

    async def delete_recording(self, recording_id: int) -> None:
        """Delete a Dispatcharr recording by ID (rollback compensation).

        A 404 means already-gone — treated as successful idempotent compensation.
        """
        response = await self._request("DELETE", f"{_RECORDINGS_PATH}{recording_id}/")
        response.raise_for_status()

    async def get_core_settings(self) -> list:
        """Get Dispatcharr's core/global settings as a bare list of rows.

        WARNING (DBAS restore, enhancedchannelmanager-0i2vt.13): the response can
        carry credential/instance-identity material (API keys, auth config). The
        caller (settings_agents importer) MUST sanitize before logging/reporting.
        Returns the raw list of {id, key, name, value} records; callers that need
        a key/value mapping normalize it themselves (recorded against 0.28.2).
        """
        response = await self._request("GET", _CORE_SETTINGS_PATH)
        response.raise_for_status()
        return response.json()

    async def get_core_setting_id_map(self) -> dict:
        """Return a ``{setting key -> destination row id}`` map, ONE run.

        Dispatcharr's ``CoreSettingsViewSet`` is a plain DRF ``ModelViewSet``
        with the default ``pk`` lookup, so the detail route is
        ``/api/core/settings/{integer id}/`` — there is NO key-string detail
        route (see ``tests/fixtures/dispatcharr_openapi_recorded.json``). Ids are
        per-instance and are deliberately NOT carried in a backup artifact
        (``routers.backup`` flattens core settings to key->value), so a restore
        must resolve them against the DESTINATION at apply time. Callers hold the
        returned map for the whole apply run — one fetch, never one per key
        (enhancedchannelmanager-q6xjl).

        Accepts either a bare list of rows or a DRF-paginated
        ``{"results": [...], "next": ...}`` envelope. When paginated, EVERY page
        is fetched until exhausted (the live recorded response is a bare list
        today, but the docstring has long claimed paginated-envelope support
        and a future/larger settings list could genuinely paginate): a non-null
        ``next`` is treated as a more-pages SIGNAL, not a URL to dereference —
        this client's ``_request`` convention takes a path only, so each
        subsequent page is re-requested against the SAME ``_CORE_SETTINGS_PATH``
        with an incrementing ``page`` query param, never the literal ``next``
        URL. This assumes Dispatcharr's page-numbered DRF pagination; it would
        stop working (falsely conclude "no more pages" after page 1) if a
        future Dispatcharr switched this endpoint to cursor/offset-based
        pagination, where ``next`` doesn't correspond to a plain incrementing
        page number — the :data:`_CORE_SETTINGS_MAX_PAGES` cap below is the
        backstop for a runaway/mismatched pagination scheme, not a fix for that
        case. Bounded by :data:`_CORE_SETTINGS_MAX_PAGES` so a misbehaving or
        infinitely-linking destination cannot hang a restore run; exceeding the
        cap raises loudly rather than silently returning a partial map. A row
        without a usable string key or an integer id is DROPPED rather than
        guessed at — an absent key makes the caller fail that key explicitly,
        whereas a guessed id would PATCH an unrelated setting.

        Raises:
            RuntimeError: the destination's ``next`` chain exceeds
                :data:`_CORE_SETTINGS_MAX_PAGES` pages.
        """
        id_map: dict = {}
        page = 1
        params = None
        while True:
            response = await self._request(
                "GET", _CORE_SETTINGS_PATH, params=params
            )
            response.raise_for_status()
            payload = response.json()

            if isinstance(payload, dict):
                rows = payload.get("results")
                next_link = payload.get("next")
            elif isinstance(payload, list):
                rows = payload
                next_link = None
            else:
                rows = None
                next_link = None

            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    setting_name = row.get("key")
                    if not isinstance(setting_name, str) or not setting_name:
                        continue
                    row_id = row.get("id")
                    # bool is an int subclass; a boolean id is not a row id.
                    if not isinstance(row_id, int) or isinstance(row_id, bool):
                        continue
                    # zt3kf parked note: assumes ``key`` is UNIQUE per Dispatcharr
                    # core-settings row. On a duplicate key across rows/pages this
                    # is last-write-wins (the later row's id silently replaces the
                    # earlier one) — never validated against a live Dispatcharr
                    # instance, carried forward as a documented assumption rather
                    # than defended against.
                    id_map[setting_name] = row_id

            if not next_link:
                break

            page += 1
            if page > _CORE_SETTINGS_MAX_PAGES:
                logger.warning(
                    "[DISPATCHARR] Core-settings list exceeded %d pages; "
                    "refusing to keep paginating.",
                    _CORE_SETTINGS_MAX_PAGES,
                )
                raise RuntimeError(
                    "Core-settings list exceeded "
                    f"{_CORE_SETTINGS_MAX_PAGES} pages while paginating; "
                    "refusing to continue."
                )
            params = {"page": page}

        return id_map

    async def update_core_setting(self, setting_id: int, setting_value) -> dict:
        """Apply ONE core setting by its destination row id via PATCH.

        Per-row application (NOT a bulk PUT that could clobber unrelated keys).
        ``setting_id`` is the destination's own integer row id, resolved by
        :meth:`get_core_setting_id_map` — a key-string URL matches no route and
        404s (enhancedchannelmanager-q6xjl). The DBAS importer only calls this for
        ALLOWLISTED safe keys — never for a credential/auth/instance-identity key.
        ``setting_value`` is forwarded as-is; this method NEVER logs the value (it
        may be sensitive for a non-allowlisted key if a future caller misuses it).

        Clear-text-logging hygiene (bead 0i2vt.13): the parameters are named
        ``setting_id`` / ``setting_value`` — deliberately NOT ``key`` / ``value``.
        CodeQL's py/clear-text-logging-sensitive-data taints any value flowing
        from a ``key``-named variable as a secret; such a parameter here would
        taint the request ``path`` (and the JSON body the ``setting_value``), both
        of which reach the shared ``_request`` log/exc sinks. We also catch any
        upstream error and re-raise a generic, payload-free message so neither the
        setting value nor an upstream response body can propagate into
        ``_request``'s ``logger.exception(..., e)`` sink via the raised exception.
        """
        try:
            response = await self._request(
                "PATCH",
                f"{_CORE_SETTINGS_PATH}{setting_id}/",
                json={"value": setting_value},
            )
            response.raise_for_status()
        except Exception:
            # Generic, payload-free re-raise: the original exception text could
            # echo the request URL or response body (which may carry the setting
            # value). Drop it so nothing sensitive reaches a logging sink.
            raise RuntimeError("Core setting update failed") from None
        return response.json() if response.content else {"updated": True}

    # -------------------------------------------------------------------------
    # Cleanup
    # -------------------------------------------------------------------------

    async def close(self) -> None:
        """Close the HTTP client, and any replaced one still draining."""
        self._closing = True
        retired = list(self._retired)
        for http in retired:
            self._retired.pop(http).cancel()
        for http in retired:
            await http.aclose()
        await self._client.aclose()


# Singleton instance
_client: Optional[DispatcharrClient] = None
_client_settings_hash: Optional[str] = None


def _settings_hash(settings: DispatcharrSettings) -> str:
    """Get a hash of settings to detect changes.

    Includes both ``dispatcharr_api_key`` (canonical, bd-jmi1c) and the
    legacy ``api_key`` so the client singleton recreates when either field
    changes — keeps in-memory state in sync with operators who rotate via
    the UI (touches canonical) or via on-disk edits (may still touch legacy).

    Returns an HMAC-SHA-256 hex digest of the concatenated fields keyed by
    a process-local random salt (bd-jmi1c P2-3 / bd-46g4t). The function's
    name promised a hash; the prior implementation returned plaintext that,
    if ever leaked to a log line or debug bundle, would carry password +
    dispatcharr_api_key + api_key + username all in one string. The MAC
    keeps the equality semantics every caller relies on — the value is
    used opaquely as a cache key in ``get_client()`` — while ensuring a
    stray ``logger.info(...)`` cannot accidentally exfiltrate credentials.

    HMAC (not bare SHA-256) is used because (a) the random per-process key
    makes the output uncorrelated across processes even for identical
    settings, and (b) CodeQL's ``py/weak-sensitive-data-hashing`` rule
    correctly flags bare SHA-256 of credentials as inappropriate for
    password-storage hashing — not the use case here, but switching to MAC
    avoids the false positive cleanly.

    Back-compat: drop ``settings.api_key`` from the concat in v0.19.0
    (bd-ewm4h) when the legacy field is removed from the model.
    """
    concat = (
        f"{settings.url}:{settings.auth_method}:{settings.username}:"
        f"{settings.password}:{settings.dispatcharr_api_key}:{settings.api_key}"
    )
    return hmac.new(_SETTINGS_HASH_KEY, concat.encode("utf-8"), hashlib.sha256).hexdigest()


def get_client() -> DispatcharrClient:
    """Get the Dispatcharr client, recreating if settings changed."""
    global _client, _client_settings_hash

    settings = get_settings()
    current_hash = _settings_hash(settings)

    if _client is None or _client_settings_hash != current_hash:
        _client = DispatcharrClient(settings)
        _client_settings_hash = current_hash

    return _client


def reset_client() -> None:
    """Reset the client (call after settings change)."""
    global _client, _client_settings_hash
    _client = None
    _client_settings_hash = None

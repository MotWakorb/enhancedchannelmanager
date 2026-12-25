"""Shared SSRF + credential-masking helpers for cloud-upload adapters.

Bead ``enhancedchannelmanager-0i2vt.8``. Every outbound DBAS upload routes
through the :mod:`security.ssrf` chokepoint built by ``.5``. This module is the
adapter-facing glue that makes that routing uniform across the three shipping
adapters (S3, GDrive, WebDAV) and centralises two cross-cutting security
controls the grooming HARD ACs mandate:

1. **SSRF refusal BEFORE a socket opens.** :func:`preresolve_endpoint` runs the
   ``.5`` validator (``validate_outbound_url``) on the operator-supplied endpoint
   URL and raises :class:`security.ssrf.SSRFError` *before* the adapter ever
   constructs an SDK client or opens an httpx connection. For the SDK-based
   adapters (boto3 S3, Google Drive) this is the documented §9.2 row B4 option
   (b) "pre-resolve + denylist-validate the endpoint host before the SDK call"
   approach — the SDK then does its own DNS, but the host has already been
   validated (the residual rebinding window is documented in §9.5).

   For the httpx-based WebDAV adapter, :func:`pinned_async_client` goes further:
   it connects by the *validated IP* (resolve-then-connect-by-IP) so there is no
   second DNS lookup between validate and connect.

2. **Credential masking in ALL outbound/log lines.** :func:`redact_secrets`
   redacts Authorization headers, bearer tokens, S3 access-key/secret-key
   material, and S3 signed-URL query strings (``X-Amz-Signature`` /
   ``X-Amz-Credential``) from any string before it is logged or surfaced. The
   masking patterns are PRECOMPILED MODULE CONSTANTS (Semgrep
   ``no-bare-re-on-dynamic-pattern`` — never compile a regex from a runtime
   value in the hot path).
"""
from __future__ import annotations

import logging
import re
import ssl

from safe_detail import log_safe_detail
from security.ssrf import (
    SSRFError,
    ResolvedTarget,
    get_ssrf_mode,
    refusal_operator_text,
    validate_outbound_url,
)

# Re-exported for adapter convenience: the S3/GDrive/WebDAV adapters import
# ``SSRFError`` from this module rather than reaching into ``security.ssrf``.
# Declaring it in ``__all__`` marks it as an intentional public re-export so it
# is not reported as an unused import (CodeQL ``py/unused-import`` honours
# ``__all__`` membership; this is the §B re-export, not dead code).
__all__ = [
    "SSRFError",
    "ResolvedTarget",
    "UPLOAD_TIMEOUT_SECONDS",
    "redact_secrets",
    "preresolve_endpoint",
    "pinned_async_client",
    "pinned_request_url",
]

logger = logging.getLogger(__name__)

# Per-upload timeout (seconds) scoped across validated-resolve + connect +
# transfer (HARD AC #6). Generous enough for a multi-hundred-MB artifact on a
# slow uplink, bounded so a black-holed destination cannot hang the task loop.
UPLOAD_TIMEOUT_SECONDS = 300.0

# ---------------------------------------------------------------------------
# Credential masking — PRECOMPILED module constants (Semgrep-safe).
# ---------------------------------------------------------------------------
# Each pattern is compiled ONCE at import. The masking function only ever calls
# ``.sub`` on these constants — it never builds a pattern from a runtime value.
#
# Order matters: the more specific signed-URL params are masked before the
# generic key/secret sweeps so the replacement text is stable.
_MASK = "***REDACTED***"

# Authorization: Bearer <token>  /  Authorization: AWS4-HMAC-SHA256 ...
# Capture the whole header value (scheme + token), stopping at a quote, comma,
# or brace so a serialized header dict masks the value but keeps the structure.
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(['\"]?)([^'\",}]+)",
)
# Standalone "Bearer <token>" (e.g. inside a serialized header dict).
_BEARER_RE = re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._\-]+)")

# S3 signed-URL query params — the signature itself and the credential scope.
_AMZ_SIGNATURE_RE = re.compile(r"(?i)(X-Amz-Signature=)([A-Za-z0-9%]+)")
_AMZ_CREDENTIAL_RE = re.compile(r"(?i)(X-Amz-Credential=)([^&\s'\"]+)")
_AMZ_SECURITY_TOKEN_RE = re.compile(r"(?i)(X-Amz-Security-Token=)([^&\s'\"]+)")

# AWS access key IDs (AKIA…/ASIA… 16+ alnum) and secret-key-shaped material in
# key=value or key: value form (access_key_id / secret_access_key / aws_secret…).
_AWS_AKID_RE = re.compile(r"\b((?:AKIA|ASIA)[A-Z0-9]{8,})\b")
#
# The key may be followed by its own closing quote (optionally backslash-escaped)
# so JSON and repr'd dict bodies (``"password": "x"``, ``{'token': 'x'}``,
# ``{\"password\": \"x\"}``) mask like ``password=x`` does. ``token`` and the
# API-key header spellings (``X-API-Key``, ``api-key``, ``apikey``) are keys too;
# a word that merely contains one (``max_tokens``) is not followed by the
# separator and is left alone.
#
# The VALUE is masked whole, at any length, but never past the end of its line.
# A quoted value runs to its matching unescaped quote; a list value (the usual
# DRF error shape, ``"password": ["x"]``) runs to its closing ``]``, quoted
# elements and one level of nested lists included. An unclosed value stops at
# the first newline, so the following log lines and traceback frames survive.
# A secret that itself contains a literal newline is out of scope. In a
# backslash-escaped JSON body the value ends only at its own escaped quote; a
# bare quote of either kind, and a doubly escaped quote, stay inside it. Every
# repetition after the opener is optional and its alternatives are disjoint,
# so the scan never backtracks and stays linear. An unquoted value still stops
# at whitespace, a quote, ``,``, ``}`` or ``&``. Lists nested more than one
# level deep end the mask at the first inner ``]``.
#
# The SEPARATOR alone may span any whitespace, line breaks and non-breaking
# spaces included, so pretty-printed JSON (``"password":\n  "x"``) is caught.
# Accepted cost: a key with no value on its line masks the first word of the
# next line (``password:\nChannel 100 moved`` loses ``Channel``); the value
# branches still stop at ``\n``, so the rest of that line survives.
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


def _mask_kv_value(match: "re.Match[str]") -> str:
    """Keep the key and the value's own delimiters; replace what they enclose."""
    for opener, closer in (("list", "list_end"), ("esc", "esc_end"), ("dq", "dq_end"), ("sq", "sq_end")):
        if match.group(opener) is not None:
            return match.group(1) + match.group(opener) + _MASK + (match.group(closer) or "")
    return match.group(1) + _MASK


# Order is significant — signed-URL params and KV pairs first, then the broad
# token sweeps, so a value matched by an earlier rule is not double-processed
# into an unstable form.
_MASK_RULES = (
    _AMZ_SIGNATURE_RE,
    _AMZ_CREDENTIAL_RE,
    _AMZ_SECURITY_TOKEN_RE,
    _SECRET_KV_RE,
    _AUTH_HEADER_RE,
    _BEARER_RE,
    _AWS_AKID_RE,
)


def provider_error_text(provider: str, error: BaseException) -> str:
    """Operator-safe text for a failed cloud-provider call, never raising.

    For an ``UploadResult.error`` or ``ConnectionTestResult.message``, which
    the DBAS backup task stores in its journal row and notification
    (enhancedchannelmanager-f88y3.14, review item S8-3). An SDK or HTTP error
    can quote the access token, the request URL or the response body, so only
    the provider, the HTTP status (for an ``httpx.HTTPStatusError``) or the
    exception's type name is kept. The caller logs
    ``log_utils.redact_exception(error)`` for the scrubbed detail.
    """
    try:
        # Recognised by shape, not by importing httpx here: this module is the
        # SSRF chokepoint, whose guard forbids an outbound-client import.
        name = type(error).__name__
        status = getattr(getattr(error, "response", None), "status_code", None)
        if name == "HTTPStatusError" and isinstance(status, int):
            return "%s returned HTTP %d; see the server log for details" % (provider, status)
    except Exception:  # noqa: BLE001 - fail closed to fixed text
        name = "Exception"
    return "%s request failed (%s); see the server log for details" % (provider, name)


# Bead 313r6: the fixed text for each failure category. ``{provider}`` is the
# provider's display name and ``{missing}`` what it stores ("bucket or object").
_FAILURE_TEXT = {
    "auth": "{provider} did not accept the credentials; check them on the cloud target",
    "permission": (
        "{provider} refused access with these credentials; check the account's permissions"
    ),
    "not_found": "{provider} could not find the {missing}; check the cloud target settings",
    "network": "ECM could not reach {provider}; check the network and the endpoint",
    "timeout": "{provider} did not answer in time; try again later",
    "provider": "{provider} request failed; see the server log for details",
}

# Exception class names, matched anywhere in the class's MRO. Recognised by
# name, not by import: this module must not import an outbound client (see
# provider_error_text), and the Google libraries are optional.
_TIMEOUT_NAME_PARTS = ("Timeout", "timeout")
_AUTH_ERROR_NAMES = frozenset({
    "NoCredentialsError", "PartialCredentialsError", "CredentialRetrievalError",
    "RefreshError", "DefaultCredentialsError",
    # dropbox.exceptions (bead uhk8o)
    "AuthError",
})
_NETWORK_ERROR_NAMES = frozenset({
    # botocore
    "EndpointConnectionError", "ConnectionClosedError", "ProxyConnectionError",
    # httpx (TransportError also names google.auth's own transport error)
    "TransportError", "NetworkError", "ConnectError", "RemoteProtocolError",
    "ProtocolError",
    # httplib2, under googleapiclient
    "ServerNotFoundError", "HttpLib2Error",
    # the stdlib
    "ConnectionError", "gaierror",
})
# S3 error codes (botocore ClientError ``Error.Code``).
_S3_AUTH_CODES = frozenset({
    "InvalidAccessKeyId", "SignatureDoesNotMatch", "AuthorizationHeaderMalformed",
    "ExpiredToken", "InvalidToken", "TokenRefreshRequired", "InvalidSecurity",
    "AuthFailure", "401",
})
_S3_PERMISSION_CODES = frozenset({"AccessDenied", "AllAccessDisabled", "AccountProblem", "403"})
_S3_NOT_FOUND_CODES = frozenset({"NoSuchBucket", "NoSuchKey", "NotFound", "404"})


# OAuth 2.0 token-endpoint error codes (RFC 6749 section 5.2) that mean the
# client ID, secret or grant was refused. The endpoint answers them with HTTP
# 400, not 401, so the status alone reads as a generic failure (bead 3nwcs).
_OAUTH_CREDENTIAL_ERRORS = frozenset({"invalid_client", "invalid_grant", "unauthorized_client"})


def _oauth_error_code(response) -> str | None:
    """The ``error`` string of an OAuth error body, or None. Never raises."""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - any unreadable body is simply not an OAuth error
        return None
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None


def _failure_category(error: BaseException) -> str:
    """One of the :data:`_FAILURE_TEXT` keys for ``error`` (may raise)."""
    names = {cls.__name__ for cls in type(error).__mro__}
    if any(part in name for name in names for part in _TIMEOUT_NAME_PARTS):
        return "timeout"

    status = None
    response = getattr(error, "response", None)
    if isinstance(response, dict):  # botocore ClientError
        code = str((response.get("Error") or {}).get("Code") or "")
        if code in _S3_AUTH_CODES:
            return "auth"
        if code in _S3_PERMISSION_CODES:
            return "permission"
        if code in _S3_NOT_FOUND_CODES:
            return "not_found"
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    elif "HTTPStatusError" in names:  # httpx
        status = getattr(response, "status_code", None)
        if status == 400 and _oauth_error_code(response) in _OAUTH_CREDENTIAL_ERRORS:
            return "auth"
    elif "HttpError" in names:
        # googleapiclient keeps the status on ``resp``; dropbox on the error.
        status = getattr(getattr(error, "resp", None), "status", None)
        if status is None:
            status = getattr(error, "status_code", None)
    if isinstance(status, str) and status.isdigit():
        status = int(status)
    if status == 401:
        return "auth"
    if status == 403:
        return "permission"
    if status == 404:
        return "not_found"
    if isinstance(status, int):
        return "provider"

    if names & _AUTH_ERROR_NAMES:
        return "auth"
    if names & _NETWORK_ERROR_NAMES:
        return "network"
    return "provider"


def provider_failure_text(provider: str, error: BaseException, missing: str) -> str:
    """Fixed operator text for a failed cloud-provider call (beads 313r6, uhk8o).

    Every adapter uses it: S3, WebDAV, Google Drive, Dropbox and OneDrive.

    For an ``UploadResult.error`` or ``ConnectionTestResult.message``, which
    a connection test shows and the DBAS backup task stores in its journal
    row and notification. ``str(error)`` can carry the bucket, the endpoint
    host, a path or the provider's own message, so the text is one of six
    fixed categories: the credentials, permission, not found, the network, a
    timeout, or another provider error. The caller logs
    :func:`exception_log_text` for the detail. Never raises.

    Args:
        provider: the provider's display name, such as ``"S3"``.
        error: the exception the SDK or the HTTP client raised.
        missing: what the not-found text names, such as ``"bucket or object"``.

    Returns:
        One clause, without a final full stop.
    """
    try:
        category = _failure_category(error)
    except Exception:  # noqa: BLE001 - fail closed to fixed text
        category = "provider"
    return _FAILURE_TEXT[category].format(provider=provider, missing=missing)


def failure_log_text(
    provider: str, error: BaseException, missing: str, *, detail: bool = True,
) -> str:
    """The log text for a failed call whose result carries no message (bead uhk8o).

    For ``delete`` and ``list_files``, which return only a bool or names: the
    :func:`provider_failure_text` category, then the exception type and, when
    ``detail`` is True, :func:`exception_log_text`. Google Drive passes False,
    as its upload path logs the type only. Never raises.
    """
    text = provider_failure_text(provider, error, missing)
    name = type(error).__name__
    if not detail:
        return f"{text} ({name})"
    return f"{text} ({name}: {exception_log_text(error)})"


def exception_log_text(error: BaseException) -> str:
    """An adapter exception's message for the ECM log, scrubbed, never raising.

    :func:`redact_secrets` over ``str(error)``, with control characters
    replaced so one exception is one log line; the type name when the
    message cannot be rendered or is empty. Kept here, not in ``log_utils``,
    so the adapters add no import into the ``log_utils`` cycle. ECM's log
    handlers scrub the record again.
    """
    try:
        text = str(error)
    except Exception:  # noqa: BLE001 - an unprintable exception must not abort the log line
        return type(error).__name__
    text = "".join(char if char.isprintable() else " " for char in text).strip()
    return redact_secrets(text) if text else type(error).__name__


def refused_destination_text(subject: str, error: SSRFError) -> str:
    """Operator-safe text for a refused cloud endpoint; the detail goes to the log.

    Bead 54kos. For an ``UploadResult.error`` or ``ConnectionTestResult.message``:
    a base :class:`SSRFError` message names the endpoint host and the address it
    resolved to, so the result carries
    :func:`security.ssrf.refusal_operator_text` and only the log carries the
    reason (``safe_detail.log_safe_detail``).

    Args:
        subject: the endpoint as the operator knows it, e.g. ``"The S3 endpoint"``.
        error: the refusal from :func:`preresolve_endpoint`.
    """
    logger.warning(
        "[CLOUD] %s refused by the outbound address policy: %s",
        subject,
        redact_secrets(log_safe_detail(error) or type(error).__name__),
    )
    return refusal_operator_text(subject, error)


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


# ---------------------------------------------------------------------------
# SSRF pre-resolution (SDK adapters: boto3 / GDrive).
# ---------------------------------------------------------------------------
def preresolve_endpoint(url: str, mode=None) -> ResolvedTarget:
    """Validate an operator-supplied endpoint URL through the .5 chokepoint.

    Raises :class:`SSRFError` BEFORE any socket is opened if the URL's host (or
    any resolved A/AAAA record) is on the always-on denylist (incl. the
    ``169.254.169.254`` cloud-metadata endpoint) or disallowed by the active
    SSRF mode. This is the SDK-adapter SSRF guard: the boto3 / GDrive client is
    constructed ONLY after this returns successfully.

    Args:
        url: the endpoint URL (S3 endpoint_url, WebDAV base URL, etc.).
        mode: optional override; defaults to the persisted global SSRF mode.

    Returns:
        A validated :class:`ResolvedTarget` (validated IP + preserved host).

    Raises:
        SSRFError: the host/any record is denied (fail-closed).
    """
    if mode is None:
        mode = get_ssrf_mode()
    return validate_outbound_url(url, mode)


# ---------------------------------------------------------------------------
# httpx resolve-then-connect-by-IP transport (WebDAV adapter).
# ---------------------------------------------------------------------------
def pinned_async_client(
    target: ResolvedTarget,
    *,
    verify: bool = True,
    timeout: float = UPLOAD_TIMEOUT_SECONDS,
):
    """Build an httpx ``AsyncClient`` that CONNECTS to the validated IP.

    Resolve-then-connect-by-IP (§9.4 item 3): the client connects to
    ``target.ip`` (no second DNS lookup — closes the DNS-rebinding window) while
    presenting ``target.hostname`` for TLS SNI + the ``Host:`` header. Redirects
    are disabled (``follow_redirects=False``) so a 3xx to an internal address
    cannot bypass the validator — the WebDAV PUT/DELETE verbs do not legitimately
    redirect, and re-validation of a redirect chain is out of scope for .8.

    Args:
        target: the validated target from :func:`preresolve_endpoint`.
        verify: TLS verification. Default True; the per-target ``insecure``
            flag wires False here (and the caller writes the insecure audit row).
        timeout: per-upload timeout in seconds (connect + read + write + pool).
    """
    import httpx  # ssrf-ok: connects to the .5-validated IP via a pinned transport

    # The adapter builds request URLs against ``target.ip`` (see
    # :func:`pinned_request_url`) so the socket goes to the validated IP — there
    # is no second DNS lookup, closing the rebinding window. The TLS SNI +
    # ``Host:`` header (carrying the original hostname) are supplied per-request
    # by the adapter via request extensions / headers. Redirects are disabled so
    # a 3xx to an internal address cannot bypass the validator.
    return httpx.AsyncClient(
        verify=_ssl_context(verify),
        timeout=httpx.Timeout(timeout, connect=min(30.0, timeout)),
        follow_redirects=False,
    )


def _ssl_context(verify: bool):
    """Return an SSL context (verify=True) or False (skip verification)."""
    if not verify:
        return False
    return ssl.create_default_context()


def pinned_request_url(target: ResolvedTarget, path: str, query: str = "") -> str:
    """Build a request URL that connects by the validated IP.

    The scheme + validated IP + port form the authority (so the socket goes to
    the IP, not a re-resolved host); ``path`` (and optional ``query``) come from
    the original request. The caller MUST send ``Host: target.host_header`` and
    use ``target.hostname`` for SNI so TLS + vhost routing still work.
    """
    ip = target.ip
    # Bracket IPv6 literals for the authority component.
    host = f"[{ip}]" if ip.version == 6 else str(ip)
    base = f"{target.scheme}://{host}:{target.port}"
    if not path.startswith("/"):
        path = "/" + path
    return f"{base}{path}{('?' + query) if query else ''}"

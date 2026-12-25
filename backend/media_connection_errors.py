"""Safe diagnostics and public categories for media connection tests (m8dvz)."""

import json
import logging
import re
import ssl
import traceback
import xml.etree.ElementTree as ET

import httpx

from obfuscate import REDACTED, obfuscate_text
# outbound_refusal_message lives in security.ssrf (no project imports, so the
# Dispatcharr client imports it and OutboundRefusedError without an import
# cycle). It is used here and re-exported for the media clients.
from security.ssrf import SSRFError, outbound_refusal_message

__all__ = [
    "media_connection_error",
    "outbound_refusal_message",
    "redact_media_diagnostic",
    "redact_media_url",
]
from tls.redaction import redact_secret_values

logger = logging.getLogger(__name__)

_MEDIA_HEADER = re.compile(
    r"(\b(?:X-Emby-Token|X-Plex-Token|Authorization)[\"']?[ \t]*:[ \t]*)[^\r\n]*",
    re.IGNORECASE,
)


def redact_media_diagnostic(text: str, api_key: str) -> str:
    """Scrub media headers and known values before the shared URL controls.

    Header dumps are untrusted: discard the rest of their physical line, not
    just the first word (MediaBrowser carries quoted token parameters). Short
    keys are covered structurally, never swept out of unrelated prose.
    Process-registered credentials are swept first, as ``redact_log_diagnostic``
    sweeps them: a URL or ``key=value`` rule stops at ``&``, ``=`` or a space,
    and run before the sweep it would leave the tail of a value holding one
    (enhancedchannelmanager-ezpzc).
    """
    text = _sweep_registered_values(text)
    text = _MEDIA_HEADER.sub(lambda match: match[1] + REDACTED, text)
    text = _sweep_api_key(text, api_key)
    text = obfuscate_text(text, secrets=frozenset({api_key}) - {""})
    # The shared Authorization sweep otherwise consumes subsequent traceback
    # lines as part of an unquoted header. Keep that sweep line-local here.
    text = "\n".join(
        redact_secret_values(line, (api_key,)) for line in text.split("\n")
    )
    return text


def redact_media_url(url: str, api_key: str) -> str:
    """A media server URL for the ECM log: the real server, no credentials.

    :func:`redact_media_diagnostic` goes through the debug-bundle obfuscator,
    which replaces every host with ``example.com``, so a request line logged
    through it cannot say which server was called
    (enhancedchannelmanager-mqxyj). This keeps the scheme, host, port and path.
    The API key in any spelling, the userinfo, credential-named query values,
    an Xtream Codes path pair and every registered value are masked
    (``log_utils.redact_stored_credentials``, the rule the ECM log uses for a
    URL it keeps). Fails closed.

    Args:
        url: A request URL or an operator-typed base URL.
        api_key: The media server key or token the URL is used with.

    Returns:
        The URL with its credentials masked, or :data:`REDACTED`.
    """
    try:
        from log_utils import redact_stored_credentials

        return redact_stored_credentials(_sweep_api_key(url, api_key))
    except Exception:  # noqa: BLE001 - a diagnostic must fail closed, not leak
        return REDACTED


def _sweep_api_key(text: str, api_key: str) -> str:
    """Mask ``api_key`` literally or percent-encoded at any depth.

    Keys shorter than four characters are left to the structural rules.
    """
    if len(api_key) < 4:
        return text
    # Literal characters or UTF-8 percent bytes, with case-insensitive hex
    # only. Repeated URL quoting adds "25" at each percent, at any depth.
    # Escape every literal: a credential must never supply regex syntax.
    pattern = "".join(
        "(?:" + re.escape(char) + "|" + "".join(
            rf"%(?:25)*(?i:{re.escape(f'{byte:02x}')})" for byte in char.encode("utf-8")
        ) + ")"
        for char in api_key
    )
    return re.sub(pattern, lambda match: REDACTED, text)


def _sweep_registered_values(text: str) -> str:
    """Remove every process-registered credential spelling, as
    ``redact_log_diagnostic`` does, with the same minimum length (shorter values
    are left to the structural rules so ids and numbers survive).

    The log guards count ``redact_media_diagnostic`` as a full redactor, so it
    must not miss a secret some other subsystem registered
    (enhancedchannelmanager-f88y3.13, review item S7-6). Fails closed.
    """
    try:
        from log_utils import get_registered_sensitive_value_forms
        from obfuscate import _MIN_LITERAL_SWEEP_LENGTH

        for form in get_registered_sensitive_value_forms():
            if len(form) >= _MIN_LITERAL_SWEEP_LENGTH:
                text = text.replace(form, REDACTED)
        return text
    except Exception:  # noqa: BLE001 - a diagnostic must fail closed, not leak
        return REDACTED


def media_connection_error(exc: Exception, api_key: str, server: str = "Media") -> str:
    """Log sanitized cause detail; return only fixed operator-safe messages.

    ``server`` names the media server in a connect-time outbound-policy
    refusal (bead cl8z5); the other categories keep their generic wording.
    """
    logger.info(
        "[SETTINGS-TEST] Media connection failed: %s",
        redact_media_diagnostic("".join(traceback.format_exception(exc)), api_key),
    )
    causes: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and id(current) not in {id(c) for c in causes}:
        causes.append(current)
        current = current.__cause__ or current.__context__
    for cause in causes:
        if isinstance(cause, SSRFError):
            return outbound_refusal_message(server, cause)
    # TLS is commonly nested below both httpx and httpcore ConnectError.
    if any(isinstance(c, ssl.SSLError) for c in causes):
        return "TLS connection failed. Check the media server certificate."
    if any(isinstance(c, (httpx.TimeoutException, TimeoutError)) for c in causes):
        return "Connection timed out. Check the media server and try again."
    for cause in causes:
        if isinstance(cause, httpx.HTTPStatusError):
            if cause.response.status_code in (401, 403):
                return "Authentication failed. Check the media server credentials."
            return "Media server returned an upstream error status."
    if any(isinstance(c, (
        json.JSONDecodeError, ET.ParseError,
        httpx.DecodingError, httpx.RemoteProtocolError,
    )) for c in causes):
        return "Media server returned a malformed response."
    if any(isinstance(c, (httpx.NetworkError, ConnectionError)) for c in causes):
        return "Media server is unreachable. Check the address and network."
    return "Connection test failed. Check server logs for details."

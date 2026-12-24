"""Safe diagnostics and public categories for media connection tests (m8dvz)."""

import json
import logging
import re
import ssl
import traceback
import xml.etree.ElementTree as ET

import httpx

from obfuscate import REDACTED, obfuscate_text
from security.ssrf import DNSResolutionError, SSRFError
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
    Process-registered credentials are swept last, as ``redact_log_diagnostic``
    sweeps them.
    """
    text = _MEDIA_HEADER.sub(lambda match: match[1] + REDACTED, text)
    if len(api_key) >= 4:
        # Literal characters or UTF-8 percent bytes, with case-insensitive hex
        # only. Repeated URL quoting adds "25" at each percent, at any depth.
        # Escape every literal: a credential must never supply regex syntax.
        pattern = "".join(
            "(?:" + re.escape(char) + "|" + "".join(
                rf"%(?:25)*(?i:{re.escape(f'{byte:02x}')})" for byte in char.encode("utf-8")
            ) + ")"
            for char in api_key
        )
        text = re.sub(pattern, lambda match: REDACTED, text)
    text = obfuscate_text(text, secrets=frozenset({api_key}) - {""})
    # The shared Authorization sweep otherwise consumes subsequent traceback
    # lines as part of an unquoted header. Keep that sweep line-local here.
    text = "\n".join(
        redact_secret_values(line, (api_key,)) for line in text.split("\n")
    )
    return _sweep_registered_values(text)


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


def outbound_refusal_message(server: str, exc: SSRFError) -> str:
    """The operator-facing text for a connect-time outbound-policy refusal.

    Bead cl8z5. The Emby, Plex and Jellyfin clients check their destination on
    every request and refuse before any socket opens. The text is fixed: it
    names the server and the kind of refusal, never the URL, the address or
    the key, so it is safe in an API response, a notification and a log.

    Args:
        server: the media server's display name (``Emby``, ``Plex``, ``Jellyfin``).
        exc: the refusal raised by the ``security.ssrf`` chokepoint.

    Returns:
        A one-sentence message for the operator.
    """
    if getattr(exc, "lookup_failed", isinstance(exc, DNSResolutionError)):
        return (
            f"{server} server address could not be resolved, so no connection "
            "was made. Check the address and DNS."
        )
    return (
        f"{server} server address is refused by the outbound address policy, "
        "so no connection was made."
    )


class OutboundRefusedError(SSRFError):
    """A request refused before any connection, with fixed operator text (bead 8mpbh).

    The Dispatcharr client (REST, login provider and ``channel_stats``
    WebSocket) checks its destination on every connection, through
    ``security.stream_outbound.SSRFPinnedTransport`` or
    ``validate_outbound_target``. When that check refuses the address, or the
    lookup fails, it raises this instead of the chokepoint's own error, whose
    text names the host and address. The message is
    :func:`outbound_refusal_message`, so it is safe in an API response, a
    notification and a log; the chokepoint's reason is the ``__cause__``.

    It is an :class:`~security.ssrf.SSRFError`, which the DBAS sync and the
    stream prober already treat as ECM's own policy, and not an httpx error,
    so the retry rules for transient network faults do not repeat it. A
    transient lookup failure has already had the transport's own bounded
    retries (``stream_outbound.DNS_RETRY_DELAYS``).

    Defined here, not in ``dispatcharr_client``, because the Dispatcharr
    contract sweep refuses any class in that module with a base from
    another module.

    Args:
        server: the display name the message names (``Dispatcharr``).
        cause: the refusal raised by the ``security.ssrf`` chokepoint.

    Attributes:
        lookup_failed: True when the name did not resolve, False when the
            outbound policy refused the address.
    """

    def __init__(self, server: str, cause: SSRFError):
        self.lookup_failed = bool(
            getattr(cause, "lookup_failed", isinstance(cause, DNSResolutionError))
        )
        super().__init__(outbound_refusal_message(server, cause))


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

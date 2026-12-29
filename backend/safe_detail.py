"""Which exception text an operator surface or the ECM log may carry.

A leaf module: it imports only the standard library and ``security.ssrf`` and
``security.stream_outbound``, which import no other ECM module, not even inside
a function. So the alert methods, the cloud adapters, ``stream_user_agent``
and the probe tasks can import it at module top without an import cycle.
``stream_prober`` keeps every name here as the same object.
"""

from __future__ import annotations

from typing import Optional

from security import ssrf as _ssrf, stream_outbound as _stream_outbound
from security.ssrf import (
    DNSResolutionError,
    InvalidRedirectError,
    PublicAccountLanStreamError,
    PublicToLanRedirectError,
    RedirectLimitError,
    SchemeDowngradeError,
    SSRFError,
)


class StreamUserAgentError(RuntimeError):
    """Configuration could not be resolved; messages contain only fixed safe text.

    Raised by ``stream_user_agent``, which imports it from here.
    """


class ProbeNetworkRouteError(RuntimeError):
    """An upstream connection failure whose raw diagnostic must stay private."""


class ResolutionDetectionError(RuntimeError):
    """A resdet failure with a fixed operator-safe message."""


class ProbeRelayPolicyError(RuntimeError):
    """FFmpeg refused probe input under ECM's fixed input policy: a protocol,
    an HLS segment type, or a media format ECM does not probe.

    Raised only with a fixed message from ``stream_prober``'s
    ``_FFPROBE_DIAGNOSTIC_CATEGORIES``, selected by FFmpeg's message shape;
    ffprobe's text itself is never copied (GH #1151, bead
    enhancedchannelmanager-yupfg).
    """


class ProbeStreamContentError(RuntimeError):
    """The provider served a resource that is not the expected media type.

    Stream evidence, unlike :class:`ProbeRelayPolicyError`. Raised only with
    fixed text from ``stream_prober``'s ``_FFPROBE_DIAGNOSTIC_CATEGORIES``.
    """


# Exception types ECM RAISES ITSELF whose message is a fixed string we wrote and
# is therefore safe to show an operator (bead enhancedchannelmanager-3dn59).
#
# Classification is by exception ORIGIN, never by string-matching or scrubbing a
# message: subprocess diagnostics from ffmpeg/ffprobe can embed the provider URL
# with its credentials, so anything not on this list is reported by type only.
# Membership is tested by EXACT type rather than isinstance, so a subclass
# defined elsewhere cannot inherit the allowance on the strength of its base
# class. If a guard message ever needs to name a host, that is a deliberate
# decision at the raise site -- tests/security/test_probe_failure_diagnostics.py
# fails if one starts interpolating a URL.
OPERATOR_SAFE_EXCEPTION_TYPES: tuple = (
    # ECM's own SSRF chokepoint. Not all fixed text: the address refusals in
    # security/ssrf.py (_validate_parsed) name the hostname and the resolved
    # address. Only the log carries that message; an operator surface gets
    # SSRF_REFUSAL_OPERATOR_TEXT instead (bead sfmql, see operator_safe_detail).
    SSRFError,
    ProbeNetworkRouteError,  # raised in stream_prober, with a fixed message
    ProbeRelayPolicyError,   # raised in stream_prober, only with _FFPROBE_DIAGNOSTIC_CATEGORIES text
    ProbeStreamContentError,  # likewise
    ResolutionDetectionError,
    DNSResolutionError,
    # Raised only in security.stream_outbound, with one of two fixed
    # messages (beads 7zp2t and 5bjhu): a probe the provider sent into the
    # LAN says so by name.
    PublicToLanRedirectError,
    # Bead cwa39: a LAN stream of a public M3U account. Raised only in
    # security.stream_outbound, with PUBLIC_ACCOUNT_LAN_STREAM_REFUSED.
    PublicAccountLanStreamError,
    # Bead 6u5la: nhwb1's redirect refusals, each raised with fixed text that
    # names no URL or address (security/ssrf.py validate_redirect and
    # check_redirect_depth, security/stream_outbound.py _redirect_target).
    RedirectLimitError,
    SchemeDowngradeError,
    InvalidRedirectError,
    StreamUserAgentError,
    # Bead sfmql: the refusals whose only text is a fixed MESSAGE
    # (security.ssrf.FixedTextRefusalError), so a report shows each by name.
    _ssrf.MissingHostnameError,
    _ssrf.PolicyNotLoadedError,
    _ssrf.InvalidOutboundHostError,  # bead nnqqz: the SMTP host check
    _ssrf.InvalidOutboundPortError,
    _stream_outbound.IsolatedTransportRequiredError,
    _stream_outbound.UnparsableStreamURLError,
    _stream_outbound.StreamURLFragmentError,
    _stream_outbound.StreamURLTimeoutRewriteError,
    _stream_outbound.RtpLocalAddressError,
    _stream_outbound.RelayResourceLimitError,
    _stream_outbound.RelayPlaylistRefusedError,
    _stream_outbound.RelayManifestRefusedError,
    _stream_outbound.StreamURLEncodingError,
    _stream_outbound.StreamURLControlCharacterError,
    _stream_outbound.StreamURLMissingHostnameError,
    _stream_outbound.LocalSocketOptionError,
    _stream_outbound.SourceFilterError,
    _stream_outbound.UdpFifoSizeError,
)


# What a probe report, a task report or any other operator surface shows for a
# base SSRFError (bead sfmql). Every base raise left names a value (the denied
# address, the host, the scheme, a parse error), so its message goes to the log
# only (log_safe_detail). The named subclasses on the list above keep their own
# fixed text.
SSRF_REFUSAL_OPERATOR_TEXT = "Refused by ECM's outbound stream policy; the ECM log has the reason"


def log_safe_detail(exc: BaseException) -> Optional[str]:
    """Return ``exc``'s message for the ECM log iff its EXACT type is listed.

    See :data:`OPERATOR_SAFE_EXCEPTION_TYPES`. Returning ``None`` means the
    caller must log the exception CLASS only. A base ``SSRFError`` message may
    name a host and an address: fine in the log, never on an operator surface,
    which uses :func:`operator_safe_detail`.
    """
    if type(exc) in OPERATOR_SAFE_EXCEPTION_TYPES:
        return "".join(char if char.isprintable() else " " for char in str(exc)).strip() or None  # stored-exception-text: only the exact operator-safe types above, whose messages are ECM's own guard text
    return None


def operator_safe_detail(exc: BaseException) -> Optional[str]:
    """Return the text an operator may see for ``exc``, or None.

    A base ``SSRFError`` reads as :data:`SSRF_REFUSAL_OPERATOR_TEXT`; another
    listed type (:data:`OPERATOR_SAFE_EXCEPTION_TYPES`) reads as its own fixed
    message. Returning ``None`` means the caller must log the exception CLASS
    only and show generic text.
    """
    if type(exc) is SSRFError:
        return SSRF_REFUSAL_OPERATOR_TEXT
    return log_safe_detail(exc)

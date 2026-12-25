"""The outbound address policy for the SMTP server (bead nnqqz).

Every other operator-configured destination (webhooks, ntfy, Dispatcharr, the
media servers, M3U and EPG sources, the cloud backup targets) is held to the
policy in :mod:`security.ssrf`. The SMTP host is held to the same one:

* **Save, restore and the mode switch** check the host with
  :func:`smtp_host_refusal` or the async
  ``security.stream_outbound.validate_outbound_host_target``. As for the base
  URLs on the Settings page, a name that does not resolve is not a refusal
  there, so a mail server that is down can still be saved.
* **Every connection** (alert emails, the M3U digest, password reset, the
  Settings test) goes through :func:`open_smtp`, which checks the host again
  under the live mode, fails closed on a failed lookup, and connects to the
  checked address.

Pinning. ``smtplib`` looks the host up itself when it connects, so a name
checked first could answer a different address a moment later (DNS
rebinding). :func:`open_smtp` hands ``smtplib`` the checked IP address
instead, then puts the host name back where ``smtplib`` reads it for TLS:

* ``SMTP.starttls`` wraps the socket with ``server_hostname=self._host``, so
  the name is written to ``_host`` once the connection is open.
* ``SMTP_SSL`` wraps the socket inside ``connect``, before that write can
  happen, so it gets a context whose ``wrap_socket`` always presents the
  checked host name (:class:`_HostnamePinnedContext`).

Either way the certificate is verified against the host name the operator
typed, and SNI carries it, while the TCP connection goes only to the address
the policy checked. ``_host`` is a private ``smtplib`` attribute, read the
same way from Python 3.4 through 3.14;
``tests/security/test_nnqqz_smtp_outbound_policy.py`` drives a real
``smtplib`` client over a socket pair and fails if that changes.
"""
from __future__ import annotations

import logging
import smtplib
import ssl
from typing import Optional

from safe_detail import log_safe_detail
from security import ssrf

logger = logging.getLogger(__name__)

#: What the operator calls this destination, in refusal text.
SMTP_HOST_SUBJECT = "The SMTP host"


class _HostnamePinnedContext:
    """An ``ssl.SSLContext`` stand-in that always presents one host name.

    ``smtplib.SMTP_SSL`` passes the address it dialled as ``server_hostname``;
    this replaces it with the checked host name, so SNI and the certificate
    check use the name, not the IP address.
    """

    def __init__(self, inner: ssl.SSLContext, hostname: str):
        self._inner = inner
        self._hostname = hostname

    def wrap_socket(self, sock, *args, server_hostname=None, **kwargs):
        return self._inner.wrap_socket(sock, *args, server_hostname=self._hostname, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def smtp_host_refusal(
    host: str, port: int, mode: Optional[ssrf.SSRFMode] = None,
) -> Optional[ssrf.SSRFError]:
    """The outbound policy's refusal of an SMTP host, or None.

    For the save and the restore: a name that does not resolve is not a
    refusal here (every connection checks again and fails closed then). The
    refusal's own message names the host and address, so it goes to the log
    only; callers show :func:`security.ssrf.refusal_operator_text`. Resolves
    DNS (blocking).

    Args:
        host: the SMTP host as saved.
        port: the SMTP port as saved.
        mode: the mode to apply; ``None`` means the live one.
    """
    try:
        ssrf.validate_outbound_host(host, port, mode or ssrf.get_ssrf_mode())
    except ssrf.DNSResolutionError:
        return None
    except ssrf.SSRFError as exc:
        log_refusal("SMTP host", exc)
        return exc
    return None


def log_refusal(what: str, exc: ssrf.SSRFError) -> None:
    """Log a refused SMTP host with the chokepoint's detail (log only).

    The detail is the chokepoint's own refusal text
    (:func:`safe_detail.log_safe_detail`), which may name the host and the
    address: fine in the log, never on an operator surface. Another type is
    logged by name only.
    """
    logger.info(
        "[SMTP] %s refused by the outbound address policy: %s",
        what, log_safe_detail(exc) or type(exc).__name__,
    )


def open_smtp(
    host: str,
    port: int,
    *,
    use_ssl: bool,
    timeout: float,
    target: Optional[ssrf.ResolvedTarget] = None,
) -> smtplib.SMTP:
    """Connect to the SMTP server at the address the outbound policy checked.

    Args:
        host: the SMTP host as saved.
        port: the SMTP port.
        use_ssl: implicit TLS (``SMTP_SSL``); otherwise plain, upgraded by the
            caller's ``starttls`` if it wants.
        timeout: the socket timeout, in seconds.
        target: a target the caller already checked for this host and port
            under the live mode, off the event loop
            (``stream_outbound.validate_outbound_host_target``); ``None``
            checks here (blocking DNS).

    Returns:
        A connected ``smtplib.SMTP`` (or ``SMTP_SSL``); the caller ends it
        with :func:`close_smtp`.

    Raises:
        SSRFError: the host is refused or did not resolve; no connection made.
        smtplib.SMTPException, OSError: as ``smtplib`` raises them.
    """
    if target is None:
        try:
            target = ssrf.validate_outbound_host(host, port, ssrf.get_ssrf_mode())
        except ssrf.SSRFError as exc:
            log_refusal("SMTP host", exc)
            raise
    address = str(target.ip)
    if use_ssl:
        context = _HostnamePinnedContext(ssl.create_default_context(), target.hostname)
        server = smtplib.SMTP_SSL(address, target.port, context=context, timeout=timeout)
    else:
        server = smtplib.SMTP(address, target.port, timeout=timeout)
    # starttls() presents ``_host`` as the TLS server name (module docstring).
    server._host = target.hostname
    return server


def smtp_failure_log_text(error: BaseException) -> Optional[str]:
    """An SMTP server's refusal for the log, by reply code only (bead v6i92).

    A server's reply text can quote the recipient address, the login it
    rejected or more, and ``SMTPRecipientsRefused`` is keyed by the recipient
    addresses. So a refusal is logged as its exception type and reply code,
    without the reply text, the sender or the recipients.

    Returns:
        The log text, or ``None`` when ``error`` carries no server reply (a
        timeout, a closed connection, an unsupported extension); the caller
        then logs its usual scrubbed message, which ``smtplib`` writes itself.
    """
    try:
        if isinstance(error, smtplib.SMTPRecipientsRefused):
            codes = sorted({
                str(reply[0]) for reply in error.recipients.values()
                if isinstance(reply, tuple) and reply
            })
            count = len(error.recipients)
            return "%s: the server refused %d recipient%s (reply %s)" % (
                type(error).__name__, count, "" if count == 1 else "s",
                ", ".join(codes) or "unknown",
            )
        if isinstance(error, smtplib.SMTPResponseException):
            return "%s (reply %s)" % (type(error).__name__, error.smtp_code)
    except Exception:  # noqa: BLE001 - a malformed exception must not abort the log line
        return "%s (reply unavailable)" % type(error).__name__
    return None


def close_smtp(server: smtplib.SMTP) -> None:
    """End an SMTP session on every path, never raising (bead kvrpd).

    ``SMTP.quit`` sends QUIT and closes the socket only when the server
    answers; on a connection a failed login or send left broken, it raises and
    the socket stays open. Here a failed QUIT still closes the socket, and
    nothing raised while closing replaces the error the caller is handling.
    """
    try:
        server.quit()
    except Exception:  # noqa: BLE001 - a failed QUIT must not mask the send's own error
        try:
            server.close()
        except Exception:  # noqa: BLE001 - closing is best effort
            pass

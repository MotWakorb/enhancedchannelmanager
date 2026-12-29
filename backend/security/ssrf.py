"""SSRF chokepoint for operator-configurable outbound destinations (DBAS).

Bead ``enhancedchannelmanager-0i2vt.5``. The authoritative spec is
``docs/security/threat_model_dbas_import.md`` §9 (Addendum B), in particular
§9.4 (the validator requirements) and §9.4 item 8 (the regression corpus that
``tests/test_ssrf_guard.py`` implements).

Why this module exists
----------------------
v0.18.0 lets an authenticated admin point ECM at arbitrary outbound URLs
(S3-compatible / WebDAV *endpoint URLs*, OneDrive/Dropbox/GDrive APIs, a second
Dispatcharr instance). ECM runs inside the operator's network, so an
attacker-influenceable URL is a classic SSRF primitive: hit the cloud metadata
endpoint (``169.254.169.254``) for instance credentials, scan internal
infrastructure, or use ECM as a proxy. This module is the single validation
chokepoint every outbound DBAS request must pass through before connect.

Design (per §9.4)
-----------------
* **Standalone.** No import of the settings router (avoids the ``wlvxh`` cyclic
  import); it reads the *mode* lazily from ``config.get_settings()`` and is
  otherwise pure. Adapters (which import ``cloud_storage.types``) and the
  settings router can both import this.
* **Scheme allowlist** — only ``http`` / ``https``.
* **Always-on denylist** (BOTH modes, no opt-out, no settings key, no
  allowlist): ``0.0.0.0/8``, ``169.254.0.0/16`` (incl. IMDS ``169.254.169.254``),
  ``::``, the cloud metadata addresses inside ULA (the AWS instance-service
  range ``fd00:ec2::/32``, bead ws3fa; GCP ``fd20:ce::254``, Scaleway
  ``fd00:42::42``, Oracle Cloud ``fd00:c1::a9fe:a9fe``, exact /128s; bead
  m1s9w), NAT64 ``64:ff9b::/96`` and ``64:ff9b:1::/48`` and Teredo
  ``2001::/32`` (bead ptzqs), ``fe80::/10`` (link-local), ``fec0::/10`` (site-local), IPv4-mapped IPv6
  ``::ffff:0:0/96`` (unwrapped + re-checked against the v4 rules),
  IPv4-compatible ``::/96`` other than ``::1`` (denied whole, bead wntmc), multicast
  (``224.0.0.0/4`` / ``ff00::/8``), and three cloud host-service addresses
  outside ``169.254/16`` (bead v4ed6): ``100.100.100.200/32`` (Alibaba Cloud
  ECS metadata, inside the ``100.64/10`` LAN band), ``168.63.129.16/32``
  (Azure WireServer, a public address) and ``192.0.0.192/32`` (Oracle Cloud
  Classic metadata). These are exact /32s: Tailscale peers and its MagicDNS
  resolver (``100.100.100.100``) live in ``100.64/10``, so the range keeps
  following the toggle. Backed by the stdlib ``ipaddress``
  ``is_private`` / ``is_reserved`` / ``is_loopback`` / ``is_link_local`` /
  ``is_multicast`` properties as a **fail-closed backstop** so a future special
  range we did not enumerate is still denied.
* **Wizard-toggled band** — RFC1918 (``10/8``, ``172.16/12``, ``192.168/16``),
  RFC 6598 Shared Address Space (``100.64/10``, less the always-on
  ``100.100.100.200``), loopback (``127.0.0.0/8`` and ``::1``) and IPv6
  unique-local ``fc00::/7`` (less the metadata /128s above) are ALLOWED in
  LAN-friendly (default) and REJECTED in public-only.

  Policy: ULA follows the toggle (bead m1s9w), a deliberate change from
  §9.4, which listed ``fc00::/7`` as always-on. ULA is the IPv6
  counterpart of RFC1918: a Docker network with ``enable_ipv6`` on an
  ``fd00::/8`` subnet answers a service name with an RFC1918 A record and a
  ULA AAAA record, and with reject-if-any-record-denied an always-on ULA
  refused the whole answer, cutting ECM off from Dispatcharr and the media
  servers there.

  ``::1`` sits in the toggled band, not the always-on list (GH #754, bead
  ``0yh70``). §9.4 item 2 is self-contradictory on this point — its always-on
  bullet lists ``::1/128`` while its wizard-toggled bullet reads
  "``127.0.0.0/8`` and RFC1918 ... **+ IPv6 equivalents**" — and we resolve it
  toward the toggled bullet, for loopback ONLY, because (a) ``::1`` and
  ``127.0.0.1`` are the same trust domain (this host's own loopback
  interface), so denying one while permitting the other blocks no attacker
  capability; and (b) Docker's generated ``/etc/hosts`` maps ``localhost``
  to BOTH ``::1`` and ``127.0.0.1``, so with reject-if-any-record-denied
  (below) an always-on ``::1`` makes ``http://localhost:<port>`` unusable in
  LAN-friendly mode on every container that is not ``network_mode: host``.
  Link-local and site-local are NOT part of the toggled band.
* **Resolve-then-connect-by-IP** — resolve the hostname ONCE, validate EVERY A
  and AAAA record (any denied → reject the whole request), and return the
  validated IP so the caller connects by IP with the hostname preserved for
  TLS SNI / ``Host:``. There is no second DNS lookup between validate and
  connect.
* **Fail-closed** — DNS failure, empty resolution, or any ambiguity REJECTS.
  The Save-time base-URL check in ``routers/settings.py`` deliberately lets an
  unresolvable name through; the Emby, Plex and Jellyfin clients then fail
  closed per request through ``security.stream_outbound.SSRFPinnedTransport``
  (bead cl8z5).
* **Redirect re-validation** — :func:`validate_redirect` re-runs the full check
  on a redirect target, rejects ``https → http`` downgrades, and
  :func:`check_redirect_depth` caps the chain at :data:`MAX_REDIRECTS`.

Scheme-downgrade scope (beads ``iyvl9`` and ``yz6rv``)
-------------------------------------------------------------
The ``https → http`` refusal is the DEFAULT for every outbound path and stays
that way. Provider-media probes and direct stream previews may opt out via the
explicit :class:`SchemeDowngrade` parameter on :func:`validate_redirect`
(``ALLOW_STREAM_PROBE`` / ``ALLOW_STREAM_PREVIEW``). It is a per-call argument:
not a global flag, not a settings key, not an environment variable — so that
reading :func:`validate_redirect` tells you who is allowed to downgrade, and so
that ``grep -rn ALLOW_STREAM_PROBE`` enumerates every site that does.

Why provider media: XC providers routinely 302 an
``https://<portal>/live/<user>/<pass>/<id>.ts`` request onto a plain-HTTP edge
node, and they serve the video over HTTP at that edge regardless. Playback is
unencrypted on that hop. The scoped policy permits this provider behavior; it
does not promise that arbitrary redirect paths contain no credentials. Every other
outbound destination (cloud backup targets, EPG sources, a second Dispatcharr
instance) is a credentialed API where a downgrade IS a real loss, so those keep
the refusal.

The relaxation is narrow in a second sense: it waives ONLY the scheme-downgrade
clause. The denylist, resolve-then-connect-by-IP, redirect depth capping and
origin pinning still apply. The authenticated Dispatcharr channel proxy retains
REFUSE. Tests: ``tests/security/test_preview_provider_policy.py`` and
``tests/security/test_probe_scheme_downgrade.py``.

Seam for bead .8
----------------
:func:`validate_outbound_url` returns a :class:`ResolvedTarget` (validated IP +
preserved hostname + scheme + port). Bead .8 wires the adapters onto this:
* httpx adapters: build a client whose transport connects to
  ``target.ip`` while sending ``Host: target.hostname`` and using the hostname
  for SNI (see :func:`connect_kwargs` for the shape .8 will consume).
* SDKs that do their own DNS (boto3 S3, Google) — per §9.2 row B4 option (b),
  .8 pre-resolves via this validator and hands the SDK an IP + ``Host:``
  override (documented residual rebinding window in §9.5).

TLS posture (§9.4 item 6): callers default ``verify=True``. The per-target
``insecure=true`` flag + per-request audit row lives on the ``CloudTarget``
model (bead .4), which is not built yet — see :data:`INSECURE_FLAG_TODO`.
"""
from __future__ import annotations

import ipaddress
import logging
import socket
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Optional, Union
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

# --- TLS / insecure-flag seam (bead .4) -----------------------------------
# §9.4 item 6: verify=True is the default. The per-target ``insecure=true``
# escape hatch (and its mandatory per-request ``journal.log_entry`` with
# category='backup_outbound', tls_verified=false) belongs on the CloudTarget
# model, which bead .4 builds. Callers should default verify=True; bead .8 wires
# the per-target override + audit row. Intentionally NOT implemented here.
INSECURE_FLAG_TODO = (
    "TODO(.4/.8): per-target insecure=true + per-request audit row "
    "(journal category='backup_outbound', tls_verified=false)"
)

# Redirect chain cap (§9.4 item 4).
MAX_REDIRECTS = 5

ALLOWED_SCHEMES = ("http", "https")


class SSRFMode(str, Enum):
    """Outbound-destination policy mode (the single wizard knob, §9.4 item 7)."""

    #: RFC1918 private + 127/8 loopback ALLOWED (default — ADR-012 D4).
    LAN_FRIENDLY = "lan_friendly"
    #: RFC1918 private + loopback BLOCKED (public destinations only).
    PUBLIC_ONLY = "public_only"


class SchemeDowngrade(str, Enum):
    """Whether a caller may follow an ``https → http`` redirect.

    Bead ``enhancedchannelmanager-iyvl9``. This is a per-call argument to
    :func:`validate_redirect`, deliberately NOT a global flag or a setting: the
    only way to obtain the relaxation is to name it at the call site, which
    makes every site that has it greppable
    (``grep -rn ALLOW_STREAM_PROBE backend/``).

    The default is :data:`REFUSE` and every existing caller gets it implicitly,
    so a new outbound path cannot acquire the relaxation by accident — only by
    writing the member name.
    """

    #: Refuse the downgrade. The default, and the policy for EVERY outbound
    #: path other than explicitly opted-in provider media.
    REFUSE = "refuse"
    #: Follow the downgrade. Reserved for the stream-probe path (ffprobe /
    #: bitrate measurement / black-screen detection). See the module docstring.
    ALLOW_STREAM_PROBE = "allow_stream_probe"
    #: Provider-media preview only; never the authenticated Dispatcharr channel proxy.
    ALLOW_STREAM_PREVIEW = "allow_stream_preview"


class SSRFError(Exception):
    """Raised when an outbound URL is rejected by the SSRF chokepoint.

    The cloud-upload path treats this as a hard, fail-closed rejection. The
    message is safe to log; do NOT echo it verbatim to an unauthenticated
    surface (these are admin-only flows, so admin-facing surfacing is fine).
    """


@dataclass(frozen=True)
class ResolvedTarget:
    """A validated outbound target — the seam bead .8's adapters consume.

    Attributes:
        scheme: ``http`` or ``https`` (validated).
        hostname: original hostname (preserved for TLS SNI / ``Host:`` header).
        port: effective port (explicit, or scheme default).
        ip: the validated IP to CONNECT to (no second DNS lookup).
        url: the original request URL (unmodified path/query for the caller).
    """

    scheme: str
    hostname: str
    port: int
    ip: _IPAddress
    url: str
    #: Every checked record of the lookup (unwrapped), ``ip`` first. Empty
    #: for a target built elsewhere; then only ``ip`` is known.
    records: tuple = field(default=(), compare=False, repr=False)

    @property
    def host_header(self) -> str:
        """Value for the ``Host:`` header (host[:port] when non-default)."""
        default = 443 if self.scheme == "https" else 80
        hostname = f"[{self.hostname}]" if ":" in self.hostname else self.hostname
        if self.port == default:
            return hostname
        return f"{hostname}:{self.port}"


# ---------------------------------------------------------------------------
# Always-on denylist CIDRs (rejected in BOTH modes — §9.4 item 2).
# ---------------------------------------------------------------------------
_ALWAYS_ON_V4 = tuple(ipaddress.ip_network(c) for c in (
    "0.0.0.0/8",            # "this" network / wildcard
    "169.254.0.0/16",      # link-local (incl. IMDS 169.254.169.254)
    "224.0.0.0/4",         # multicast
    # Cloud host-service addresses outside 169.254/16 (bead v4ed6). Exact /32s
    # only: 100.100.100.200 sits in 100.64/10, the LAN band, where Tailscale
    # peers and its MagicDNS resolver (100.100.100.100) live, so the range
    # itself must keep following the toggle.
    "100.100.100.200/32",  # Alibaba Cloud ECS metadata (RAM-role STS credentials)
    "168.63.129.16/32",    # Azure WireServer (a public address: allowed in both modes before)
    "192.0.0.192/32",      # Oracle Cloud Classic metadata (also caught by the not-global backstop)
))
_ALWAYS_ON_V6 = tuple(ipaddress.ip_network(c) for c in (
    "::/128",              # unspecified
    # Cloud metadata services inside fc00::/7. ULA itself is the LAN band
    # (bead m1s9w); these exact /128s keep the metadata services denied in
    # both modes, as they were while the whole of fc00::/7 was.
    # AWS instance services over IPv6 (bead ws3fa): IMDS ::254, Route 53
    # Resolver ::253, Time Sync ::123, EKS Pod Identity ::23. The whole /32,
    # so a later AWS service address there is covered; AWS reserves fd00::/16.
    "fd00:ec2::/32",
    "fd20:ce::254/128",    # GCP metadata over IPv6
    "fd00:42::42/128",     # Scaleway metadata over IPv6
    "fd00:c1::a9fe:a9fe/128",  # Oracle Cloud (OCI) IMDS over IPv6 (cloud-init DataSourceOracle)
    # NAT64 and Teredo (bead ptzqs). The stdlib refused these only by its
    # is_reserved / is_global tables. Denied whole, not by the embedded IPv4
    # address: a NAT64 gateway decides where 64:ff9b::a9fe:a9fe goes, the
    # RFC 8215 prefix embeds IPv4 at an operator-chosen length, and nothing
    # ECM talks to is served from a Teredo address.
    "64:ff9b::/96",        # NAT64 well-known prefix (RFC 6052)
    "64:ff9b:1::/48",      # NAT64 local-use prefix (RFC 8215)
    "2001::/32",           # Teredo (RFC 4380)
    "fe80::/10",           # link-local
    "fec0::/10",           # site-local (deprecated, still denied)
    "ff00::/8",            # multicast
))
# IPv4-compatible IPv6, ``::a.b.c.d`` (RFC 4291 section 2.5.5.1, deprecated;
# bead wntmc). Denied whole in both modes, not unwrapped or judged by the IPv4
# address it carries: nothing ECM talks to is addressed that way. It cannot sit
# on _ALWAYS_ON_V6 because it contains ``::1``, the loopback band, so
# _is_always_on_denied checks it after the toggled band.
_IPV4_COMPATIBLE_V6 = ipaddress.ip_network("::/96")

# ---------------------------------------------------------------------------
# Wizard-toggled band — ALLOWED in LAN-friendly, DENIED in public-only.
# ---------------------------------------------------------------------------
_TOGGLED_V4 = tuple(ipaddress.ip_network(c) for c in (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",       # RFC 6598 Shared Address Space / intended peers
    "127.0.0.0/8",         # loopback toggles with the band per §9.4 item 2
))

_TOGGLED_V6 = tuple(ipaddress.ip_network(c) for c in (
    # The v6 equivalent of 127.0.0.0/8 — same trust domain, so it follows the
    # same toggle (GH #754 / bead 0yh70; rationale in the module docstring).
    "::1/128",
    # Unique-local (ULA), the v6 counterpart of RFC1918 (bead m1s9w): a Docker
    # network with IPv6 on answers a service name with an RFC1918 A and a ULA
    # AAAA. Link-local fe80::/10 and site-local fec0::/10 stay always-on.
    "fc00::/7",
))


def _in_any(ip: _IPAddress, nets) -> bool:
    return any(ip in net for net in nets)


def _is_always_on_denied(ip: _IPAddress) -> bool:
    """Always-on denial — explicit CIDRs + fail-closed ipaddress backstop.

    The explicit CIDR list is the contract; the ``ipaddress`` property backstop
    (§9.5) closes the gap for special-purpose ranges we did not enumerate. Note
    we deliberately do NOT use ``is_private`` here because RFC1918 is the
    wizard-toggled band, handled separately — ``is_private`` would also match
    RFC1918 and break LAN-friendly mode. Likewise ``is_loopback`` is excluded
    from the backstop in BOTH address families: ``127.0.0.0/8`` and ``::1``
    are the toggled band (GH #754 / bead ``0yh70``), not always-on denials.
    """
    if ip.version == 4:
        if _in_any(ip, _ALWAYS_ON_V4):
            return True
        # Backstop: reserved / multicast / unspecified (NOT is_private — that's
        # the toggled band; NOT is_loopback — 127/8 is the toggled band).
        if ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return True
        if ip.is_link_local:  # 169.254/16 — already covered, belt-and-braces
            return True
        return False

    # IPv6
    if _in_any(ip, _ALWAYS_ON_V6):
        return True
    if _in_any(ip, _TOGGLED_V6):
        # ``::1`` and ULA — the mode decides in _ip_allowed, not here. This
        # early return is load-bearing: ``::1`` IS IETF-reserved, so the
        # is_reserved backstop below would otherwise deny it unconditionally
        # and silently re-create GH #754 (the v4 branch needs no equivalent —
        # 127.0.0.0/8 is not is_reserved). The metadata /128s inside ULA are
        # checked above, before this.
        return False
    if ip in _IPV4_COMPATIBLE_V6:
        return True
    # Backstop — NOT is_loopback: ``::1`` is the toggled band (see docstring).
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return True
    if ip.is_reserved:
        return True
    # site-local (fec0::/10) is deprecated; ipaddress has is_site_local on some
    # versions — covered by the explicit CIDR above regardless.
    return False


def _is_toggled_band(ip: _IPAddress) -> bool:
    """RFC1918, RFC 6598, loopback and IPv6 ULA — the LAN-friendly policy band."""
    if ip.version == 4:
        return _in_any(ip, _TOGGLED_V4)
    # ``::1`` (GH #754 / bead 0yh70) and ULA ``fc00::/7`` (bead m1s9w).
    # Link-local / site-local stay always-on denied. (IPv4-mapped IPv6 is
    # unwrapped before we ever reach here.)
    return _in_any(ip, _TOGGLED_V6)


def is_lan_band(ip: _IPAddress) -> bool:
    """True for the band ``public_only`` toggles off: RFC1918, ``100.64/10``,
    loopback and IPv6 unique-local ``fc00::/7``.

    An IPv4-mapped IPv6 address is judged by the IPv4 address it carries.
    """
    return _is_toggled_band(_unwrap_mapped(ip))


def _unwrap_mapped(ip: _IPAddress) -> _IPAddress:
    """Unwrap an IPv4-mapped IPv6 address (``::ffff:a.b.c.d``) to the v4 form.

    §9.4 item 2: ``::ffff:0:0/96`` must be unwrapped and re-checked against the
    IPv4 rules so ``::ffff:169.254.169.254`` is caught. A 6to4 ``2002::/16``
    address is unwrapped to the IPv4 address it embeds too.

    The deprecated IPv4-compatible form ``::a.b.c.d`` is NOT unwrapped: it is
    denied whole, in both modes, by :data:`_IPV4_COMPATIBLE_V6` (bead wntmc).
    """
    if ip.version != 6:
        return ip
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return mapped
    sixto4 = getattr(ip, "sixtofour", None)
    if sixto4 is not None:
        return sixto4
    return ip


def _ip_allowed(ip: _IPAddress, mode: SSRFMode) -> bool:
    """Return True if ``ip`` is permitted under ``mode``; False = reject.

    Order matters: unwrap mapped → always-on denylist (both modes) → toggled
    band (mode-dependent) → public is allowed.
    """
    ip = _unwrap_mapped(ip)

    if _is_always_on_denied(ip):
        return False

    if _is_toggled_band(ip):
        # RFC1918 / RFC 6598 / loopback: the explicit LAN-friendly allowlist —
        # allowed only in LAN-friendly. A mapped ::ffff:<RFC1918> reaches after
        # unwrap and follows the same toggle (§9.4 item 2: "re-checked against
        # the IPv4 rules").
        return mode is SSRFMode.LAN_FRIENDLY

    # Fail-closed backstop (§9.5): anything the stdlib still considers
    # non-global / non-public but that is NOT in our explicit LAN allowlist
    # (TEST-NET documentation ranges, 240/4 reserved-future, benchmarking,
    # and any future special-purpose prefix we did not enumerate) is DENIED in
    # BOTH modes. The LAN toggle is a tight allowlist of real LAN ranges, not
    # "everything private" — so we never silently allow a documentation/reserved
    # range just because it parses as private.
    if not ip.is_global:
        return False

    return True


class RedirectLimitError(SSRFError):
    """A redirect chain longer than :data:`MAX_REDIRECTS` (bead nhwb1).

    A subclass so a caller can tell the operator the source redirected too
    many times rather than that its address was refused.
    """


class SchemeDowngradeError(SSRFError):
    """A redirect from ``https`` to ``http`` the caller does not allow (bead nhwb1)."""


class PublicToLanRedirectError(SSRFError):
    """A redirect from a public address into the LAN band (bead nhwb1).

    Refused on every ``security.stream_outbound.stream_request`` (ECM's own
    M3U and XMLTV reads, stream previews, the loopback relay and the probes;
    beads nhwb1 and 7zp2t) even under ``lan_friendly``: a provider on the
    internet has no business sending ECM to an address on the operator's
    network. A LAN source redirecting within the LAN, or out to the internet,
    is not affected.
    """


class PublicAccountLanStreamError(PublicToLanRedirectError):
    """A stream in the LAN band whose M3U account's server is public (bead cwa39).

    The public-to-LAN rule applied to a stream's first hop: a provider on the
    internet writes its own M3U, so it can list a LAN address directly instead
    of redirecting there. Raised by ``security.stream_outbound`` for stream
    previews and probes, before any socket, with one fixed message. A local
    cache that answers a public provider's name with a LAN address (split DNS)
    is refused too. Trade-off: that split-DNS setup breaks, by design.

    ``server_checked`` is False when ECM could not check the account's server
    (its lookup failed, the policy refused its address, or the account could
    not be read) and so counted it as public; the operator text says so.
    """

    def __init__(self, message: str, *, server_checked: bool = True):
        super().__init__(message)
        self.server_checked = server_checked


class InvalidRedirectError(SSRFError):
    """A redirect ``Location`` that is not an http or https URL (bead nhwb1)."""


class DNSResolutionError(SSRFError):
    """A failed lookup, distinct from a destination-policy refusal.

    Raised for every caller of the chokepoint (streams, Dispatcharr, the media
    servers, alert methods, cloud targets), so :attr:`MESSAGE` names none of
    them (bead xvtb4). It keeps the words "DNS resolution failed".
    """

    MESSAGE = "DNS resolution failed (no connection made)"

    def __init__(self, *, transient: bool = False):
        super().__init__(self.MESSAGE)
        self.transient = transient


class FixedTextRefusalError(SSRFError):
    """A refusal whose only text is its class's :attr:`MESSAGE` (bead sfmql).

    Raised with no arguments, so the text cannot carry a URL, a host or an
    address and a probe report can show it as written. A base
    :class:`SSRFError` may name the host and the address it resolved to; the
    probe report shows fixed text for it instead
    (``safe_detail.SSRF_REFUSAL_OPERATOR_TEXT``). Each subclass is listed in
    ``safe_detail.OPERATOR_SAFE_EXCEPTION_TYPES``;
    tests/security/test_sfmql_ssrf_operator_text.py fails if one is missing
    or is raised with an argument.
    """

    MESSAGE = ""

    def __init__(self):
        super().__init__(self.MESSAGE)


class MissingHostnameError(FixedTextRefusalError):
    MESSAGE = "Outbound URL has no hostname"


class PolicyNotLoadedError(FixedTextRefusalError):
    MESSAGE = "Outbound address policy is not loaded"


class InvalidOutboundHostError(FixedTextRefusalError):
    """A host that is not a host name or an address (bead nnqqz)."""

    MESSAGE = "it is not a host name or an IP address"


class InvalidOutboundPortError(FixedTextRefusalError):
    """A port outside 1 to 65535 (bead nnqqz)."""

    MESSAGE = "its port is not a TCP port number"


def refusal_operator_text(subject: str, exc: SSRFError) -> str:
    """The text an API response or a stored result shows for a refused destination.

    Bead 54kos, the same split bead sfmql made for probe reports: a base
    :class:`SSRFError` names the host and the address it resolved to, so the
    operator text is fixed and the caller logs the detail
    (``safe_detail.log_safe_detail``); a :class:`FixedTextRefusalError`
    keeps its own fixed :attr:`~FixedTextRefusalError.MESSAGE`, which names no
    value; a failed lookup says so.

    Args:
        subject: what was refused, as the operator knows it, such as
            ``"The webhook URL"`` or ``"The S3 endpoint"``.
        exc: the refusal raised by this module's chokepoint.

    Returns:
        One clause, without a final full stop.
    """
    if isinstance(exc, DNSResolutionError):
        return (
            f"{subject} could not be resolved, so no connection was made; check the "
            "address and DNS"
        )
    if isinstance(exc, FixedTextRefusalError):
        return f"{subject} is refused by the outbound address policy: {exc.MESSAGE}"
    return f"{subject} is refused by the outbound address policy; the ECM log has the reason"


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


def outbound_source_refusal_message(subject: str, exc: SSRFError) -> str:
    """The operator-facing text for a refused M3U or EPG source fetch (bead nhwb1).

    ECM reads an M3U playlist or an XMLTV file itself in a few places (stream
    metadata, the LCN lookup, the guide migration preview). Each request, and
    each redirect hop, is checked against the live outbound mode before any
    socket opens. The text is fixed: it names the source and the kind of
    refusal, never the URL, the address or the credentials an Xtream Codes
    URL carries, so it is safe in an API response and a log.

    Args:
        subject: the source as an operator reads it, such as
            ``M3U account 'Provider'`` (``operator_names.name_phrase``).
        exc: the refusal raised by the ``security.ssrf`` chokepoint.

    Returns:
        A one-sentence message for the operator.
    """
    if getattr(exc, "lookup_failed", isinstance(exc, DNSResolutionError)):
        return (
            f"The address of {subject}, or of an address it redirected to, could "
            "not be resolved, so no connection was made. Check the address and DNS."
        )
    if isinstance(exc, RedirectLimitError):
        return (
            f"{subject} redirected more than {MAX_REDIRECTS} times, so ECM "
            "stopped following it."
        )
    if isinstance(exc, PublicAccountLanStreamError):
        # Bead cwa39. Checked before its base class, whose text is about a redirect.
        if not exc.server_checked:
            return (
                f"{subject} is on a local network address, and ECM could not check "
                "where its M3U account's server is, so it counts as on the internet, "
                "which ECM refuses, and no connection was made. Check that ECM can "
                "resolve the account's server address."
            )
        return (
            f"{subject} is on a local network address, but its M3U account's "
            "server is on the internet, which ECM refuses, so no connection was "
            "made. A local cache of an internet provider (split DNS) is refused "
            "by design."
        )
    if isinstance(exc, PublicToLanRedirectError):
        return (
            f"{subject} redirected to a local network address from a public "
            "one, which ECM refuses, so no connection was made."
        )
    if isinstance(exc, InvalidRedirectError):
        return (
            f"{subject} redirected to an address that is not an http or https "
            "URL, so ECM did not follow it."
        )
    if isinstance(exc, SchemeDowngradeError):
        return (
            f"{subject} redirected from https to http, which the outbound "
            "address policy refuses, so no connection was made."
        )
    return (
        f"The address of {subject}, or an address it redirected to, is refused "
        "by the outbound address policy, so no connection was made."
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
    another module; and here rather than in ``media_connection_errors``
    (which re-exports it) because this module imports nothing from ECM, so
    the client can import it without an import cycle.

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


# getaddrinfo answers that are facts about the HOST: it does not exist
# (EAI_NONAME) or has no address (EAI_NODATA, not defined on every platform).
_PERMANENT_DNS_ERRNOS = frozenset(
    errno for errno in (getattr(socket, "EAI_NONAME", None), getattr(socket, "EAI_NODATA", None))
    if errno is not None
)


def _dns_failure_is_transient(exc: BaseException) -> bool:
    """Allow-list of KNOWN-PERMANENT lookup failures; everything else is transient.

    Permanent: the host does not exist or has no address, or the hostname is
    not encodable (UnicodeError: a fact about the URL). Anything else, such as
    EAI_AGAIN, EAI_FAIL (glibc's mapping of a resolver answering REFUSED,
    FORMERR or NOTIMP), EAI_SYSTEM, a bare OSError (e.g. fd exhaustion) or
    socket.herror, says the resolver or ECM itself is in trouble, not the
    stream. The stream prober treats a permanent failure as a stream failure
    that counts toward the strike rule and a transient one as an ECM-side
    error that does not (bead enhancedchannelmanager-q7yir); transient lookups
    are also the ones the outbound transport retries.
    """
    if isinstance(exc, UnicodeError):
        return False
    if isinstance(exc, socket.gaierror) and exc.errno in _PERMANENT_DNS_ERRNOS:
        return False
    return True


def _resolve(host: str, port: Optional[int]) -> list[_IPAddress]:
    """Resolve ``host`` to a list of IP addresses (ONE lookup).

    Isolated so tests can patch it deterministically (no real network). Raises
    on resolution failure — the caller turns that into a fail-closed
    :class:`SSRFError`. Returns an empty list only if the resolver yields no
    usable address (also fail-closed by the caller).
    """
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    out: list[_IPAddress] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        addr = sockaddr[0]
        if addr in seen:
            continue
        seen.add(addr)
        try:
            out.append(ipaddress.ip_address(addr))
        except ValueError:
            continue
    return out


def _validate_parsed(scheme: str, hostname: str, port: int, url: str,
                     mode: SSRFMode) -> ResolvedTarget:
    """Validate a parsed (scheme, host, port) and return a pinned target.

    Resolve-then-connect-by-IP (§9.4 item 3): resolve once, validate EVERY
    record, reject the whole request if ANY is denied, return the first
    validated IP.
    """
    if scheme not in ALLOWED_SCHEMES:
        raise SSRFError(f"Disallowed URL scheme '{scheme}' (only http/https permitted)")
    return _validate_host(scheme, hostname, port, url, mode)


def _validate_host(scheme: str, hostname: str, port: int, url: str,
                   mode: SSRFMode) -> ResolvedTarget:
    """The host half of :func:`_validate_parsed`, with no scheme rule.

    Shared by the URL entrypoints and :func:`validate_outbound_host`, so an
    SMTP server and a web URL meet exactly the same address policy.
    """
    if not hostname:
        raise MissingHostnameError()

    # Literal IP host — no DNS, validate directly.
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None

    if literal is not None:
        if not _ip_allowed(literal, mode):
            raise SSRFError(f"Destination IP {hostname} is denied by SSRF policy ({mode.value})")
        ip = _unwrap_mapped(literal)
        return ResolvedTarget(scheme=scheme, hostname=hostname, port=port,
                              ip=ip, url=url, records=(ip,))

    # Hostname — resolve ONCE, fail closed on any error / empty result.
    try:
        records = _resolve(hostname, port)
    except (socket.gaierror, socket.herror, UnicodeError, OSError) as exc:
        # FAIL CLOSED. An unresolvable or ambiguous host is rejected. The
        # Save-time base-URL check in routers/settings.py deliberately treats
        # this as "not a denial" (so a powered-off LAN server stays saveable);
        # the Emby, Plex and Jellyfin clients then fail closed here on every
        # request through SSRFPinnedTransport (bead cl8z5).
        raise DNSResolutionError(transient=_dns_failure_is_transient(exc)) from exc

    if not records:
        # The resolver answered, with no usable address: a fact about the host.
        raise DNSResolutionError(transient=False)

    # Validate EVERY record; ANY denied → reject the whole request (do not
    # cherry-pick the allowed one — that is the DNS-rebinding bypass).
    for rec in records:
        if not _ip_allowed(rec, mode):
            raise SSRFError(
                f"Host '{hostname}' resolves to denied address {rec} — "
                f"rejected (DNS-rebinding mitigation, {mode.value})"
            )

    checked = tuple(_unwrap_mapped(rec) for rec in records)
    return ResolvedTarget(scheme=scheme, hostname=hostname, port=port,
                          ip=checked[0], url=url, records=checked)


def _split(url: str) -> tuple[str, str, int]:
    """Parse a URL into (scheme, hostname, port), filling the default port."""
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise SSRFError(f"Could not parse outbound URL: {exc}") from exc

    scheme = (parts.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        # Reject early with a clear message before touching host/port.
        raise SSRFError(f"Disallowed URL scheme '{scheme or '(none)'}' (only http/https permitted)")

    hostname = parts.hostname or ""
    try:
        port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise SSRFError(f"Invalid port in outbound URL: {exc}") from exc
    return scheme, hostname, port


def validate_outbound_url(url: str, mode: SSRFMode) -> ResolvedTarget:
    """Validate an operator-supplied outbound URL; return a pinned target.

    This is THE chokepoint entrypoint bead .8's adapters route through.

    Args:
        url: the outbound URL (endpoint URL, API base, etc.).
        mode: the active :class:`SSRFMode` (use :func:`get_ssrf_mode` to read
            the persisted global setting).

    Returns:
        A :class:`ResolvedTarget` carrying the validated connect IP plus the
        preserved hostname/scheme/port for SNI + ``Host:``.

    Raises:
        SSRFError: scheme not http(s); hostname missing; any resolved record
            denied by the always-on denylist or the active mode; resolution
            failed or empty (fail-closed).
    """
    scheme, hostname, port = _split(url)
    target = _validate_parsed(scheme, hostname, port, url, mode)
    logger.debug(
        "[SSRF] Validated outbound: scheme=%s host=%s port=%s ip=%s mode=%s",
        target.scheme, target.hostname, target.port, target.ip, mode.value,
    )
    return target


# Characters no host name or address may hold. A URL delimiter here would let
# the text the policy checked differ from the host a client library dials.
_HOST_FORBIDDEN_CHARS = frozenset("/\\@?#[]%")


def validate_outbound_host(host: str, port: int, mode: SSRFMode) -> ResolvedTarget:
    """Validate a non-HTTP destination given as a host and a port (bead nnqqz).

    For a client that is not an HTTP client, such as ``smtplib``. The address
    policy is exactly :func:`validate_outbound_url`'s: the always-on denylist in
    every mode, the LAN band only under ``lan_friendly``, every DNS record of a
    name checked and a failed lookup refused. The returned target's ``scheme``
    is ``"tcp"``; connect to ``target.ip`` and present ``target.hostname`` for
    TLS.

    Args:
        host: a host name, an IP address, or an IPv6 address in brackets.
        port: the TCP port, 1 to 65535.
        mode: the active :class:`SSRFMode`.

    Returns:
        A :class:`ResolvedTarget` carrying the validated connect IP.

    Raises:
        SSRFError: the host or port is malformed, the address is refused, or
            (``DNSResolutionError``) the name did not resolve.
    """
    if not isinstance(host, str) or not host:
        raise MissingHostnameError()
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise InvalidOutboundPortError()
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if not bare or any(
        char.isspace() or not char.isprintable() or char in _HOST_FORBIDDEN_CHARS
        for char in bare
    ):
        raise InvalidOutboundHostError()
    if ":" in bare:
        # Only an IPv6 address may hold a colon; ``host:port`` is refused.
        try:
            ipaddress.IPv6Address(bare)
        except ValueError:
            raise InvalidOutboundHostError() from None
    elif bare != host:
        raise InvalidOutboundHostError()
    target = _validate_host("tcp", bare, port, "", mode)
    logger.debug(
        "[SSRF] Validated outbound host: host=%s port=%s ip=%s mode=%s",
        target.hostname, target.port, target.ip, mode.value,
    )
    return target


def validate_redirect(
    from_url: str,
    to_url: str,
    mode: SSRFMode,
    *,
    scheme_downgrade: SchemeDowngrade = SchemeDowngrade.REFUSE,
) -> ResolvedTarget:
    """Re-validate a redirect target before following it (§9.4 item 4).

    * Re-runs the full denylist + resolve-by-IP on ``to_url``.
    * Rejects an ``https → http`` scheme downgrade UNLESS the caller explicitly
      passes an explicit provider-media downgrade policy.

    The caller is responsible for capping the chain length via
    :func:`check_redirect_depth`.

    Who may downgrade
    -----------------
    Provider probes and direct stream previews. ``scheme_downgrade``
    is keyword-only and defaults to :data:`SchemeDowngrade.REFUSE`, so every
    other caller — cloud backup targets, EPG source fetches, the
    cross-instance sync client, the authenticated channel preview, keeps refusal
    without doing anything, and a new caller cannot inherit the relaxation by
    accident. Waiving the downgrade waives ONLY the downgrade: the denylist,
    resolve-then-connect-by-IP, depth cap and origin pinning are unaffected.
    See the module docstring for why the probe path is the exception.

    Args:
        from_url: the URL that issued the 3xx (its scheme governs downgrade).
        to_url: the ``Location:`` target.
        mode: active SSRF mode.
        scheme_downgrade: downgrade policy for THIS hop. Defaults to
            :data:`SchemeDowngrade.REFUSE`; provider probes/previews opt in.

    Returns:
        A validated :class:`ResolvedTarget` for ``to_url``.

    Raises:
        SSRFError: downgrade (unless explicitly allowed for this hop), or any
            reason :func:`validate_outbound_url` would.
    """
    from_scheme, _, _ = _split(from_url)
    to_scheme = (urlsplit(to_url).scheme or "").lower()
    if from_scheme == "https" and to_scheme == "http":
        if scheme_downgrade not in (
            SchemeDowngrade.ALLOW_STREAM_PROBE, SchemeDowngrade.ALLOW_STREAM_PREVIEW
        ):
            raise SchemeDowngradeError("Refusing redirect that downgrades https → http")
        # Deliberate, scoped waiver — record it so the downgrade is never
        # silent. No URL or credential in the message (bead
        # ``enhancedchannelmanager-3dn59``): the probe path surfaces guard
        # messages to the operator, so they must stay credential-free.
        logger.warning(
            "[SSRF] Following an https → http redirect on the provider-media "
            "path (policy=%s); this hop is not confidential",
            scheme_downgrade.value,
        )
    return validate_outbound_url(to_url, mode)


def check_redirect_depth(depth: int) -> None:
    """Raise :class:`RedirectLimitError` if the chain exceeds :data:`MAX_REDIRECTS`.

    Args:
        depth: number of redirects followed so far (1-based).
    """
    if depth > MAX_REDIRECTS:
        raise RedirectLimitError(f"Redirect chain exceeded cap ({MAX_REDIRECTS})")


def connect_kwargs(target: ResolvedTarget, *, verify: bool = True) -> dict:
    """Return the connect parameters bead .8's httpx transport will consume.

    Centralises the resolve-then-connect-by-IP wiring so every adapter pins the
    SAME way:

    * connect to ``target.ip`` (no second DNS lookup),
    * present ``target.hostname`` as TLS SNI (``server_hostname``),
    * send ``Host: target.host_header``.

    ``verify`` defaults to True (§9.4 item 6). The per-target ``insecure=true``
    override + audit row is bead .4/.8 — see :data:`INSECURE_FLAG_TODO`.
    """
    return {
        "connect_ip": str(target.ip),
        "port": target.port,
        "server_hostname": target.hostname,   # TLS SNI
        "host_header": target.host_header,
        "scheme": target.scheme,
        "verify": verify,
    }


# The settings store, as ``config`` registers it when it is imported. This
# module imports nothing from ECM, so every client can import the chokepoint
# without an import cycle (bead 8mpbh); ``config`` imports this module and
# hands over its reader, never the reverse.
_settings_reader: Optional[Callable[[], object]] = None


def register_settings_reader(reader: Callable[[], object]) -> None:
    """Set the callable :func:`get_ssrf_mode` reads the settings from.

    ``config`` calls this at import with a reader that looks up
    ``config.get_settings`` on every call, so a patched one is seen.
    """
    global _settings_reader
    _settings_reader = reader


def get_ssrf_mode() -> SSRFMode:
    """Read the persisted global outbound mode from the settings store.

    Single global setting (``ssrf_outbound_mode`` on ``DispatcharrSettings``),
    NOT the per-target insecure flag. Defaults to LAN-friendly (ADR-012 D4) on
    a missing or unrecognised value — fail SAFE for availability, never opening
    the always-on denylist (which is unconditional regardless of mode).

    Raises:
        SSRFError: no settings store is registered (``config`` was never
            imported), so the mode in effect is unknown. Fails closed rather
            than guessing a mode.
    """
    if _settings_reader is None:
        logger.error("[SSRF] Outbound mode read before the settings were loaded; refusing")
        raise PolicyNotLoadedError()
    raw = getattr(_settings_reader(), "ssrf_outbound_mode", SSRFMode.LAN_FRIENDLY.value)
    try:
        return SSRFMode(raw)
    except ValueError:
        logger.warning(
            "[SSRF] Unknown ssrf_outbound_mode=%r; defaulting to lan_friendly", raw
        )
        return SSRFMode.LAN_FRIENDLY

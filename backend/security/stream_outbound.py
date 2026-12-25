"""SSRF-safe outbound helpers for stream preview and probing.

``stream_request`` also carries ECM's own reads of M3U playlists and XMLTV
sources (``routers/m3u.py``, ``routers/epg.py``; bead nhwb1).

HTTP callers connect to the address returned by the shared SSRF validator and
manually follow redirects so every hop is validated and pinned independently.
HTTP subprocess inputs use ECM's tokenized loopback relay; direct UDP/RTP/RTMP
inputs use ``validate_stream_subprocess_url`` as documented in
``docs/security/stream_outbound_ssrf.md``.

Scheme-downgrade policy (bead ``enhancedchannelmanager-iyvl9``)
--------------------------------------------------------------
This module serves provider probes, direct previews and channel-proxy previews.
Every entrypoint here
takes an explicit ``scheme_downgrade`` argument that defaults to
:data:`~security.ssrf.SchemeDowngrade.REFUSE` and is forwarded verbatim to
:func:`~security.ssrf.validate_redirect`. Provider probes and direct previews
explicitly opt in; the authenticated Dispatcharr channel proxy keeps REFUSE.
The scoped policies are enforced by tests/security/test_preview_provider_policy.py.

Public-to-LAN redirects (beads nhwb1 and 7zp2t)
-----------------------------------------------
``stream_request`` refuses a redirect from a public address into the LAN band
by default, so every preview, relay fetch and probe refuses it as ECM's own
M3U and XMLTV reads do. A resource an HLS playlist served from a public
address lists (segment, child playlist, key) inherits that standing: its first
hop may not be in the LAN band either (bead 5bjhu; the relay and the bitrate
sample's HLS walk, through ``listed_by_public_playlist``). Tests:
tests/security/test_7zp2t_stream_public_to_lan_redirect.py.

A stream of a public M3U account (bead cwa39)
---------------------------------------------
A provider writes its own M3U, so it can list a LAN address as a stream URL
without any redirect. A stream preview or probe runs inside
:func:`stream_media_source` with the stream's :class:`M3UAccountSource`; every
``stream_request`` hop and every direct UDP/RTP/RTMP input in that scope that
is in the LAN band is then refused with ``PublicAccountLanStreamError`` when
the account's server is public. Tests:
tests/security/test_cwa39_public_account_lan_stream.py.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
import contextvars
import functools
import logging
import time
from dataclasses import dataclass, field
import ipaddress
import re
import secrets
import socket
from typing import AsyncIterator, Callable, Mapping
from urllib.parse import urljoin
from urllib.parse import urlsplit

import anyio
import httpx
from aiohttp import web

from security.ssrf import (
    ALLOWED_SCHEMES,
    DNSResolutionError,
    FixedTextRefusalError,
    InvalidRedirectError,
    PublicAccountLanStreamError,
    PublicToLanRedirectError,
    SchemeDowngrade,
    SSRFError,
    SSRFMode,
    ResolvedTarget,
    check_redirect_depth,
    get_ssrf_mode,
    is_lan_band,
    validate_outbound_host,
    validate_outbound_url,
    validate_redirect,
)

# Two short retries only for EAI_AGAIN: 100ms then 200ms. Validation runs in a
# worker thread; every successful answer still passes the complete SSRF policy.
DNS_RETRY_DELAYS = (0.1, 0.2)
# The whole check (every attempt and the backoff between them) for one request
# must finish inside this budget (bead 2of26). SSRFPinnedTransport uses the
# request's own connect timeout; this is for a request without one and for
# validate_outbound_target. It matches the websockets default open_timeout.
DEFAULT_LOOKUP_TIMEOUT = 10.0
# getaddrinfo cannot be interrupted: a lookup abandoned at its deadline keeps
# its thread until the resolver gives up. The lookups therefore run on their
# own small pool, not the event loop's default executor, so a dead resolver can
# hold at most this many threads and cannot starve other to_thread work. A
# lookup still queued when its caller gives up is cancelled before it starts,
# so the queue holds only lookups whose callers are still waiting.
LOOKUP_WORKERS = 16
_LOOKUP_EXECUTOR = ThreadPoolExecutor(
    max_workers=LOOKUP_WORKERS, thread_name_prefix="ecm-outbound-lookup",
)
RETRYABLE_STREAM_HTTP_STATUSES = frozenset({500, 502, 503, 504, 520})

# The two texts of PublicToLanRedirectError (beads nhwb1, 7zp2t and 5bjhu).
# Fixed, with no URL or address, so the probe report can show them.
PUBLIC_TO_LAN_REDIRECT_REFUSED = (
    "Refusing redirect from a public address to a local network address"
)
PUBLIC_PLAYLIST_LAN_RESOURCE_REFUSED = (
    "Refusing a local network address listed by a playlist served from a public address"
)
# The text of PublicAccountLanStreamError (bead cwa39). Fixed, no URL or address.
PUBLIC_ACCOUNT_LAN_STREAM_REFUSED = (
    "Refusing a local network address for a stream whose M3U account's server is "
    "public; local caches of an internet provider (split DNS) are refused by design"
)
PUBLIC_ACCOUNT_SERVER_UNCHECKED_REFUSED = (
    "Refusing a local network address for a stream whose M3U account's server ECM "
    "could not check; it counts as public until ECM can look it up"
)

logger = logging.getLogger(__name__)


class M3UAccountSource:
    """The M3U account a stream URL came from, for the public-to-LAN rule (bead cwa39).

    :meth:`is_public` says whether the account's server is on the internet:
    ECM looks ``server_url`` up as a pinned request would, under the live mode
    (:func:`validate_outbound_target`), and the server is public when ANY
    checked record is outside :func:`~security.ssrf.is_lan_band`. Judging by
    the first record alone would let a provider add one LAN record, listed
    first, and have its account taken for a LAN one while every other client
    still reaches the public record. The lookup runs only when a stream hop is
    in the LAN band, once per source, shared by concurrent hops.

    An account ECM cannot classify:

    * no ``server_url`` (an uploaded M3U file): not public. The operator
      supplied the list; there is no provider server to be public.
    * a ``server_url`` whose lookup fails, whose address the policy refuses,
      or that does not parse; or an account read that failed
      (:meth:`unreadable`): public. Only a LAN stream is refused by it, and a
      provider controls its own DNS, so a name that stops resolving must not
      open the LAN.

    A stream with no M3U account at all (a custom stream) has no source;
    callers pass None to :func:`stream_media_source`.
    """

    def __init__(self, server_url: str | None, *, readable: bool = True,
                 account_id: object = None) -> None:
        self._server_url = server_url if isinstance(server_url, str) else None
        self._readable = readable
        self._account_id = account_id
        self._classification: asyncio.Future | None = None

    @classmethod
    def for_account(cls, account: Mapping) -> "M3UAccountSource":
        """The source for a Dispatcharr M3U account row; a malformed row is unreadable."""
        if not isinstance(account, Mapping):
            return cls.unreadable()
        server_url = account.get("server_url")
        if server_url is not None and not isinstance(server_url, str):
            return cls(None, readable=False, account_id=account.get("id"))
        return cls(server_url, account_id=account.get("id"))

    @classmethod
    def unreadable(cls, account_id: object = None) -> "M3UAccountSource":
        """An account ECM could not read: treated as public."""
        return cls(None, readable=False, account_id=account_id)

    async def is_public(self) -> bool:
        """Whether the account's server counts as public (see the class docstring)."""
        return (await self.classify())[0]

    async def classify(self) -> tuple[bool, bool]:
        """``(public, checked)``; ``checked`` is False when ECM could not check
        the server and counts it as public for that reason.

        One lookup per source: concurrent callers await the same one, and a
        caller that is cancelled does not cancel it for the others.
        """
        if self._classification is None:
            self._classification = asyncio.ensure_future(self._classify())
        return await asyncio.shield(self._classification)

    async def _classify(self) -> tuple[bool, bool]:
        if not self._readable:
            logger.warning(
                "[STREAM-OUTBOUND] M3U account %s could not be read; its server counts as public",
                self._account_id,
            )
            return True, False
        if not self._server_url or not self._server_url.strip():
            return False, True
        try:
            target = await validate_outbound_target(self._server_url)
        except SSRFError as exc:
            # The type only: the chokepoint's text names the host and address.
            logger.warning(
                "[STREAM-OUTBOUND] M3U account %s server could not be classified (%s); "
                "it counts as public",
                self._account_id, type(exc).__name__,
            )
            return True, False
        records = target.records or (target.ip,)
        return not all(is_lan_band(record) for record in records), True


_STREAM_SOURCE: contextvars.ContextVar[M3UAccountSource | None] = contextvars.ContextVar(
    "ecm_stream_media_source", default=None,
)


@contextmanager
def stream_media_source(source: M3UAccountSource | None):
    """Fetch stream media for ``source`` in this scope (bead cwa39).

    Inside it, every :func:`stream_request` hop and every direct input
    :func:`validated_subprocess_input` opens that is in the LAN band is
    refused with ``PublicAccountLanStreamError`` when ``source`` is public.
    A task created inside the scope keeps it (asyncio copies the context).
    None (a stream with no M3U account) applies no check.
    """
    token = _STREAM_SOURCE.set(source)
    try:
        yield
    finally:
        _STREAM_SOURCE.reset(token)


async def _refuse_lan_stream_of_public_source(source, ip) -> None:
    if source is None or not is_lan_band(ip):
        return
    public, checked = await source.classify()
    if public:
        raise PublicAccountLanStreamError(
            PUBLIC_ACCOUNT_LAN_STREAM_REFUSED if checked else PUBLIC_ACCOUNT_SERVER_UNCHECKED_REFUSED,
            server_checked=checked,
        )


def is_retryable_stream_failure(exc: Exception) -> bool:
    """Provider failures eligible for the metadata probe's shared retry budget."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STREAM_HTTP_STATUSES
    return isinstance(exc, (httpx.ConnectError, httpx.ReadError, httpx.WriteError,
                            httpx.RemoteProtocolError))


def _preferred_stream_failure(primary: Exception, secondary: Exception) -> Exception:
    """Keep policy refusals first, then nonretryable failures, then transients."""
    def policy_refusal(error):
        return isinstance(error, SSRFError) and not isinstance(error, DNSResolutionError)

    if policy_refusal(primary):
        return primary
    if policy_refusal(secondary) or (
        is_retryable_stream_failure(primary) and not is_retryable_stream_failure(secondary)
    ):
        return secondary
    return primary


@asynccontextmanager
async def _stream_cleanup(close):
    """Close owned resources without replacing a primary refusal/cancellation.

    Regression: test_primary_refusal_survives_cleanup_failure covers startup,
    initial bodies and later resources with simultaneous HTTP cleanup failures.
    """
    primary = None
    try:
        yield
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            with anyio.CancelScope(shield=True):
                await close()
        except (SSRFError, httpx.HTTPError) as secondary:
            if primary is None:
                raise
            if isinstance(primary, (SSRFError, httpx.HTTPError)):
                raise _preferred_stream_failure(primary, secondary) from None
            # Cancellation and programming errors retain their original cause.


async def _in_lookup_thread(validator, *args, **kwargs):
    # Like asyncio.to_thread (context variables carried), on the lookup pool.
    # Cancelling the await cancels a lookup that has not started; one that has
    # runs on, and its answer is discarded.
    call = functools.partial(contextvars.copy_context().run, validator, *args, **kwargs)
    return await asyncio.wrap_future(_LOOKUP_EXECUTOR.submit(call))


async def _validate_with_dns_retry(validator, *args, lookup_timeout: float | None = None,
                                   **kwargs):
    """Run ``validator`` off the loop, retrying a transient lookup failure.

    Every attempt and every backoff together finish within ``lookup_timeout``
    seconds (``DEFAULT_LOOKUP_TIMEOUT`` when None; bead 2of26). A slow or dead
    resolver then fails closed as an unresolvable name (a transient
    ``DNSResolutionError``) at the deadline instead of stalling the caller for
    several resolver timeouts.
    """
    budget = DEFAULT_LOOKUP_TIMEOUT if lookup_timeout is None else lookup_timeout
    try:
        async with asyncio.timeout(budget):
            for delay in DNS_RETRY_DELAYS:
                try:
                    return await _in_lookup_thread(validator, *args, **kwargs)
                except DNSResolutionError as exc:
                    if not exc.transient:
                        raise
                await asyncio.sleep(delay)
            # The last attempt: any failure is final.
            return await _in_lookup_thread(validator, *args, **kwargs)
    except TimeoutError as exc:
        raise DNSResolutionError(transient=True) from exc


async def validate_outbound_target(
    url: str,
    mode: SSRFMode | None = None,
    *,
    lookup_timeout: float = DEFAULT_LOOKUP_TIMEOUT,
) -> ResolvedTarget:
    """Check ``url`` once and return the address to connect to.

    For a caller that opens its own socket rather than going through
    :class:`SSRFPinnedTransport` (the Dispatcharr ``channel_stats`` WebSocket,
    bead 8mpbh). The lookup runs off the event loop with the same retries for
    a transient failure, all within ``lookup_timeout`` seconds; ``mode``
    defaults to the live one.

    Raises:
        SSRFError: the address is refused, or (``DNSResolutionError``) the
            name did not resolve within ``lookup_timeout``.
    """
    return await _validate_with_dns_retry(
        validate_outbound_url, url, mode or get_ssrf_mode(), lookup_timeout=lookup_timeout,
    )


async def validate_outbound_host_target(
    host: str,
    port: int,
    mode: SSRFMode | None = None,
    *,
    lookup_timeout: float = DEFAULT_LOOKUP_TIMEOUT,
) -> ResolvedTarget:
    """:func:`validate_outbound_target` for a host and a port (bead nnqqz).

    For a non-HTTP client such as ``smtplib``
    (:func:`security.ssrf.validate_outbound_host`), checked off the event loop
    with the same bounded retries.

    Raises:
        SSRFError: the host or port is malformed, the address is refused, or
            (``DNSResolutionError``) the name did not resolve within
            ``lookup_timeout``.
    """
    return await _validate_with_dns_retry(
        validate_outbound_host, host, port, mode or get_ssrf_mode(),
        lookup_timeout=lookup_timeout,
    )


class SSRFPinnedTransport(httpx.AsyncBaseTransport):
    """Validate each request and connect to its validated IP address."""

    def __init__(
        self,
        *,
        inner: httpx.AsyncBaseTransport | None = None,
        inner_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
        mode: SSRFMode | None = None,
        verify: bool = True,
        scheme_downgrade: SchemeDowngrade = SchemeDowngrade.REFUSE,
    ) -> None:
        if inner is not None and inner_factory is not None:
            raise ValueError("Pass inner or inner_factory, not both")
        self._inner_factory = inner_factory or (
            None if inner is not None else lambda: httpx.AsyncHTTPTransport(verify=verify)
        )
        self._inner = inner or self._inner_factory()
        self._mode = mode
        # Redirect scheme-downgrade policy for every hop this transport follows.
        # Defaults to REFUSE; provider-media callers explicitly override it.
        self._scheme_downgrade = scheme_downgrade
        self._origin: tuple[str, str, int] | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        original_url = str(request.url)
        mode = self._mode or get_ssrf_mode()
        prepared_target = request.extensions.get("ssrf_prepared_target")
        from_url = request.extensions.get("ssrf_from_url")
        # The lookup is part of connecting (bead 2of26): it and the socket
        # connect share the request's connect timeout, as when httpcore did the
        # lookup itself. With no connect timeout the lookup still has a bound.
        timeouts = request.extensions.get("timeout") or {}
        connect_timeout = timeouts.get("connect")
        started = time.monotonic()
        if prepared_target is not None:
            target = prepared_target
        elif from_url:
            target = await _validate_with_dns_retry(
                validate_redirect,
                str(from_url),
                original_url,
                mode,
                scheme_downgrade=self._scheme_downgrade,
                lookup_timeout=connect_timeout,
            )
        else:
            target = await _validate_with_dns_retry(
                validate_outbound_url, original_url, mode, lookup_timeout=connect_timeout,
            )
        refusal = request.extensions.get("ssrf_refuse_lan_target")
        if refusal and is_lan_band(target.ip):
            # A hop into the LAN band that came from a public address: a
            # redirect (bead nhwb1) or a resource a public playlist listed
            # (bead 5bjhu). ``refusal`` is the fixed text. Checked before any
            # socket.
            raise PublicToLanRedirectError(refusal)
        # A stream hop of a public M3U account (bead cwa39), set only by
        # stream_request inside stream_media_source. Also before any socket.
        # The account's own lookup has its own bound (DEFAULT_LOOKUP_TIMEOUT),
        # so it does not count against this hop's connect timeout.
        account_check_started = time.monotonic()
        await _refuse_lan_stream_of_public_source(
            request.extensions.get("ssrf_stream_source"), target.ip,
        )
        started += time.monotonic() - account_check_started
        extensions = {**request.extensions, "sni_hostname": target.hostname}
        if connect_timeout is not None:
            remaining = max(connect_timeout - (time.monotonic() - started), 0.001)
            extensions["timeout"] = {**timeouts, "connect": remaining}

        target_origin = (target.scheme, target.hostname.lower(), target.port)
        if self._origin is not None and target_origin != self._origin:
            if self._inner_factory is None:
                # An injected transport is generally a test double. It has no
                # safe recreation contract, so fail closed instead of risking
                # a TLS pool keyed only by the pinned IP address.
                raise IsolatedTransportRequiredError()
            await self._inner.aclose()
            self._inner = self._inner_factory()
        self._origin = target_origin

        host = f"[{target.ip}]" if target.ip.version == 6 else str(target.ip)
        pinned_request = httpx.Request(
            method=request.method,
            url=request.url.copy_with(host=host, port=target.port),
            headers=request.headers,
            stream=request.stream,
            extensions=extensions,
        )
        pinned_request.headers["Host"] = target.host_header
        response = await self._inner.handle_async_request(pinned_request)
        # The address this hop connected to, for stream_request's redirect
        # rules (bead nhwb1).
        response.extensions["ssrf_connected_ip"] = target.ip
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


# Request headers a redirect to another origin keeps (bead nhwb1, review N2).
# Everything else (Authorization, Cookie, a caller's own header) stays with the
# origin it was meant for.
_CROSS_ORIGIN_HEADERS = frozenset({"range", "accept", "accept-encoding", "user-agent"})


def _cross_origin_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        name: value for name, value in headers.items()
        if name.lower() in _CROSS_ORIGIN_HEADERS or name.lower().startswith("if-")
    }


def _redirect_target(current_url: str, location: str) -> str:
    """The absolute URL a ``Location`` names, if ECM may follow it.

    Raises:
        InvalidRedirectError: the Location cannot be parsed, or names a
            scheme other than http or https (``file:``, ``data:``,
            ``gopher:``...). The text quotes neither URL.
    """
    try:
        next_url = urljoin(current_url, location)
        parts = urlsplit(next_url)
        scheme = parts.scheme.lower()
        _ = parts.port  # raises ValueError on a port that is not a number
    except ValueError:
        raise InvalidRedirectError("Refusing redirect to an unparsable Location") from None
    if scheme not in ALLOWED_SCHEMES:
        raise InvalidRedirectError("Refusing redirect to a URL that is not http or https")
    return next_url


async def _hold_redirect_location(response: httpx.Response) -> None:
    """Take the ``Location`` off a redirect before httpx parses it.

    httpx builds the next request for a redirect even when it does not follow
    it, and a ``Location`` it cannot parse fails ``send`` with a protocol
    error. ``stream_request`` follows redirects itself, so the header is kept
    in an extension and parsed there (``_redirect_target``), where a bad one
    is refused by name (bead nhwb1).
    """
    if response.has_redirect_location:
        response.extensions["ssrf_location"] = response.headers["location"]
        del response.headers["location"]


def served_from_public_address(response: httpx.Response) -> bool:
    """Whether ``response`` came from an address outside the LAN band.

    Read from the address :class:`SSRFPinnedTransport` connected to. A
    response that does not report one (a transport that is not the pinned
    one) counts as public: the rules that use this fail closed.
    """
    connected = (getattr(response, "extensions", None) or {}).get("ssrf_connected_ip")
    return connected is None or not is_lan_band(connected)


@asynccontextmanager
async def stream_request(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: httpx.Timeout | float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    initial_target: ResolvedTarget | None = None,
    scheme_downgrade: SchemeDowngrade = SchemeDowngrade.REFUSE,
    refuse_public_to_lan_redirect: bool = True,
    listed_by_public_playlist: bool = False,
) -> AsyncIterator[httpx.Response]:
    """Open a pinned streaming GET, revalidating and capping redirects.

    Every request, each redirect hop included, goes through
    :class:`SSRFPinnedTransport` under the live outbound mode: one bounded
    lookup, every record checked, then a connection to the checked address.
    The chain stops at :data:`~security.ssrf.MAX_REDIRECTS` hops, a
    ``Location`` that is not an http or https URL is refused
    (``InvalidRedirectError``), and a hop to another origin keeps only the
    headers in ``_CROSS_ORIGIN_HEADERS`` and ``If-*``. The body is not read
    here: the caller streams it from the yielded response.

    ``scheme_downgrade`` is forwarded to the transport and from there to
    :func:`~security.ssrf.validate_redirect`. It defaults to REFUSE; provider
    probes and direct stream previews opt in at their call sites.

    ``refuse_public_to_lan_redirect`` (beads nhwb1 and 7zp2t): a redirect
    from a hop that connected to a public address to one in the LAN band
    (RFC1918, ``100.64/10``, loopback) is refused with
    ``PublicToLanRedirectError``, whatever the mode. LAN to LAN and LAN to
    public are not affected. It is on by default, so it covers every caller:
    ECM's own M3U and XMLTV reads, stream previews (whose body reaches the
    browser, so a followed redirect would be a readable request into the
    LAN), the loopback relay's every fetch, and the probes. No caller turns
    it off; ``False`` exists for a future caller with a documented need, and
    naming it is the only way to get it.

    ``listed_by_public_playlist`` (bead 5bjhu): ``url`` is a resource (a
    segment, child playlist or key) that a playlist served from a public
    address listed. Its first hop is then refused with
    ``PublicToLanRedirectError`` when it is in the LAN band, as a redirect
    there would be; see :func:`served_from_public_address`. Later hops follow
    ``refuse_public_to_lan_redirect`` as usual.

    Inside :func:`stream_media_source` (bead cwa39), every hop in the LAN band
    is also refused with ``PublicAccountLanStreamError`` when the stream's M3U
    account's server is public. The scope is read once, here.
    """

    if transport is not None and scheme_downgrade is not SchemeDowngrade.REFUSE:
        # A caller-supplied transport carries its OWN policy, so honouring the
        # argument here would be a lie and ignoring it would silently drop a
        # security-relevant request. Fail loudly instead.
        raise ValueError(
            "scheme_downgrade applies to the transport this function builds; "
            "pass it to SSRFPinnedTransport when supplying your own transport"
        )
    pinned_transport = transport or SSRFPinnedTransport(
        scheme_downgrade=scheme_downgrade
    )
    client = httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        transport=pinned_transport,
        event_hooks={"response": [_hold_redirect_location]},
    )
    async with _stream_cleanup(client.aclose):
        current_url = url
        current_headers = dict(headers or {})
        from_url: str | None = None
        refuse_lan_target = (
            PUBLIC_PLAYLIST_LAN_RESOURCE_REFUSED if listed_by_public_playlist else None
        )
        stream_source = _STREAM_SOURCE.get()
        depth = 0
        while True:
            try:
                request = client.build_request("GET", current_url, headers=current_headers)
            except (httpx.InvalidURL, ValueError):
                if from_url is None:
                    raise UnparsableStreamURLError() from None
                raise InvalidRedirectError("Refusing redirect to an unparsable Location") from None
            if from_url is None and initial_target is not None:
                request.extensions["ssrf_prepared_target"] = initial_target
            elif from_url is not None:
                request.extensions["ssrf_from_url"] = from_url
            if refuse_lan_target:
                request.extensions["ssrf_refuse_lan_target"] = refuse_lan_target
            if stream_source is not None:
                request.extensions["ssrf_stream_source"] = stream_source
            response = await client.send(request, stream=True)

            location = response.extensions.pop("ssrf_location", None)
            if location:
                await response.aclose()
                depth += 1
                check_redirect_depth(depth)
                next_url = _redirect_target(current_url, location)
                if _origin(current_url) != _origin(next_url):
                    current_headers = _cross_origin_headers(current_headers)
                if refuse_public_to_lan_redirect:
                    # Unknown (a transport that does not report it) counts
                    # as public: the rule fails closed.
                    refuse_lan_target = (
                        PUBLIC_TO_LAN_REDIRECT_REFUSED
                        if served_from_public_address(response) else None
                    )
                else:
                    refuse_lan_target = None
                from_url, current_url = current_url, next_url
                continue

            async with _stream_cleanup(response.aclose):
                response.extensions["ssrf_logical_url"] = current_url
                yield response
            return


# FFmpeg's -format_whitelist for subprocess inputs (bead
# enhancedchannelmanager-043iy). FFmpeg picks a demuxer from what an input
# looks like and applies this list to it and to every demuxer it opens inside
# the input (HLS segments, renditions and init sections). Each listed demuxer
# reads only the bytes it is given. Demuxers that open further resources the
# input names (dash, imf, concat, sdp, rtsp, image2, ...) are not listed.
RELAY_FORMAT_WHITELIST = ",".join((
    # HLS, and its segments: MPEG-TS, fMP4, packed audio, WebVTT subtitles.
    "hls", "mpegts", "mov", "aac", "ac3", "eac3", "mp3", "webvtt",
    # Other media files served directly over HTTP.
    "matroska", "flv", "live_flv", "avi", "mpeg", "ogg",
))
# Direct inputs have no relay: MPEG-TS over UDP, RTP, and FLV over RTMP.
DIRECT_FORMAT_WHITELIST = "mpegts,rtp,flv,live_flv"

# FFmpeg's ``-timeout`` input option means something different per protocol
# (bead enhancedchannelmanager-g0zj1; FFmpeg 8.1.3, ``ffprobe -h protocol=X``).
# For http (the relay) and udp it is the socket I/O / read timeout in
# microseconds. For rtmp it is the wait for an INCOMING connection, in seconds,
# and it switches the protocol into listen mode. Every other input gets the
# generic ``-rw_timeout`` (microseconds, any protocol, no mode switch), except
# rtp, which gets no input option at all: the RTP demuxer opens its URL itself,
# so neither option reaches the protocol, and once packets arrive ffmpeg rejects
# the unused option ("Option not found") and cannot read a live RTP input. The
# RTP protocol reads ``timeout`` (microseconds) from its URL query instead
# (bead enhancedchannelmanager-3b5t2); see :func:`input_io_timeout`. The UDP
# protocol reads its URL query too, after the ``-timeout`` option and in its
# place, so a UDP input also carries ECM's value in its URL (bead
# enhancedchannelmanager-ooi0n).
_IO_TIMEOUT_OPTION_SCHEMES = frozenset({"http", "udp"})
_NO_INPUT_OPTION_SCHEMES = frozenset({"rtp"})
_URL_QUERY_TIMEOUT_SCHEMES = frozenset({"rtp", "udp"})


def _io_timeout_microseconds(microseconds: int) -> str:
    # The value is spliced into a URL, so only an int ECM chose is accepted.
    if type(microseconds) is not int:
        raise TypeError("I/O timeout must be an int number of microseconds")
    if microseconds <= 0:
        raise ValueError("I/O timeout must be positive")
    return str(microseconds)


def input_io_timeout_options(argument: str, microseconds: int) -> list[str]:
    """FFmpeg input options that bound network I/O for ``argument``.

    ``argument`` is the subprocess input (a relay URL or a direct UDP, RTP or
    RTMP URL); the returned options go before its ``-i``. An RTP input gets
    none: use :func:`input_io_timeout`, which also bounds it through its URL.
    """
    value = _io_timeout_microseconds(microseconds)
    scheme = urlsplit(argument).scheme.lower()
    if scheme in _NO_INPUT_OPTION_SCHEMES:
        return []
    option = "-timeout" if scheme in _IO_TIMEOUT_OPTION_SCHEMES else "-rw_timeout"
    return [option, value]


def _url_with_query_timeout(url: str, value: str, *, local_address: str | None = None) -> str:
    """``url`` with ``timeout=value`` appended as the last query parameter.

    FFmpeg's RTP and UDP protocols (8.1.3, ``rtp_open`` and ``udp_open``,
    both through ``ff_parse_opts_from_query_string``) apply the query left to
    right after URL-decoding each key, and UDP applies it after the
    ``-timeout`` option, so the last ``timeout`` in the query is the one in
    effect: ECM's, whatever the provider's URL carries. The URL as given is
    kept whole in front of it, so the scheme, host, port, path and existing
    query are unchanged. FFmpeg does not treat ``#`` as a fragment there, so
    a URL with one, whose query Python and FFmpeg would read differently, is
    refused.

    ``local_address``, when given, is appended as ``localaddr`` just before
    ``timeout`` (see :func:`_rtp_local_address`).
    """
    if "#" in url:
        raise StreamURLFragmentError()
    head, _sep, query = url.partition("?")
    suffix = (f"localaddr={local_address}&" if local_address else "") + f"timeout={value}"
    bounded = f"{head}?" + (f"{query}&" if query else "") + suffix
    # Re-check the result against the URL that passed address validation: the
    # policy reads only scheme, host and port, and those must be identical.
    before, after = urlsplit(url), urlsplit(bounded)
    if (
        after.scheme, after.netloc, after.hostname, after.port, after.path, after.fragment
    ) != (
        before.scheme, before.netloc, before.hostname, before.port, before.path, ""
    ) or not (
        after.query == suffix or after.query.endswith(f"&{suffix}")
    ):
        raise StreamURLTimeoutRewriteError()
    return bounded


# Bead enhancedchannelmanager-almrn. FFmpeg 8.1.3's rtp_open
# (libavformat/rtpproto.c) opens the RTCP socket (port + 1) for reading and
# writing, and udp_open (libavformat/udp.c) binds a socket that is not
# read-only to its ``localaddr`` option rather than to the URL's host, as it
# does for the read-only RTP socket. ECM sets ``localaddr`` to the URL's host,
# so both sockets bind the same address. The RTP demuxer carries ``localaddr``
# from the URL into its second open (rtsp.c sdp_read_header). A multicast
# group gets none: udp_open binds both sockets to the group already and joins
# it on the ``localaddr`` interface, which a group address would fail. The
# host is copied into the query unescaped, so only a plain address or name is
# accepted: FFmpeg reads it back unchanged.
_PLAIN_HOST = re.compile(r"[a-z0-9._:-]+")


def _rtp_local_address(url: str) -> str | None:
    """The ``localaddr`` for a direct RTP URL: its host, or None for a group.

    The host is the one FFmpeg binds the RTP socket to: the URL's host as
    written (lower case). A numeric host is parsed the way the resolver parses
    it (``AI_NUMERICHOST``, no lookup) to tell a multicast group apart.
    """
    host = urlsplit(url).hostname
    if not host or not _PLAIN_HOST.fullmatch(host):
        raise RtpLocalAddressError()
    try:
        infos = socket.getaddrinfo(
            host, None, type=socket.SOCK_DGRAM, flags=socket.AI_NUMERICHOST
        )
    except socket.gaierror:
        return host  # a host name
    if any(ipaddress.ip_address(info[4][0]).is_multicast for info in infos):
        return None
    return host


def input_io_timeout(argument: str, microseconds: int) -> tuple[list[str], str]:
    """FFmpeg input options and the input argument, with network I/O bounded.

    ``argument`` is a validated subprocess input (``ValidatedSubprocessInput``
    ``.argument``). Call this after validation, at the spawn: the options go
    before the input, and the returned input replaces ``argument``. An RTP or
    UDP URL changes (``timeout`` appended as the last query parameter, and for
    a unicast RTP URL ``localaddr=<host>`` just before it; see
    :func:`_rtp_local_address`); every other input is returned unchanged.
    The options come from
    :func:`input_io_timeout_options`: none for RTP, ``-timeout`` with the same
    value for UDP.
    """
    options = input_io_timeout_options(argument, microseconds)
    scheme = urlsplit(argument).scheme.lower()
    if scheme in _URL_QUERY_TIMEOUT_SCHEMES:
        local_address = _rtp_local_address(argument) if scheme == "rtp" else None
        argument = _url_with_query_timeout(
            argument, _io_timeout_microseconds(microseconds), local_address=local_address
        )
    return options, argument


@dataclass(frozen=True)
class ValidatedSubprocessInput:
    """A subprocess input that cannot perform its own HTTP request."""

    argument: str
    is_http_relay: bool = False
    _relay: _LocalStreamRelay | None = field(default=None, repr=False, compare=False)

    async def raise_for_relay_failure(self) -> None:
        """Settle handlers before trusting decoder output, then raise typed failure.

        Explicitly consumed by probes; preview cleanup must not expose upstream
        exception messages through its streaming response exception handler.
        """
        if self._relay is not None:
            try:
                with anyio.CancelScope(shield=True):
                    await self._relay.close()
            except (SSRFError, httpx.HTTPError) as exc:
                self._relay._record_failure(exc)
            if self._relay.failure is not None:
                raise self._relay.failure


_MAX_HLS_MANIFEST_BYTES = 2 * 1024 * 1024
_MAX_RELAY_RESOURCES = 1024
# Retain only public media-type hints, never a provider filename/path/query.
# FFmpeg's HLS segment-extension checks remain enabled; opaque extensionless
# tokens otherwise reject valid TS/fMP4 resources before the pinned fetch.
_RELAY_MEDIA_SUFFIXES = frozenset({
    ".m3u8", ".m3u", ".ts", ".m2ts", ".mts", ".m2t", ".mpegts",
    ".mp4", ".m4s", ".m4v", ".mov", ".m4a", ".aac", ".ac3", ".ec3",
    ".mp3", ".mp2", ".flac", ".ogg", ".opus", ".webm", ".mkv",
    ".vtt", ".webvtt", ".ttml",
})
# When the upstream path has no known media suffix (extensionless, ``.php``,
# image-disguised segments), the resource's playlist role supplies the public
# hint (GH #1151): FFmpeg still checks that the fetched bytes demux as the
# hinted container, so this satisfies its extension policy without disabling
# it. Keys and other URI attributes get no hint; FFmpeg does not check them.
_HLS_PLAYLIST_SUFFIX = ".m3u8"
_HLS_URI_TAG_SUFFIXES = {
    "#EXT-X-MEDIA": _HLS_PLAYLIST_SUFFIX,
    "#EXT-X-I-FRAME-STREAM-INF": _HLS_PLAYLIST_SUFFIX,
    "#EXT-X-MAP": ".mp4",
}
# A body is a playlist when it starts with this marker, whatever its URL or
# Content-Type says, so every playlist FFmpeg could read is rewritten.
_HLS_MARKER = b"#EXTM3U"
_HLS_SNIFF_BYTES = 64
# The relay reads playlists as bytes, the way FFmpeg's HLS demuxer does
# (ff_get_line / read_chomp_line, ff_parse_key_value), and validates the
# rewritten output line by line the same way: it must reference only relay
# tokens (bead enhancedchannelmanager-yupfg). NUL and C0 controls other than
# FFmpeg's whitespace are refused rather than emulated. Text is Latin-1
# decoded so every byte round-trips unchanged; playlist syntax is ASCII.
_HLS_CONTROL_BYTES_RE = re.compile(rb"[\x00-\x08\x0e-\x1f]")
_FFMPEG_LINE_BREAK_RE = re.compile(r"\r\n|[\r\n\x00]")
_FFMPEG_LINE_BREAK_BYTES_RE = re.compile(rb"\r\n|[\r\n\x00]")
_FFMPEG_LINE_LIMIT = 4095
_FFMPEG_SPACE = " \t\n\x0b\x0c\r"
_NON_ASCII_RE = re.compile(r"[\x80-\xff]")
_HLS_SUBTITLE_SEGMENT_SUFFIX = ".vtt"
_HLS_PLAYLIST_REFUSED = "Stream playlist refused: malformed or unrelayable resource reference"
# DASH (MPD) and IMF (CPL) manifests are refused before FFmpeg reads them.
# FFmpeg's probes for both look for these root elements in the text before the
# first NUL byte; the relay checks that text within the bytes it has already
# read to sniff for a playlist, ignoring case and namespace prefix, and never
# delays a stream to read further. RELAY_FORMAT_WHITELIST is the control that
# keeps FFmpeg from opening either format wherever the element appears.
_UNPROBED_MANIFEST_RE = re.compile(rb"<(?:[\w.-]+:)?(?:mpd|compositionplaylist)", re.I)
RELAY_MANIFEST_REFUSED = "Stream manifest refused: DASH and IMF manifests are not probed"


# The stream refusals with fixed text (bead sfmql): see
# security.ssrf.FixedTextRefusalError. A probe report shows each one's MESSAGE.
class IsolatedTransportRequiredError(FixedTextRefusalError):
    MESSAGE = "Cross-origin request requires an isolated transport"


class UnparsableStreamURLError(FixedTextRefusalError):
    MESSAGE = "Outbound URL could not be parsed"


class StreamURLFragmentError(FixedTextRefusalError):
    MESSAGE = "RTP or UDP stream URL must not contain a fragment"


class StreamURLTimeoutRewriteError(FixedTextRefusalError):
    MESSAGE = "RTP or UDP stream URL changed while adding its I/O timeout"


class RtpLocalAddressError(FixedTextRefusalError):
    MESSAGE = "RTP stream URL host cannot be used as its local address"


class RelayResourceLimitError(FixedTextRefusalError):
    MESSAGE = "Stream manifest exceeds the relay resource limit"


class RelayPlaylistRefusedError(FixedTextRefusalError):
    MESSAGE = _HLS_PLAYLIST_REFUSED


class RelayManifestRefusedError(FixedTextRefusalError):
    MESSAGE = RELAY_MANIFEST_REFUSED


class StreamURLEncodingError(FixedTextRefusalError):
    MESSAGE = "Stream URL is not valid UTF-8"


class StreamURLControlCharacterError(FixedTextRefusalError):
    MESSAGE = "Stream URL contains a control character or leading whitespace"


class StreamURLMissingHostnameError(FixedTextRefusalError):
    MESSAGE = "Stream URL has no hostname"


class LocalSocketOptionError(FixedTextRefusalError):
    MESSAGE = "Direct UDP or RTP stream URL sets a local socket option"


class SourceFilterError(FixedTextRefusalError):
    MESSAGE = "Direct UDP or RTP stream URL has an invalid source filter"


class UdpFifoSizeError(FixedTextRefusalError):
    MESSAGE = "Direct UDP stream URL sets fifo_size above ECM's limit or not as a plain number"


def _playlist_url(base_url: str, value: str) -> str:
    """Resolve a playlist URI; non-ASCII bytes are percent-encoded as sent."""
    value = _NON_ASCII_RE.sub(lambda match: "%{:02X}".format(ord(match.group())), value)
    return urljoin(base_url, value)


def _starts_like_hls(head: bytes) -> bool:
    return head.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(_HLS_MARKER)


def _ffmpeg_attributes(attributes: str):
    """Yield ``(key, start, end, value)`` the way ff_parse_key_value reads them.

    ``start:end`` spans the raw value including any quotes; ``value`` is the
    unescaped string FFmpeg would use.
    """
    index, length = 0, len(attributes)
    while True:
        while index < length and (attributes[index] in _FFMPEG_SPACE or attributes[index] == ","):
            index += 1
        if index >= length:
            return
        equals = attributes.find("=", index)
        if equals < 0:
            return
        key = attributes[index:equals]
        start = index = equals + 1
        value = []
        if index < length and attributes[index] == '"':
            index += 1
            while index < length and attributes[index] != '"':
                if attributes[index] == "\\":
                    if index + 1 >= length:
                        break
                    value.append(attributes[index + 1])
                    index += 2
                else:
                    value.append(attributes[index])
                    index += 1
            if index < length and attributes[index] == '"':
                index += 1
        else:
            while index < length and not (
                attributes[index] in _FFMPEG_SPACE or attributes[index] == ","
            ):
                value.append(attributes[index])
                index += 1
        yield key, start, index, "".join(value)


class _LocalStreamRelay:
    """Loopback-only token relay whose every upstream fetch uses ``stream_request``."""

    def __init__(
        self,
        url: str,
        headers: Mapping[str, str] | None,
        timeout,
        scheme_downgrade: SchemeDowngrade = SchemeDowngrade.REFUSE,
    ) -> None:
        self._initial_url = url
        self._headers = dict(headers or {})
        self._timeout = timeout
        # Applies to the initial fetch AND to every per-resource fetch the relay
        # makes on behalf of ffmpeg, so an HLS segment follows the same policy
        # as the manifest that named it.
        self._scheme_downgrade = scheme_downgrade
        self._targets: dict[str, str] = {}
        self._tokens_by_target: dict[str, str] = {}
        # Child playlist URL -> segment hint its parent's rendition implies.
        self._segment_suffix_by_playlist: dict[str, str] = {}
        # Resources a playlist served from a public address listed (bead
        # 5bjhu): their first hop may not be in the LAN band. A URL listed by
        # both a LAN and a public playlist stays in the set (fail closed).
        self._listed_by_public: set[str] = set()
        self._runner: web.AppRunner | None = None
        self._initial_context = None
        self._initial_response = None
        self.failure: Exception | None = None
        self._initial_token = self._register(url)

    def _record_failure(self, exc: Exception) -> None:
        # Keep one typed cause, with policy > nonretryable > transient. Concurrent
        # resource fetches must not let a 503 hide a later denial or timeout.
        self.failure = exc if self.failure is None else _preferred_stream_failure(self.failure, exc)

    def _register(self, url: str, role_suffix: str = "") -> str:
        existing = self._tokens_by_target.get(url)
        if existing is not None:
            return existing
        if len(self._targets) >= _MAX_RELAY_RESOURCES:
            raise RelayResourceLimitError()
        suffix = "." + urlsplit(url).path.rsplit(".", 1)[-1].lower()
        if suffix not in _RELAY_MEDIA_SUFFIXES:
            suffix = role_suffix
        token = secrets.token_hex(16) + suffix
        while token in self._targets:
            token = secrets.token_hex(16) + suffix
        self._targets[token] = url
        self._tokens_by_target[url] = token
        return token

    async def _read_hls_manifest(
        self, response: httpx.Response, head: bytes = b"", chunks=None
    ) -> bytes:
        content_length = response.headers.get("content-length") or response.headers.get(
            "Content-Length"
        )
        if content_length is not None and int(content_length) > _MAX_HLS_MANIFEST_BYTES:
            raise web.HTTPRequestEntityTooLarge(
                max_size=_MAX_HLS_MANIFEST_BYTES, actual_size=int(content_length)
            )

        body = bytearray(head)
        if chunks is None:
            chunks = response.aiter_bytes(chunk_size=65536)
        async for chunk in chunks:
            remaining = _MAX_HLS_MANIFEST_BYTES + 1 - len(body)
            body.extend(chunk[:remaining])
            if len(body) > _MAX_HLS_MANIFEST_BYTES:
                raise web.HTTPRequestEntityTooLarge(
                    max_size=_MAX_HLS_MANIFEST_BYTES, actual_size=len(body)
                )
        return bytes(body)

    async def start(self) -> str:
        # Resolve the initial redirect chain before any subprocess can start.
        self._initial_context = stream_request(
            self._initial_url,
            headers=self._headers,
            timeout=self._timeout,
            scheme_downgrade=self._scheme_downgrade,
        )
        self._initial_response = await self._initial_context.__aenter__()
        self._initial_response.raise_for_status()

        app = web.Application()
        app.router.add_get("/resource/{token}", self._handle)
        # A consumer may quit while the provider is stalled between chunks.
        # Cancel that handler too, so upstream cleanup need not wait for a read.
        self._runner = web.AppRunner(
            app, access_log=None, shutdown_timeout=1.0, handler_cancellation=True
        )
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}/resource/{self._initial_token}"

    async def close(self) -> None:
        runner, self._runner = self._runner, None
        context, self._initial_context = self._initial_context, None
        try:
            if runner is not None:
                await runner.cleanup()
        finally:
            if context is not None:
                await context.__aexit__(None, None, None)

    def _headers_for(self, url: str) -> dict[str, str]:
        if _origin(url) == _origin(self._initial_url):
            return dict(self._headers)
        return {
            name: value
            for name, value in self._headers.items()
            if name.lower() != "authorization"
        }

    def _local_url(
        self, request: web.Request, upstream: str, role_suffix: str = "",
        listed_by_public: bool = False,
    ) -> str:
        token = self._register(upstream, role_suffix)
        if listed_by_public:
            self._listed_by_public.add(upstream)
        return f"{request.scheme}://{request.host}/resource/{token}"

    def _rewrite_hls(
        self, request: web.Request, body: bytes, base_url: str, url: str | None = None,
        served_from_public: bool = True,
    ) -> bytes:
        """Rewrite a playlist so FFmpeg can reach only relay tokens, or refuse it.

        ``url`` is the playlist's registered upstream URL, which carries any
        segment hint its parent rendition implied; it defaults to ``base_url``.
        ``served_from_public`` marks every resource the playlist lists (bead
        5bjhu); it defaults to True, so a caller that does not know fails
        closed.
        """
        rewritten = None
        if not _HLS_CONTROL_BYTES_RE.search(body):
            text = body.removeprefix(b"\xef\xbb\xbf").decode("latin-1")
            segment_suffix = self._segment_suffix_by_playlist.get(url or base_url)
            rewritten = self._rewrite_hls_text(
                request, text, base_url, segment_suffix, served_from_public
            ).encode("latin-1")
        if rewritten is None or not self._references_only_relay(request, rewritten):
            raise RelayPlaylistRefusedError()
        return rewritten

    def _rewrite_hls_text(
        self, request: web.Request, text: str, base_url: str, segment_suffix: str | None = None,
        served_from_public: bool = True,
    ) -> str:
        source_lines = [
            line.rstrip(_FFMPEG_SPACE) for line in _FFMPEG_LINE_BREAK_RE.split(text)
        ]
        if source_lines and not source_lines[-1]:
            source_lines.pop()
        tags = {line.split(":", 1)[0].upper() for line in source_lines}
        # URI lines are variant playlists in a master playlist and media
        # segments otherwise; EXT-X-MAP marks fragmented-MP4 segments, and a
        # subtitle rendition's playlist carries WebVTT segments.
        if "#EXT-X-STREAM-INF" in tags:
            line_suffix = _HLS_PLAYLIST_SUFFIX
        elif "#EXT-X-MAP" in tags:
            line_suffix = ".m4s"
        else:
            line_suffix = segment_suffix or ".ts"
        lines = []
        for line in source_lines:
            if line and not line.startswith("#"):
                line = self._local_url(
                    request, _playlist_url(base_url, line.strip()), line_suffix,
                    served_from_public,
                )
            elif ":" in line:
                tag, attributes = line.split(":", 1)
                tag_suffix = _HLS_URI_TAG_SUFFIXES.get(tag.upper(), "")
                parsed = list(_ffmpeg_attributes(attributes))
                subtitles = tag.upper() == "#EXT-X-MEDIA" and any(
                    key == "TYPE" and value == "SUBTITLES" for key, _s, _e, value in parsed
                )
                rewritten, cursor = [], 0
                for key, start, end, value in parsed:
                    if key != "URI" or not value:
                        continue
                    upstream = _playlist_url(base_url, value)
                    local = self._local_url(request, upstream, tag_suffix, served_from_public)
                    if subtitles:
                        self._segment_suffix_by_playlist[upstream] = _HLS_SUBTITLE_SEGMENT_SUFFIX
                    rewritten += [attributes[cursor:start], f'"{local}"']
                    cursor = end
                line = f"{tag}:{''.join(rewritten)}{attributes[cursor:]}"
            lines.append(line)
        return "\n".join(lines) + "\n"

    def _references_only_relay(self, request: web.Request, data: bytes) -> bool:
        """Read ``data`` line by line as FFmpeg will; every URI must be a relay token.

        FFmpeg takes resources only from URI lines and URI attributes, so
        other attributes (session data, steering, date ranges) are not read.
        """
        prefix = f"{request.scheme}://{request.host}/resource/"

        def is_relay(value: str) -> bool:
            return value.startswith(prefix) and value[len(prefix):] in self._targets

        for raw in _FFMPEG_LINE_BREAK_BYTES_RE.split(data):
            line = raw[:_FFMPEG_LINE_LIMIT].decode("latin-1").rstrip(_FFMPEG_SPACE)
            if not line:
                continue
            if not line.startswith("#"):
                if not is_relay(line):
                    return False
                continue
            if ":" not in line:
                continue
            _tag, attributes = line.split(":", 1)
            for key, _start, _end, value in _ffmpeg_attributes(attributes):
                if key == "URI" and value and not is_relay(value):
                    return False
        return True

    async def _serve(self, request: web.Request, response: httpx.Response, url: str):
        content_type = response.headers.get("content-type", "")
        is_hls = urlsplit(url).path.lower().endswith(".m3u8") or "mpegurl" in content_type.lower()
        chunks = response.aiter_bytes(chunk_size=65536)
        head = b""
        if not is_hls:
            # Undeclared playlists are still playlists to FFmpeg; sniff them.
            async for chunk in chunks:
                head += chunk
                if len(head) >= _HLS_SNIFF_BYTES:
                    break
            is_hls = _starts_like_hls(head[:_HLS_SNIFF_BYTES])
        if is_hls:
            body = await self._read_hls_manifest(response, head, chunks)
            base_url = str(response.extensions.get("ssrf_logical_url", url))
            rewritten = self._rewrite_hls(
                request, body, base_url, url, served_from_public_address(response)
            )
            return web.Response(body=rewritten, content_type="application/vnd.apple.mpegurl")
        if _UNPROBED_MANIFEST_RE.search(head.split(b"\0", 1)[0]):
            raise RelayManifestRefusedError()

        downstream = web.StreamResponse(
            status=response.status_code,
            headers={"Content-Type": content_type or "application/octet-stream"},
        )
        request["_ecm_relay_downstream"] = downstream
        try:
            await downstream.prepare(request)
        except (ConnectionResetError, BrokenPipeError):
            return downstream
        if head:
            try:
                await downstream.write(head)
            except (ConnectionResetError, BrokenPipeError):
                return downstream
        async for chunk in chunks:
            # Only downstream writes are suppressed. An upstream read failure
            # or cancellation must retain its own failure/cleanup semantics.
            try:
                await downstream.write(chunk)
            except (ConnectionResetError, BrokenPipeError):
                return downstream
        try:
            await downstream.write_eof()
        except (ConnectionResetError, BrokenPipeError):
            return downstream
        return downstream

    async def _handle(self, request: web.Request):
        token = request.match_info["token"]
        url = self._targets.get(token)
        if url is None:
            raise web.HTTPNotFound()
        try:
            if token == self._initial_token and self._initial_response is not None:
                response, self._initial_response = self._initial_response, None
                context, self._initial_context = self._initial_context, None
                # Ownership moves to this handler. Retain the serve failure
                # even if response/client cleanup fails at the same time.
                async with _stream_cleanup(lambda: context.__aexit__(None, None, None)):
                    return await self._serve(request, response, url)
            async with stream_request(
                url,
                headers=self._headers_for(url),
                timeout=self._timeout,
                scheme_downgrade=self._scheme_downgrade,
                listed_by_public_playlist=url in self._listed_by_public,
            ) as response:
                response.raise_for_status()
                return await self._serve(request, response, url)
        except (SSRFError, httpx.HTTPError) as exc:
            # Keep provenance private, before sending the generic loopback error.
            self._record_failure(exc)
            downstream = request.get("_ecm_relay_downstream")
            if downstream is not None and downstream.prepared:
                # Headers already went out: abort the partial body rather than
                # injecting a second HTTP response into its chunked payload.
                downstream.force_close()
                if request.transport is not None:
                    request.transport.close()
                return downstream
            raise web.HTTPBadGateway(text="Upstream stream resource denied") from exc


@asynccontextmanager
async def validated_subprocess_input(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: httpx.Timeout | float | None = None,
    startup_timeout: float | None = None,
    scheme_downgrade: SchemeDowngrade = SchemeDowngrade.REFUSE,
) -> AsyncIterator[ValidatedSubprocessInput]:
    """Resolve redirects before spawn and expose HTTP through a loopback relay.

    Direct IPTV transports remain subprocess-owned after address validation.
    For HTTP(S), ECM owns DNS, redirects, TLS identity and credentials for the
    lifetime of every resource; FFmpeg receives only opaque loopback URLs.

    ``scheme_downgrade`` defaults to REFUSE and is forwarded to the relay's
    redirect validation. Provider probes and direct stream previews opt in.

    ``startup_timeout`` bounds the complete acquisition (DNS and redirects
    included), separately from HTTP inactivity timeouts and media sampling.
    Cancelling a worker-thread DNS lookup stops awaiting it, not the OS lookup;
    its result is discarded and cannot initiate a provider connection.
    """

    scheme = urlsplit(url).scheme.lower()
    if scheme not in {"http", "https"}:
        source = _STREAM_SOURCE.get()

        async def validate():
            target = await _validate_with_dns_retry(validate_stream_subprocess_url, url)
            # Bead cwa39. FFmpeg resolves a direct input's name itself, so this
            # shares the validation-to-connect race documented on
            # validate_stream_subprocess_url.
            if source is not None:
                await _refuse_lan_stream_of_public_source(source, target.ip)

        await asyncio.wait_for(validate(), timeout=startup_timeout)
        yield ValidatedSubprocessInput(argument=url)
        return

    relay = _LocalStreamRelay(url, headers, timeout, scheme_downgrade)
    # Startup can fail after acquiring upstream but before yield. Retain that
    # primary outcome while closing owned resources, including cancellation.
    async with _stream_cleanup(relay.close):
        relay_url = await asyncio.wait_for(relay.start(), timeout=startup_timeout)
        yield ValidatedSubprocessInput(
            argument=relay_url, is_http_relay=True, _relay=relay
        )




def validate_stream_subprocess_url(url: str) -> ResolvedTarget:
    """Validate a direct non-HTTP FFmpeg/ffprobe input before process start.

    HTTP(S) inputs use :func:`validated_subprocess_input` and the pinned relay.
    This function preserves direct UDP/RTP/RTMP compatibility by validating
    literal addresses and every current DNS answer at each process start/retry.
    Those direct transports retain a DNS validation-to-connect race.

    A URL that is not strict UTF-8, or that contains a control character
    (or starts with a space), is refused before it is parsed. After the address check, a UDP or RTP URL
    whose query sets FFmpeg's local socket options, or carries a source
    filter that is not a plain address list, is refused
    (:func:`_refuse_local_socket_options`), as is a UDP URL whose
    ``fifo_size`` is not a plain number up to
    :data:`MAX_UDP_FIFO_SIZE_PACKETS` (:func:`_refuse_unbounded_fifo_size`).

    Returns the checked target (for a direct input, its host and port behind
    a synthetic ``http`` scheme), so a caller can judge the address it checked.
    """

    # FFmpeg's argv is os.fsencode(url) (surrogateescape): a lone surrogate
    # U+DC80..U+DCFF becomes one byte there. Only strict UTF-8 is accepted,
    # so the bytes the checks below read are the bytes FFmpeg receives.
    try:
        url.encode("utf-8")
    except UnicodeEncodeError:
        raise StreamURLEncodingError() from None

    # Before urlsplit, which drops tab, CR and LF anywhere and strips leading
    # C0 characters and spaces: FFmpeg receives the URL exactly as given, so
    # the two would read different hosts, schemes or queries.
    if _CONTROL_CHARACTERS.search(url) or url[:1] == " ":
        raise StreamURLControlCharacterError()

    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    mode = get_ssrf_mode()
    if scheme in {"http", "https"}:
        return validate_outbound_url(url, mode)

    # FFmpeg also supports direct IPTV transports. Reuse the shared address
    # policy through a synthetic HTTP authority; only the scheme is synthetic,
    # while hostname/port and every resolved record are the real destination.
    if scheme not in {"udp", "rtp", "rtmp"}:
        raise SSRFError(f"Disallowed stream URL scheme '{scheme or '(none)'}'")
    if not parsed.hostname:
        raise StreamURLMissingHostnameError()
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    try:
        port = parsed.port
    except ValueError as exc:
        raise SSRFError(f"Invalid port in stream URL: {exc}") from exc
    authority = f"{host}:{port}" if port is not None else host
    target = validate_outbound_url(f"http://{authority}/", mode)
    if scheme in _LOCAL_SOCKET_QUERY_SCHEMES:
        _refuse_local_socket_options(url)
    if scheme == "udp":
        _refuse_unbounded_fifo_size(url)
    return target


# Bead enhancedchannelmanager-dragr. FFmpeg 8.1.3's udp and rtp protocols
# (udp_open, rtp_open) read options from a direct input's URL query. The
# ones below move the local socket FFmpeg binds for the input (by default to
# the URL's host and port: udp_open's bind_addr and local_port) or set
# SO_REUSEADDR on it: udp.c options[] localport, local_port, localaddr
# (also the multicast join interface), reuse and reuse_socket; rtpproto.c
# options[] local_rtpport, localrtpport, localport, local_rtcpport,
# localrtcpport and localaddr, which rtp_open copies into the inner udp URLs
# it opens (build_udp_url). The RTP demuxer also copies a raw ``localaddr``
# from the URL into the RTP URL it reopens (rtsp.c sdp_read_header). The
# URL's query does not choose ECM's local socket, so a URL setting any of
# them is refused, whatever its value. FFmpeg matches option names exactly; ECM
# refuses them in any letter case.
_LOCAL_SOCKET_QUERY_SCHEMES = frozenset({"udp", "rtp"})
_REFUSED_LOCAL_SOCKET_OPTIONS = frozenset({
    b"localaddr", b"localport", b"local_port", b"reuse", b"reuse_socket",
    b"local_rtpport", b"localrtpport", b"local_rtcpport", b"localrtcpport",
})
# Source filtering (``sources`` for source-specific multicast, ``block``)
# is kept, but its value must be a plain list of addresses or host names:
# rtp_open copies the URL-decoded value unescaped into the inner udp URL, and
# the RTP demuxer copies the raw value into the SDP it builds, so anything
# else (an encoded '&', '%', '+', quoting) could carry further options.
_SOURCE_FILTER_OPTIONS = frozenset({b"sources", b"block"})
_SOURCE_FILTER_VALUE = re.compile(rb"[A-Za-z0-9.:,_-]*")
# C0 controls and DEL. urlsplit drops '\t', '\r', '\n' and leading C0s.
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
# find_opt decodes a name into a 128-byte buffer and treats a name that does
# not fit (raw length 128 or more) as unknown, so FFmpeg ignores it.
_FFMPEG_OPTION_NAME_BUFFER = 128
_HEX_DIGITS = frozenset(b"0123456789abcdefABCDEF")


def _ffmpeg_urldecode(raw: bytes) -> bytes:
    """FFmpeg 8.1.3 ``urldecode`` (libavformat/urldecode.c), '+' as space.

    A '%' followed by two hex digits is that byte; a '%' with at least two
    more bytes that are not both hex digits is copied with them, unchanged;
    a '%' closer to the end is copied as-is.
    """
    decoded = bytearray()
    index, length = 0, len(raw)
    while index < length:
        char = raw[index]
        index += 1
        if char == 0x25 and index + 1 < length:  # '%'
            high, low = raw[index], raw[index + 1]
            index += 2
            if high in _HEX_DIGITS and low in _HEX_DIGITS:
                decoded.append(int(bytes((high, low)), 16))
            else:
                decoded += bytes((char, high, low))
        elif char == 0x2B:  # '+'
            decoded.append(0x20)
        else:
            decoded.append(char)
    return bytes(decoded)


def _ffmpeg_query_options(url: str):
    """(name, raw value) for each option FFmpeg reads from ``url``'s query.

    Ported from ``ff_parse_opts_from_query_string`` and ``find_opt``
    (libavformat/utils.c, 8.1.3): the query starts at the first '?' (FFmpeg
    has no fragment); options split on raw '&' and a name ends at the first
    raw '='; the name is URL-decoded with '+' as space and, being a C string,
    ends at a decoded NUL. A name of 128 raw bytes or more is ignored by
    FFmpeg and given as ``None``.
    """
    _head, separator, query = url.encode("utf-8").partition(b"?")
    if not separator:
        return
    for part in query.split(b"&"):
        name, _equals, value = part.partition(b"=")
        if len(name) >= _FFMPEG_OPTION_NAME_BUFFER:
            yield None, value
        else:
            yield _ffmpeg_urldecode(name).split(b"\0", 1)[0], value


def _ffmpeg_query_option_names(url: str):
    for name, _value in _ffmpeg_query_options(url):
        yield name


def _refuse_local_socket_options(url: str) -> None:
    """Refuse a direct UDP/RTP URL that sets FFmpeg's local socket options."""
    for name, value in _ffmpeg_query_options(url):
        if name is None:
            continue
        name = name.lower()
        if name in _REFUSED_LOCAL_SOCKET_OPTIONS:
            raise LocalSocketOptionError()
        if name in _SOURCE_FILTER_OPTIONS and not _SOURCE_FILTER_VALUE.fullmatch(value):
            raise SourceFilterError()


# Bead enhancedchannelmanager-vkckc. FFmpeg 8.1.3's udp protocol reads
# ``fifo_size`` (packets of 188 bytes; default 7*4096 = 28672, about 5.4 MB;
# range 0 to INT_MAX) from the URL query and, for an input, allocates a ring
# buffer of that size when it opens (udp_open: circular_buffer_size *= 188,
# then av_fifo_alloc2). av_opt_set also accepts expressions and suffixes
# ("10M", "0x989680"), so ECM accepts only plain decimal digits, after
# FFmpeg's URL decoding, up to 1,000,000 packets (188 MB), the value commonly
# given in provider URLs. The rtp protocol has no fifo_size option and opens
# its inner udp URLs with fifo_size=0 (rtpproto.c build_udp_url), so RTP URLs
# are not checked.
MAX_UDP_FIFO_SIZE_PACKETS = 1_000_000
_FIFO_SIZE_OPTION = b"fifo_size"
_DECIMAL_DIGITS = re.compile(rb"[0-9]+")


def _refuse_unbounded_fifo_size(url: str) -> None:
    """Refuse a direct UDP URL whose ``fifo_size`` is not a plain number in bounds."""
    for name, value in _ffmpeg_query_options(url):
        if name is None or name.lower() != _FIFO_SIZE_OPTION:
            continue
        decoded = _ffmpeg_urldecode(value)
        # Leading zeros stripped first: the length check keeps int() small.
        digits = decoded.lstrip(b"0")
        if (
            not _DECIMAL_DIGITS.fullmatch(decoded)
            or len(digits) > len(str(MAX_UDP_FIFO_SIZE_PACKETS))
            or int(digits or b"0") > MAX_UDP_FIFO_SIZE_PACKETS
        ):
            raise UdpFifoSizeError()


def prepare_stream_http_url(url: str) -> ResolvedTarget:
    """Validate an HTTP stream once for a later pinned ``stream_request``."""

    return validate_outbound_url(url, get_ssrf_mode())


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return scheme, (parsed.hostname or "").lower(), port

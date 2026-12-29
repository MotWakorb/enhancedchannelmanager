"""Read a provider's response body with a cap on what it can cost (bead eyjxn).

ECM reads M3U playlists and XMLTV files from provider URLs (``routers/m3u.py``,
``routers/epg.py``). A provider controls the size of the body, whether it
honours ``Range``, what ``Content-Length`` says (or whether it says anything),
and how it compresses: a gzip body of about 100 KB inflates to 100 MB, and
nesting a ``.gz`` file inside ``Content-Encoding: gzip`` doubles that trick.

:func:`read_bounded` reads the raw bytes off the wire (``aiter_raw``, so httpx
does not inflate them on its own), stops at ``max_download`` raw bytes, and
inflates up to :data:`MAX_GZIP_LAYERS` gzip layers (``Content-Encoding`` and
then a gzip file, or a gzip file in a gzip file) with every layer's output
held to ``max_output``. A layer is recognised by the gzip magic number, so a
``.gz`` file served without ``Content-Encoding`` is inflated and a plain file
is not. With ``stop_at`` the read ends once the inflated text contains it
(the XMLTV readers stop at the first ``<programme>``).

The caps bound the size, not the time: httpx's read timeout applies to each
read, so a server that sends a byte just inside it can hold a fetch open with
no end (bead hdhms). :func:`fetch_deadline` puts one wall-clock deadline over
the whole fetch (connect, headers and body), and
:func:`fetch_deadline_seconds` sizes it from the download cap.
"""
from __future__ import annotations

import asyncio
import zlib
from contextlib import asynccontextmanager
from typing import AsyncIterator

import httpx

#: ``Content-Encoding: gzip`` and a ``.gz`` file inside it; never deeper.
MAX_GZIP_LAYERS = 2
_GZIP_MAGIC = b"\x1f\x8b"
# Inflate in pieces of at most this many bytes, so no single call can
# allocate more than the remaining budget plus this.
_INFLATE_STEP = 1024 * 1024


class BodyTooLargeError(Exception):
    """The body went past a cap.

    Attributes:
        limit: the cap, in bytes.
        inflated: True when the inflated output went past ``max_output``,
            False when the raw download went past ``max_download``.
    """

    def __init__(self, limit: int, *, inflated: bool):
        self.limit = limit
        self.inflated = inflated
        super().__init__(
            f"{'Inflated body' if inflated else 'Download'} exceeded {limit} bytes"
        )


class BodyDecodeError(Exception):
    """The body says it is compressed and does not inflate."""


#: The slowest average rate a source fetch is allowed: 256 KiB/s (2 Mbit/s).
FETCH_MIN_RATE_BYTES_PER_SECOND = 256 * 1024
#: Time for the lookup, the connect and the first byte, on top of the transfer.
FETCH_START_ALLOWANCE_SECONDS = 60
#: No fetch runs longer than this, whatever its cap.
FETCH_MAX_DEADLINE_SECONDS = 600


def fetch_deadline_seconds(max_download: int) -> float:
    """The wall-clock deadline for a fetch whose download is capped at ``max_download``.

    The cap read at :data:`FETCH_MIN_RATE_BYTES_PER_SECOND`, plus
    :data:`FETCH_START_ALLOWANCE_SECONDS`, held to
    :data:`FETCH_MAX_DEADLINE_SECONDS`. A source that sends its whole
    capped body slower than that on average is failed; a real one sends a
    few MB in seconds.
    """
    return min(
        FETCH_START_ALLOWANCE_SECONDS + max_download / FETCH_MIN_RATE_BYTES_PER_SECOND,
        FETCH_MAX_DEADLINE_SECONDS,
    )


def deadline_text(seconds: float) -> str:
    """``seconds`` as an operator reads it: ``10 minutes``, ``160 seconds``."""
    if seconds >= 120 and seconds % 60 == 0:
        return f"{int(seconds // 60)} minutes"
    return f"{seconds:g} seconds"


class FetchDeadlineError(Exception):
    """The fetch ran past its wall-clock deadline (bead hdhms).

    Attributes:
        seconds: the deadline, in seconds.
    """

    def __init__(self, seconds: float):
        self.seconds = seconds
        super().__init__(f"Fetch exceeded its {seconds:g} s deadline")


@asynccontextmanager
async def fetch_deadline(seconds: float) -> AsyncIterator[None]:
    """Cancel the block once ``seconds`` have passed; raise :class:`FetchDeadlineError`.

    Wrap the whole ``stream_request(...)`` block, so leaving it on the
    deadline closes the response and its connection. A ``TimeoutError`` the
    block raises itself is not the deadline and propagates unchanged.
    """
    scope = asyncio.timeout(seconds)
    try:
        async with scope:
            yield
    except TimeoutError:
        if scope.expired():
            raise FetchDeadlineError(seconds) from None
        raise


class _Layer:
    """One gzip (or deflate) layer, with its own output budget."""

    def __init__(self, wbits: int, budget: int):
        self._wbits = wbits
        self._budget = budget
        self._produced = 0
        self._decompressor = zlib.decompressobj(wbits)

    def inflate(self, data: bytes) -> bytes:
        out = bytearray()
        pending = data
        while pending:
            room = self._budget - self._produced
            try:
                piece = self._decompressor.decompress(
                    pending, min(room + 1, _INFLATE_STEP)
                )
            except zlib.error:
                raise BodyDecodeError("Compressed body does not inflate") from None
            self._produced += len(piece)
            if self._produced > self._budget:
                raise BodyTooLargeError(self._budget, inflated=True)
            out.extend(piece)
            pending = self._decompressor.unconsumed_tail
            if self._decompressor.eof:
                # A gzip file may hold several members, one after another.
                rest = self._decompressor.unused_data
                if not rest.startswith(_GZIP_MAGIC):
                    break
                self._decompressor = zlib.decompressobj(self._wbits)
                pending = rest
        return bytes(out)


class _Pipeline:
    """Raw chunks in, inflated bytes out, through at most MAX_GZIP_LAYERS layers."""

    def __init__(self, content_encoding: str, max_output: int):
        self._max_output = max_output
        self._layers: list[_Layer] = []
        encoding = content_encoding.strip().lower()
        if encoding in ("gzip", "x-gzip"):
            self._layers.append(_Layer(zlib.MAX_WBITS | 16, max_output))
        elif encoding == "deflate":
            self._layers.append(_Layer(zlib.MAX_WBITS, max_output))
        elif encoding not in ("", "identity"):
            raise BodyDecodeError(f"Unsupported Content-Encoding {encoding!r}")
        # The first bytes out of the last layer, held until it is known
        # whether they start another gzip layer.
        self._sniff: bytearray | None = bytearray()

    def feed(self, chunk: bytes) -> bytes:
        data = chunk
        for layer in self._layers:
            data = layer.inflate(data)
        while self._sniff is not None:
            self._sniff.extend(data)
            if len(self._sniff) < len(_GZIP_MAGIC):
                return b""
            held, self._sniff = bytes(self._sniff), None
            if held.startswith(_GZIP_MAGIC) and len(self._layers) < MAX_GZIP_LAYERS:
                layer = _Layer(zlib.MAX_WBITS | 16, self._max_output)
                self._layers.append(layer)
                data = layer.inflate(held)
                self._sniff = bytearray()
                continue
            return held
        return data

    def finish(self) -> bytes:
        """What is still held (a body shorter than the gzip magic number)."""
        held, self._sniff = bytes(self._sniff or b""), None
        return held


async def read_bounded(
    response: httpx.Response,
    *,
    max_download: int,
    max_output: int,
    stop_at: bytes | None = None,
) -> bytes:
    """Read ``response``'s body, inflated, within the caps.

    Args:
        response: a streamed response whose body has not been read.
        max_download: the most raw bytes to read off the wire.
        max_output: the most bytes any layer may inflate to, and the most
            the returned body may hold.
        stop_at: stop reading once the body contains this.

    Returns:
        The inflated body (up to and a little past ``stop_at`` when given).

    Raises:
        BodyTooLargeError: a cap was passed before the body (or ``stop_at``)
            was complete.
        BodyDecodeError: the body does not inflate, or uses a
            ``Content-Encoding`` other than gzip or deflate.
    """
    pipeline = _Pipeline(response.headers.get("content-encoding", ""), max_output)
    downloaded = 0
    body = bytearray()
    async for chunk in response.aiter_raw():
        downloaded += len(chunk)
        if downloaded > max_download:
            raise BodyTooLargeError(max_download, inflated=False)
        previous = len(body)
        body.extend(pipeline.feed(chunk))
        if len(body) > max_output:
            raise BodyTooLargeError(max_output, inflated=True)
        if stop_at is not None and body.find(
            stop_at, max(0, previous - len(stop_at))
        ) >= 0:
            return bytes(body)
    body.extend(pipeline.finish())
    if len(body) > max_output:
        raise BodyTooLargeError(max_output, inflated=True)
    return bytes(body)

"""OneDrive uploads a file over the simple-upload limit through a Graph upload session (bead 0mr9t).

Graph's one-request upload (``PUT .../content``) takes at most 250 MB. A larger
backup now goes through an upload session: ``createUploadSession`` on
``graph.microsoft.com`` returns an ``uploadUrl``, and the file is sent to it
in ordered byte ranges. The ``uploadUrl`` is the one host outside the two
fixed Microsoft hosts the adapter may reach, so it is held narrowly:

* accepted only from the ``createUploadSession`` response;
* ``https`` on port 443, no user info, on a single-label ``*.sharepoint.com``
  host (Microsoft 365 endpoint set 31, SharePoint Online and OneDrive for
  Business);
* resolved, checked and pinned by ``SSRFPinnedTransport`` like every other
  request, with no redirect followed;
* sent no ``Authorization`` header (the URL is pre-authenticated);
* a secret: never in a log line or an error;
* chunks are a multiple of 320 KiB, read from the open file one at a time,
  each retried a bounded number of times;
* a failed upload cancels the session (``DELETE`` on the ``uploadUrl``).

Layer: the adapter, its pinned transport and the address check are real;
below them the socket layer is :class:`FakeGraph`. No real Microsoft account
and no network: this proves ECM's code paths, not the real service.
"""
from __future__ import annotations

import json
import logging
from urllib.parse import unquote

import httpx
import pytest

from cloud_storage import onedrive_adapter
from cloud_storage.onedrive_adapter import OneDriveAdapter
from log_utils import install_http_client_log_redaction
from security import stream_outbound
from tests._outbound_pin_harness import (  # noqa: F401 -- fixtures
    install_resolver,
    socket_guard,
)

MS_IP = "20.190.151.68"
GRAPH_HOST = "graph.microsoft.com"
UPLOAD_HOST = "contoso-my.sharepoint.com"
DRIVE = "b!synthetic-drive_01"
TOKEN = "synthetic-graph-token-0mr9t"
# The part of an uploadUrl that authenticates it. It must never be logged.
UPLOAD_SECRET = "tempauth=synthetic-0mr9t-preauth"
UPLOAD_URL = (
    f"https://{UPLOAD_HOST}/personal/ecm/_api/v2.0/drives/{DRIVE}/items/x/uploadSession"
    f"?guid=0mr9t&{UPLOAD_SECRET}"
)
CHUNK = 320 * 1024
WEB_URL = "https://contoso-my.sharepoint.com/personal/ecm/Documents/ECM/big.zip"


class FakeGraph:
    """Graph and one upload-session host behind the socket layer.

    ``session_url`` is what ``createUploadSession`` answers. ``chunk_script``
    gives the status for each PUT to the session in order; when it runs out,
    a PUT answers 202, or 201 with the item once the last byte is in.
    """

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.session_url: object = UPLOAD_URL
        self.chunk_script: list[int] = []
        self.received = bytearray()
        self.total: int | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.headers["Host"]
        if host == GRAPH_HOST:
            assert request.headers["Authorization"] == f"Bearer {TOKEN}"
            path = unquote(request.url.path)
            if request.method == "POST" and path.endswith(":/createUploadSession"):
                return _json(request, 200, {
                    "uploadUrl": self.session_url,
                    "expirationDateTime": "2026-12-28T00:00:00Z",
                })
            if request.method == "PUT" and path.endswith(":/content"):
                return _json(request, 201, {"webUrl": WEB_URL + "?simple"})
            return _json(request, 400, {"error": {"code": "unexpectedRequest"}})

        if request.method == "DELETE":
            return httpx.Response(204, request=request)
        assert request.method == "PUT", request.method
        if self.chunk_script:
            status = self.chunk_script.pop(0)
            if status != 202:
                return _json(request, status, {"error": {"code": "scripted",
                                                         "message": f"echo {request.url}"}})
        start, end, total = _content_range(request)
        assert start == len(self.received), (start, len(self.received))
        self.received.extend(request.content)
        self.total = total
        if end + 1 == total:
            return _json(request, 201, {"name": "big.zip", "webUrl": WEB_URL})
        return _json(request, 202, {"nextExpectedRanges": [f"{end + 1}-"]})

    def chunk_puts(self):
        return [r for r in self.requests if r.headers["Host"] != GRAPH_HOST and r.method == "PUT"]

    def deletes(self):
        return [r for r in self.requests if r.method == "DELETE"]


def _json(request, status, body):
    return httpx.Response(status, text=json.dumps(body), request=request)


def _content_range(request):
    unit, _, rest = request.headers["Content-Range"].partition(" ")
    assert unit == "bytes"
    span, _, total = rest.partition("/")
    start, _, end = span.partition("-")
    return int(start), int(end), int(total)


@pytest.fixture
def graph(monkeypatch, socket_guard):
    fake = FakeGraph()

    class Transport(httpx.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            pass

        async def handle_async_request(self, request):
            await request.aread()
            fake.requests.append(request)
            return fake.handle(request)

        async def aclose(self):
            return None

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Transport)
    monkeypatch.setattr(httpx._client, "AsyncHTTPTransport", Transport)
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    # As main does at startup (bead evoj1): httpx's own request line, which
    # quotes the whole URL at INFO, is cut to the origin before any handler.
    install_http_client_log_redaction()
    # Small files take the session path, in 320 KiB chunks, with no retry wait.
    # raising=False so a red check against code without these constants fails
    # on behaviour, not in setup; test_the_chunk_size_is_a_bounded_multiple_of_320_kib
    # pins that the names exist.
    monkeypatch.setattr(onedrive_adapter, "_SIMPLE_UPLOAD_MAX_BYTES", CHUNK, raising=False)
    monkeypatch.setattr(onedrive_adapter, "_SESSION_CHUNK_BYTES", CHUNK, raising=False)
    monkeypatch.setattr(onedrive_adapter, "_SESSION_RETRY_DELAYS", (0.0, 0.0, 0.0), raising=False)
    return fake


def _adapter():
    adapter = OneDriveAdapter({
        "client_id": "cid", "client_secret": "synthetic-client-secret",
        "tenant_id": "contoso.onmicrosoft.com", "drive_id": DRIVE, "folder_path": "/ECM",
    })
    adapter._token = TOKEN
    return adapter


def _file(tmp_path, size):
    path = tmp_path / "ecm-backup-2026-12-27_120000.zip"
    path.write_bytes(bytes(i % 251 for i in range(size)))
    return path


def _assert_secret_kept(caplog, result=None):
    """The uploadUrl's path and query (what authenticates it) are in no log line.

    Its host is in no line the adapter writes either. Two infrastructure lines
    written for every outbound request ECM makes may name it, and only by
    origin: the shared chokepoint's DEBUG "[SSRF] Validated outbound" record
    (scheme, host, port, address, mode), and httpx's own request line, which
    ``log_utils.install_http_client_log_redaction`` cuts to the origin.
    """
    for record in caplog.records:
        text = record.getMessage()
        assert UPLOAD_SECRET not in text, text
        assert "tempauth" not in text, text
        assert "uploadSession" not in text, text
        if record.name not in ("security.ssrf", "httpx"):
            assert UPLOAD_HOST not in text, (record.name, text)
    if result is not None:
        assert UPLOAD_SECRET not in (result.error or "")
        assert UPLOAD_HOST not in (result.error or "")


# --- the session path ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_large_file_goes_up_in_ordered_chunks_without_the_bearer(
    monkeypatch, graph, tmp_path, caplog,
):
    caplog.set_level(logging.DEBUG)
    resolver = install_resolver(monkeypatch, [MS_IP])
    path = _file(tmp_path, 2 * CHUNK + 1000)

    result = await _adapter().upload(path, "daily/big.zip")

    assert result.success is True, result.error
    assert result.remote_url == WEB_URL
    assert result.file_size == 2 * CHUNK + 1000
    assert bytes(graph.received) == path.read_bytes()
    session = [r for r in graph.requests if r.headers["Host"] == GRAPH_HOST]
    assert [r.method for r in session] == ["POST"]
    assert unquote(session[0].url.path) == (
        f"/v1.0/drives/{DRIVE}/root:/ECM/daily/big.zip:/createUploadSession"
    )
    assert json.loads(session[0].content) == {
        "item": {"@microsoft.graph.conflictBehavior": "replace"},
    }
    puts = graph.chunk_puts()
    assert [r.headers["Content-Range"] for r in puts] == [
        f"bytes 0-{CHUNK - 1}/{2 * CHUNK + 1000}",
        f"bytes {CHUNK}-{2 * CHUNK - 1}/{2 * CHUNK + 1000}",
        f"bytes {2 * CHUNK}-{2 * CHUNK + 999}/{2 * CHUNK + 1000}",
    ]
    for request in puts:
        assert "Authorization" not in request.headers
        assert request.url.scheme == "https"
        assert request.url.host == MS_IP           # pinned to the checked address
        assert request.headers["Host"] == UPLOAD_HOST
        assert request.extensions["sni_hostname"] == UPLOAD_HOST
        assert request.url.params.get("tempauth") == "synthetic-0mr9t-preauth"
    assert UPLOAD_HOST in resolver.lookups
    assert graph.deletes() == []
    _assert_secret_kept(caplog, result)


@pytest.mark.asyncio
async def test_a_file_at_the_limit_still_uses_one_request(monkeypatch, graph, tmp_path):
    install_resolver(monkeypatch, [MS_IP])

    result = await _adapter().upload(_file(tmp_path, CHUNK), "daily/small.zip")

    assert result.success is True, result.error
    assert [(r.method, r.headers["Host"]) for r in graph.requests] == [("PUT", GRAPH_HOST)]


def test_the_chunk_size_is_a_bounded_multiple_of_320_kib():
    size = onedrive_adapter._SESSION_CHUNK_BYTES
    assert size % (320 * 1024) == 0
    assert 0 < size < 60 * 1024 * 1024
    assert onedrive_adapter._SIMPLE_UPLOAD_MAX_BYTES <= 250_000_000


# --- the uploadUrl is held narrowly -------------------------------------------


REFUSED_URLS = [
    pytest.param(f"https://evil.example/up?{UPLOAD_SECRET}", id="other-host"),
    pytest.param(f"https://{UPLOAD_HOST}.evil.example/up", id="suffix-trick"),
    pytest.param("https://evilsharepoint.com/up", id="no-dot"),
    pytest.param("https://sharepoint.com/up", id="bare-domain"),
    pytest.param("https://a.b.sharepoint.com/up", id="two-labels"),
    pytest.param("https://sn3302.up.1drv.com/up/x", id="personal-onedrive"),
    pytest.param("https://169.254.169.254/latest/meta-data/", id="metadata-ip"),
    pytest.param(f"http://{UPLOAD_HOST}/up", id="http"),
    pytest.param(f"https://{UPLOAD_HOST}:8443/up", id="port"),
    pytest.param(f"https://user:pw@{UPLOAD_HOST}/up", id="userinfo"),
    pytest.param(["not", "a", "url"], id="not-a-string"),
    pytest.param(None, id="missing"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_url", REFUSED_URLS)
async def test_an_upload_url_off_the_allowlist_is_never_contacted(
    monkeypatch, graph, tmp_path, caplog, session_url,
):
    caplog.set_level(logging.DEBUG)
    install_resolver(monkeypatch, [MS_IP])
    graph.session_url = session_url

    result = await _adapter().upload(_file(tmp_path, 2 * CHUNK), "daily/big.zip")

    assert result.success is False
    assert result.error.startswith("The OneDrive upload session address")
    # Only the createUploadSession request: no chunk, and no cancel either.
    assert [r.headers["Host"] for r in graph.requests] == [GRAPH_HOST]
    _assert_secret_kept(caplog, result)
    assert all("evil.example" not in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_an_upload_host_that_resolves_to_metadata_is_refused(
    monkeypatch, graph, tmp_path, caplog,
):
    caplog.set_level(logging.DEBUG)
    # Graph resolves normally; the upload host answers a metadata address.
    install_resolver(monkeypatch, [MS_IP], ["169.254.169.254"])

    result = await _adapter().upload(_file(tmp_path, 2 * CHUNK), "daily/big.zip")

    assert result.success is False
    assert [r.headers["Host"] for r in graph.requests] == [GRAPH_HOST]
    _assert_secret_kept(caplog, result)


# --- failure cancels the session ------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 403, 404, 409, 416, 302])
async def test_a_refused_chunk_cancels_the_session(
    monkeypatch, graph, tmp_path, caplog, status,
):
    caplog.set_level(logging.DEBUG)
    install_resolver(monkeypatch, [MS_IP])
    graph.chunk_script = [202, status]

    result = await _adapter().upload(_file(tmp_path, 3 * CHUNK), "daily/big.zip")

    assert result.success is False
    assert len(graph.chunk_puts()) == 2          # not retried
    deletes = graph.deletes()
    assert len(deletes) == 1
    assert deletes[0].headers["Host"] == UPLOAD_HOST
    assert deletes[0].url.params.get("tempauth") == "synthetic-0mr9t-preauth"
    assert "Authorization" not in deletes[0].headers
    _assert_secret_kept(caplog, result)


@pytest.mark.asyncio
async def test_a_server_error_is_retried_a_bounded_number_of_times(
    monkeypatch, graph, tmp_path, caplog,
):
    caplog.set_level(logging.DEBUG)
    install_resolver(monkeypatch, [MS_IP])
    attempts = len(onedrive_adapter._SESSION_RETRY_DELAYS) + 1
    graph.chunk_script = [503] * (attempts + 5)

    result = await _adapter().upload(_file(tmp_path, 2 * CHUNK), "daily/big.zip")

    assert result.success is False
    assert len(graph.chunk_puts()) == attempts
    assert len(graph.deletes()) == 1
    _assert_secret_kept(caplog, result)


@pytest.mark.asyncio
async def test_a_transient_server_error_is_retried_and_the_upload_completes(
    monkeypatch, graph, tmp_path,
):
    install_resolver(monkeypatch, [MS_IP])
    graph.chunk_script = [202, 503, 202]
    path = _file(tmp_path, 2 * CHUNK + 10)

    result = await _adapter().upload(path, "daily/big.zip")

    assert result.success is True, result.error
    assert bytes(graph.received) == path.read_bytes()
    assert len(graph.chunk_puts()) == 4
    assert graph.deletes() == []

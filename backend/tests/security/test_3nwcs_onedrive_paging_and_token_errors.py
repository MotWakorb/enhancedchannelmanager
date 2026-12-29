"""OneDrive follows ``@odata.nextLink`` safely, and a refused credential says so (bead 3nwcs).

1. ``list_files`` read only the first page of a folder's children (Graph
   returns about 200 a page), so retention under-counted a large backup
   folder. It now follows ``@odata.nextLink``. Each hop is a URL Graph wrote,
   so each goes through ``_checked_url`` (``https`` on a fixed Microsoft host)
   and the pinned transport like the first request, and the number of pages
   is capped.
2. The token endpoint answers a wrong client secret or ID with HTTP 400 and
   an OAuth error code (``invalid_client``, ``invalid_grant``,
   ``unauthorized_client``), which ``provider_failure_text`` mapped to the
   generic "request failed" text. It now maps to the credentials category.

No real network: the resolver and the socket layer are stubbed.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from cloud_storage import onedrive_adapter
from cloud_storage.onedrive_adapter import OneDriveAdapter
from cloud_storage.upload_security import provider_failure_text
from security import stream_outbound
from tests._outbound_pin_harness import (  # noqa: F401 -- fixtures
    install_resolver,
    mode,
    socket_guard,
)

MS_IP = "20.190.151.68"
GRAPH = "https://graph.microsoft.com/v1.0"
DRIVE_ID = "b!synthetic-drive"
CHILDREN = f"{GRAPH}/drives/{DRIVE_ID}/root:/ecm/backups:/children"
CREDENTIALS_TEXT = "OneDrive did not accept the credentials; check them on the cloud target"
GENERIC_TEXT = "OneDrive request failed; see the server log for details"


@pytest.fixture
def graph(monkeypatch, socket_guard):
    """A socket layer that answers each request with the next scripted response."""
    seen: list[httpx.Request] = []
    script: list[tuple[int, dict]] = []

    class Scripted(httpx.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            pass

        async def handle_async_request(self, request):
            seen.append(request)
            status, body = script.pop(0) if len(script) > 1 else script[0]
            return httpx.Response(status, text=json.dumps(body), request=request)

        async def aclose(self):
            return None

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Scripted)
    monkeypatch.setattr(httpx._client, "AsyncHTTPTransport", Scripted)
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    return SimpleNamespace(requests=seen, script=script)


def _adapter(token="synthetic-graph-token"):
    adapter = OneDriveAdapter({
        "client_id": "cid", "client_secret": "synthetic-client-secret",
        "tenant_id": "contoso.onmicrosoft.com", "drive_id": DRIVE_ID, "folder_path": "/ecm",
    })
    adapter._token = token
    return adapter


def _page(names, next_link=None):
    body = {"value": [{"name": n} for n in names]}
    if next_link is not None:
        body["@odata.nextLink"] = next_link
    return 200, body


# --- 1. paging -----------------------------------------------------------


@pytest.mark.asyncio
async def test_list_files_follows_every_page_through_the_pinned_transport(
    monkeypatch, mode, graph,
):
    resolver = install_resolver(monkeypatch, [MS_IP])
    graph.script.extend([
        _page(["a.zip", "b.zip"], f"{CHILDREN}?$skiptoken=p2"),
        _page(["c.zip"], f"{CHILDREN}?$skiptoken=p3"),
        _page(["d.zip"]),
    ])

    names = await _adapter().list_files("backups")

    assert names == ["a.zip", "b.zip", "c.zip", "d.zip"]
    assert resolver.lookups == ["graph.microsoft.com"] * 3
    assert [r.url.host for r in graph.requests] == [MS_IP] * 3
    assert [r.headers["Host"] for r in graph.requests] == ["graph.microsoft.com"] * 3
    assert [r.extensions["sni_hostname"] for r in graph.requests] == ["graph.microsoft.com"] * 3
    assert [r.url.params.get("$skiptoken") for r in graph.requests] == [None, "p2", "p3"]
    assert all(r.headers["Authorization"] == "Bearer synthetic-graph-token" for r in graph.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("next_link", [
    "https://169.254.169.254/latest/meta-data/",
    "https://evil.example/v1.0/me/drive/root/children?$skiptoken=x",
    "http://graph.microsoft.com/v1.0/me/drive/root/children?$skiptoken=x",
    "https://graph.microsoft.com:8443/v1.0/me/drive/root/children",
    "https://user:pw@graph.microsoft.com/v1.0/me/drive/root/children",
    ["not", "a", "url"],
])
async def test_a_next_link_off_the_fixed_hosts_is_refused_and_lists_nothing(
    monkeypatch, mode, graph, next_link,
):
    install_resolver(monkeypatch, [MS_IP])
    graph.script.extend([_page(["a.zip"], next_link), _page(["leaked.zip"])])

    names = await _adapter().list_files("backups")

    assert names == []
    assert len(graph.requests) == 1
    assert all(urlsplit(str(r.url)).hostname == MS_IP for r in graph.requests)


@pytest.mark.asyncio
async def test_a_next_link_whose_lookup_is_poisoned_is_refused(monkeypatch, mode, graph):
    install_resolver(monkeypatch, [MS_IP], ["169.254.169.254"])
    graph.script.extend([_page(["a.zip"], f"{CHILDREN}?$skiptoken=p2"), _page(["b.zip"])])

    names = await _adapter().list_files("backups")

    assert names == []
    assert len(graph.requests) == 1


@pytest.mark.asyncio
async def test_paging_stops_at_the_cap_and_keeps_each_name_once(monkeypatch, mode, graph):
    install_resolver(monkeypatch, [MS_IP])
    monkeypatch.setattr(onedrive_adapter, "_MAX_LIST_PAGES", 3)
    # A next link that never ends, returning the same page each time.
    graph.script.append(_page(["a.zip", "b.zip"], f"{CHILDREN}?$skiptoken=again"))

    names = await _adapter().list_files("backups")

    assert len(graph.requests) == 3
    assert names == ["a.zip", "b.zip"]


@pytest.mark.asyncio
async def test_a_failed_later_page_lists_nothing(monkeypatch, mode, graph):
    install_resolver(monkeypatch, [MS_IP])
    graph.script.extend([
        _page(["a.zip"], f"{CHILDREN}?$skiptoken=p2"),
        (503, {"error": {"code": "serviceNotAvailable"}}),
    ])

    names = await _adapter().list_files("backups")

    assert names == []
    assert len(graph.requests) == 2


# --- 2. token errors -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["invalid_client", "invalid_grant", "unauthorized_client"])
async def test_a_refused_credential_reads_as_a_credentials_failure(monkeypatch, mode, graph, code):
    install_resolver(monkeypatch, [MS_IP])
    graph.script.append((400, {"error": code, "error_description": "AADSTS7000215: synthetic"}))

    result = await _adapter(token=None).test_connection()

    assert result.success is False
    assert result.message == CREDENTIALS_TEXT
    assert [r.headers["Host"] for r in graph.requests] == ["login.microsoftonline.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status, body", [
    (400, {"error": "invalid_request", "error_description": "AADSTS90002: synthetic"}),
    (400, {"error": {"code": "invalidRequest", "message": "Graph-shaped error"}}),
    (400, "not json"),
    (500, {"error": "invalid_client"}),
])
async def test_other_errors_keep_their_category(monkeypatch, mode, graph, status, body):
    install_resolver(monkeypatch, [MS_IP])
    graph.script.append((status, body))

    result = await _adapter(token=None).test_connection()

    assert result.message == GENERIC_TEXT


def test_the_mapper_never_raises_on_an_unreadable_body():
    class Response:
        status_code = 400

        def json(self):
            raise ValueError("unreadable")

    class HTTPStatusError(Exception):
        response = Response()

    assert provider_failure_text("OneDrive", HTTPStatusError(), "folder or file") == GENERIC_TEXT

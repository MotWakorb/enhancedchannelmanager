"""An in-memory fake of the Google endpoints the Drive adapter calls (bead 9buo8).

It answers at the socket layer, under ``security.stream_outbound.SSRFPinnedTransport``,
so a test drives the real adapter, the real pinned transport and the real
outbound policy, with no real DNS and no real socket:

* ``oauth2.googleapis.com`` ``POST /token``: the JWT-bearer grant. The fake
  checks the assertion's RS256 signature with the service account's public key
  and its claims, then answers an access token;
* ``www.googleapis.com``: Drive v3 ``files`` list, get, create and delete, and
  resumable uploads (``/upload/drive/v3/files``), each needing the bearer token.

It proves code paths against Google's documented request shapes, not
behaviour against the real service.

Usage::

    from tests._fake_google_drive import FakeDrive, fake_drive, service_account  # noqa: F401
    from tests._outbound_pin_harness import socket_guard  # noqa: F401 -- fixture

    async def test_x(fake_drive):
        drive = fake_drive()          # installs the resolver and the socket layer
        adapter = drive.adapter()     # a real GDriveAdapter on that fake
"""
from __future__ import annotations

import base64
import contextlib
import functools
import ipaddress
import json
import re
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

import config
from security import stream_outbound

GOOGLE_IP = "142.250.80.42"
TOKEN_HOST = "oauth2.googleapis.com"
API_HOST = "www.googleapis.com"
ACCESS_TOKEN = "synthetic-google-access-token-9buo8"
CLIENT_EMAIL = "ecm-backup@ecm-test.iam.gserviceaccount.com"
PRIVATE_KEY_ID = "synthetic-private-key-id-9buo8"
FOLDER_MIME = "application/vnd.google-apps.folder"
SCOPE = "https://www.googleapis.com/auth/drive.file"
JWT_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"


@functools.lru_cache(maxsize=1)
def _key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def service_account(**overrides) -> dict:
    """A service-account key dict with a real RSA key, as the Cloud Console downloads it."""
    pem = _key().private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    info = {
        "type": "service_account",
        "project_id": "ecm-test",
        "private_key_id": PRIVATE_KEY_ID,
        "private_key": pem,
        "client_email": CLIENT_EMAIL,
        "client_id": "100000000000000000001",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    info.update(overrides)
    return info


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _json(status: int, body, headers=None) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers or {})


def _unescape(text: str) -> str:
    return text.replace("\\'", "'").replace("\\\\", "\\")


class FakeDrive:
    """Google's token endpoint and Drive v3, in memory, under the Folder ID ``root_id``.

    ``items`` maps an ID to ``(name, parent, mime)``. ``overrides`` maps a route
    (``token``, ``list``, ``get``, ``create``, ``delete``, ``upload_start``,
    ``upload_chunk``) to a callable taking the request and returning a
    response, or ``None`` to answer normally.
    """

    def __init__(self, root_id="ROOT", folders=None, *, page_size=1000, accept_limit=None):
        self.items: dict[str, tuple[str, str, str]] = dict(folders or {})
        self.root_id = root_id
        self.page_size = page_size
        # The most bytes one chunk PUT is taken from (a server may keep less).
        self.accept_limit = accept_limit
        self.overrides: dict = {}
        self.contents: dict[str, bytes] = {}
        self.requests: list[httpx.Request] = []
        self.token_requests: list[dict] = []
        self.assertions: list[tuple[dict, dict]] = []
        self.queries: list[str] = []
        self.list_calls: list[dict] = []
        self.created: list[dict] = []
        self.deleted: list[str] = []
        self.chunks: list[tuple[str, int]] = []
        self.sessions: dict[str, dict] = {}
        self._n = 0
        self._monkeypatch = None

    # -- wiring ------------------------------------------------------------
    def adapter(self, **credential_overrides):
        """A real GDriveAdapter for this fake's Folder ID and a valid key."""
        from cloud_storage import get_adapter

        credentials = {
            "service_account_json": json.dumps(service_account()),
            "folder_id": self.root_id,
        }
        credentials.update(credential_overrides)
        return get_adapter("gdrive", credentials)

    # -- helpers -----------------------------------------------------------
    def _new_id(self, prefix="id") -> str:
        self._n += 1
        return f"{prefix}{self._n}"

    def _match(self, q: str) -> list[dict]:
        name = re.search(r"name='((?:[^'\\]|\\.)*)'", q)
        parent = re.search(r"'((?:[^'\\]|\\.)*)' in parents", q).group(1)
        folder_only = f"mimeType='{FOLDER_MIME}'" in q
        out = []
        for fid, (n, p, mime) in self.items.items():
            if p != _unescape(parent):
                continue
            if name and n != _unescape(name.group(1)):
                continue
            if folder_only and mime != FOLDER_MIME:
                continue
            out.append({"id": fid, "name": n})
        return out

    def _override(self, route, request):
        hook = self.overrides.get(route)
        return hook(request) if hook else None

    # -- the endpoints -----------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.headers.get("Host", request.url.host)
        path = request.url.path
        if host == TOKEN_HOST:
            if request.method == "POST" and path == "/token":
                return self._override("token", request) or self._token(request)
            return _json(404, {"error": "not_found"})
        if host != API_HOST:
            return _json(404, {"error": "unknown host"})
        if request.headers.get("Authorization") != f"Bearer {ACCESS_TOKEN}":
            return _json(401, {"error": {"code": 401, "message": "Invalid Credentials"}})
        params = {k: v[-1] for k, v in parse_qs(request.url.query.decode()).items()}
        if path == "/drive/v3/files" and request.method == "GET":
            return self._override("list", request) or self._list(params)
        if path == "/drive/v3/files" and request.method == "POST":
            return self._override("create", request) or self._create(request)
        if path.startswith("/drive/v3/files/"):
            fid = path.rsplit("/", 1)[1]
            if request.method == "GET":
                return self._override("get", request) or self._get(fid)
            if request.method == "DELETE":
                return self._override("delete", request) or self._delete(fid)
        if path.startswith("/upload/drive/v3/files"):
            if "upload_id" in params:
                return self._override("upload_chunk", request) or self._chunk(request, params)
            if params.get("uploadType") == "resumable" and request.method in ("POST", "PATCH"):
                return self._override("upload_start", request) or self._start(request, path)
        return _json(404, {"error": {"code": 404, "message": "File not found"}})

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[-1] for k, v in parse_qs(request.content.decode()).items()}
        self.token_requests.append(form)
        if form.get("grant_type") != JWT_GRANT:
            return _json(400, {"error": "unsupported_grant_type"})
        try:
            head_b64, claims_b64, sig_b64 = form["assertion"].split(".")
            _key().public_key().verify(
                _unb64(sig_b64), f"{head_b64}.{claims_b64}".encode("ascii"),
                padding.PKCS1v15(), hashes.SHA256(),
            )
            header, claims = json.loads(_unb64(head_b64)), json.loads(_unb64(claims_b64))
        except Exception:  # noqa: BLE001 - any bad assertion is Google's invalid_grant
            return _json(400, {"error": "invalid_grant", "error_description": "Invalid JWT Signature."})
        self.assertions.append((header, claims))
        if (
            header.get("alg") != "RS256" or claims.get("iss") != CLIENT_EMAIL
            or claims.get("aud") != "https://oauth2.googleapis.com/token"
            or claims.get("scope") != SCOPE
            or not 0 < claims.get("exp", 0) - claims.get("iat", 0) <= 3600
        ):
            return _json(400, {"error": "invalid_grant", "error_description": "Invalid JWT."})
        return _json(200, {"access_token": ACCESS_TOKEN, "expires_in": 3599, "token_type": "Bearer"})

    def _list(self, params: dict) -> httpx.Response:
        self.list_calls.append(params)
        q = params["q"]
        self.queries.append(q)
        matches = self._match(q)
        start = int(params.get("pageToken", "p0").removeprefix("p"))
        size = min(int(params.get("pageSize", 100)), self.page_size)
        body = {"files": matches[start:start + size]}
        if start + size < len(matches):
            body["nextPageToken"] = f"p{start + size}"
        return _json(200, body)

    def _get(self, fid: str) -> httpx.Response:
        if fid in self.items:
            name, _parent, mime = self.items[fid]
            return _json(200, {"id": fid, "name": name, "mimeType": mime})
        if fid == self.root_id:
            return _json(200, {"id": fid, "name": "ECM Backups", "mimeType": FOLDER_MIME})
        return _json(404, {"error": {"code": 404, "message": f"File not found: {fid}."}})

    def _create(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.created.append(body)
        fid = self._new_id()
        self.items[fid] = (body["name"], body["parents"][0], body.get("mimeType", "file"))
        return _json(200, {"id": fid})

    def _delete(self, fid: str) -> httpx.Response:
        if fid not in self.items:
            return _json(404, {"error": {"code": 404, "message": "File not found"}})
        self.deleted.append(fid)
        self.items.pop(fid)
        return httpx.Response(204)

    def _start(self, request: httpx.Request, path: str) -> httpx.Response:
        session = self._new_id("session")
        total = int(request.headers["X-Upload-Content-Length"])
        if request.method == "POST":
            metadata = json.loads(request.content)
            self.created.append(metadata)
            target = None
        else:
            metadata = None
            target = path.rsplit("/", 1)[1]
        self.sessions[session] = {"metadata": metadata, "target": target, "data": b"", "total": total}
        location = f"https://{API_HOST}/upload/drive/v3/files?uploadType=resumable&upload_id={session}"
        return httpx.Response(200, headers={"Location": location})

    def _chunk(self, request: httpx.Request, params: dict) -> httpx.Response:
        state = self.sessions.get(params["upload_id"])
        if state is None or request.method != "PUT":
            return _json(404, {"error": {"code": 404, "message": "No such upload"}})
        body = request.content
        self.chunks.append((request.headers.get("Content-Range", ""), len(body)))
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", request.headers.get("Content-Range", ""))
        if match:
            start, end, _total = (int(g) for g in match.groups())
            if start != len(state["data"]) or end - start + 1 != len(body):
                return _json(400, {"error": {"code": 400, "message": "Bad range"}})
            keep = body if self.accept_limit is None else body[: self.accept_limit]
            state["data"] += keep
        if len(state["data"]) < state["total"]:
            headers = {"Range": f"bytes=0-{len(state['data']) - 1}"} if state["data"] else {}
            return httpx.Response(308, headers=headers)
        fid = state["target"]
        if fid is None:
            fid = self._new_id()
            meta = state["metadata"]
            self.items[fid] = (meta["name"], meta["parents"][0], "file")
        self.contents[fid] = state["data"]
        return _json(200, {"id": fid, "webViewLink": f"https://drive.google.com/file/d/{fid}/view"})


class _Resolver:
    def __init__(self, answer):
        self.answer = answer
        self.lookups: list[str] = []

    def __call__(self, host, port):
        self.lookups.append(host)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return [ipaddress.ip_address(a) for a in self.answer]


def install(monkeypatch, drive=None, *, answer=None, mode="lan_friendly") -> FakeDrive:
    """Route the pinned transport's requests to ``drive`` and return it.

    Installs a resolver answering ``answer`` (default: one public Google
    address) and a socket layer that hands every request to ``drive``, and
    sets the outbound mode to ``mode`` unless it is ``None``.
    ``drive.resolver``, ``drive.connected`` (the pinned requests as they
    reached the socket layer) and ``drive.built`` are set on the returned fake.
    """
    drive = drive or FakeDrive()
    resolver = _Resolver([GOOGLE_IP] if answer is None else answer)
    connected: list[httpx.Request] = []
    built: list[dict] = []

    class Socket(httpx.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            built.append(kwargs)

        async def handle_async_request(self, request):
            connected.append(request)
            await request.aread()
            response = drive.handle(request)
            response.request = request
            return response

        async def aclose(self):
            return None

    monkeypatch.setattr("security.ssrf._resolve", resolver)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Socket)
    monkeypatch.setattr(httpx._client, "AsyncHTTPTransport", Socket)
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    if mode is not None:
        # ``mode=None`` keeps the app's own settings (route tests).
        monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(ssrf_outbound_mode=mode))
    drive.resolver = resolver
    drive.connected = connected
    drive.built = built  # the keyword arguments of every socket-layer transport
    return drive


@contextlib.contextmanager
def installed(drive=None, **kwargs):
    """:func:`install` for a ``with`` block, for callers without the fixture."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        yield install(monkeypatch, drive, **kwargs)


@pytest.fixture
def fake_drive(monkeypatch, socket_guard):
    """Return ``make(drive=None, *, answer=[GOOGLE_IP], mode="lan_friendly")``: :func:`install`.

    ``socket_guard`` (from ``tests/_outbound_pin_harness.py``) fails the test
    on any real non-loopback connection.
    """
    def make(drive=None, **kwargs):
        return install(monkeypatch, drive, **kwargs)
    return make

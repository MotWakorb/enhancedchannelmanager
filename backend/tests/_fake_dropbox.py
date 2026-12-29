"""An in-memory fake of the Dropbox HTTP API for the adapter tests (bead nponj).

The fake sits at the socket layer: :func:`serving` replaces
``httpx.AsyncHTTPTransport`` (what ``SSRFPinnedTransport`` builds to open a
connection) and the SSRF chokepoint's resolver. A request therefore still goes
through the real pinned transport: one lookup, every record checked, then a
"connection" to the checked address with the host name kept in ``Host:``. The
fake routes on that ``Host:`` header, so a request sent to the wrong Dropbox
host fails as it would against the real service.

What it emulates, from Dropbox's HTTP documentation (not from a real account,
so it proves the adapter's code paths, not the real service's behaviour):

* ``POST https://api.dropboxapi.com/oauth2/token`` with
  ``grant_type=refresh_token``;
* the RPC endpoints on ``api.dropboxapi.com``: ``users/get_current_account``,
  ``files/list_folder``, ``files/list_folder/continue`` and
  ``files/delete_v2``;
* the content endpoints on ``content.dropboxapi.com``: ``files/upload`` and
  ``files/upload_session/{start,append_v2,finish}``, arguments in the
  ``Dropbox-API-Arg`` header;
* a missing path as HTTP 409 with an ``error_summary`` such as
  ``path/not_found/..``, and a bad token as HTTP 401.
"""
from __future__ import annotations

import ipaddress
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

from security import stream_outbound

API_HOST = "api.dropboxapi.com"
CONTENT_HOST = "content.dropboxapi.com"
# A public address the scripted resolver answers for every Dropbox host.
DROPBOX_IP = "162.125.6.18"

_RPC = {"users/get_current_account", "files/list_folder", "files/list_folder/continue", "files/delete_v2"}
_CONTENT = {
    "files/upload", "files/upload_session/start",
    "files/upload_session/append_v2", "files/upload_session/finish",
}


def _json(status: int, body) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(body).encode(), headers={
        "Content-Type": "application/json",
    })


def _not_found(kind: str = "path") -> httpx.Response:
    return _json(409, {
        "error_summary": f"{kind}/not_found/..",
        "error": {".tag": kind, kind: {".tag": "not_found"}},
    })


class FakeDropbox:
    """The Dropbox API over an in-memory store.

    Args:
        files: paths (``ecm/a.zip``, no leading slash) or a path-to-bytes dict.
        access_token: the token the API accepts as ``Bearer``.
        refresh_token, app_key, app_secret: what the token endpoint accepts.
            ``app_secret`` None means a PKCE app, which sends none.
        pages: scripted listing pages (lists of names) in place of ``files``.
        cursors, has_more: override a scripted page's ``cursor`` or
            ``has_more``, by page index.
        fail_at: the scripted page index that answers HTTP 500.
        endless: every scripted page has one name and asks for another.

    Attributes:
        calls: ``(operation, detail)`` for every request, in order.
        requests: every ``httpx.Request`` that reached the socket layer.
        fail: endpoint name to ``(status, body)``, which that endpoint
            answers, or to an exception, which the socket layer raises.
        sessions: upload session id to the bytes received so far.
    """

    def __init__(
        self, files=(), *, access_token="synthetic-dropbox-token",
        refresh_token="synthetic-refresh-token", app_key="synthetic-app-key",
        app_secret="synthetic-app-secret", pages=None, cursors=None,
        has_more=None, fail_at=None, endless=False,
    ):
        if isinstance(files, dict):
            self.files = dict(files)
        else:
            self.files = {path: b"" for path in files}
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.app_key = app_key
        self.app_secret = app_secret
        self.pages = pages
        self.cursors = cursors or {}
        self.has_more = has_more or {}
        self.fail_at = fail_at
        self.endless = endless
        self.calls: list[tuple] = []
        self.requests: list[httpx.Request] = []
        self.fail: dict[str, tuple[int, object]] = {}
        self.sessions: dict[str, bytearray] = {}
        self.issued_token = "synthetic-issued-token"

    # -- what the store holds ------------------------------------------------

    @property
    def deletes(self) -> list[str]:
        return [detail.lstrip("/") for op, detail in self.calls if op == "delete"]

    def names(self) -> set[str]:
        return set(self.files)

    def _children(self, folder: str) -> list[str] | None:
        prefix = folder + "/" if folder else ""
        out = []
        for path in sorted(self.files):
            if path.startswith(prefix) and "/" not in path[len(prefix):]:
                out.append(path[len(prefix):])
        if not out and folder and not any(p.startswith(prefix) for p in self.files):
            return None
        return out

    # -- request handling ----------------------------------------------------

    def handle(self, request: httpx.Request, body: bytes) -> httpx.Response:
        self.requests.append(request)
        host = request.headers.get("Host", "")
        path = request.url.path
        if request.method != "POST":
            return httpx.Response(405)
        if path == "/oauth2/token":
            if host != API_HOST:
                return httpx.Response(400, text="wrong host")
            return self._token(body)
        if not path.startswith("/2/"):
            return httpx.Response(404)
        endpoint = path[len("/2/"):]
        expected = API_HOST if endpoint in _RPC else CONTENT_HOST if endpoint in _CONTENT else None
        if expected is None:
            return httpx.Response(404)
        if host != expected:
            return httpx.Response(400, text="wrong host for this endpoint")
        if request.headers.get("Authorization") not in (
            f"Bearer {self.access_token}", f"Bearer {self.issued_token}",
        ):
            self.calls.append(("unauthorized", endpoint))
            return _json(401, {
                "error_summary": "invalid_access_token/..",
                "error": {".tag": "invalid_access_token"},
            })
        if endpoint in self.fail:
            self.calls.append(("failed", endpoint))
            if isinstance(self.fail[endpoint], BaseException):
                raise self.fail[endpoint]
            status, payload = self.fail[endpoint]
            if isinstance(payload, (dict, list)):
                return _json(status, payload)
            return httpx.Response(status, text=str(payload))
        if endpoint in _RPC:
            if request.headers.get("Content-Type") != "application/json":
                return httpx.Response(400, text="Error in call: bad content type")
            try:
                arg = json.loads(body)
            except ValueError:
                return httpx.Response(400, text="Error in call: body is not JSON")
            return getattr(self, "_rpc_" + endpoint.replace("/", "_"))(arg)
        raw_arg = request.headers.get("Dropbox-API-Arg", "")
        if not raw_arg.isascii():
            return httpx.Response(400, text="Dropbox-API-Arg is not ASCII")
        if request.headers.get("Content-Type") != "application/octet-stream":
            return httpx.Response(400, text="Error in call: bad content type")
        arg = json.loads(raw_arg)
        return getattr(self, "_content_" + endpoint.replace("/", "_"))(arg, body)

    def _token(self, body: bytes) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
        self.calls.append(("token", form.get("grant_type")))
        good = (
            form.get("grant_type") == "refresh_token"
            and form.get("refresh_token") == self.refresh_token
            and form.get("client_id") == self.app_key
            and form.get("client_secret") == self.app_secret
        )
        if not good:
            return _json(400, {"error": "invalid_grant", "error_description": "refresh token is malformed"})
        return _json(200, {
            "access_token": self.issued_token, "token_type": "bearer", "expires_in": 14400,
        })

    def _rpc_users_get_current_account(self, arg):
        self.calls.append(("account", arg))
        return _json(200, {
            "account_id": "dbid:synthetic",
            "name": {"display_name": "Synthetic Owner"},
            "email": "owner@example.invalid",
        })

    def _page(self, index: int) -> httpx.Response:
        if index == self.fail_at:
            return httpx.Response(500, text="internal")
        if self.endless:
            entries, more, cursor = ["f%d" % index], True, "c%d" % (index + 1)
        else:
            entries = self.pages[index]
            more = self.has_more.get(index, index + 1 < len(self.pages))
            cursor = self.cursors.get(index, "c%d" % (index + 1))
        return _json(200, {
            "entries": [{".tag": "file", "name": n} for n in entries],
            "cursor": cursor, "has_more": more,
        })

    def _rpc_files_list_folder(self, arg):
        self.calls.append(("list", arg["path"]))
        if self.pages is not None or self.endless:
            return self._page(0)
        names = self._children(arg["path"].lstrip("/"))
        if names is None:
            return _not_found()
        return _json(200, {
            "entries": [{".tag": "file", "name": n} for n in names],
            "cursor": "c-end", "has_more": False,
        })

    def _rpc_files_list_folder_continue(self, arg):
        self.calls.append(("continue", arg["cursor"]))
        return self._page(int(arg["cursor"].removeprefix("c")))

    def _rpc_files_delete_v2(self, arg):
        self.calls.append(("delete", arg["path"]))
        key = arg["path"].lstrip("/")
        if key not in self.files:
            return _not_found("path_lookup")
        del self.files[key]
        return _json(200, {"metadata": {".tag": "file", "name": key.rsplit("/", 1)[-1]}})

    def _store(self, commit: dict, data: bytes) -> httpx.Response:
        key = commit["path"].lstrip("/")
        self.files[key] = bytes(data)
        return _json(200, {"name": key.rsplit("/", 1)[-1], "path_display": commit["path"], "size": len(data)})

    def _content_files_upload(self, arg, body):
        self.calls.append(("upload", arg))
        return self._store(arg, body)

    def _content_files_upload_session_start(self, arg, body):
        self.calls.append(("start", len(body)))
        session_id = "session-%d" % (len(self.sessions) + 1)
        self.sessions[session_id] = bytearray(body)
        return _json(200, {"session_id": session_id})

    def _check_cursor(self, cursor):
        data = self.sessions.get(cursor["session_id"])
        if data is None:
            return None, _not_found("lookup_failed")
        if cursor["offset"] != len(data):
            return None, _json(409, {
                "error_summary": "incorrect_offset/..",
                "error": {".tag": "incorrect_offset", "correct_offset": len(data)},
            })
        return data, None

    def _content_files_upload_session_append_v2(self, arg, body):
        self.calls.append(("append", arg["cursor"]["offset"], len(body)))
        data, error = self._check_cursor(arg["cursor"])
        if error is not None:
            return error
        data.extend(body)
        return _json(200, None)

    def _content_files_upload_session_finish(self, arg, body):
        self.calls.append(("finish", arg["cursor"]["offset"], len(body), arg["commit"]))
        data, error = self._check_cursor(arg["cursor"])
        if error is not None:
            return error
        data.extend(body)
        return self._store(arg["commit"], bytes(data))


@contextmanager
def serving(fake: FakeDropbox, *answers):
    """Serve ``fake`` behind the real pinned transport; yield the resolver's log.

    ``answers`` are the resolver's answers in order (lists of addresses or an
    exception); the default is :data:`DROPBOX_IP` for every lookup.
    """
    answers = list(answers) or [[DROPBOX_IP]]
    lookups: list[str] = []

    def resolve(host, port):
        lookups.append(host)
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return [ipaddress.ip_address(a) for a in answer]

    class Socket(httpx.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            pass

        async def handle_async_request(self, request):
            body = await request.aread()
            response = fake.handle(request, body)
            response.request = request
            return response

        async def aclose(self):
            return None

    with patch.object(httpx, "AsyncHTTPTransport", Socket), \
         patch.object(httpx._client, "AsyncHTTPTransport", Socket), \
         patch("security.ssrf._resolve", resolve), \
         patch.object(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0)):
        yield SimpleNamespace(lookups=lookups)

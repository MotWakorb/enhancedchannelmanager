"""
Dropbox cloud storage adapter over Dropbox's HTTP API (bead nponj).

The adapter calls the API with httpx; it needs neither the Dropbox SDK nor
``requests``.

SSRF chokepoint. The adapter reaches three fixed Dropbox hosts:
``api.dropboxapi.com`` for the token and the RPC endpoints,
``content.dropboxapi.com`` for uploads, and ``api.dropbox.com``, which
Dropbox also documents for the token endpoint. The operator supplies only
tokens and app credentials, never a URL. Every request goes through
:class:`security.stream_outbound.SSRFPinnedTransport`: one lookup, every
record checked under the live outbound mode, then a connection to the checked
address with the host name kept for TLS and ``Host:``. So a poisoned resolver
cannot send the refresh token, the app secret or the bearer token to a
metadata or LAN address. Before that, :func:`_checked_url` refuses any URL
that is not ``https`` on one of the three hosts on the default port, and
redirects are not followed (a 3xx is a failed request). TLS is always
verified; the target's ``insecure`` flag does not apply to these public hosts.

Authentication. A refresh token with the app key (and the app secret, unless
the app uses PKCE) is exchanged at the token endpoint for a short-lived access
token, once per adapter. An access token alone is used as it is, for a
legacy long-lived token; Dropbox's current tokens expire after a few hours, so
a scheduled backup needs the refresh token.

A failed upload or test returns fixed category text
(:func:`cloud_storage.upload_security.provider_failure_text`, bead uhk8o),
never Dropbox's own error text; a failed delete or listing logs the category
and the scrubbed detail (:func:`cloud_storage.upload_security.failure_log_text`).
No token, key or secret is logged.

Every remote path is split with
:func:`cloud_storage.remote_path.split_remote_path`, as the other adapters do
(bead n8c5i): a ``..`` folder, a backslash, a drive prefix or a control
character is refused before any request, and repeated slashes and ``.``
folders are dropped. Dropbox paths start with ``/``; its root is ``""``.
"""
import asyncio
import json
import logging
import time
from typing import BinaryIO
from urllib.parse import urlsplit

import httpx  # ssrf-ok: every client is built on SSRFPinnedTransport, every URL on a fixed host (_checked_url)

from cloud_storage.remote_path import RemotePathError, split_remote_path
from cloud_storage.types import CloudStorageAdapter, UploadResult, ConnectionTestResult, read_at
from cloud_storage.upload_security import (
    SSRFError,
    failure_log_text,
    provider_failure_text,
    refused_destination_text,
)
from log_utils import redact_exception
from security.stream_outbound import SSRFPinnedTransport

logger = logging.getLogger(__name__)

API_BASE = "https://api.dropboxapi.com/2"
CONTENT_BASE = "https://content.dropboxapi.com/2"
TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"

# The only hosts the adapter reaches, over https on the default port.
_ALLOWED_HOSTS = frozenset({"api.dropboxapi.com", "content.dropboxapi.com", "api.dropbox.com"})
# What a refusal names (bead 54kos).
_REFUSAL_SUBJECT = "The Dropbox endpoint"
_PROVIDER = "Dropbox"
# What a not-found failure names (bead uhk8o).
_MISSING = "folder or file"
# The most pages one listing reads (bead ine6c), as OneDrive (bead 3nwcs). A
# listing that stops here returns a subset; retention over a subset prunes
# only files it would also prune over the whole folder.
_MAX_LIST_PAGES = 100
# Bytes per upload request. A file up to this size is one ``files/upload``;
# a larger one is an upload session of chunks this size (a multiple of
# 4 MiB, as Dropbox recommends; the API allows up to 150 MiB a request). At
# most one chunk is held in memory.
_CHUNK_SIZE = 8 * 1024 * 1024
# Per-request timeouts, in seconds: RPC calls, and content uploads of one chunk.
_RPC_TIMEOUT = 10.0
_CONTENT_TIMEOUT = 60.0


def _checked_url(url: str) -> str:
    """Return ``url`` if it is ``https`` on a fixed Dropbox host, else raise.

    Raises:
        SSRFError: another scheme, host, port or userinfo. Its message names
            the host for the log; the operator sees fixed text.
    """
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = -1
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https" or host not in _ALLOWED_HOSTS
        or port not in (None, 443) or parts.username or parts.password
    ):
        raise SSRFError(f"Dropbox request to {host or 'no host'} is not a fixed Dropbox host")
    return url


def _client(timeout: float) -> httpx.AsyncClient:
    """An httpx client that checks and pins every request and follows no redirect."""
    return httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, transport=SSRFPinnedTransport(),
    )


def _api_arg(arg: dict) -> str:
    """``arg`` as a ``Dropbox-API-Arg`` header value.

    HTTP headers carry ASCII, so Dropbox wants every other character, and
    DEL, as a JSON ``\\uXXXX`` escape.
    """
    return json.dumps(arg, ensure_ascii=True).replace("\x7f", "\\u007f")


def _checked(resp: httpx.Response) -> httpx.Response:
    """``resp`` if it is a 2xx, else raise :class:`httpx.HTTPStatusError`.

    The error's text names the status and the URL, never the body, so
    Dropbox's own error text stays out of the result and the log. A 3xx is a
    failure too: redirects are not followed.
    """
    return resp.raise_for_status()


def _json_object(resp: httpx.Response) -> dict:
    """The response body as a JSON object, or raise ``TypeError``."""
    body = resp.json()
    if not isinstance(body, dict):
        raise TypeError("Dropbox answered something other than a JSON object")
    return body


def _dropbox_folder(remote_path: str | None) -> str:
    """``remote_path`` as a Dropbox folder path: ``/a/b``, or ``""`` for the root.

    Raises:
        RemotePathError: as :func:`split_remote_path`.
    """
    segments = split_remote_path(remote_path)
    return "/" + "/".join(segments) if segments else ""


def _dropbox_file(remote_path: str | None) -> str:
    """``remote_path`` as a Dropbox file path, ``/a/b/name``.

    Raises:
        RemotePathError: as :func:`split_remote_path`, or the path names no file.
    """
    path = _dropbox_folder(remote_path)
    if not path:
        raise RemotePathError("the path names no file")
    return path


def _text(value) -> str:
    """``value`` stripped if it is text, else ``""``."""
    return value.strip() if isinstance(value, str) else ""


class DropboxAdapter(CloudStorageAdapter):
    """Adapter for Dropbox.

    Credentials, one of:
        refresh_token + app_key (+ app_secret): the refresh-token flow. The
            app secret is left out for an app that uses PKCE.
        access_token: a token used as it is (a legacy long-lived token).

    A set with a refresh token uses the refresh-token flow, even when it also
    holds an access token.

    Raises:
        ValueError: no usable credential set. The message names keys only.
    """

    def __init__(self, credentials: dict):
        self.access_token = _text(credentials.get("access_token"))
        self.refresh_token = _text(credentials.get("refresh_token"))
        self.app_key = _text(credentials.get("app_key"))
        self.app_secret = _text(credentials.get("app_secret"))
        if self.refresh_token and not self.app_key:
            raise ValueError("Dropbox: a refresh_token needs the app_key")
        if not self.refresh_token and not self.access_token:
            raise ValueError("Dropbox needs a refresh_token and app_key, or an access_token")
        self._token: str | None = None if self.refresh_token else self.access_token

    async def _bearer(self, client: httpx.AsyncClient) -> str:
        """The access token, exchanging the refresh token for one the first time."""
        if self._token:
            return self._token
        form = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.app_key,
        }
        if self.app_secret:
            form["client_secret"] = self.app_secret
        resp = _checked(await client.post(_checked_url(TOKEN_URL), data=form))
        issued = _json_object(resp).get("access_token")
        if not isinstance(issued, str) or not issued:
            raise TypeError("Dropbox token response carries no access token")
        self._token = issued
        return issued

    async def _rpc(self, client: httpx.AsyncClient, endpoint: str, arg: dict | None) -> httpx.Response:
        """POST ``arg`` as JSON to the RPC ``endpoint``; a 2xx response or raise."""
        url = _checked_url(f"{API_BASE}/{endpoint}")
        headers = {
            "Authorization": f"Bearer {await self._bearer(client)}",
            "Content-Type": "application/json",
        }
        return _checked(await client.post(url, headers=headers, content=json.dumps(arg).encode()))

    async def _content(
        self, client: httpx.AsyncClient, endpoint: str, arg: dict, data: bytes,
    ) -> httpx.Response:
        """POST ``data`` to the content ``endpoint`` with ``arg`` in the header."""
        url = _checked_url(f"{CONTENT_BASE}/{endpoint}")
        headers = {
            "Authorization": f"Bearer {await self._bearer(client)}",
            "Content-Type": "application/octet-stream",
            "Dropbox-API-Arg": _api_arg(arg),
        }
        return _checked(await client.post(url, headers=headers, content=data))

    async def _send(self, client: httpx.AsyncClient, handle: BinaryIO, path: str, size: int) -> int:
        """Upload the open file to ``path``, overwriting; return the bytes sent.

        One ``files/upload`` for a file up to :data:`_CHUNK_SIZE`; an upload
        session above it. Each chunk is one positional read of the open file
        in a worker thread (bead dn77m). A session ends with the first short
        chunk, or the chunk that reaches the size taken before the upload, so
        a file that grows while it is read still ends after a bounded number
        of requests.
        """
        commit = {"path": path, "mode": "overwrite", "autorename": False, "mute": True}

        async def read(offset: int) -> bytes:
            return await asyncio.to_thread(read_at, handle, offset, _CHUNK_SIZE)

        if size <= _CHUNK_SIZE:
            data = await read(0)
            await self._content(client, "files/upload", commit, data)
            return len(data)
        first = await read(0)
        started = _json_object(
            await self._content(client, "files/upload_session/start", {"close": False}, first)
        )
        session_id = started.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise TypeError("Dropbox upload session has no id")
        offset = len(first)
        while True:
            chunk = await read(offset)
            cursor = {"session_id": session_id, "offset": offset}
            if len(chunk) < _CHUNK_SIZE or offset + len(chunk) >= size:
                await self._content(
                    client, "files/upload_session/finish",
                    {"cursor": cursor, "commit": commit}, chunk,
                )
                return offset + len(chunk)
            await self._content(
                client, "files/upload_session/append_v2",
                {"cursor": cursor, "close": False}, chunk,
            )
            offset += len(chunk)

    async def _upload_open(self, handle: BinaryIO, size: int, remote_path: str) -> UploadResult:
        start = time.time()
        try:
            remote_path = _dropbox_file(remote_path)
            async with _client(_CONTENT_TIMEOUT) as client:
                sent = await self._send(client, handle, remote_path, size)
            duration_ms = int((time.time() - start) * 1000)
            logger.info("[DROPBOX] Uploaded %s (%s bytes, %sms)", remote_path, sent, duration_ms)
            return UploadResult(
                success=True, remote_url=f"dropbox://{remote_path}",
                file_size=sent, duration_ms=duration_ms,
            )
        except RemotePathError as e:
            duration_ms = int((time.time() - start) * 1000)
            return UploadResult(
                success=False, error=f"The Dropbox path is not valid: {e}",  # stored-exception-text: RemotePathError is fixed text that never quotes the path (cloud_storage/remote_path.py)
                duration_ms=duration_ms,
            )
        except SSRFError as e:
            duration_ms = int((time.time() - start) * 1000)
            return UploadResult(
                success=False, error=refused_destination_text(_REFUSAL_SUBJECT, e),
                duration_ms=duration_ms,
            )
        except Exception as e:
            duration_ms = int((time.time() - start) * 1000)
            # The error is stored in the journal and the notification: fixed
            # category text (f88y3.14 S8-3, bead uhk8o). The scrubbed chain
            # goes to the log.
            logger.warning("[DROPBOX] Upload failed: %s", redact_exception(e))
            return UploadResult(
                success=False, error=provider_failure_text(_PROVIDER, e, _MISSING),
                duration_ms=duration_ms,
            )

    async def test_connection(self) -> ConnectionTestResult:
        try:
            async with _client(_RPC_TIMEOUT) as client:
                account = _json_object(await self._rpc(client, "users/get_current_account", None))
            name = account.get("name")
            display_name = _text(name.get("display_name")) if isinstance(name, dict) else ""
            return ConnectionTestResult(
                success=True,
                message=f"Connected as {display_name or 'the Dropbox account'}",
                provider_info={"account_name": display_name, "email": _text(account.get("email"))},
            )
        except SSRFError as e:
            return ConnectionTestResult(
                success=False, message=refused_destination_text(_REFUSAL_SUBJECT, e),
            )
        except Exception as e:
            logger.warning("[DROPBOX] Connection test failed: %s", redact_exception(e))
            return ConnectionTestResult(
                success=False, message=provider_failure_text(_PROVIDER, e, _MISSING),
            )

    async def delete(self, remote_path: str) -> bool:
        try:
            remote_path = _dropbox_file(remote_path)
            async with _client(_RPC_TIMEOUT) as client:
                await self._rpc(client, "files/delete_v2", {"path": remote_path})
            logger.info("[DROPBOX] Deleted %s", remote_path)
            return True
        except RemotePathError as e:
            logger.warning("[DROPBOX] Delete refused: %s", e)
            return False
        except SSRFError as e:
            # Logs the reason; delete reports only a bool.
            refused_destination_text(_REFUSAL_SUBJECT, e)
            return False
        except Exception as e:
            logger.warning(
                "[DROPBOX] Delete of %s failed: %s", remote_path,
                failure_log_text(_PROVIDER, e, _MISSING),
            )
            return False

    async def list_files(self, remote_path: str = "") -> list[str]:
        """The names of the entries directly inside ``remote_path``, every page.

        Dropbox sets ``has_more`` and a ``cursor`` for
        ``files/list_folder/continue`` while pages remain (bead ine6c). Only a
        ``has_more`` of ``True`` asks for another page, and it must come with
        a text cursor; a failed or malformed page, or a missing cursor, lists
        nothing. Paging stops after :data:`_MAX_LIST_PAGES` pages with what it
        has; a name repeated across pages is kept once.
        """
        try:
            remote_path = _dropbox_folder(remote_path)
            names: dict[str, None] = {}
            async with _client(_RPC_TIMEOUT) as client:
                page = _json_object(await self._rpc(client, "files/list_folder", {"path": remote_path}))
                for number in range(1, _MAX_LIST_PAGES + 1):
                    entries = page.get("entries")
                    if not isinstance(entries, list):
                        raise TypeError("Dropbox listing entries are not a list")
                    for entry in entries:
                        name = entry.get("name") if isinstance(entry, dict) else None
                        if not isinstance(name, str):
                            raise TypeError("Dropbox listing entry has no name")
                        names[name] = None
                    if page.get("has_more") is not True:
                        return list(names)
                    cursor = page.get("cursor")
                    if not isinstance(cursor, str) or not cursor:
                        raise TypeError("Dropbox listing cursor is not text")
                    if number == _MAX_LIST_PAGES:
                        break
                    page = _json_object(
                        await self._rpc(client, "files/list_folder/continue", {"cursor": cursor})
                    )
            logger.warning(
                "[DROPBOX] Listing %s stopped after %d pages; %d names listed",
                remote_path or "/", _MAX_LIST_PAGES, len(names),
            )
            return list(names)
        except RemotePathError as e:
            logger.warning("[DROPBOX] List files refused: %s", e)
            return []
        except SSRFError as e:
            # Logs the reason; a listing reports only names.
            refused_destination_text(_REFUSAL_SUBJECT, e)
            return []
        except Exception as e:
            logger.warning(
                "[DROPBOX] List files under %s failed: %s", remote_path,
                failure_log_text(_PROVIDER, e, _MISSING),
            )
            return []

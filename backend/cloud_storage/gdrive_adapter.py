"""
Google Drive cloud storage adapter: a service account over the Drive v3 REST API.

No Google SDK (bead 9buo8). The adapter signs the service account's JWT with
``cryptography``, trades it at Google's token endpoint for an access token
(the OAuth 2.0 JWT-bearer grant, RFC 7523), and calls Drive v3 with httpx.

SSRF chokepoint. The adapter reaches two fixed Google hosts:
``oauth2.googleapis.com`` for the token and ``www.googleapis.com`` for Drive v3
and its resumable uploads. The operator supplies only the service-account key
and the Folder ID; the key's own ``token_uri`` is never used, and the Folder ID
and every ID Drive returns are shape-checked before they reach a URL path.
Every request goes through :class:`security.stream_outbound.SSRFPinnedTransport`:
one lookup, every record checked under the live outbound mode, then a
connection to the checked address with the host name kept for TLS and
``Host:``. Before that, :func:`_checked_url` refuses any URL that is not
``https`` on one of the two hosts, including the upload-session URL Google
returns, and redirects are not followed (a 3xx is a failed request). An
upload's ``webViewLink`` is stored for display, never fetched.

Uploads use Drive's resumable protocol: one session per file, sent in
:data:`_CHUNK_SIZE` pieces read from the file the caller opened (never
re-opened by path, bead dn77m), so the artifact is never read whole into
memory. Failures show fixed category text
(:func:`cloud_storage.upload_security.provider_failure_text`); the log gets
known-safe fields and the exception type, never Google's error text, the
token, the signed assertion or the session URL.
"""
import asyncio
import base64
import json
import logging
import re
import time
from typing import BinaryIO
from urllib.parse import quote, urlsplit

import httpx  # ssrf-ok: every client is built on SSRFPinnedTransport, every URL on a fixed host (_checked_url)
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from cloud_storage.gdrive_ids import DRIVE_ID_RE, validate_folder_id
from cloud_storage.remote_path import RemotePathError, split_remote_path
from cloud_storage.types import CloudStorageAdapter, UploadResult, ConnectionTestResult, read_at
from cloud_storage.upload_security import (
    SSRFError,
    failure_log_text,
    provider_failure_text,
    refused_destination_text,
)
from security.stream_outbound import SSRFPinnedTransport

logger = logging.getLogger(__name__)

TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"

# The only hosts the adapter reaches, over https on the default port.
_ALLOWED_HOSTS = frozenset({"oauth2.googleapis.com", "www.googleapis.com"})
# The JWT's audience is Google's token endpoint, whatever the key file says.
_TOKEN_AUDIENCE = "https://oauth2.googleapis.com/token"
_JWT_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
# The full Drive scope. ``drive.file`` covers only files this app created or
# opened, so it cannot see a folder or shared drive the operator creates and
# shares with the service account, which is how a target is set up. A service
# account reaches only what is shared with it, so the reach is whatever the
# operator shares: the backup folder or shared drive, nothing more.
_SCOPE = "https://www.googleapis.com/auth/drive"
_ASSERTION_LIFETIME = 3600
# A cached token is renewed this long before Google says it expires.
_TOKEN_MARGIN = 60

# What a refusal names (bead 54kos).
_REFUSAL_SUBJECT = "The Google Drive endpoint"
_PROVIDER = "Google Drive"
# What a not-found failure names (bead 313r6).
_MISSING = "folder or file"
_NOT_A_FOLDER = (
    "The Google Drive Folder ID names a file, not a folder; check the cloud target settings"
)

_FOLDER_MIME = "application/vnd.google-apps.folder"

# Drive's largest files.list page (the default is 100).
_LIST_PAGE_SIZE = 1000
# The most pages one listing reads (bead ine6c), as OneDrive (bead 3nwcs):
# about 100,000 files. A listing that stops here returns a subset; retention
# over a subset prunes only files it would also prune over the whole folder.
_MAX_LIST_PAGES = 100

# One resumable-upload request. Drive wants a multiple of 256 KiB.
_CHUNK_SIZE = 8 * 1024 * 1024
# How many answers in a row may leave the upload where it was before it fails.
_MAX_STALLED_CHUNKS = 3

# Shared drives: a service account has no storage of its own, so its uploads
# land in a shared drive or a folder shared with it.
_ALL_DRIVES = {"supportsAllDrives": "true"}

_TIMEOUT = httpx.Timeout(60.0, connect=10.0)

# Drive file and folder IDs, and shared-drive IDs (cloud_storage/gdrive_ids.py).
_DRIVE_ID_RE = DRIVE_ID_RE


class ServiceAccountKeyError(Exception):
    """The service-account key cannot sign a token request. Fixed text only."""


def _checked_url(url: str) -> str:
    """Return ``url`` if it is ``https`` on a fixed Google host, else raise.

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
        raise SSRFError(f"Google Drive request to {host or 'no host'} is not a fixed Google host")
    return url


def _drive_id(value) -> str:
    """Return ``value`` if it has the shape of a Drive ID, else raise ``ValueError``.

    The message never quotes the value.
    """
    if not isinstance(value, str) or not _DRIVE_ID_RE.match(value):
        raise ValueError("Google Drive ID is not a Drive ID")
    return value


def _q(value: str) -> str:
    """Escape ``value`` for a single-quoted string in a Drive ``q`` query."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _client() -> httpx.AsyncClient:
    """An httpx client that checks and pins every request and follows no redirect."""
    return httpx.AsyncClient(
        timeout=_TIMEOUT, follow_redirects=False, transport=SSRFPinnedTransport(),
    )


def _read_at(handle, offset: int, size: int) -> bytes:
    """One positional read of the open file (bead dn77m)."""
    return read_at(handle, offset, size)


def _received_through(response: httpx.Response) -> int:
    """The byte count Google holds after a ``308``: ``Range: bytes=0-N`` is N + 1."""
    value = response.headers.get("Range")
    if not value:
        return 0
    match = re.fullmatch(r"bytes=0-(\d{1,15})", value.strip())
    if not match:
        raise ValueError("Google Drive upload answered an unreadable Range")
    return int(match.group(1)) + 1


class GDriveAdapter(CloudStorageAdapter):
    """Adapter for Google Drive via a service account.

    Required credentials:
        service_account_json: the service account's JSON key (text or dict),
            as the Google Cloud Console downloads it. ``client_email``,
            ``private_key`` (RSA, PEM) and, optionally, ``private_key_id`` are
            read; ``token_uri`` is not, the token endpoint is fixed.
        folder_id: the Drive folder (or shared drive) the backups go in.

    Where a file goes (bead enhancedchannelmanager-v3h1u): the Folder ID is
    this provider's root, as the bucket is for S3, and the ``remote_path`` the
    caller passes (the target's Upload Path joined to the file name) names
    subfolders inside it by name. An upload creates any that are missing; a
    listing or delete never creates one. With the default ``/`` Upload Path
    the file goes into the Folder ID itself.

    Raises:
        ValueError: the key is not a JSON object or the Folder ID is not a
            Drive ID. The message is fixed text that quotes neither.
        KeyError: a required credential is missing.
    """

    def __init__(self, credentials: dict):
        sa_json = credentials["service_account_json"]
        if isinstance(sa_json, str):
            try:
                sa_json = json.loads(sa_json)
            except ValueError:
                raise ValueError("The Google Drive service account key is not valid JSON") from None
        if not isinstance(sa_json, dict):
            raise ValueError("The Google Drive service account key is not a JSON object")
        self.sa_info = sa_json
        self.folder_id = validate_folder_id(credentials["folder_id"])
        self._token: str | None = None
        self._token_expires = 0.0

    # -- the token ---------------------------------------------------------
    def _signed_assertion(self) -> str:
        """The JWT the token endpoint trades for an access token (RFC 7523)."""
        email = self.sa_info.get("client_email")
        pem = self.sa_info.get("private_key")
        if not isinstance(email, str) or not email or not isinstance(pem, str):
            raise ServiceAccountKeyError("the service account key lacks client_email or private_key")
        try:
            key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
        except Exception:  # noqa: BLE001 - any unreadable key is the same operator failure
            raise ServiceAccountKeyError("the service account private key is unreadable") from None
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ServiceAccountKeyError("the service account private key is not an RSA key")
        header = {"alg": "RS256", "typ": "JWT"}
        key_id = self.sa_info.get("private_key_id")
        if isinstance(key_id, str) and key_id:
            header["kid"] = key_id
        now = int(time.time())
        claims = {
            "iss": email, "scope": _SCOPE, "aud": _TOKEN_AUDIENCE,
            "iat": now, "exp": now + _ASSERTION_LIFETIME,
        }
        signing_input = ".".join(
            _b64(json.dumps(part, separators=(",", ":")).encode("utf-8"))
            for part in (header, claims)
        )
        signature = key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input}.{_b64(signature)}"

    async def _access_token(self, client: httpx.AsyncClient) -> str:
        if self._token and time.monotonic() < self._token_expires:
            return self._token
        assertion = self._signed_assertion()
        resp = await client.post(
            _checked_url(TOKEN_URL),
            data={"grant_type": _JWT_GRANT, "assertion": assertion},
        )
        resp.raise_for_status()
        body = resp.json()
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise ValueError("Google token endpoint answered no access token")
        lifetime = body.get("expires_in")
        if not isinstance(lifetime, (int, float)) or isinstance(lifetime, bool):
            lifetime = _ASSERTION_LIFETIME
        self._token = token
        self._token_expires = time.monotonic() + max(float(lifetime) - _TOKEN_MARGIN, 0.0)
        return token

    async def _call(
        self, client: httpx.AsyncClient, method: str, url: str, *,
        params: dict | None = None, json_body: dict | None = None,
        headers: dict | None = None,
    ) -> httpx.Response:
        """One authorised Drive request; any answer but 2xx raises."""
        token = await self._access_token(client)
        resp = await client.request(
            method, _checked_url(url), params=params, json=json_body,
            headers={"Authorization": f"Bearer {token}", **(headers or {})},
        )
        resp.raise_for_status()
        return resp

    # -- folders -----------------------------------------------------------
    async def _find(self, client, parent: str, name: str | None, folders_only: bool) -> list[str]:
        """The IDs of the (folder, if ``folders_only``) items named ``name`` in ``parent``."""
        q = f"'{_q(parent)}' in parents and trashed=false"
        if name is not None:
            q = f"name='{_q(name)}' and {q}"
        if folders_only:
            q = f"{q} and mimeType='{_FOLDER_MIME}'"
        resp = await self._call(client, "GET", f"{DRIVE_API}/files", params={
            "q": q, "fields": "files(id)", "pageSize": "100",
            "includeItemsFromAllDrives": "true", **_ALL_DRIVES,
        })
        files = resp.json().get("files") or []
        return [_drive_id(f.get("id")) for f in files]

    async def _resolve_folder(self, client, segments: list[str], create: bool) -> str | None:
        """Walk ``segments`` down from the Folder ID; return the last folder's ID.

        Returns ``None`` when a folder is missing and ``create`` is false.
        """
        parent = self.folder_id
        for name in segments:
            found = await self._find(client, parent, name, folders_only=True)
            if found:
                parent = found[0]
                continue
            if not create:
                return None
            resp = await self._call(
                client, "POST", f"{DRIVE_API}/files",
                params={"fields": "id", **_ALL_DRIVES},
                json_body={"name": name, "parents": [parent], "mimeType": _FOLDER_MIME},
            )
            parent = _drive_id(resp.json().get("id"))
        return parent

    @staticmethod
    def _file_segments(remote_path: str) -> tuple[list[str], str]:
        """Split ``remote_path`` into its folder segments and its file name."""
        segments = split_remote_path(remote_path)
        if not segments:
            raise RemotePathError("the path names no file")
        return segments[:-1], segments[-1]

    # -- resumable upload --------------------------------------------------
    async def _start_session(
        self, client, existing_id: str | None, metadata: dict | None, size: int,
    ) -> str:
        """Open a resumable session; return its URL, checked like any other."""
        params = {"uploadType": "resumable", "fields": "id,webViewLink", **_ALL_DRIVES}
        headers = {
            "X-Upload-Content-Type": "application/octet-stream",
            "X-Upload-Content-Length": str(size),
        }
        if existing_id is None:
            resp = await self._call(
                client, "POST", f"{UPLOAD_API}/files",
                params=params, json_body=metadata, headers=headers,
            )
        else:
            resp = await self._call(
                client, "PATCH", f"{UPLOAD_API}/files/{quote(existing_id, safe='')}",
                params=params, headers=headers,
            )
        location = resp.headers.get("Location")
        if not location:
            raise ValueError("Google Drive opened no upload session")
        return _checked_url(location)

    async def _send(self, client, session: str, handle: BinaryIO, size: int) -> dict:
        """Send the open file to ``session`` in chunks; return Drive's file resource."""
        token = await self._access_token(client)
        offset = 0
        stalled = 0
        while True:
            # Never past the size the session was opened for.
            want = min(_CHUNK_SIZE, size - offset)
            chunk = await asyncio.to_thread(_read_at, handle, offset, want) if want > 0 else b""
            if chunk:
                content_range = f"bytes {offset}-{offset + len(chunk) - 1}/{size}"
            else:
                # Nothing left to send (or an empty file): ask for the result.
                content_range = f"bytes */{size}"
            resp = await client.put(
                session, content=chunk,
                headers={"Authorization": f"Bearer {token}", "Content-Range": content_range},
            )
            if resp.status_code != 308:
                resp.raise_for_status()
                return resp.json()
            received = _received_through(resp)
            if received > size:
                raise ValueError("Google Drive upload holds more bytes than the file")
            if received <= offset:
                stalled += 1
                if stalled > _MAX_STALLED_CHUNKS:
                    raise ValueError("Google Drive upload stopped advancing")
            else:
                stalled = 0
            offset = received

    # -- operations --------------------------------------------------------
    async def _upload_open(self, handle: BinaryIO, size: int, remote_path: str) -> UploadResult:
        start = time.time()
        try:
            folders, filename = self._file_segments(remote_path)
            file_size = size
            async with _client() as client:
                parent = await self._resolve_folder(client, folders, True)
                existing = await self._find(client, parent, filename, folders_only=False)
                if existing:
                    session = await self._start_session(client, existing[0], None, file_size)
                else:
                    session = await self._start_session(
                        client, None, {"name": filename, "parents": [parent]}, file_size,
                    )
                result = await self._send(client, session, handle, file_size)

            duration_ms = int((time.time() - start) * 1000)
            # Display only: stored with the backup, never fetched.
            link = result.get("webViewLink") if isinstance(result, dict) else None
            file_id = result.get("id", "") if isinstance(result, dict) else ""
            remote_url = link if isinstance(link, str) and link else f"gdrive://{file_id}"
            logger.info("[GDRIVE] Uploaded %s (%s bytes, %sms)", filename, file_size, duration_ms)
            return UploadResult(success=True, remote_url=remote_url, file_size=file_size, duration_ms=duration_ms)
        except RemotePathError as e:
            duration_ms = int((time.time() - start) * 1000)
            return UploadResult(
                success=False, error=f"The Google Drive path is not valid: {e}",  # stored-exception-text: RemotePathError is fixed text that never quotes the path (cloud_storage/remote_path.py)
                duration_ms=duration_ms,
            )
        except SSRFError as e:
            duration_ms = int((time.time() - start) * 1000)
            # Fixed text in the result; the refusal's host and address only in
            # the log (bead 54kos).
            logger.warning("[GDRIVE] Upload to folder %s refused by SSRF policy", self.folder_id)
            return UploadResult(
                success=False, error=refused_destination_text(_REFUSAL_SUBJECT, e),
                duration_ms=duration_ms,
            )
        except Exception as e:
            duration_ms = int((time.time() - start) * 1000)
            # Fixed category text in the result (bead 313r6). The log keeps
            # its known-safe fields and the exception type, not its text.
            logger.warning(
                "[GDRIVE] Upload to folder %s failed: %s", self.folder_id, type(e).__name__,
            )
            return UploadResult(
                success=False, error=provider_failure_text(_PROVIDER, e, _MISSING),
                duration_ms=duration_ms,
            )

    async def test_connection(self) -> ConnectionTestResult:
        try:
            async with _client() as client:
                resp = await self._call(
                    client, "GET", f"{DRIVE_API}/files/{quote(self.folder_id, safe='')}",
                    params={"fields": "id,name,mimeType", **_ALL_DRIVES},
                )
                folder = resp.json()
            if not isinstance(folder, dict):
                raise ValueError("Google Drive answered no folder")
            mime = folder.get("mimeType")
            if mime is not None and mime != _FOLDER_MIME:
                return ConnectionTestResult(success=False, message=_NOT_A_FOLDER)
            name = folder.get("name")
            name = name if isinstance(name, str) else ""
            return ConnectionTestResult(
                success=True,
                message=f"Connected to folder '{name or self.folder_id}'",
                provider_info={"folder_id": self.folder_id, "folder_name": name},
            )
        except SSRFError as e:
            # Fixed text in the result; the refusal's host and address only in
            # the log (bead 54kos).
            logger.warning("[GDRIVE] Connection to folder %s refused by SSRF policy", self.folder_id)
            return ConnectionTestResult(
                success=False, message=refused_destination_text(_REFUSAL_SUBJECT, e),
            )
        except Exception as e:
            logger.warning(
                "[GDRIVE] Connection test to folder %s failed: %s",
                self.folder_id, type(e).__name__,
            )
            return ConnectionTestResult(
                success=False, message=provider_failure_text(_PROVIDER, e, _MISSING),
            )

    async def delete(self, remote_path: str) -> bool:
        try:
            folders, filename = self._file_segments(remote_path)
            async with _client() as client:
                parent = await self._resolve_folder(client, folders, False)
                if parent is None:
                    # The folder is not there, so neither is the file.
                    return True
                for file_id in await self._find(client, parent, filename, folders_only=False):
                    await self._call(
                        client, "DELETE", f"{DRIVE_API}/files/{quote(file_id, safe='')}",
                        params=dict(_ALL_DRIVES),
                    )
            logger.info("[GDRIVE] Deleted %s", filename)
            return True
        except RemotePathError as e:
            logger.warning("[GDRIVE] Delete refused: %s", e)
            return False
        except SSRFError as e:
            # Logs the reason; delete reports only a bool.
            refused_destination_text(_REFUSAL_SUBJECT, e)
            return False
        except Exception as e:
            # The category and the exception type, as the upload path logs
            # (bead uhk8o).
            logger.warning(
                "[GDRIVE] Delete from folder %s failed: %s", self.folder_id,
                failure_log_text(_PROVIDER, e, _MISSING, detail=False),
            )
            return False

    async def list_files(self, remote_path: str = "") -> list[str]:
        """The names of the files directly inside ``remote_path``, every page.

        Drive pages ``files.list`` and names the next page in
        ``nextPageToken`` (bead ine6c). A failed page, or a token that is not
        text, lists nothing. Paging stops after :data:`_MAX_LIST_PAGES` pages
        with what it has; a name repeated across pages (Drive allows two files
        of one name) is kept once. The query is always the one folder, so a
        token cannot widen it.
        """
        try:
            folders = split_remote_path(remote_path)
            async with _client() as client:
                parent = await self._resolve_folder(client, folders, False)
                if parent is None:
                    return []
                params = {
                    "q": f"'{_q(parent)}' in parents and trashed=false",
                    "fields": "nextPageToken, files(name)",
                    "pageSize": str(_LIST_PAGE_SIZE),
                    "includeItemsFromAllDrives": "true",
                    **_ALL_DRIVES,
                }
                names: dict[str, None] = {}
                for _page in range(_MAX_LIST_PAGES):
                    resp = await self._call(client, "GET", f"{DRIVE_API}/files", params=params)
                    results = resp.json()
                    names.update(
                        (f["name"], None) for f in results.get("files", [])
                        if isinstance(f.get("name"), str)
                    )
                    token = results.get("nextPageToken")
                    if token is None or token == "":
                        return list(names)
                    if not isinstance(token, str):
                        raise TypeError("Google Drive next page token is not text")
                    params["pageToken"] = token
            logger.warning(
                "[GDRIVE] Listing in folder %s stopped after %d pages; %d names listed",
                self.folder_id, _MAX_LIST_PAGES, len(names),
            )
            return list(names)
        except RemotePathError as e:
            logger.warning("[GDRIVE] List files refused: %s", e)
            return []
        except SSRFError as e:
            # Logs the reason; a listing reports only names.
            refused_destination_text(_REFUSAL_SUBJECT, e)
            return []
        except Exception as e:
            logger.warning(
                "[GDRIVE] List files in folder %s failed: %s", self.folder_id,
                failure_log_text(_PROVIDER, e, _MISSING, detail=False),
            )
            return []

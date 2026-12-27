"""WebDAV cloud storage adapter (bead 0i2vt.8 — NET-NEW).

Conforms to the :class:`cloud_storage.types.CloudStorageAdapter` ABC
(``upload`` / ``test_connection`` / ``delete`` / ``list_files``). Targets any
RFC 4918 WebDAV endpoint (Nextcloud, ownCloud, Apache mod_dav, rclone serve
webdav, a NAS, …) reached over http/https with optional Basic auth.

Security posture (HARD ACs, grooming SRE + Security):

* **SSRF chokepoint (.5).** Every outbound request is pre-validated through
  :func:`cloud_storage.upload_security.preresolve_endpoint`, which raises
  :class:`security.ssrf.SSRFError` BEFORE any socket opens if the base URL host
  (or any resolved record) is denied — including the ``169.254.169.254``
  metadata endpoint. The httpx client then CONNECTS by the validated IP
  (resolve-then-connect-by-IP), preserving the hostname for TLS SNI + ``Host:``.

* **Stream from the open file.** The upload sends the artifact from the file
  the caller opened (bead dn77m), as an async body of bounded pieces
  (:func:`cloud_storage.types.iter_file_chunks`) with a
  ``Content-Length``, so the whole artifact is NEVER buffered into RAM
  (HARD AC #2) and the file is never re-opened by path.

* **Missing folders are created (bead 45996).** Before the PUT, each folder
  of the remote path is created with MKCOL through the same pinned client.
  An existing folder's 405 (or a 3xx, never followed, or a 409) lets the PUT
  go ahead; a refused MKCOL (401, 403, 507) is fixed text. The remote path is
  checked by :func:`cloud_storage.remote_path.split_remote_path` first.

* **Executor safety.** Reads/writes are async httpx calls on the event loop;
  each file read runs in a worker thread. No blocking SDK call runs on the
  loop (HARD AC #1).

* **Credential masking.** Any logged/surfaced string is passed through
  :func:`cloud_storage.upload_security.redact_secrets` so Authorization headers
  and tokens never reach the logs (HARD AC #5). A failed upload or test
  returns fixed category text (:func:`cloud_storage.upload_security.provider_failure_text`,
  bead 313r6), never the exception's own text, which can name the host or path.

* **TLS.** ``verify=True`` by default; the per-target ``insecure`` flag wires
  ``verify=False`` (the caller — :mod:`tasks.dbas_backup` — writes the
  per-request insecure audit row, HARD AC #4).
"""
from __future__ import annotations

import base64
import logging
import time
from pathlib import PurePosixPath
from typing import BinaryIO
from urllib.parse import quote, urlsplit

from cloud_storage.remote_path import RemotePathError, split_remote_path
from cloud_storage.types import (
    CloudStorageAdapter,
    ConnectionTestResult,
    UploadResult,
    iter_file_chunks,
)
from cloud_storage.upload_security import (
    SSRFError,
    UPLOAD_TIMEOUT_SECONDS,
    exception_log_text,
    failure_log_text,
    pinned_async_client,
    pinned_request_url,
    preresolve_endpoint,
    provider_failure_text,
    refused_destination_text,
)

# What a refusal names (bead 54kos).
_REFUSAL_SUBJECT = "The WebDAV server URL"
# What a not-found failure names (bead 313r6).
_MISSING = "folder or file"

# A refused MKCOL (bead 45996): fixed text, never the server's body or the URL.
_FOLDER_REFUSED = "The upload folder could not be created on the WebDAV server"
_FOLDER_REFUSED_TEXT = {
    401: _FOLDER_REFUSED + ": it did not accept the credentials; check them on the cloud target",
    403: _FOLDER_REFUSED + ": it refused access; check the account's permissions and the Upload Path",
    507: _FOLDER_REFUSED + ": it has no space left",
}
# MKCOL answers that mean the folder is usable, or may be, so the PUT goes
# ahead and its own answer decides. 405 is RFC 4918's "already exists"
# (9.3.1). Some servers answer an existing folder with a redirect to its
# canonical URL (never followed: the client refuses redirects) or with 409.
_MKCOL_EXISTS = frozenset({405, 409, 301, 302, 303, 307, 308})
# A remote path that is not plain (a ".." segment, a backslash, a drive
# prefix, a control character): refused before any request.
_PATH_REFUSED_TEXT = "The WebDAV upload path is not a plain folder path inside the target"


class _FolderRefused(Exception):
    """MKCOL was refused with one of the :data:`_FOLDER_REFUSED_TEXT` statuses."""

    def __init__(self, status: int) -> None:
        super().__init__(f"MKCOL refused with HTTP {status}")
        self.status = status

logger = logging.getLogger(__name__)


class WebDAVAdapter(CloudStorageAdapter):
    """Adapter for a generic WebDAV endpoint.

    Required credentials:
        base_url: WebDAV collection base URL (http/https), e.g.
            ``https://nas.example.com/remote.php/dav/files/admin``

    Optional credentials:
        username: Basic-auth username (omit for anonymous endpoints).
        password: Basic-auth password.
        insecure: When True, skip TLS verification (default False). The caller
            is responsible for the per-request insecure audit row.
    """

    def __init__(self, credentials: dict):
        base_url = credentials.get("base_url") or credentials.get("url")
        if not base_url:
            raise ValueError("WebDAV adapter requires a 'base_url'")
        self.base_url = base_url.rstrip("/")
        self.username = credentials.get("username") or ""
        self.password = credentials.get("password") or ""
        self.insecure = bool(credentials.get("insecure", False))

        parts = urlsplit(self.base_url)
        # The path prefix the collection lives under (preserved when building
        # per-file URLs). e.g. "/remote.php/dav/files/admin".
        self._base_path = parts.path.rstrip("/")

    # -- internal helpers --------------------------------------------------
    def _auth_header(self) -> dict:
        if not self.username:
            return {}
        raw = f"{self.username}:{self.password}".encode("utf-8")
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}

    def _remote_url_for(self, remote_path: str) -> str:
        """Compose the absolute WebDAV URL for ``remote_path`` (display only)."""
        rp = remote_path.lstrip("/")
        return f"{self.base_url}/{quote(rp)}"

    def _validate(self, remote_path: str):
        """Pre-resolve + denylist-validate the destination URL (.5 chokepoint).

        Raises SSRFError BEFORE any socket opens. Returns (target, full_url,
        connect_url) where connect_url is pinned to the validated IP.
        """
        full_url = self._remote_url_for(remote_path)
        target = preresolve_endpoint(full_url)
        parts = urlsplit(full_url)
        connect_url = pinned_request_url(target, parts.path, parts.query)
        return target, full_url, connect_url

    def _request_kwargs(self, target) -> dict:
        """Per-request headers/extensions that preserve hostname for TLS+vhost."""
        headers = {"Host": target.host_header}
        headers.update(self._auth_header())
        # Preserve TLS SNI for the original hostname even though we connect by IP.
        return {
            "headers": headers,
            "extensions": {"sni_hostname": target.hostname},
        }

    async def _ensure_folders(self, client, target, folders: list[str]) -> None:
        """Create each folder of ``folders`` with MKCOL, from the top down (bead 45996).

        A PUT into a folder the server does not have is 409 Conflict (RFC
        4918 9.7.1), so the folders are made first. Each MKCOL goes through
        the caller's pinned client, to the validated address, with the same
        ``Host``, SNI and TLS posture as the PUT; no name is resolved again.

        Args:
            client: the pinned client the PUT will use.
            target: the validated target the client connects to.
            folders: the checked segments of the folder part, in order.

        Raises:
            _FolderRefused: an MKCOL was answered 401, 403 or 507.
            httpx.HTTPStatusError: an MKCOL got another answer that is not a
                success and not one of :data:`_MKCOL_EXISTS`.
        """
        path = self._base_path
        for segment in folders:
            # Each segment is encoded whole, so "/", "?", "#" and "%" in a
            # name stay part of it; the trailing "/" names a collection.
            path = f"{path}/{quote(segment, safe='')}"
            req = self._request_kwargs(target)
            resp = await client.request(
                "MKCOL", pinned_request_url(target, path + "/"), **req,
            )
            status = resp.status_code
            if status in _FOLDER_REFUSED_TEXT:
                raise _FolderRefused(status)
            if status in _MKCOL_EXISTS or 200 <= status < 300:
                continue
            resp.raise_for_status()

    # -- ABC surface -------------------------------------------------------
    async def _upload_open(self, handle: BinaryIO, size: int, remote_path: str) -> UploadResult:
        start = time.time()
        name = PurePosixPath(remote_path).name
        try:
            # The adapter's own path check (cloud_storage.remote_path): no
            # "..", backslash, drive prefix or control character reaches the
            # server, and "a//b" or "./a" is sent as "a/b" and "a".
            segments = split_remote_path(remote_path)
        except RemotePathError as e:
            logger.warning("[WEBDAV] Upload of %s refused: %s", name, e)
            return UploadResult(
                success=False, error=_PATH_REFUSED_TEXT,
                duration_ms=int((time.time() - start) * 1000),
            )
        try:
            target, display_url, connect_url = self._validate("/".join(segments))
            file_size = size
            req = self._request_kwargs(target)
            # A streamed body has no length of its own; without this httpx
            # sends it chunked, which some WebDAV servers refuse for PUT.
            req["headers"]["Content-Length"] = str(size)

            async with pinned_async_client(
                target, verify=not self.insecure, timeout=UPLOAD_TIMEOUT_SECONDS
            ) as client:
                # Folders first, then one PUT. Trying the PUT first and
                # creating folders on 409 would save the MKCOLs when the
                # folder exists, but a server that refuses the PUT can close
                # the connection before reading the body, so the client sees
                # a dropped connection rather than the 409, and the artifact
                # would be sent twice on the first run into a new folder.
                await self._ensure_folders(client, target, segments[:-1])
                # Stream the artifact from the open file in bounded pieces,
                # never buffering it whole (bead dn77m). An AsyncClient needs
                # an async body: a sync file object raises before sending.
                resp = await client.put(
                    connect_url, content=iter_file_chunks(handle, size), **req,
                )
                resp.raise_for_status()

            duration_ms = int((time.time() - start) * 1000)
            # Log only safe fields (filename, byte count, duration, validated
            # host). The display URL — which can carry credential-bearing query
            # material — is returned via UploadResult.remote_url, never logged.
            logger.info(
                "[WEBDAV] Uploaded %s to host %s (%s bytes, %sms)",
                name, target.hostname, file_size, duration_ms,
            )
            return UploadResult(
                success=True, remote_url=display_url, file_size=file_size,
                duration_ms=duration_ms,
            )
        except SSRFError as e:
            duration_ms = int((time.time() - start) * 1000)
            # Fixed text in the result; the refusal's host and address only in
            # the log (bead 54kos).
            logger.warning("[WEBDAV] Upload of %s refused by SSRF policy", name)
            return UploadResult(
                success=False, error=refused_destination_text(_REFUSAL_SUBJECT, e),
                duration_ms=duration_ms,
            )
        except _FolderRefused as e:
            # Fixed text for the status; never the server's body or the URL.
            logger.warning(
                "[WEBDAV] Upload of %s failed: the server refused to create a "
                "folder of the Upload Path (HTTP %s)", name, e.status,
            )
            return UploadResult(
                success=False, error=_FOLDER_REFUSED_TEXT[e.status],
                duration_ms=int((time.time() - start) * 1000),
            )
        except Exception as e:
            duration_ms = int((time.time() - start) * 1000)
            # Fixed category text in the result; the detail only in the log
            # (bead 313r6).
            logger.warning(
                "[WEBDAV] Upload of %s failed: %s: %s",
                name, type(e).__name__, exception_log_text(e),
            )
            return UploadResult(
                success=False, error=provider_failure_text("WebDAV", e, _MISSING),
                duration_ms=duration_ms,
            )

    async def test_connection(self) -> ConnectionTestResult:
        try:
            target, display_url, connect_url = self._validate("")
            req = self._request_kwargs(target)
            async with pinned_async_client(
                target, verify=not self.insecure, timeout=30.0
            ) as client:
                # PROPFIND depth 0 on the collection root is the canonical
                # WebDAV "are you there?" probe.
                req["headers"]["Depth"] = "0"
                resp = await client.request("PROPFIND", connect_url, **req)
                resp.raise_for_status()
            return ConnectionTestResult(
                success=True,
                message=f"Connected to WebDAV collection '{target.hostname}'",
                provider_info={"host": target.hostname},
            )
        except SSRFError as e:
            logger.warning("[WEBDAV] Connection refused by SSRF policy")
            return ConnectionTestResult(
                success=False, message=refused_destination_text(_REFUSAL_SUBJECT, e),
            )
        except Exception as e:
            logger.warning(
                "[WEBDAV] Connection test failed: %s: %s",
                type(e).__name__, exception_log_text(e),
            )
            return ConnectionTestResult(
                success=False, message=provider_failure_text("WebDAV", e, _MISSING),
            )

    async def delete(self, remote_path: str) -> bool:
        try:
            target, _display, connect_url = self._validate(remote_path)
            req = self._request_kwargs(target)
            async with pinned_async_client(
                target, verify=not self.insecure, timeout=30.0
            ) as client:
                resp = await client.delete(connect_url, **req)
                resp.raise_for_status()
            logger.info("[WEBDAV] Deleted %s", remote_path)
            return True
        except SSRFError as e:
            # Logs the reason; delete reports only a bool.
            refused_destination_text(_REFUSAL_SUBJECT, e)
            return False
        except Exception as e:
            # The category and the scrubbed detail, in the log (bead uhk8o).
            logger.warning(
                "[WEBDAV] Delete of %s failed: %s", remote_path,
                failure_log_text("WebDAV", e, _MISSING),
            )
            return False

    async def list_files(self, remote_path: str = "") -> list[str]:
        try:
            target, _display, connect_url = self._validate(remote_path)
            req = self._request_kwargs(target)
            req["headers"]["Depth"] = "1"
            async with pinned_async_client(
                target, verify=not self.insecure, timeout=30.0
            ) as client:
                resp = await client.request("PROPFIND", connect_url, **req)
                resp.raise_for_status()
                body = resp.text
            return _parse_propfind_names(body)
        except SSRFError as e:
            # Logs the reason; a listing reports only names.
            refused_destination_text(_REFUSAL_SUBJECT, e)
            return []
        except Exception as e:
            logger.warning(
                "[WEBDAV] List files under %s failed: %s", remote_path,
                failure_log_text("WebDAV", e, _MISSING),
            )
            return []


def _parse_propfind_names(xml_body: str) -> list[str]:
    """Extract <d:href> leaf names from a PROPFIND multistatus response.

    Best-effort: WebDAV servers vary in namespace prefix. We scan for href
    elements regardless of prefix and return the final path segment of each.
    """
    import re as _re

    names: list[str] = []
    for match in _re.finditer(r"<[^>]*href[^>]*>([^<]+)</[^>]*href[^>]*>", xml_body, _re.IGNORECASE):
        href = match.group(1).strip().rstrip("/")
        if not href:
            continue
        leaf = href.rsplit("/", 1)[-1]
        if leaf:
            names.append(leaf)
    return names

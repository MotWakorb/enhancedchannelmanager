"""
OneDrive/SharePoint cloud storage adapter via Microsoft Graph API.
Uses client credentials (app-only) OAuth2 flow.

SSRF chokepoint (bead 73dgw). The adapter reaches two fixed Microsoft hosts,
``login.microsoftonline.com`` for the token and ``graph.microsoft.com`` for
the drive; the operator supplies only the tenant and drive IDs, which are
shape-checked before they reach a URL path. Every request still goes through
:class:`security.stream_outbound.SSRFPinnedTransport`: one lookup, every
record checked under the live outbound mode, then a connection to the checked
address with the host name kept for TLS and ``Host:``. So a poisoned resolver
cannot send the client secret or the bearer token to a metadata or LAN
address. Before that, :func:`_checked_url` refuses any URL that is not
``https`` on one of the two hosts, and redirects are not followed (a 3xx is a
failed request). The adapter downloads nothing: an upload's ``webUrl`` is
stored for display, never fetched.
"""
import asyncio
import logging
import re
import time
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote, urlsplit

import httpx  # ssrf-ok: every client is built on SSRFPinnedTransport, every URL on a fixed host (_checked_url)

from cloud_storage.remote_path import RemotePathError, split_remote_path
from cloud_storage.types import (
    CloudStorageAdapter,
    ConnectionTestResult,
    UploadResult,
    iter_file_chunks,
)
from cloud_storage.upload_security import (
    SSRFError,
    failure_log_text,
    provider_failure_text,
    refused_destination_text,
)
from log_utils import redact_exception
from security.stream_outbound import SSRFPinnedTransport

logger = logging.getLogger(__name__)

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
TOKEN_URL = "https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"

# The only hosts the adapter reaches, over https on the default port.
_ALLOWED_HOSTS = frozenset({"graph.microsoft.com", "login.microsoftonline.com"})
# What a refusal names (bead 54kos).
_REFUSAL_SUBJECT = "The OneDrive endpoint"
_PROVIDER = "OneDrive"
# What a not-found failure names (bead uhk8o).
_MISSING = "folder or file"
# What every operation answers for a target with no Drive ID (bead hqn9c).
# The adapter signs in as an app, and Graph has no default drive (``/me``)
# for app-only sign-in, so without one nothing can work; it is refused
# before the token request.
_DRIVE_ID_TEXT = "OneDrive needs a Drive ID; set it on the cloud target"


class _MissingDriveIdError(Exception):
    """The target has no Drive ID; its message is :data:`_DRIVE_ID_TEXT`."""

    def __init__(self):
        super().__init__(_DRIVE_ID_TEXT)


# The most pages of a folder's children one listing reads (bead 3nwcs). Graph
# returns up to 200 items a page, so this is about 20,000 items. A listing
# that stops here returns a subset; retention over a subset prunes only files
# it would also prune over the whole folder.
_MAX_LIST_PAGES = 100


# Upload sessions (bead 0mr9t). Graph's one-request upload (PUT .../content)
# takes at most 250 MB (Graph docs: "Upload small files"); a larger file is
# sent in ordered byte ranges to the session's uploadUrl.
_SIMPLE_UPLOAD_MAX_BYTES = 250_000_000
# Each range: a multiple of 320 KiB, which Graph requires, and under its
# 60 MiB per-request cap. 10 MiB is the size Graph recommends.
_SESSION_CHUNK_BYTES = 32 * 320 * 1024
# The wait before each retry of a range that failed with a 5xx or a dropped
# connection. A range is tried once more than there are waits; any other
# failure is not retried.
_SESSION_RETRY_DELAYS = (1.0, 2.0, 4.0)
# What a refused uploadUrl names (bead 54kos style: fixed operator text).
_SESSION_SUBJECT = "The OneDrive upload session address"

# The hosts an uploadUrl may be on: exactly one DNS label under
# sharepoint.com, such as contoso.sharepoint.com or contoso-my.sharepoint.com.
# Source: Microsoft 365 URLs and IP address ranges, endpoint set 31,
# "SharePoint Online and OneDrive for Business": *.sharepoint.com, TCP 443.
# Narrower than that wildcard on purpose: tenant hosts are one label.
# Personal OneDrive hosts (*.1drv.com) are left out: app-only sign-in cannot
# reach a personal drive. Anchored; matched against the lowercased host.
_UPLOAD_HOST_RE = re.compile(r"\A[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.sharepoint\.com\Z")


class _UploadSessionRefusedError(SSRFError):
    """The uploadUrl, or the address it resolved to, was refused.

    Its message is fixed: the uploadUrl authenticates the upload (Graph calls
    it pre-authenticated), so neither it nor its host goes in a log or an
    error.
    """


def _checked_upload_url(url: object) -> str:
    """Return ``url`` if it may receive this upload's byte ranges, else raise.

    Only ever called on the ``uploadUrl`` of a ``createUploadSession``
    response from ``graph.microsoft.com``. It must be ``https`` on the
    default port, with no user info, on a host :data:`_UPLOAD_HOST_RE`
    matches. The address check and pinning still apply when it is used.

    Raises:
        _UploadSessionRefusedError: anything else, with fixed text.
    """
    if not isinstance(url, str):
        raise _UploadSessionRefusedError("OneDrive upload session URL is missing")
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = -1
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https" or port not in (None, 443)
        or parts.username or parts.password or not _UPLOAD_HOST_RE.match(host)
    ):
        raise _UploadSessionRefusedError(
            "OneDrive upload session URL is not https on an allowed SharePoint host"
        )
    return url


def _session_status_error(resp: httpx.Response) -> httpx.HTTPStatusError:
    """An HTTP status failure from the session whose message names no URL."""
    return httpx.HTTPStatusError(
        f"OneDrive upload session answered HTTP {resp.status_code}",
        request=resp.request, response=resp,
    )


async def _put_range(
    client: httpx.AsyncClient, upload_url: str, chunk: bytes, start: int, total: int,
) -> httpx.Response:
    """PUT one byte range, retrying a 5xx or a dropped connection a bounded number of times.

    No ``Authorization`` header: the uploadUrl is pre-authenticated, and
    Graph may answer 401 to a bearer sent there. Returns the last response;
    the caller judges its status.

    Raises:
        _UploadSessionRefusedError: the address check refused the host.
        httpx.TimeoutException, httpx.ConnectError: every attempt failed to
            connect or timed out; fixed text, no URL.
    """
    headers = {
        "Content-Range": f"bytes {start}-{start + len(chunk) - 1}/{total}",
        "Content-Type": "application/octet-stream",
    }
    for delay in (*_SESSION_RETRY_DELAYS, None):
        try:
            resp = await client.put(upload_url, headers=headers, content=chunk)
        except SSRFError:
            raise _UploadSessionRefusedError(
                "OneDrive upload session address was refused by the outbound address policy"
            ) from None
        except httpx.TimeoutException:
            if delay is None:
                raise httpx.TimeoutException("OneDrive upload session timed out") from None
        except httpx.TransportError:
            if delay is None:
                raise httpx.ConnectError("OneDrive upload session connection failed") from None
        else:
            if resp.status_code < 500 or delay is None:
                return resp
        await asyncio.sleep(delay)
    raise AssertionError("unreachable: the last attempt returns or raises")


async def _send_ranges(upload_url: str, handle: BinaryIO, file_size: int) -> dict:
    """Send the open file in order, one range read from it at a time.

    Returns the item Graph answers once the last byte is in.

    Raises:
        httpx.HTTPStatusError: a range was not accepted (202 before the last,
            200 or 201 for the last); fixed text, no URL.
        OSError: the file could not be read, or shrank.
    """
    async with _client(60.0) as client:
        offset = 0
        async for chunk in iter_file_chunks(handle, file_size, _SESSION_CHUNK_BYTES):
            resp = await _put_range(client, upload_url, chunk, offset, file_size)
            offset += len(chunk)
            if offset >= file_size:
                if resp.status_code not in (200, 201):
                    raise _session_status_error(resp)
                body = resp.json()
                return body if isinstance(body, dict) else {}
            if resp.status_code != 202:
                raise _session_status_error(resp)
    raise OSError("the backup file is empty")


async def _cancel_session(upload_url: str) -> None:
    """Cancel the session (DELETE its uploadUrl); best effort, logs no URL.

    Graph discards an abandoned session when it expires anyway.
    """
    try:
        async with _client(10.0) as client:
            await client.delete(upload_url)
        logger.info("[ONEDRIVE] Upload session cancelled")
    except Exception:  # noqa: BLE001 - the detail could quote the uploadUrl
        logger.warning(
            "[ONEDRIVE] Cancelling the upload session failed; Graph discards it when it expires"
        )


def _checked_url(url: str) -> str:
    """Return ``url`` if it is ``https`` on a fixed Microsoft host, else raise.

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
        raise SSRFError(f"OneDrive request to {host or 'no host'} is not a fixed Microsoft host")
    return url


# Characters OneDrive refuses in a file or folder name. ``:`` also ends the
# item path in Graph's ``root:/<path>:`` addressing, so it can never be sent.
_ONEDRIVE_FORBIDDEN_CHARS = frozenset('"*:<>?|')


def _onedrive_segments(path: str | None) -> list[str]:
    """Split ``path`` with :func:`split_remote_path` and refuse OneDrive-illegal names.

    Raises:
        RemotePathError: as :func:`split_remote_path`, or a segment holds a
            character OneDrive refuses.
    """
    segments = split_remote_path(path)
    for segment in segments:
        if _ONEDRIVE_FORBIDDEN_CHARS.intersection(segment):
            raise RemotePathError(
                'a name in the path contains a character OneDrive refuses (" * : < > ? |)'
            )
    return segments


def _item_path(segments: list[str]) -> str:
    """Percent-encode each segment so ``#``, ``?`` and ``%`` stay in the path."""
    return "/".join(quote(segment, safe="") for segment in segments)


def _client(timeout: float) -> httpx.AsyncClient:
    """An httpx client that checks and pins every request and follows no redirect."""
    return httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, transport=SSRFPinnedTransport(),
    )

# Azure AD tenant IDs are either GUIDs (common.onmicrosoft.com case not permitted
# for app-only flows) or verified domain names such as `contoso.onmicrosoft.com`.
# Anchored start/end to prevent URL injection (e.g. `evil.com/`, `../`, null bytes).
# Module-level constant assembled from raw-string literal fragments; no runtime
# interpolation — safe by construction.
_TENANT_ID_RE = re.compile(  # nosemgrep: no-bare-re-on-dynamic-pattern
    r"\A(?:"
    # GUID form
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|"
    # DNS domain form (labels separated by dots; each label 1-63 chars, LDH)
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*"
    r")\Z"
)

# Microsoft Graph drive IDs are base64url-ish identifiers. Accept only
# characters that appear in real drive IDs; reject path separators, URL
# schemes, percent-encoding, whitespace, and unicode.
_DRIVE_ID_RE = re.compile(r"\A[A-Za-z0-9!_\-]{1,128}\Z")


def _validate_tenant_id(value: str) -> str:
    """Validate an Azure AD tenant identifier.

    Accepts GUID form (`00000000-0000-0000-0000-000000000000`) or a DNS
    domain (`contoso.onmicrosoft.com`). Raises ``ValueError`` otherwise.

    This guards against SSRF via URL injection into the Microsoft
    Graph OAuth token endpoint (see CodeQL alert 1361).
    """
    if not isinstance(value, str) or not value:
        raise ValueError("tenant_id must be a non-empty string")
    if len(value) > 253:
        raise ValueError("tenant_id is too long")
    if not _TENANT_ID_RE.match(value):
        raise ValueError(
            "tenant_id must be an Azure AD GUID or verified domain name"
        )
    return value


def _validate_drive_id(value: str) -> str:
    """Validate a Microsoft Graph drive identifier.

    Accepts base64url-style identifiers (alnum, ``!``, ``_``, ``-``).
    Raises ``ValueError`` otherwise.

    This guards against SSRF via URL injection into the Microsoft
    Graph drives endpoint (see CodeQL alert 1362). A blank value (none,
    empty or only spaces) returns ``""``: the API refuses it on save
    (bead hqn9c), but a target saved before that must still load, and the
    adapter then refuses each operation with :data:`_DRIVE_ID_TEXT`.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return ""
    if not isinstance(value, str):
        raise ValueError("drive_id must be a string")
    if not _DRIVE_ID_RE.match(value):
        raise ValueError(
            "drive_id must be a base64url-style Microsoft Graph identifier"
        )
    return value


class OneDriveAdapter(CloudStorageAdapter):
    """Adapter for OneDrive/SharePoint via Microsoft Graph API.

    Required credentials:
        client_id: Azure AD app client ID
        client_secret: Azure AD app client secret
        tenant_id: Azure AD tenant ID (GUID or verified domain)
        drive_id: The drive's ID (base64url-style). App-only sign-in has no
            default drive, so the API refuses a set without one (bead
            hqn9c). A target saved without one still builds an adapter;
            every operation then fails with :data:`_DRIVE_ID_TEXT` before
            any request.

    Optional credentials:
        folder_path: Folder path within the drive (default: "/"). The key
            ``CloudTargetEditor.tsx`` sends. ``upload_folder_path``, this
            adapter's original spelling, is still read for a target saved
            with it; ``folder_path`` wins when both hold a value (bead
            enhancedchannelmanager-hn5pn).

    Where a file goes (bead enhancedchannelmanager-v3h1u): the Folder Path is
    this provider's root, as the bucket is for S3 and the URL for WebDAV, and
    the ``remote_path`` the caller passes (the target's Upload Path joined to
    the file name) is inside it: ``<folder_path>/<upload_path>/<file>``. A
    target with a Folder Path and the default ``/`` Upload Path therefore
    keeps uploading where it always did.

    Raises:
        ValueError: if ``tenant_id`` or ``drive_id`` fail shape validation,
            or ``folder_path`` is not a plain relative path. This is
            defense-in-depth; the Pydantic request models at the API boundary
            reject bad identifiers with HTTP 422 first.
    """

    def __init__(self, credentials: dict):
        self.client_id = credentials["client_id"]
        self.client_secret = credentials["client_secret"]
        # Validate tenant_id and drive_id before they ever reach URL
        # construction. See CodeQL alerts 1361 / 1362.
        self.tenant_id = _validate_tenant_id(credentials["tenant_id"])
        self.drive_id = _validate_drive_id(credentials.get("drive_id") or "")
        folder = credentials.get("folder_path") or credentials.get("upload_folder_path")
        try:
            self._folder_segments = _onedrive_segments(folder)
        except RemotePathError as exc:
            raise ValueError(f"OneDrive Folder Path: {exc}") from exc
        self.folder_path = "/".join(self._folder_segments)
        self._token: str | None = None

    def _segments(self, remote_path: str) -> list[str]:
        """The Folder Path's segments followed by ``remote_path``'s, all checked."""
        return self._folder_segments + _onedrive_segments(remote_path)

    async def _get_token(self) -> str:
        if self._token:
            return self._token
        url = _checked_url(TOKEN_URL.format(tenant_id=self.tenant_id))
        async with _client(10.0) as client:
            resp = await client.post(url, data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "scope": "https://graph.microsoft.com/.default",
            })
            resp.raise_for_status()
            self._token = resp.json()["access_token"]
            return self._token

    def _drive_prefix(self) -> str:
        """The drive's Graph URL.

        Raises:
            _MissingDriveIdError: the target has no Drive ID (bead hqn9c).
                Each operation calls this before it asks for a token.
        """
        if not self.drive_id:
            raise _MissingDriveIdError()
        return _checked_url(f"{GRAPH_BASE}/drives/{self.drive_id}")

    async def _upload_in_session(
        self, prefix: str, item_path: str, token: str, handle: BinaryIO, file_size: int,
    ) -> dict:
        """Upload through a Graph upload session (bead 0mr9t); return the item.

        ``createUploadSession`` goes to ``graph.microsoft.com`` with the
        bearer. Its ``uploadUrl`` must pass :func:`_checked_upload_url`
        before anything is sent to it; a refused one is never contacted, not
        even to cancel. Once ranges are being sent, any failure cancels the
        session.
        """
        async with _client(30.0) as client:
            resp = await client.post(
                _checked_url(f"{prefix}/root:/{item_path}:/createUploadSession"),
                headers={"Authorization": f"Bearer {token}"},
                json={"item": {"@microsoft.graph.conflictBehavior": "replace"}},
            )
            resp.raise_for_status()
            body = resp.json()
        upload_url = _checked_upload_url(body.get("uploadUrl") if isinstance(body, dict) else None)
        try:
            return await _send_ranges(upload_url, handle, file_size)
        except (Exception, asyncio.CancelledError):
            await _cancel_session(upload_url)
            raise

    async def _upload_open(self, handle: BinaryIO, size: int, remote_path: str) -> UploadResult:
        start = time.time()
        try:
            segments = self._segments(remote_path)
            if not segments:
                raise RemotePathError("the path names no file")
            item_path = _item_path(segments)
            filename = segments[-1]
            prefix = self._drive_prefix()
            token = await self._get_token()
            file_size = size

            if file_size > _SIMPLE_UPLOAD_MAX_BYTES:
                data = await self._upload_in_session(prefix, item_path, token, handle, file_size)
            else:
                headers = {
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/octet-stream",
                    # The body streams, so it carries its length explicitly
                    # rather than going chunked.
                    "Content-Length": str(file_size),
                }
                # One request to graph.microsoft.com, its body streamed from
                # the open file in bounded pieces (bead dn77m), so the file is
                # never read whole. Kept up to Graph's 250 MB simple-upload
                # limit rather than moved to a session, which would send
                # nearly every backup to the upload-session host exception.
                async with _client(60.0) as client:
                    resp = await client.put(
                        f"{prefix}/root:/{item_path}:/content", headers=headers,
                        content=iter_file_chunks(handle, file_size),
                    )
                    resp.raise_for_status()
                data = resp.json()

            duration_ms = int((time.time() - start) * 1000)
            # Display only: stored with the backup, never fetched.
            remote_url = data.get("webUrl", f"onedrive://{item_path}")
            logger.info("[ONEDRIVE] Uploaded %s (%s bytes, %sms)", filename, file_size, duration_ms)
            return UploadResult(success=True, remote_url=remote_url, file_size=file_size, duration_ms=duration_ms)
        except RemotePathError as e:
            duration_ms = int((time.time() - start) * 1000)
            return UploadResult(
                success=False, error=f"The OneDrive path is not valid: {e}",  # stored-exception-text: RemotePathError is fixed text that never quotes the path (cloud_storage/remote_path.py)
                duration_ms=duration_ms,
            )
        except _MissingDriveIdError:
            return UploadResult(
                success=False, error=_DRIVE_ID_TEXT,
                duration_ms=int((time.time() - start) * 1000),
            )
        except _UploadSessionRefusedError as e:
            return UploadResult(
                success=False, error=refused_destination_text(_SESSION_SUBJECT, e),
                duration_ms=int((time.time() - start) * 1000),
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
            logger.warning("[ONEDRIVE] Upload failed: %s", redact_exception(e))
            return UploadResult(
                success=False, error=provider_failure_text(_PROVIDER, e, _MISSING),
                duration_ms=duration_ms,
            )

    async def test_connection(self) -> ConnectionTestResult:
        try:
            url = f"{self._drive_prefix()}/root"
            token = await self._get_token()
            headers = {"Authorization": f"Bearer {token}"}
            async with _client(10.0) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
            return ConnectionTestResult(
                success=True,
                message=f"Connected to drive '{data.get('name', 'root')}'",
                provider_info={"drive_name": data.get("name", ""), "drive_id": self.drive_id},
            )
        except _MissingDriveIdError:
            return ConnectionTestResult(success=False, message=_DRIVE_ID_TEXT)
        except SSRFError as e:
            return ConnectionTestResult(
                success=False, message=refused_destination_text(_REFUSAL_SUBJECT, e),
            )
        except Exception as e:
            logger.warning("[ONEDRIVE] Connection test failed: %s", redact_exception(e))
            return ConnectionTestResult(
                success=False, message=provider_failure_text(_PROVIDER, e, _MISSING),
            )

    async def delete(self, remote_path: str) -> bool:
        try:
            segments = self._segments(remote_path)
            if not segments:
                raise RemotePathError("the path names no file")
            item_path = _item_path(segments)
            url = f"{self._drive_prefix()}/root:/{item_path}"
            token = await self._get_token()
            headers = {"Authorization": f"Bearer {token}"}
            async with _client(10.0) as client:
                resp = await client.delete(url, headers=headers)
                resp.raise_for_status()
            logger.info("[ONEDRIVE] Deleted %s", "/".join(segments))
            return True
        except RemotePathError as e:
            logger.warning("[ONEDRIVE] Delete refused: %s", e)
            return False
        except _MissingDriveIdError:
            logger.warning("[ONEDRIVE] Delete refused: %s", _DRIVE_ID_TEXT)
            return False
        except SSRFError as e:
            # Logs the reason; delete reports only a bool.
            refused_destination_text(_REFUSAL_SUBJECT, e)
            return False
        except Exception as e:
            logger.warning(
                "[ONEDRIVE] Delete of %s failed: %s", Path(remote_path).name,
                failure_log_text(_PROVIDER, e, _MISSING),
            )
            return False

    async def list_files(self, remote_path: str = "") -> list[str]:
        """The names of the items directly inside ``remote_path``, every page.

        Graph pages a folder's children and names the next page in
        ``@odata.nextLink`` (bead 3nwcs). Graph writes that URL, so each hop
        goes through :func:`_checked_url` and the pinned transport exactly
        like the first request. A refused or failed page lists nothing.
        Paging stops after :data:`_MAX_LIST_PAGES` pages with what it has; a
        name repeated across pages is kept once.
        """
        try:
            segments = self._segments(remote_path)
            if segments:
                url = f"{self._drive_prefix()}/root:/{_item_path(segments)}:/children"
            else:
                url = f"{self._drive_prefix()}/root/children"
            token = await self._get_token()
            headers = {"Authorization": f"Bearer {token}"}
            names: dict[str, None] = {}
            async with _client(10.0) as client:
                for _page in range(_MAX_LIST_PAGES):
                    resp = await client.get(_checked_url(url), headers=headers)
                    resp.raise_for_status()
                    data = resp.json()
                    names.update((item["name"], None) for item in data.get("value", []))
                    next_link = data.get("@odata.nextLink")
                    if next_link is None:
                        return list(names)
                    if not isinstance(next_link, str):
                        raise SSRFError("OneDrive next page link is not a URL")
                    url = next_link
            logger.warning(
                "[ONEDRIVE] Listing %s stopped after %d pages; %d names listed",
                remote_path or self.folder_path or "/", _MAX_LIST_PAGES, len(names),
            )
            return list(names)
        except RemotePathError as e:
            logger.warning("[ONEDRIVE] List files refused: %s", e)
            return []
        except _MissingDriveIdError:
            logger.warning("[ONEDRIVE] List files refused: %s", _DRIVE_ID_TEXT)
            return []
        except SSRFError as e:
            # Logs the reason; a listing reports only names.
            refused_destination_text(_REFUSAL_SUBJECT, e)
            return []
        except Exception as e:
            logger.warning(
                "[ONEDRIVE] List files under %s failed: %s", remote_path or self.folder_path or "/",
                failure_log_text(_PROVIDER, e, _MISSING),
            )
            return []

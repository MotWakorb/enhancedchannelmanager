"""
Google Drive cloud storage adapter via service account.

Security (bead 0i2vt.8):
* **SSRF chokepoint (.5).** The Google Drive API endpoint host
  (``www.googleapis.com``) is pre-resolved + denylist-validated via
  :func:`cloud_storage.upload_security.preresolve_endpoint` before any SDK call
  — the §9.2 row B4 option (b) "pre-resolve + validate the endpoint host before
  the SDK call" approach. The endpoint is a fixed Google host (not
  operator-supplied), so in practice this defends against a poisoned resolver
  pointing googleapis.com at an internal/metadata address: such a record is
  denied BEFORE any socket opens.
* **Event-loop safety.** The googleapiclient is synchronous; every blocking
  ``.execute()`` call is wrapped in :func:`asyncio.to_thread` so it runs on a
  worker thread and never blocks the event loop (HARD AC #1).
* **Stream from disk.** ``MediaFileUpload(..., resumable=True)`` streams the
  artifact from the on-disk path in chunks — it never reads the whole file
  into RAM (HARD AC #2).
* **Credential masking.** A failure surfaced via the non-logging
  :class:`UploadResult.error` / :class:`ConnectionTestResult.message` sinks is
  fixed category text (:func:`cloud_storage.upload_security.provider_failure_text`,
  bead 313r6), never the SDK exception's own text; the logger itself only ever
  receives known-safe fields (provider, filename, folder id, byte count,
  duration, exception type) so no credential-derived or SDK-exception string
  reaches the logs (HARD AC #5).
"""
import asyncio
import json
import logging
import time
from pathlib import Path

from cloud_storage.remote_path import RemotePathError, split_remote_path
from cloud_storage.types import CloudStorageAdapter, UploadResult, ConnectionTestResult
from cloud_storage.upload_security import (
    SSRFError,
    failure_log_text,
    preresolve_endpoint,
    provider_failure_text,
    refused_destination_text,
)

# What a refusal names (bead 54kos): the Drive API host or the token endpoint.
_REFUSAL_SUBJECT = "The Google Drive endpoint"
# What a not-found failure names (bead 313r6).
_MISSING = "folder or file"

logger = logging.getLogger(__name__)

# Fixed Google Drive API endpoint host — pre-validated through the .5 chokepoint
# so a poisoned resolver pointing it at an internal address is refused.
_GOOGLE_API_ENDPOINT = "https://www.googleapis.com/"

# Google's well-known service-account token-exchange endpoint. Used as the
# default when the service-account JSON omits ``token_uri`` so the SSRF
# validation always has a concrete host to check (SEC-1, bead
# enhancedchannelmanager-uomwu).
_DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"

_FOLDER_MIME = "application/vnd.google-apps.folder"

# Drive's largest files.list page (the default is 100).
_LIST_PAGE_SIZE = 1000
# The most pages one listing reads (bead ine6c), as OneDrive (bead 3nwcs):
# about 100,000 files. A listing that stops here returns a subset; retention
# over a subset prunes only files it would also prune over the whole folder.
_MAX_LIST_PAGES = 100


def _q(value: str) -> str:
    """Escape ``value`` for a single-quoted string in a Drive ``q`` query."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


class GDriveAdapter(CloudStorageAdapter):
    """Adapter for Google Drive via service account.

    Required credentials:
        service_account_json: Full service account key JSON (as string or dict)
        folder_id: Target Google Drive folder ID

    Where a file goes (bead enhancedchannelmanager-v3h1u): the Folder ID is
    this provider's root, as the bucket is for S3, and the ``remote_path`` the
    caller passes (the target's Upload Path joined to the file name) names
    subfolders inside it by name. An upload creates any that are missing; a
    listing or delete never creates one. With the default ``/`` Upload Path
    the file goes into the Folder ID itself, as it always has.
    """

    def __init__(self, credentials: dict):
        sa_json = credentials["service_account_json"]
        self.sa_info = json.loads(sa_json) if isinstance(sa_json, str) else sa_json
        self.folder_id = credentials["folder_id"]

    def _resolve_folder(self, service, segments: list[str], create: bool):
        """Walk ``segments`` down from the Folder ID; return the last folder's ID.

        Blocking (Drive SDK calls); run it in a worker thread. Returns ``None``
        when a folder is missing and ``create`` is false.
        """
        parent = self.folder_id
        for name in segments:
            found = service.files().list(
                q=(
                    f"name='{_q(name)}' and '{_q(parent)}' in parents and "
                    f"mimeType='{_FOLDER_MIME}' and trashed=false"
                ),
                fields="files(id)",
            ).execute().get("files", [])
            if found:
                parent = found[0]["id"]
                continue
            if not create:
                return None
            parent = service.files().create(
                body={"name": name, "parents": [parent], "mimeType": _FOLDER_MIME},
                fields="id",
            ).execute()["id"]
        return parent

    @staticmethod
    def _file_segments(remote_path: str) -> tuple[list[str], str]:
        """Split ``remote_path`` into its folder segments and its file name."""
        segments = split_remote_path(remote_path)
        if not segments:
            raise RemotePathError("the path names no file")
        return segments[:-1], segments[-1]

    def _validate_endpoint(self) -> None:
        """Pre-resolve + denylist-validate both Google API hosts (.5 chokepoint).

        Two hosts must be validated BEFORE the Drive service / any socket is
        built:

        * ``_GOOGLE_API_ENDPOINT`` — the fixed Drive API host the SDK calls.
        * ``token_uri`` — the OAuth token-exchange endpoint from the
          operator-supplied service-account JSON. ``google-auth`` opens an
          outbound request to THIS host during ``.execute()`` to mint the bearer
          token, and it is NOT otherwise routed through the chokepoint. A
          malicious service-account JSON with
          ``token_uri=http://169.254.169.254/...`` would otherwise trigger an
          unvalidated request to the cloud-metadata endpoint (SEC-1, bead
          enhancedchannelmanager-uomwu). Validating it here fails closed before
          the token exchange runs.

        Raises :class:`SSRFError` if either host resolves to a denied address.
        """
        preresolve_endpoint(_GOOGLE_API_ENDPOINT)
        token_uri = self.sa_info.get("token_uri") if isinstance(self.sa_info, dict) else None
        preresolve_endpoint(token_uri or _DEFAULT_TOKEN_URI)

    def _get_service(self):
        from google.oauth2 import service_account as sa_module  # ssrf-ok: endpoint pre-validated (.5)
        from googleapiclient.discovery import build  # ssrf-ok: endpoint pre-validated (.5)

        creds = sa_module.Credentials.from_service_account_info(
            self.sa_info, scopes=["https://www.googleapis.com/auth/drive.file"]
        )
        return build("drive", "v3", credentials=creds)

    async def upload(self, local_path: Path, remote_path: str) -> UploadResult:
        start = time.time()
        try:
            folders, filename = self._file_segments(remote_path)
            self._validate_endpoint()
            from googleapiclient.http import MediaFileUpload  # ssrf-ok: endpoint pre-validated (.5)

            service = self._get_service()
            file_size = local_path.stat().st_size

            parent = await asyncio.to_thread(self._resolve_folder, service, folders, True)

            # Check if file already exists in folder (blocking → executor).
            existing = await asyncio.to_thread(
                lambda: service.files().list(
                    q=f"name='{_q(filename)}' and '{_q(parent)}' in parents and trashed=false",
                    fields="files(id)",
                ).execute()
            )

            # resumable=True streams the artifact from the on-disk path in
            # chunks — never a whole-file read into RAM.
            media = MediaFileUpload(str(local_path), resumable=True)

            if existing.get("files"):
                file_id = existing["files"][0]["id"]
                result = await asyncio.to_thread(
                    lambda: service.files().update(
                        fileId=file_id, media_body=media
                    ).execute()
                )
            else:
                metadata = {"name": filename, "parents": [parent]}
                result = await asyncio.to_thread(
                    lambda: service.files().create(
                        body=metadata, media_body=media, fields="id,webViewLink"
                    ).execute()
                )

            duration_ms = int((time.time() - start) * 1000)
            remote_url = result.get("webViewLink", f"gdrive://{result.get('id', '')}")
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
                success=False, error=provider_failure_text("Google Drive", e, _MISSING),
                duration_ms=duration_ms,
            )

    async def test_connection(self) -> ConnectionTestResult:
        try:
            self._validate_endpoint()
            service = self._get_service()
            folder = await asyncio.to_thread(
                lambda: service.files().get(fileId=self.folder_id, fields="id,name").execute()
            )
            return ConnectionTestResult(
                success=True,
                message=f"Connected to folder '{folder.get('name', self.folder_id)}'",
                provider_info={"folder_id": self.folder_id, "folder_name": folder.get("name", "")},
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
                success=False, message=provider_failure_text("Google Drive", e, _MISSING),
            )

    async def delete(self, remote_path: str) -> bool:
        try:
            folders, filename = self._file_segments(remote_path)
            self._validate_endpoint()
            service = self._get_service()
            parent = await asyncio.to_thread(self._resolve_folder, service, folders, False)
            if parent is None:
                # The folder is not there, so neither is the file.
                return True
            results = await asyncio.to_thread(
                lambda: service.files().list(
                    q=f"name='{_q(filename)}' and '{_q(parent)}' in parents and trashed=false",
                    fields="files(id)",
                ).execute()
            )
            for f in results.get("files", []):
                await asyncio.to_thread(
                    lambda fid=f["id"]: service.files().delete(fileId=fid).execute()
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
                failure_log_text("Google Drive", e, _MISSING, detail=False),
            )
            return False

    async def list_files(self, remote_path: str = "") -> list[str]:
        """The names of the files directly inside ``remote_path``, every page.

        Drive pages ``files.list`` and names the next page in
        ``nextPageToken`` (bead ine6c). A failed page, or a token that is not
        text, lists nothing. Paging stops after :data:`_MAX_LIST_PAGES` pages
        with what it has; a name repeated across pages (Drive allows two files
        of one name) is kept once.
        """
        try:
            folders = split_remote_path(remote_path)
            self._validate_endpoint()
            service = self._get_service()
            parent = await asyncio.to_thread(self._resolve_folder, service, folders, False)
            if parent is None:
                return []
            request = {
                "q": f"'{_q(parent)}' in parents and trashed=false",
                "fields": "nextPageToken, files(name)",
                "pageSize": _LIST_PAGE_SIZE,
            }
            names: dict[str, None] = {}
            for _page in range(_MAX_LIST_PAGES):
                results = await asyncio.to_thread(
                    lambda kwargs=dict(request): service.files().list(**kwargs).execute()
                )
                names.update((f["name"], None) for f in results.get("files", []))
                token = results.get("nextPageToken")
                if token is None or token == "":
                    return list(names)
                if not isinstance(token, str):
                    raise TypeError("Google Drive next page token is not text")
                request["pageToken"] = token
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
                failure_log_text("Google Drive", e, _MISSING, detail=False),
            )
            return []

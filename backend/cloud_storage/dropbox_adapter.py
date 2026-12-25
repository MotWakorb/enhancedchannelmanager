"""
Dropbox cloud storage adapter.

A failed upload or test returns fixed category text
(:func:`cloud_storage.upload_security.provider_failure_text`, bead uhk8o); a
failed delete or listing logs the category and the scrubbed detail
(:func:`cloud_storage.upload_security.failure_log_text`).

Every remote path is split with
:func:`cloud_storage.remote_path.split_remote_path`, as the other adapters do
(bead n8c5i): a ``..`` folder, a backslash, a drive prefix or a control
character is refused before the SDK sees it, and repeated slashes and ``.``
folders are dropped. Dropbox paths start with ``/``; its root is ``""``.

The SDK opens its own connections, so this module is exempt from the SSRF
chokepoint guard (bead jg3qf). Dropbox stays out of
``cloud_storage.SUPPORTED_PROVIDERS`` and its SDK out of the image until its
calls are pinned; see docs/security/stream_outbound_ssrf.md, "The Dropbox
exemption".
"""
import logging
import time
from pathlib import Path

from cloud_storage.remote_path import RemotePathError, split_remote_path
from cloud_storage.types import CloudStorageAdapter, UploadResult, ConnectionTestResult
from cloud_storage.upload_security import failure_log_text, provider_failure_text
from log_utils import redact_exception

logger = logging.getLogger(__name__)

_PROVIDER = "Dropbox"
# What a not-found failure names (bead uhk8o).
_MISSING = "folder or file"
# The most pages one listing reads (bead ine6c), as OneDrive (bead 3nwcs). A
# listing that stops here returns a subset; retention over a subset prunes
# only files it would also prune over the whole folder.
_MAX_LIST_PAGES = 100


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


class DropboxAdapter(CloudStorageAdapter):
    """Adapter for Dropbox.

    Required credentials:
        access_token: Dropbox access token (long-lived or from refresh)

    Optional credentials:
        app_key: Dropbox app key (for refresh token flow)
        app_secret: Dropbox app secret (for refresh token flow)
    """

    def __init__(self, credentials: dict):
        self.access_token = credentials["access_token"]
        self.app_key = credentials.get("app_key") or ""
        self.app_secret = credentials.get("app_secret") or ""

    def _get_client(self):
        import dropbox as dbx_module
        if self.app_key and self.app_secret:
            return dbx_module.Dropbox(
                oauth2_access_token=self.access_token,
                app_key=self.app_key,
                app_secret=self.app_secret,
            )
        return dbx_module.Dropbox(oauth2_access_token=self.access_token)

    async def upload(self, local_path: Path, remote_path: str) -> UploadResult:
        start = time.time()
        try:
            remote_path = _dropbox_file(remote_path)
            import dropbox as dbx_module

            dbx = self._get_client()
            file_size = local_path.stat().st_size

            with open(local_path, "rb") as f:
                dbx.files_upload(
                    f.read(),
                    remote_path,
                    mode=dbx_module.files.WriteMode.overwrite,
                )

            duration_ms = int((time.time() - start) * 1000)
            remote_url = f"dropbox://{remote_path}"
            logger.info("[DROPBOX] Uploaded %s (%s bytes, %sms)", remote_path, file_size, duration_ms)
            return UploadResult(success=True, remote_url=remote_url, file_size=file_size, duration_ms=duration_ms)
        except RemotePathError as e:
            duration_ms = int((time.time() - start) * 1000)
            return UploadResult(
                success=False, error=f"The Dropbox path is not valid: {e}",  # stored-exception-text: RemotePathError is fixed text that never quotes the path (cloud_storage/remote_path.py)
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
            dbx = self._get_client()
            account = dbx.users_get_current_account()
            return ConnectionTestResult(
                success=True,
                message=f"Connected as {account.name.display_name}",
                provider_info={
                    "account_name": account.name.display_name,
                    "email": account.email,
                },
            )
        except Exception as e:
            logger.warning("[DROPBOX] Connection test failed: %s", redact_exception(e))
            return ConnectionTestResult(
                success=False, message=provider_failure_text(_PROVIDER, e, _MISSING),
            )

    async def delete(self, remote_path: str) -> bool:
        try:
            remote_path = _dropbox_file(remote_path)
            dbx = self._get_client()
            dbx.files_delete_v2(remote_path)
            logger.info("[DROPBOX] Deleted %s", remote_path)
            return True
        except RemotePathError as e:
            logger.warning("[DROPBOX] Delete refused: %s", e)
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
        ``files_list_folder_continue`` while pages remain (bead ine6c). Only a
        ``has_more`` of ``True`` asks for another page, and it must come with
        a text cursor; a failed page or a missing cursor lists nothing. Paging
        stops after :data:`_MAX_LIST_PAGES` pages with what it has; a name
        repeated across pages is kept once.
        """
        try:
            remote_path = _dropbox_folder(remote_path)
            dbx = self._get_client()
            names: dict[str, None] = {}
            result = dbx.files_list_folder(remote_path)
            for page in range(1, _MAX_LIST_PAGES + 1):
                names.update((entry.name, None) for entry in result.entries)
                if result.has_more is not True:
                    return list(names)
                cursor = result.cursor
                if not isinstance(cursor, str) or not cursor:
                    raise TypeError("Dropbox listing cursor is not text")
                if page == _MAX_LIST_PAGES:
                    break
                result = dbx.files_list_folder_continue(cursor)
            logger.warning(
                "[DROPBOX] Listing %s stopped after %d pages; %d names listed",
                remote_path or "/", _MAX_LIST_PAGES, len(names),
            )
            return list(names)
        except RemotePathError as e:
            logger.warning("[DROPBOX] List files refused: %s", e)
            return []
        except Exception as e:
            logger.warning(
                "[DROPBOX] List files under %s failed: %s", remote_path,
                failure_log_text(_PROVIDER, e, _MISSING),
            )
            return []

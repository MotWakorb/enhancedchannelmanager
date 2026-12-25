"""
Validation for the folder part of a cloud target's remote paths.

A cloud target's Upload Path (``CloudStorageTarget.upload_path``) is the folder
its backups go to, relative to the provider's own root: the S3 bucket, the
WebDAV URL, the Google Drive folder ID, or the OneDrive Folder Path (bead
enhancedchannelmanager-v3h1u). A leading or trailing ``/`` means that root, so
``/``, ``""`` and ``/ecm/`` are the root, the root and ``ecm``.

Every segment is checked before it reaches a provider. Harmless forms are
normalised: repeated slashes collapse (``a//b`` is ``a/b``), leading and
trailing slashes go, and a ``.`` segment is dropped. Dangerous forms are
refused: a ``..`` segment would climb out of the root on WebDAV and OneDrive,
a backslash or a drive prefix (``C:``) is a path from another system, and a
control character has no place in a folder name.

This module imports nothing from the app, so the router, the DBAS task and the
adapters can all use it without an import cycle.
"""
import re

# A Windows drive prefix as a first segment ("C:", "c:"). Literal pattern.
_DRIVE_PREFIX_RE = re.compile(r"\A[A-Za-z]:\Z")

# The longest name most providers accept for one folder or file.
MAX_SEGMENT_LENGTH = 255
# The column is String(500).
MAX_UPLOAD_PATH_LENGTH = 500


class RemotePathError(ValueError):
    """An Upload Path or remote file path that is not a plain relative path."""


def _has_control_character(text: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in text)


def split_remote_path(path: str | None) -> list[str]:
    """Split a remote path into its checked segments.

    Args:
        path: An Upload Path, or an Upload Path joined to a file name. ``None``,
            ``""`` and ``"/"`` are the provider's root.

    Returns:
        The segments in order, an empty list for the root. Empty and ``.``
        segments are dropped.

    Raises:
        RemotePathError: a segment is ``..``, the path holds a backslash or a
            control character, starts with a drive prefix, or is too long. The
            message says which, without echoing the path.
    """
    if path is None:
        return []
    if not isinstance(path, str):
        raise RemotePathError("the path must be text")
    if len(path) > MAX_UPLOAD_PATH_LENGTH:
        raise RemotePathError(
            f"the path is longer than {MAX_UPLOAD_PATH_LENGTH} characters"
        )
    if _has_control_character(path):
        raise RemotePathError("the path contains a control character")
    if "\\" in path:
        raise RemotePathError("the path contains a backslash; separate folders with /")
    segments = [segment for segment in path.split("/") if segment not in ("", ".")]
    for segment in segments:
        if segment == "..":
            raise RemotePathError("the path contains a '..' folder name")
        if len(segment) > MAX_SEGMENT_LENGTH:
            raise RemotePathError(
                f"a folder name in the path is longer than {MAX_SEGMENT_LENGTH} characters"
            )
    if segments and _DRIVE_PREFIX_RE.match(segments[0]):
        raise RemotePathError("the path starts with a drive letter; use a path inside the target")
    return segments


def normalize_upload_path(path: str | None) -> str:
    """Return the normal form of an Upload Path: ``a/b``, or ``/`` for the root.

    Raises:
        RemotePathError: as :func:`split_remote_path`.
    """
    return "/".join(split_remote_path(path)) or "/"


def upload_path_needed_normalizing(path: str | None) -> bool:
    """Whether ``path`` held a repeated slash or a ``.`` segment.

    A leading or trailing slash alone does not count: ``/ecm`` and ``ecm/``
    are ordinary ways to write ``ecm``.
    """
    if path is None:
        return False
    return normalize_upload_path(path) != (path.strip("/") or "/")


def validate_upload_path(path: str | None) -> str:
    """Return the normal form of ``path`` (see :func:`normalize_upload_path`).

    Raises:
        RemotePathError: as :func:`split_remote_path`.
    """
    return normalize_upload_path(path)

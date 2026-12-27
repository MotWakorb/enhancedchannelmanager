"""Google Drive ID shapes, shared by the adapter and the cloud-target API (bead 9buo8).

A leaf module: it imports nothing from the app, so the router can check a
Folder ID without importing the adapter and its outbound transport.
"""
import re

# Drive file and folder IDs, and shared-drive IDs: letters, digits, - and _.
DRIVE_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,256}\Z")

# What the operator sees for a Folder ID that is not a Drive ID: at the API
# when a target is saved, and in a saved target's test and backups. It never
# quotes the value.
FOLDER_ID_REFUSED = (
    "The Google Drive Folder ID is not a Drive folder ID; copy the ID from the "
    "folder's address in Google Drive"
)


class FolderIdError(ValueError):
    """A Folder ID that is not a Drive ID. Its text is :data:`FOLDER_ID_REFUSED`."""

    def __init__(self) -> None:
        super().__init__(FOLDER_ID_REFUSED)


def validate_folder_id(value) -> str:
    """Return ``value`` if it is a Drive folder or shared-drive ID, else raise.

    Raises:
        FolderIdError: fixed text that never quotes the value.
    """
    if not isinstance(value, str) or not DRIVE_ID_RE.match(value):
        raise FolderIdError()
    return value

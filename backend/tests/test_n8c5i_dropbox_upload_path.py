"""The Dropbox adapter checks and normalises remote paths (bead n8c5i, part 1).

The other adapters split every remote path with
``cloud_storage.remote_path.split_remote_path`` (bead v3h1u): a ``..`` folder,
a backslash, a drive prefix or a control character is refused, and repeated
slashes and ``.`` folders are dropped. Dropbox only added a leading ``/``.
Dropbox addresses its root as ``""`` for a listing, not ``/``.
"""
from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

import pytest

from cloud_storage import get_adapter


@pytest.fixture
def dbx(monkeypatch):
    """A fake ``dropbox`` SDK module and the client the adapter builds from it."""
    monkeypatch.setitem(sys.modules, "dropbox", MagicMock(name="dropbox"))
    client = MagicMock(name="client")
    client.files_list_folder.return_value = MagicMock(entries=[])
    adapter = get_adapter("dropbox", {"access_token": "synthetic-dropbox-token"})
    with patch.object(adapter, "_get_client", return_value=client):
        yield adapter, client


BAD_PATHS = ["ecm/../other/f.zip", "ecm\\f.zip", "C:/f.zip", "ecm/\x07/f.zip"]


@pytest.mark.asyncio
@pytest.mark.parametrize("remote, sent", [
    ("ecm/f.zip", "/ecm/f.zip"),
    ("/ecm//daily/./f.zip", "/ecm/daily/f.zip"),
    ("f.zip", "/f.zip"),
])
async def test_upload_sends_the_normal_form(dbx, tmp_path, remote, sent):
    adapter, client = dbx
    artifact = tmp_path / "f.zip"
    artifact.write_bytes(b"PK")

    result = await adapter.upload(artifact, remote)

    assert result.success is True
    assert client.files_upload.call_args.args[1] == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", BAD_PATHS + ["/", ""])
async def test_upload_refuses_a_path_that_is_not_a_plain_file_path(dbx, tmp_path, remote):
    adapter, client = dbx
    artifact = tmp_path / "f.zip"
    artifact.write_bytes(b"PK")

    result = await adapter.upload(artifact, remote)

    assert result.success is False
    assert result.error.startswith("The Dropbox path is not valid: ")
    client.files_upload.assert_not_called()


@pytest.mark.asyncio
async def test_delete_sends_the_normal_form(dbx):
    adapter, client = dbx

    ok = await adapter.delete("/ecm//./ecm-backup-1.zip")

    assert ok is True
    client.files_delete_v2.assert_called_once_with("/ecm/ecm-backup-1.zip")


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", BAD_PATHS + ["/"])
async def test_delete_refuses_a_bad_path(dbx, remote):
    adapter, client = dbx

    ok = await adapter.delete(remote)

    assert ok is False
    client.files_delete_v2.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("remote, sent", [
    ("ecm", "/ecm"),
    ("/ecm//daily/", "/ecm/daily"),
    ("/", ""),
    ("", ""),
])
async def test_list_files_lists_the_normal_form(dbx, remote, sent):
    adapter, client = dbx
    entry = MagicMock()
    entry.name = "ecm-backup-1.zip"
    client.files_list_folder.return_value = MagicMock(entries=[entry])

    names = await adapter.list_files(remote)

    assert names == ["ecm-backup-1.zip"]
    client.files_list_folder.assert_called_once_with(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", ["ecm/../other", "ecm\\x"])
async def test_list_files_refuses_a_bad_path(dbx, remote):
    adapter, client = dbx

    names = await adapter.list_files(remote)

    assert names == []
    client.files_list_folder.assert_not_called()

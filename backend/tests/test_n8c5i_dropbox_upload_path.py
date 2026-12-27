"""The Dropbox adapter checks and normalises remote paths (bead n8c5i, part 1).

The other adapters split every remote path with
``cloud_storage.remote_path.split_remote_path`` (bead v3h1u): a ``..`` folder,
a backslash, a drive prefix or a control character is refused, and repeated
slashes and ``.`` folders are dropped. Dropbox only added a leading ``/``.
Dropbox addresses its root as ``""`` for a listing, not ``/``.

Since bead nponj the adapter speaks Dropbox's HTTP API; the API here is the
in-memory fake in ``tests/_fake_dropbox.py``.
"""
from __future__ import annotations

import pytest

from cloud_storage import get_adapter
from tests._fake_dropbox import FakeDropbox, serving


def _adapter():
    return get_adapter("dropbox", {"access_token": "synthetic-dropbox-token"})


BAD_PATHS = ["ecm/../other/f.zip", "ecm\\f.zip", "C:/f.zip", "ecm/\x07/f.zip"]


@pytest.mark.asyncio
@pytest.mark.parametrize("remote, sent", [
    ("ecm/f.zip", "/ecm/f.zip"),
    ("/ecm//daily/./f.zip", "/ecm/daily/f.zip"),
    ("f.zip", "/f.zip"),
])
async def test_upload_sends_the_normal_form(tmp_path, remote, sent):
    fake = FakeDropbox()
    artifact = tmp_path / "f.zip"
    artifact.write_bytes(b"PK")

    with serving(fake):
        result = await _adapter().upload(artifact, remote)

    assert result.success is True
    [(op, arg)] = fake.calls
    assert op == "upload"
    assert arg["path"] == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", BAD_PATHS + ["/", ""])
async def test_upload_refuses_a_path_that_is_not_a_plain_file_path(tmp_path, remote):
    fake = FakeDropbox()
    artifact = tmp_path / "f.zip"
    artifact.write_bytes(b"PK")

    with serving(fake):
        result = await _adapter().upload(artifact, remote)

    assert result.success is False
    assert result.error.startswith("The Dropbox path is not valid: ")
    assert fake.requests == []


@pytest.mark.asyncio
async def test_delete_sends_the_normal_form():
    fake = FakeDropbox(["ecm/ecm-backup-1.zip"])

    with serving(fake):
        ok = await _adapter().delete("/ecm//./ecm-backup-1.zip")

    assert ok is True
    assert fake.calls == [("delete", "/ecm/ecm-backup-1.zip")]


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", BAD_PATHS + ["/"])
async def test_delete_refuses_a_bad_path(remote):
    fake = FakeDropbox()

    with serving(fake):
        ok = await _adapter().delete(remote)

    assert ok is False
    assert fake.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("remote, sent", [
    ("ecm", "/ecm"),
    ("/ecm//daily/", "/ecm/daily"),
    ("/", ""),
    ("", ""),
])
async def test_list_files_lists_the_normal_form(remote, sent):
    fake = FakeDropbox(pages=[["ecm-backup-1.zip"]])

    with serving(fake):
        names = await _adapter().list_files(remote)

    assert names == ["ecm-backup-1.zip"]
    assert fake.calls == [("list", sent)]


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", ["ecm/../other", "ecm\\x"])
async def test_list_files_refuses_a_bad_path(remote):
    fake = FakeDropbox()

    with serving(fake):
        names = await _adapter().list_files(remote)

    assert names == []
    assert fake.requests == []

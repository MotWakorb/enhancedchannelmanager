"""S3 retention lists the folder the backups were uploaded to (bead txqxu).

Uploads join the target's Upload Path to the file name through
``remote_path.split_remote_path``, so a target stored as ``/ecm`` writes keys
``ecm/ecm-backup-<ts>.zip``. Retention used to list with the stored path as
the key prefix: ``/ecm`` matches no key, the listing came back empty, and the
target was never pruned. These tests use a fake S3 client that applies
``Prefix`` and ``Delimiter`` the way S3 does, so a wrong prefix lists nothing,
a prefix without its trailing ``/`` also lists ``ecm-old/``, and a listing
without a delimiter also lists ``ecm/nested/``.

``tasks.dbas_backup`` hands retention the normal form; that hand-off is
tested in ``tests/tasks/test_dbas_backup_retention.py``.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from cloud_storage.remote_path import split_remote_path
from cloud_storage.s3_adapter import S3Adapter
from dbas import retention

_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def _name(days_ago: int) -> str:
    return "ecm-backup-%s.zip" % (_NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d_%H%M%S")


class FakeS3Client:
    """The two S3 calls retention makes, over an in-memory key set.

    ``list_objects_v2`` returns two keys a page so the continuation token is
    followed too.
    """

    PAGE = 2

    def __init__(self, keys):
        self.keys = set(keys)
        self.list_calls: list[dict] = []
        self.deleted: list[str] = []

    def list_objects_v2(self, Bucket, Prefix="", Delimiter=None, ContinuationToken=None):
        self.list_calls.append({"Prefix": Prefix, "Delimiter": Delimiter})
        contents, common = [], set()
        for key in sorted(self.keys):
            if not key.startswith(Prefix):
                continue
            rest = key[len(Prefix):]
            if Delimiter and Delimiter in rest:
                common.add(Prefix + rest.split(Delimiter, 1)[0] + Delimiter)
                continue
            contents.append(key)
        start = int(ContinuationToken or 0)
        page = contents[start:start + self.PAGE]
        response = {"Contents": [{"Key": key} for key in page]}
        if start == 0 and common:
            response["CommonPrefixes"] = [{"Prefix": p} for p in sorted(common)]
        if start + self.PAGE < len(contents):
            response["IsTruncated"] = True
            response["NextContinuationToken"] = str(start + self.PAGE)
        return response

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)
        self.keys.discard(Key)


def _adapter():
    return S3Adapter({"bucket_name": "b", "access_key_id": "ak", "secret_access_key": "sk"})


async def _prune(client, stored_upload_path, last_n=2):
    """Prune as tasks.dbas_backup does: with the stored path's normal form."""
    with patch.object(S3Adapter, "_get_client", return_value=client):
        return await retention.prune_cloud_destination(
            adapter=_adapter(),
            remote_dir="/".join(split_remote_path(stored_upload_path)),
            dest_name="Office S3",
            verified_success=True,
            last_n=last_n,
            max_age_days=3650,
            now=_NOW,
        )


# Keys around the ecm/ folder that retention must neither count nor delete.
_NEIGHBOURS = [
    "ecm-old/" + _name(9),          # shares the folder name's first characters
    "ecm/nested/" + _name(8),       # one level down
    "ecm/notes.txt",                # not a backup
    _name(7),                       # the bucket root
    "elsewhere/" + _name(6),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["/ecm", "ecm", "/ecm/", "ecm/", "//ecm//", "./ecm"])
async def test_prunes_the_folder_whatever_way_the_upload_path_was_stored(stored):
    backups = ["ecm/" + _name(d) for d in range(4)]
    client = FakeS3Client(backups + _NEIGHBOURS)

    summary = await _prune(client, stored)

    assert summary == {"deleted": 2, "failed": 0, "skipped_reason": None}
    assert sorted(client.deleted) == sorted(["ecm/" + _name(2), "ecm/" + _name(3)])
    assert client.keys == set(backups[:2] + _NEIGHBOURS)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["/", "", None])
async def test_prunes_the_bucket_root_without_touching_folders(stored):
    root = [_name(d) for d in range(3)]
    folders = ["ecm/" + _name(10), "ecm/" + _name(11)]
    client = FakeS3Client(root + folders)

    summary = await _prune(client, stored, last_n=1)

    assert summary["deleted"] == 2
    assert sorted(client.deleted) == sorted(root[1:])
    assert client.keys == set(root[:1] + folders)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["/ecm", "ecm", "/ecm/", "//ecm//", "./ecm"])
async def test_s3_lists_only_direct_children_whatever_the_stored_form(stored):
    """The adapter normalises its own argument, whoever calls it."""
    backups = ["ecm/" + _name(d) for d in range(3)]
    client = FakeS3Client(backups + _NEIGHBOURS)

    with patch.object(S3Adapter, "_get_client", return_value=client):
        listed = await _adapter().list_files(stored)

    assert sorted(listed) == sorted(backups + ["ecm/notes.txt"])
    assert {call["Prefix"] for call in client.list_calls} == {"ecm/"}
    assert {call["Delimiter"] for call in client.list_calls} == {"/"}


@pytest.mark.asyncio
async def test_s3_refuses_a_climbing_path_without_listing():
    client = FakeS3Client(["ecm/" + _name(d) for d in range(4)])

    with patch.object(S3Adapter, "_get_client", return_value=client):
        listed = await _adapter().list_files("ecm/../other")

    assert listed == []
    assert client.list_calls == []

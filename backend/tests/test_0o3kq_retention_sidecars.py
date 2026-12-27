"""Retention deletes each pruned backup's ``.sha256`` sidecar with it (bead 0o3kq).

Every backup is written as ``ecm-backup-<ts>.zip`` plus ``<zip>.sha256``, and
the DBAS task uploads both into the target's Upload Path. Retention deleted
only the ZIP, so the sidecars piled up without bound, locally and at every
cloud target.

Now a pruned ZIP's sidecar goes with it:

* the sidecar is exactly ``<zip>.sha256`` in the same folder, and only for a
  ZIP retention has just deleted;
* a kept ZIP keeps its sidecar, and a sidecar with no ZIP is left alone;
* a missing sidecar is not an error. At a cloud target, retention deletes the
  sidecar only when the listing showed it, so a missing one costs no request
  and logs no failed delete;
* a ZIP that fails to delete keeps its sidecar.

Each cloud adapter runs for real over an in-memory fake of its provider: S3's
client, the WebDAV server behind ``pinned_async_client``, the Drive service,
the Graph client and the Dropbox SDK client. No network.
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote, urlsplit

import pytest

from cloud_storage import get_adapter
from cloud_storage import onedrive_adapter as onedrive_mod
from cloud_storage import webdav_adapter as webdav_mod
from dbas import retention
from tests.conftest import patch_ssrf_dns

_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
FOLDER = "ecm"


def _name(days_ago: int) -> str:
    return "ecm-backup-%s.zip" % (_NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d_%H%M%S")


def _in(folder: str, name: str) -> str:
    return "%s/%s" % (folder, name) if folder else name


def _layout(folder: str = FOLDER):
    """Four backups (two kept, two pruned with last_n=2) and the files around them.

    Returns ``(files, expected_left)`` as paths under the provider's root.
    """
    zips = [_in(folder, _name(d)) for d in range(4)]
    # Day 3 has no sidecar: retention must not trip over the missing one.
    sidecars = [z + ".sha256" for z in zips[:3]]
    others = [
        _in(folder, _name(9) + ".sha256"),        # a sidecar whose ZIP is gone
        _in(folder, "notes.txt"),
        "other/" + _name(2) + ".sha256",          # same name, another folder
        _in(folder, _name(2) + ".sha256.bak"),    # not the sidecar's name
    ]
    files = zips + sidecars + others
    expected_left = zips[:2] + sidecars[:2] + others
    return files, expected_left


async def _prune(adapter, folder: str = FOLDER, last_n: int = 2):
    return await retention.prune_cloud_destination(
        adapter=adapter,
        remote_dir=folder,
        dest_name="Office target",
        verified_success=True,
        last_n=last_n,
        max_age_days=3650,
        now=_NOW,
    )


# ---------------------------------------------------------------------------
# Provider fakes. Each holds ``files`` (paths under the provider's root) and
# ``deletes`` (every delete the adapter sent, as such a path).
# ---------------------------------------------------------------------------

def _children(files: set[str], folder: str) -> list[str]:
    prefix = folder + "/" if folder else ""
    out = []
    for path in sorted(files):
        if path.startswith(prefix) and "/" not in path[len(prefix):]:
            out.append(path[len(prefix):])
    return out


class FakeS3:
    def __init__(self, files):
        self.files = set(files)
        self.deletes: list[str] = []

    def list_objects_v2(self, Bucket, Prefix="", Delimiter=None, ContinuationToken=None):
        folder = Prefix.rstrip("/")
        return {"Contents": [{"Key": _in(folder, n)} for n in _children(self.files, folder)]}

    def delete_object(self, Bucket, Key):
        self.deletes.append(Key)
        self.files.discard(Key)


def _s3(files):
    backend = FakeS3(files)
    adapter = get_adapter("s3", {
        "bucket_name": "b", "access_key_id": "ak", "secret_access_key": "sk",
    })
    adapter._get_client = lambda: backend
    return adapter, backend, None


class FakeWebDAV:
    """The WebDAV server: PROPFIND Depth 1 lists a folder, DELETE removes a file."""

    ROOT = "/dav"

    def __init__(self, files):
        self.files = set(files)
        self.deletes: list[str] = []

    def _path(self, url):
        path = unquote(urlsplit(url).path)
        assert path.startswith(self.ROOT)
        return path[len(self.ROOT):].strip("/")

    def client(self, *args, **kwargs):
        server = self

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def request(self, method, url, **kwargs):
                assert method == "PROPFIND"
                folder = server._path(url)
                hrefs = [server.ROOT + "/" + folder + "/"] + [
                    server.ROOT + "/" + _in(folder, n) for n in _children(server.files, folder)
                ]
                body = "<d:multistatus xmlns:d='DAV:'>%s</d:multistatus>" % "".join(
                    "<d:response><d:href>%s</d:href></d:response>" % h for h in hrefs
                )
                return SimpleNamespace(text=body, raise_for_status=lambda: None)

            async def delete(self, url, **kwargs):
                path = server._path(url)
                server.deletes.append(path)
                server.files.discard(path)
                return SimpleNamespace(raise_for_status=lambda: None)

        return Client()


def _webdav(files):
    backend = FakeWebDAV(files)
    adapter = get_adapter("webdav", {
        "base_url": "https://files.example.com/dav", "username": "u", "password": "p",
    })
    return adapter, backend, patch.object(webdav_mod, "pinned_async_client", backend.client)


class FakeDrive:
    """A Drive v3 service: folders and files by ID under the Folder ID ``ROOT``."""

    FOLDER_MIME = "application/vnd.google-apps.folder"

    def __init__(self, files):
        self.items: dict[str, tuple[str, str, str]] = {}
        self._n = 0
        for path in files:
            parent = "ROOT"
            *folders, leaf = path.split("/")
            for name in folders:
                parent = self._folder(name, parent)
            self._add(leaf, parent, "file")
        self.deletes: list[str] = []

    def _add(self, name, parent, mime):
        self._n += 1
        fid = "id%d" % self._n
        self.items[fid] = (name, parent, mime)
        return fid

    def _folder(self, name, parent):
        for fid, (n, p, mime) in self.items.items():
            if n == name and p == parent and mime == self.FOLDER_MIME:
                return fid
        return self._add(name, parent, self.FOLDER_MIME)

    def _full(self, fid):
        name, parent, _mime = self.items[fid]
        parts = [name]
        while parent != "ROOT":
            pname, parent, _ = self.items[parent]
            parts.insert(0, pname)
        return "/".join(parts)

    @property
    def files(self):
        return {self._full(f) for f, (_n, _p, m) in self.items.items() if m != self.FOLDER_MIME}

    def list(self, q, fields, pageToken=None, pageSize=None):
        name = re.search(r"name='((?:[^'\\]|\\.)*)'", q)
        parent = re.search(r"'((?:[^'\\]|\\.)*)' in parents", q).group(1)
        folder_only = "mimeType='%s'" % self.FOLDER_MIME in q
        out = [
            {"id": fid, "name": n}
            for fid, (n, p, mime) in self.items.items()
            if p == parent and (not name or n == name.group(1))
            and (not folder_only or mime == self.FOLDER_MIME)
        ]
        return SimpleNamespace(execute=lambda: {"files": out})

    def delete(self, fileId):
        def run():
            self.deletes.append(self._full(fileId))
            self.items.pop(fileId)
            return {}
        return SimpleNamespace(execute=run)


def _gdrive(files):
    backend = FakeDrive(files)
    # The SDK's service.files(); the fake's own ``files`` is the stored set.
    service = SimpleNamespace(files=lambda: backend)
    adapter = get_adapter("gdrive", {"service_account_json": "{}", "folder_id": "ROOT"})
    adapter._validate_endpoint = lambda: None
    adapter._get_service = lambda: service
    return adapter, backend, None


class FakeGraph:
    """The Graph client: GET <item>:/children lists, DELETE <item> removes."""

    def __init__(self, files):
        self.files = set(files)
        self.deletes: list[str] = []

    @staticmethod
    def _item(url):
        path = urlsplit(url).path
        if "/root:/" not in path:
            return ""
        return unquote(path.split("/root:/", 1)[1]).removesuffix(":/children")

    def client(self, timeout):
        graph = self

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, headers=None):
                names = _children(graph.files, graph._item(url))
                data = {"value": [{"name": n} for n in names]}
                return SimpleNamespace(json=lambda: data, raise_for_status=lambda: None)

            async def delete(self, url, headers=None):
                path = graph._item(url)
                graph.deletes.append(path)
                graph.files.discard(path)
                return SimpleNamespace(raise_for_status=lambda: None)

        return Client()


def _onedrive(files):
    backend = FakeGraph(files)
    adapter = get_adapter("onedrive", {
        "client_id": "cid", "client_secret": "synthetic-client-secret",
        "tenant_id": "contoso.onmicrosoft.com", "drive_id": "b!synthetic-drive",
    })
    adapter._token = "synthetic-graph-token"
    return adapter, backend, patch.object(onedrive_mod, "_client", backend.client)


class FakeDropbox:
    def __init__(self, files):
        self.files = set(files)
        self.deletes: list[str] = []

    def files_list_folder(self, path):
        names = _children(self.files, path.lstrip("/"))
        return SimpleNamespace(
            entries=[SimpleNamespace(name=n) for n in names], has_more=False, cursor="c",
        )

    def files_delete_v2(self, path):
        self.deletes.append(path.lstrip("/"))
        self.files.discard(path.lstrip("/"))


def _dropbox(files):
    backend = FakeDropbox(files)
    adapter = get_adapter("dropbox", {"access_token": "synthetic-dropbox-token"})
    adapter._get_client = lambda: backend
    return adapter, backend, None


ADAPTERS = {
    "s3": _s3, "webdav": _webdav, "gdrive": _gdrive,
    "onedrive": _onedrive, "dropbox": _dropbox,
}


@pytest.fixture(autouse=True)
def _quiet_journal(monkeypatch):
    monkeypatch.setitem(sys.modules, "dropbox", MagicMock(name="dropbox"))
    audit = MagicMock()
    monkeypatch.setattr(retention.journal, "log_entry", audit)
    return audit


async def _run(name, files, folder=FOLDER, last_n=2):
    adapter, backend, ctx = ADAPTERS[name](files)
    with patch_ssrf_dns("93.184.216.34"):
        if ctx is None:
            summary = await _prune(adapter, folder, last_n)
        else:
            with ctx:
                summary = await _prune(adapter, folder, last_n)
    return summary, backend


# ---------------------------------------------------------------------------
# Every cloud adapter
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(ADAPTERS))
async def test_a_pruned_backup_takes_its_sidecar_and_nothing_else(name, _quiet_journal):
    files, expected_left = _layout()

    summary, backend = await _run(name, files)

    assert summary == {"deleted": 2, "failed": 0, "skipped_reason": None}
    assert backend.files == set(expected_left)
    # The ZIP goes before its sidecar, and the missing day-3 sidecar costs no
    # delete request.
    assert backend.deletes == [
        _in(FOLDER, _name(2)), _in(FOLDER, _name(2) + ".sha256"),
        _in(FOLDER, _name(3)),
    ]
    # One audit row per pruned backup, as before.
    assert _quiet_journal.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(ADAPTERS))
async def test_the_root_folder_prunes_its_sidecars(name):
    files, expected_left = _layout(folder="")

    summary, backend = await _run(name, files, folder="")

    assert summary["deleted"] == 2
    assert backend.files == set(expected_left)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(ADAPTERS))
async def test_kept_backups_keep_their_sidecars(name):
    zips = [_in(FOLDER, _name(d)) for d in range(3)]
    files = zips + [z + ".sha256" for z in zips]

    summary, backend = await _run(name, files, last_n=7)

    assert summary["deleted"] == 0
    assert backend.deletes == []
    assert backend.files == set(files)


# ---------------------------------------------------------------------------
# The retention rules, on a stand-in adapter
# ---------------------------------------------------------------------------

def _stub_adapter(listing, results):
    adapter = SimpleNamespace(
        list_files=AsyncMock(return_value=list(listing)),
        delete=AsyncMock(side_effect=lambda path: results.get(path, True)),
    )
    return adapter


@pytest.mark.asyncio
async def test_a_zip_that_fails_to_delete_keeps_its_sidecar():
    zips = [_in(FOLDER, _name(d)) for d in range(3)]
    listing = [z.split("/")[-1] for z in zips] + [z.split("/")[-1] + ".sha256" for z in zips]
    adapter = _stub_adapter(listing, {zips[2]: False})

    summary = await _prune(adapter)

    assert summary == {"deleted": 0, "failed": 1, "skipped_reason": None}
    assert [c.args[0] for c in adapter.delete.await_args_list] == [zips[2]]


@pytest.mark.asyncio
async def test_a_zip_whose_delete_raises_keeps_its_sidecar():
    zips = [_in(FOLDER, _name(d)) for d in range(3)]
    listing = [z.split("/")[-1] for z in zips] + [z.split("/")[-1] + ".sha256" for z in zips]
    adapter = SimpleNamespace(
        list_files=AsyncMock(return_value=listing),
        delete=AsyncMock(side_effect=RuntimeError("boom")),
    )

    summary = await _prune(adapter)

    assert summary["failed"] == 1
    assert adapter.delete.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [False, RuntimeError("boom")])
async def test_a_sidecar_that_fails_to_delete_is_logged_and_the_backup_still_counts(
    caplog, outcome,
):
    zips = [_in(FOLDER, _name(d)) for d in range(3)]
    listing = [z.split("/")[-1] for z in zips] + [z.split("/")[-1] + ".sha256" for z in zips]
    sidecar = zips[2] + ".sha256"

    async def delete(path):
        if path == sidecar:
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return True

    adapter = SimpleNamespace(list_files=AsyncMock(return_value=listing), delete=delete)

    with caplog.at_level("WARNING"):
        summary = await _prune(adapter)

    assert summary == {"deleted": 1, "failed": 0, "skipped_reason": None}
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert _name(2) + ".sha256" in logged
    assert "Office target" in logged
    assert "boom" not in logged


# ---------------------------------------------------------------------------
# Local retention
# ---------------------------------------------------------------------------

def test_local_prune_deletes_each_pruned_backups_sidecar(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir()
    zips = [_name(d) for d in range(4)]
    for z in zips:
        (backups / z).write_bytes(b"zip")
    for z in zips[:3]:                       # day 3 has no sidecar
        (backups / (z + ".sha256")).write_text("hash  %s\n" % z)
    orphan = backups / (_name(9) + ".sha256")
    orphan.write_text("x")
    (backups / "notes.txt").write_text("x")
    monkeypatch.setattr(retention, "BACKUPS_DIR", backups)

    result = retention.prune_local_backups(
        verified_success=True, last_n=2, max_age_days=3650, now=_NOW,
    )

    assert result == {"deleted": 2, "failed": 0, "skipped_reason": None}
    assert {p.name for p in backups.iterdir()} == {
        zips[0], zips[1], zips[0] + ".sha256", zips[1] + ".sha256",
        orphan.name, "notes.txt",
    }


def test_local_zip_that_fails_to_delete_keeps_its_sidecar(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir()
    zips = [_name(d) for d in range(2)]
    for z in zips:
        (backups / z).write_bytes(b"zip")
        (backups / (z + ".sha256")).write_text("x")
    monkeypatch.setattr(retention, "BACKUPS_DIR", backups)
    real_unlink = type(backups).unlink

    def unlink(self, *args, **kwargs):
        if self.name == zips[1]:
            raise PermissionError("read-only")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(type(backups), "unlink", unlink)

    result = retention.prune_local_backups(
        verified_success=True, last_n=1, max_age_days=3650, now=_NOW,
    )

    assert result["failed"] == 1
    assert (backups / zips[1]).exists()
    assert (backups / (zips[1] + ".sha256")).exists()


def test_local_sidecar_that_fails_to_delete_is_logged(tmp_path, monkeypatch, caplog):
    backups = tmp_path / "backups"
    backups.mkdir()
    zips = [_name(d) for d in range(2)]
    for z in zips:
        (backups / z).write_bytes(b"zip")
        (backups / (z + ".sha256")).write_text("x")
    monkeypatch.setattr(retention, "BACKUPS_DIR", backups)
    real_unlink = type(backups).unlink

    def unlink(self, *args, **kwargs):
        if self.name == zips[1] + ".sha256":
            raise PermissionError("read-only")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(type(backups), "unlink", unlink)

    with caplog.at_level("WARNING"):
        result = retention.prune_local_backups(
            verified_success=True, last_n=1, max_age_days=3650, now=_NOW,
        )

    assert result == {"deleted": 1, "failed": 0, "skipped_reason": None}
    assert not (backups / zips[1]).exists()
    assert any(zips[1] + ".sha256" in r.getMessage() for r in caplog.records)


def test_local_symlinked_sidecar_inside_the_folder_is_not_followed(tmp_path, monkeypatch):
    """A link named like a pruned ZIP's sidecar must not delete the kept backup it points to.

    Bead bx56s: the rule manual delete follows (bead 73rsh). The link itself is
    left alone too, as manual delete leaves it.
    """
    backups = tmp_path / "backups"
    backups.mkdir()
    kept, pruned = _name(0), _name(1)
    (backups / kept).write_bytes(b"kept zip")
    (backups / pruned).write_bytes(b"zip")
    link = backups / (pruned + ".sha256")
    os.symlink(backups / kept, link)
    monkeypatch.setattr(retention, "BACKUPS_DIR", backups)

    result = retention.prune_local_backups(
        verified_success=True, last_n=1, max_age_days=3650, now=_NOW,
    )

    assert result == {"deleted": 1, "failed": 0, "skipped_reason": None}
    assert not (backups / pruned).exists()
    assert (backups / kept).read_bytes() == b"kept zip"
    assert link.is_symlink()


def test_local_symlinked_sidecar_outside_the_folder_is_not_followed(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    kept, pruned = _name(0), _name(1)
    (backups / kept).write_bytes(b"kept zip")
    (backups / pruned).write_bytes(b"zip")
    os.symlink(outside, backups / (pruned + ".sha256"))
    monkeypatch.setattr(retention, "BACKUPS_DIR", backups)

    result = retention.prune_local_backups(
        verified_success=True, last_n=1, max_age_days=3650, now=_NOW,
    )

    assert result == {"deleted": 1, "failed": 0, "skipped_reason": None}
    assert not (backups / pruned).exists()
    assert outside.read_text() == "keep me"

"""OneDrive and Google Drive honour the cloud target's Upload Path (bead v3h1u).

Before: both adapters uploaded by file name only, so the Upload Path the editor
shows for every provider was ignored. OneDrive put every backup in its Folder
Path credential and Google Drive in its Folder ID, whatever the Upload Path.

Now the Upload Path is the folder inside the provider's own root, the same as
S3 (inside the bucket) and WebDAV (inside the URL):

* OneDrive: ``<Folder Path>/<Upload Path>/<file>``. A target with a Folder Path
  and the default ``/`` Upload Path keeps uploading where it always did.
* Google Drive: ``<Folder ID>/<Upload Path>/<file>``, creating the subfolders
  on upload. A target with the default ``/`` Upload Path keeps uploading into
  the Folder ID itself.

Every segment is checked at the API, in the DBAS task and in the adapters.
Harmless forms are normalised (a repeated slash collapses, leading and trailing
slashes go, a ``.`` segment is dropped): the API stores the normal form and
the task uploads to it. Dangerous forms (a ``..`` segment, a backslash, a drive
prefix, a control character) are refused, and fail that target's upload.

Layers: pure validation; API integration (router + Pydantic); DBAS task with
the DB real and the adapter faked; the real OneDrive and Google Drive adapters
with only ``httpx.AsyncClient`` / the Drive service faked.
"""
import re
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote, urlsplit

import pytest

from cloud_storage.remote_path import (
    RemotePathError,
    normalize_upload_path,
    split_remote_path,
    upload_path_needed_normalizing,
)

BAD_PATHS = [
    "..",
    "../x",
    "a/../b",
    "a/..",
    "./..",
    "a\\b",
    "C:/backups",
    "c:",
    "a\x00b",
    "a\nb",
    "a\tb",
    "a\x7fb",
    "a\x85b",
    "x" * 256,
    "a/" * 251,
]


class TestSplitRemotePath:
    @pytest.mark.parametrize("path, segments", [
        (None, []),
        ("", []),
        ("/", []),
        ("///", []),
        ("ecm", ["ecm"]),
        ("/ecm/", ["ecm"]),
        ("/ECM/Daily Backups", ["ECM", "Daily Backups"]),
        ("a/b/c.zip", ["a", "b", "c.zip"]),
        ("x" * 255, ["x" * 255]),
        ("a..b/c.", ["a..b", "c."]),
        ("a//b/", ["a", "b"]),
        ("./a", ["a"]),
        ("a/./b", ["a", "b"]),
        ("/./", []),
    ])
    def test_accepts_plain_relative_paths(self, path, segments):
        assert split_remote_path(path) == segments

    @pytest.mark.parametrize("path, normal, noted", [
        ("/", "/", False),
        (None, "/", False),
        ("/ecm", "ecm", False),
        ("ecm/", "ecm", False),
        ("/x//y/", "x/y", True),
        ("a/./b", "a/b", True),
        ("//", "/", False),
    ])
    def test_normal_form(self, path, normal, noted):
        assert normalize_upload_path(path) == normal
        assert upload_path_needed_normalizing(path) is noted

    @pytest.mark.parametrize("path", BAD_PATHS)
    def test_refuses_paths_that_leave_the_root_or_are_malformed(self, path):
        with pytest.raises(RemotePathError):
            split_remote_path(path)

    def test_refusal_does_not_echo_the_path(self):
        with pytest.raises(RemotePathError) as info:
            split_remote_path("secret-folder/../x")
        assert "secret-folder" not in str(info.value)
        assert "'..'" in str(info.value)


class TestApiRefusesBadUploadPaths:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["../escape", "a/../../b", "C:/x", "a\\b", "a\x01b"])
    @patch("routers.cloud_targets.journal")
    async def test_create_refuses(self, mock_journal, async_client, bad):
        resp = await async_client.post("/api/cloud-targets", json={
            "name": "t", "provider_type": "s3", "upload_path": bad,
            "credentials": {"bucket_name": "b", "access_key_id": "k", "secret_access_key": "s"},
        })
        assert resp.status_code == 422
        assert "upload_path" in resp.text

    @pytest.mark.asyncio
    @patch("routers.cloud_targets.journal")
    async def test_update_refuses_and_keeps_the_stored_path(
        self, mock_journal, async_client, tmp_path,
    ):
        from cloud_storage.crypto import reset_key_cache

        reset_key_cache()
        try:
            with patch("cloud_storage.crypto.KEY_FILE", tmp_path / ".k"), \
                 patch("cloud_storage.crypto.CONFIG_DIR", tmp_path):
                resp = await async_client.post("/api/cloud-targets", json={
                    "name": "t", "provider_type": "gdrive", "upload_path": "/ecm/daily",
                    "credentials": {"service_account_json": "{}", "folder_id": "f1"},
                })
                assert resp.status_code == 201, resp.text
                tid = resp.json()["id"]
                bad = await async_client.patch(
                    f"/api/cloud-targets/{tid}", json={"upload_path": "ecm/../../x"},
                )
                listed = await async_client.get("/api/cloud-targets")
        finally:
            reset_key_cache()
        assert bad.status_code == 422
        assert [t["upload_path"] for t in listed.json()] == ["ecm/daily"]

    @pytest.mark.asyncio
    @patch("routers.cloud_targets.journal")
    async def test_save_stores_the_normal_form(self, mock_journal, async_client, tmp_path):
        from cloud_storage.crypto import reset_key_cache

        reset_key_cache()
        try:
            with patch("cloud_storage.crypto.KEY_FILE", tmp_path / ".k"), \
                 patch("cloud_storage.crypto.CONFIG_DIR", tmp_path):
                created = await async_client.post("/api/cloud-targets", json={
                    "name": "t", "provider_type": "s3", "upload_path": "/x//y/",
                    "credentials": {"bucket_name": "b", "access_key_id": "k", "secret_access_key": "s"},
                })
                assert created.status_code == 201, created.text
                tid = created.json()["id"]
                after_create = (await async_client.get("/api/cloud-targets")).json()
                patched = await async_client.patch(
                    f"/api/cloud-targets/{tid}", json={"upload_path": "a/./b//"},
                )
                after_patch = (await async_client.get("/api/cloud-targets")).json()
        finally:
            reset_key_cache()
        assert [t["upload_path"] for t in after_create] == ["x/y"]
        assert patched.status_code == 200, patched.text
        assert [t["upload_path"] for t in after_patch] == ["a/b"]


class TestDbasRemotePaths:
    def _paths(self, upload_path):
        from tasks.dbas_backup import DbasBackupTask
        artifact = MagicMock(zip_path="/x/ecm-backup-1.zip", sidecar_path="/x/ecm-backup-1.zip.sha256")
        return DbasBackupTask._remote_paths(upload_path, artifact)

    @pytest.mark.parametrize("upload_path, expected", [
        ("/", "ecm-backup-1.zip"),
        ("", "ecm-backup-1.zip"),
        (None, "ecm-backup-1.zip"),
        ("/ecm/", "ecm/ecm-backup-1.zip"),
        ("ECM/Daily", "ECM/Daily/ecm-backup-1.zip"),
        ("a//b/", "a/b/ecm-backup-1.zip"),
        ("./a/./b", "a/b/ecm-backup-1.zip"),
    ])
    def test_joins_the_upload_path(self, upload_path, expected):
        assert self._paths(upload_path) == (expected, expected + ".sha256")

    @pytest.mark.parametrize("bad", ["../x", "a/../..", "a\x00", "C:/x", "a\\b"])
    def test_refuses_a_bad_stored_upload_path(self, bad):
        with pytest.raises(RemotePathError):
            self._paths(bad)

    @staticmethod
    async def _run_one(test_engine, test_session, monkeypatch, tmp_path, upload_path, adapter):
        """Run the DBAS task for one existing S3 row with ``upload_path``."""
        from sqlalchemy.orm import sessionmaker

        import database
        from tests.tasks.test_dbas_backup_upload import _make_target, _run
        from tasks import dbas_backup
        from tasks.dbas_backup import DbasBackupTask

        monkeypatch.setattr(database, "_SessionLocal", sessionmaker(
            autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False,
        ))
        target = _make_target(test_session, name="Office NAS", upload_path=upload_path)
        return await _run(
            dbas_backup, DbasBackupTask, Path(tmp_path) / "backups",
            {"cloud_targets": [{"cloud_target_id": target.id, "cloud_credential_version": 1}]},
            [adapter],
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["../../etc", "ecm/\x07bell"])
    async def test_dangerous_stored_path_fails_the_target_by_name_without_uploading(
        self, test_engine, test_session, monkeypatch, tmp_path, bad,
    ):
        """A row saved before this check is not uploaded anywhere."""
        adapter = MagicMock(upload=AsyncMock())
        result, notify = await self._run_one(
            test_engine, test_session, monkeypatch, tmp_path, bad, adapter,
        )
        assert result.details["upload"]["run_result"] == "failed"
        adapter.upload.assert_not_called()
        messages = " ".join(c.kwargs.get("message", "") for c in notify.await_args_list)
        assert "Office NAS" in messages
        assert "Upload Path" in messages

    @pytest.mark.asyncio
    async def test_harmless_stored_path_uploads_to_its_normal_form(
        self, test_engine, test_session, monkeypatch, tmp_path, caplog,
    ):
        """An existing S3 row ``a//b/`` keeps backing up, to ``a/b``."""
        import logging

        from cloud_storage.types import UploadResult

        adapter = AsyncMock()
        adapter.upload = AsyncMock(return_value=UploadResult(
            success=True, remote_url="s3://b/x", file_size=10, duration_ms=1,
        ))
        with caplog.at_level(logging.INFO, logger="tasks.dbas_backup"):
            result, _notify = await self._run_one(
                test_engine, test_session, monkeypatch, tmp_path, "a//b/", adapter,
            )
        assert result.details["upload"]["run_result"] == "success"
        remotes = [call.args[1] for call in adapter.upload.await_args_list]
        assert remotes == ["a/b/ecm-artifact-abc123.zip", "a/b/ecm-artifact-abc123.zip.sha256"]
        notes = [r for r in caplog.records if "Upload Path" in r.getMessage()]
        assert len(notes) == 1
        assert notes[0].levelno == logging.INFO
        assert "Office NAS" in notes[0].getMessage()
        assert "'a/b'" in notes[0].getMessage()


# ---------------------------------------------------------------------------
# OneDrive
# ---------------------------------------------------------------------------
REQUIRED = {
    "client_id": "<synthetic-client-id>",
    "client_secret": "<synthetic-client-secret>",
    "tenant_id": "contoso.onmicrosoft.com",
    "drive_id": "b!synthetic-drive",  # required since bead hqn9c
}
DRIVE_PATH = "/v1.0/drives/b!synthetic-drive"


class _FakeGraph:
    """Stands in for ``httpx.AsyncClient``; records every request URL."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def __call__(self, *args, **kwargs):
        client = AsyncMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)

        token = MagicMock()
        token.json.return_value = {"access_token": "<synthetic-token>"}
        token.raise_for_status = MagicMock()
        client.post.return_value = token

        def record(method):
            async def call(url, **_kw):
                self.calls.append((method, url))
                resp = MagicMock()
                resp.raise_for_status = MagicMock()
                resp.json.return_value = {"value": [{"name": "ecm-backup-1.zip"}]}
                return resp
            return call

        client.put.side_effect = record("PUT")
        client.get.side_effect = record("GET")
        client.delete.side_effect = record("DELETE")
        return client


def _graph_path(url: str) -> str:
    """The drive item path of a Graph URL, decoded (``root:/<path>:/...``)."""
    path = urlsplit(url).path
    return unquote(path.split("/root:/", 1)[1].rsplit(":/", 1)[0]) if "/root:/" in path else ""


def _onedrive(**creds):
    from cloud_storage import get_adapter
    return get_adapter("onedrive", {**REQUIRED, **creds})


def _artifact(tmp_path):
    path = tmp_path / "ecm-backup-1.zip"
    path.write_bytes(b"PK\x03\x04" + b"x" * 16)
    return path


class TestOneDriveUploadPath:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("folder, remote, expected", [
        # Upload Path inside the Folder Path.
        ("/ECM", "backups/daily/ecm-backup-1.zip", "ECM/backups/daily/ecm-backup-1.zip"),
        # No Folder Path: the Upload Path is from the drive root.
        ("", "backups/ecm-backup-1.zip", "backups/ecm-backup-1.zip"),
        # An old target: Folder Path and the default "/" Upload Path. Unchanged.
        ("/ECM/Backups", "ecm-backup-1.zip", "ECM/Backups/ecm-backup-1.zip"),
    ])
    async def test_upload_goes_to_folder_then_upload_path(self, tmp_path, folder, remote, expected):
        fake = _FakeGraph()
        with patch("cloud_storage.onedrive_adapter.httpx.AsyncClient", fake):
            result = await _onedrive(folder_path=folder).upload(_artifact(tmp_path), remote)
        assert result.success is True, result.error
        assert [(m, _graph_path(u)) for m, u in fake.calls] == [("PUT", expected)]

    @pytest.mark.asyncio
    async def test_segments_are_percent_encoded(self, tmp_path):
        fake = _FakeGraph()
        with patch("cloud_storage.onedrive_adapter.httpx.AsyncClient", fake):
            result = await _onedrive().upload(_artifact(tmp_path), "Q1 #2 50%/ecm-backup-1.zip")
        assert result.success is True, result.error
        parts = urlsplit(fake.calls[0][1])
        assert parts.path == f"{DRIVE_PATH}/root:/Q1%20%232%2050%25/ecm-backup-1.zip:/content"
        # Nothing spilled into a query or a fragment.
        assert parts.fragment == "" and parts.query == ""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("remote", ["../ecm-backup-1.zip", "a/../../x.zip", "a:b/x.zip", "a\x07/x.zip"])
    async def test_bad_remote_path_sends_nothing(self, tmp_path, remote):
        fake = _FakeGraph()
        with patch("cloud_storage.onedrive_adapter.httpx.AsyncClient", fake):
            result = await _onedrive(folder_path="/ECM").upload(_artifact(tmp_path), remote)
        assert result.success is False
        assert fake.calls == []

    @pytest.mark.parametrize("folder", ["../x", "a/../../b", "a\\b", "a:b", "x\x00"])
    def test_bad_folder_path_is_refused_at_construction(self, folder):
        with pytest.raises(ValueError):
            _onedrive(folder_path=folder)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("remote_dir, expected", [
        # What retention passes for the default Upload Path.
        ("/", "ECM"),
        ("", "ECM"),
        ("backups", "ECM/backups"),
    ])
    async def test_list_files_lists_the_upload_path(self, remote_dir, expected):
        fake = _FakeGraph()
        with patch("cloud_storage.onedrive_adapter.httpx.AsyncClient", fake):
            names = await _onedrive(folder_path="/ECM").list_files(remote_dir)
        assert names == ["ecm-backup-1.zip"]
        assert [(m, _graph_path(u)) for m, u in fake.calls] == [("GET", expected)]
        assert urlsplit(fake.calls[0][1]).path.endswith(":/children")

    @pytest.mark.asyncio
    async def test_list_files_at_the_drive_root(self):
        fake = _FakeGraph()
        with patch("cloud_storage.onedrive_adapter.httpx.AsyncClient", fake):
            await _onedrive().list_files("/")
        assert fake.calls == [("GET", f"https://graph.microsoft.com{DRIVE_PATH}/root/children")]

    @pytest.mark.asyncio
    async def test_delete_removes_the_file_under_the_upload_path(self):
        fake = _FakeGraph()
        with patch("cloud_storage.onedrive_adapter.httpx.AsyncClient", fake):
            ok = await _onedrive(folder_path="/ECM").delete("backups/ecm-backup-1.zip")
        assert ok is True
        assert [(m, _graph_path(u + ":/")) for m, u in fake.calls] == [
            ("DELETE", "ECM/backups/ecm-backup-1.zip"),
        ]

    @pytest.mark.asyncio
    async def test_delete_refuses_a_climbing_path(self):
        fake = _FakeGraph()
        with patch("cloud_storage.onedrive_adapter.httpx.AsyncClient", fake):
            ok = await _onedrive(folder_path="/ECM").delete("../ecm-backup-1.zip")
        assert ok is False
        assert fake.calls == []


# ---------------------------------------------------------------------------
# Google Drive
# ---------------------------------------------------------------------------
FOLDER_MIME = "application/vnd.google-apps.folder"


class _Call:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class _FakeDrive:
    """A Drive v3 ``service`` holding an in-memory tree under ``root_id``."""

    def __init__(self, root_id="ROOT", folders=None):
        # id -> (name, parent, mime)
        self.items: dict[str, tuple[str, str, str]] = dict(folders or {})
        self.root_id = root_id
        self.queries: list[str] = []
        self.created: list[dict] = []
        self.deleted: list[str] = []
        self._n = 0

    def files(self):
        return self

    def _match(self, q):
        # Parse the adapter's query: name='..' (optional), '<parent>' in parents,
        # mimeType (optional), trashed=false.
        name = re.search(r"name='((?:[^'\\]|\\.)*)'", q)
        parent = re.search(r"'((?:[^'\\]|\\.)*)' in parents", q).group(1)
        folder_only = f"mimeType='{FOLDER_MIME}'" in q

        def unesc(text):
            return text.replace("\\'", "'").replace("\\\\", "\\")

        out = []
        for fid, (n, p, mime) in self.items.items():
            if p != unesc(parent):
                continue
            if name and n != unesc(name.group(1)):
                continue
            if folder_only and mime != FOLDER_MIME:
                continue
            out.append({"id": fid, "name": n})
        return out

    def list(self, q, fields, pageSize=None, pageToken=None):
        # Every match on one page: no nextPageToken (paging: bead ine6c).
        self.queries.append(q)
        return _Call(lambda: {"files": self._match(q)})

    def create(self, body, fields, media_body=None):
        def run():
            self._n += 1
            fid = f"id{self._n}"
            self.items[fid] = (body["name"], body["parents"][0], body.get("mimeType", "file"))
            self.created.append(body)
            return {"id": fid, "webViewLink": f"https://drive.example/{fid}"}
        return _Call(run)

    def update(self, fileId, media_body):
        return _Call(lambda: {"id": fileId})

    def delete(self, fileId):
        def run():
            self.deleted.append(fileId)
            self.items.pop(fileId, None)
            return {}
        return _Call(run)


@pytest.fixture
def gdrive(monkeypatch):
    """A real GDriveAdapter on a fake Drive service; no Google SDK or network."""
    http = types.ModuleType("googleapiclient.http")
    http.MediaFileUpload = MagicMock(name="MediaFileUpload")
    pkg = types.ModuleType("googleapiclient")
    pkg.http = http
    monkeypatch.setitem(sys.modules, "googleapiclient", pkg)
    monkeypatch.setitem(sys.modules, "googleapiclient.http", http)

    from cloud_storage.gdrive_adapter import GDriveAdapter

    def make(drive):
        adapter = GDriveAdapter({"service_account_json": "{}", "folder_id": drive.root_id})
        monkeypatch.setattr(adapter, "_validate_endpoint", lambda: None)
        monkeypatch.setattr(adapter, "_get_service", lambda: drive)
        return adapter
    return make


class TestGDriveUploadPath:
    @pytest.mark.asyncio
    async def test_default_upload_path_uploads_into_the_folder_id(self, gdrive, tmp_path):
        drive = _FakeDrive()
        result = await gdrive(drive).upload(_artifact(tmp_path), "ecm-backup-1.zip")
        assert result.success is True, result.error
        assert drive.created == [{"name": "ecm-backup-1.zip", "parents": ["ROOT"]}]

    @pytest.mark.asyncio
    async def test_upload_creates_the_upload_path_folders(self, gdrive, tmp_path):
        drive = _FakeDrive()
        result = await gdrive(drive).upload(_artifact(tmp_path), "ECM/daily/ecm-backup-1.zip")
        assert result.success is True, result.error
        assert drive.created == [
            {"name": "ECM", "parents": ["ROOT"], "mimeType": FOLDER_MIME},
            {"name": "daily", "parents": ["id1"], "mimeType": FOLDER_MIME},
            {"name": "ecm-backup-1.zip", "parents": ["id2"]},
        ]

    @pytest.mark.asyncio
    async def test_upload_reuses_existing_folders(self, gdrive, tmp_path):
        drive = _FakeDrive(folders={"F1": ("ECM", "ROOT", FOLDER_MIME)})
        result = await gdrive(drive).upload(_artifact(tmp_path), "ECM/ecm-backup-1.zip")
        assert result.success is True, result.error
        assert drive.created == [{"name": "ecm-backup-1.zip", "parents": ["F1"]}]

    @pytest.mark.asyncio
    async def test_quotes_in_names_are_escaped_in_the_query(self, gdrive, tmp_path):
        drive = _FakeDrive(folders={"F1": ("it's", "ROOT", FOLDER_MIME)})
        result = await gdrive(drive).upload(_artifact(tmp_path), "it's/ecm-backup-1.zip")
        assert result.success is True, result.error
        assert any("name='it\\'s'" in q for q in drive.queries)
        assert drive.created == [{"name": "ecm-backup-1.zip", "parents": ["F1"]}]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("remote", ["../ecm-backup-1.zip", "C:/ecm-backup-1.zip", "a\\b/x.zip"])
    async def test_bad_remote_path_touches_nothing(self, gdrive, tmp_path, remote):
        drive = _FakeDrive()
        result = await gdrive(drive).upload(_artifact(tmp_path), remote)
        assert result.success is False
        assert drive.queries == [] and drive.created == []

    @pytest.mark.asyncio
    async def test_list_files_lists_the_upload_path_without_creating_it(self, gdrive):
        drive = _FakeDrive(folders={
            "F1": ("ECM", "ROOT", FOLDER_MIME),
            "Z1": ("ecm-backup-1.zip", "F1", "file"),
            "Z0": ("ecm-backup-0.zip", "ROOT", "file"),
        })
        adapter = gdrive(drive)
        in_upload_path = await adapter.list_files("ECM")
        assert in_upload_path == ["ecm-backup-1.zip"]
        at_root = await adapter.list_files("/")
        assert at_root == ["ECM", "ecm-backup-0.zip"]
        in_missing = await adapter.list_files("missing/deeper")
        assert in_missing == []
        assert drive.created == []

    @pytest.mark.asyncio
    async def test_delete_removes_only_the_file_under_the_upload_path(self, gdrive):
        drive = _FakeDrive(folders={
            "F1": ("ECM", "ROOT", FOLDER_MIME),
            "Z1": ("ecm-backup-1.zip", "F1", "file"),
            "Z0": ("ecm-backup-1.zip", "ROOT", "file"),
        })
        deleted = await gdrive(drive).delete("ECM/ecm-backup-1.zip")
        assert deleted is True
        assert drive.deleted == ["Z1"]

    @pytest.mark.asyncio
    async def test_delete_in_a_missing_folder_deletes_nothing(self, gdrive):
        drive = _FakeDrive(folders={"Z0": ("ecm-backup-1.zip", "ROOT", "file")})
        deleted = await gdrive(drive).delete("gone/ecm-backup-1.zip")
        assert deleted is True
        assert drive.deleted == [] and drive.created == []

    @pytest.mark.asyncio
    async def test_delete_refuses_a_climbing_path(self, gdrive):
        drive = _FakeDrive(folders={"Z0": ("ecm-backup-1.zip", "ROOT", "file")})
        deleted = await gdrive(drive).delete("../ecm-backup-1.zip")
        assert deleted is False
        assert drive.deleted == [] and drive.queries == []

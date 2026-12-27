"""The OneDrive folder chosen in the editor is the folder uploads go to.

Bead enhancedchannelmanager-hn5pn. ``CloudTargetEditor.tsx`` sends the folder
as ``credentials.folder_path``; ``OneDriveAdapter`` read only
``upload_folder_path``, so the operator's folder was ignored and every upload
landed in the drive root. ``folder_path`` is the canonical key; the adapter
still reads ``upload_folder_path`` for a target saved with it, preferring
``folder_path`` when both are present.

Layer: API integration + real adapter. The PATCH body is the recorded editor
payload in ``tests/fixtures/hn5pn/onedrive_editor_patch_body.json``, which
``CloudTargetEditor.oneDriveFolder.test.tsx`` asserts the editor sends.
Router, Fernet encryption, the persisted row, decryption, factory, the DBAS
remote-path builder and the adapter are real; only ``httpx.AsyncClient`` is
faked. The DBAS task itself is not run here; a scheduled OneDrive backup end
to end is pinned in ``tests/test_td9iy_onedrive_supported.py``.
"""
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cloud_storage import get_adapter

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "fixtures" / "hn5pn" / "onedrive_editor_patch_body.json"
)
RECORDED = json.loads(FIXTURE.read_text())
EDITOR_BODY = RECORDED["patch_body"]
EDITOR_CREDS = EDITOR_BODY["credentials"]

REQUIRED = {
    "client_id": EDITOR_CREDS["client_id"],
    "client_secret": EDITOR_CREDS["client_secret"],
    "tenant_id": EDITOR_CREDS["tenant_id"],
    "drive_id": EDITOR_CREDS["drive_id"],  # required since bead hqn9c
}
DRIVE = f"https://graph.microsoft.com/v1.0/drives/{EDITOR_CREDS['drive_id']}"


class _FakeGraph:
    """Stands in for ``httpx.AsyncClient``; records the upload PUT URLs."""

    def __init__(self):
        self.put_urls: list[str] = []
        self.get_urls: list[str] = []

    def __call__(self, *args, **kwargs):
        client = AsyncMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)

        token = MagicMock()
        token.json.return_value = {"access_token": "<synthetic-graph-token>"}
        token.raise_for_status = MagicMock()
        client.post.return_value = token

        async def put(url, **_kw):
            self.put_urls.append(url)
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json.return_value = {}
            return resp

        async def get(url, **_kw):
            self.get_urls.append(url)
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json.return_value = {"value": []}
            return resp

        client.put.side_effect = put
        client.get.side_effect = get
        return client


async def _upload(creds: dict, upload_path: str, tmp_path: Path) -> str:
    """Upload a backup through the real adapter; return the PUT URL."""
    from tasks.dbas_backup import DbasBackupTask

    artifact = tmp_path / "ecm-backup-hn5pn.zip"
    artifact.write_bytes(b"PK\x03\x04" + b"x" * 64)
    sidecar = tmp_path / "ecm-backup-hn5pn.zip.json"
    sidecar.write_text("{}")
    zip_remote, _ = DbasBackupTask._remote_paths(
        upload_path, MagicMock(zip_path=str(artifact), sidecar_path=str(sidecar))
    )
    fake = _FakeGraph()
    with patch("cloud_storage.onedrive_adapter.httpx.AsyncClient", fake):
        result = await get_adapter("onedrive", creds).upload(artifact, zip_remote)
    assert result.success is True, result.error
    assert len(fake.put_urls) == 1
    return fake.put_urls[0]


class TestEditorPayloadReachesTheAdapter:
    @pytest.mark.asyncio
    @patch("routers.cloud_targets.journal")
    async def test_editor_folder_is_the_upload_folder(
        self, mock_journal, async_client, test_session, tmp_path
    ):
        from cloud_storage.crypto import decrypt_credentials, reset_key_cache
        from export_models import CloudStorageTarget

        reset_key_cache()
        try:
            with patch("cloud_storage.crypto.KEY_FILE", tmp_path / ".test_key"), \
                 patch("cloud_storage.crypto.CONFIG_DIR", tmp_path):
                resp = await async_client.post("/api/cloud-targets", json={
                    "name": RECORDED["target"]["name"],
                    "provider_type": "onedrive",
                    "credentials": dict(REQUIRED),
                    "upload_path": RECORDED["target"]["upload_path"],
                })
                assert resp.status_code == 201, resp.status_code
                target_id = resp.json()["id"]

                # The editor's own PATCH body, unchanged.
                resp = await async_client.patch(
                    f"/api/cloud-targets/{target_id}", json=EDITOR_BODY,
                )
                assert resp.status_code == 200, resp.status_code

                row = test_session.query(CloudStorageTarget).filter(
                    CloudStorageTarget.id == target_id
                ).first()
                creds = decrypt_credentials(row.credentials)
                put_url = await _upload(creds, row.upload_path, tmp_path)
        finally:
            reset_key_cache()

        assert put_url.endswith(
            "/drives/b!abcDEF123-_xyz/root:/ECM/Backups/ecm-backup-hn5pn.zip:/content"
        ), put_url


class TestStoredFolderKeys:
    @pytest.mark.asyncio
    async def test_old_upload_folder_path_key_still_works(self, tmp_path):
        creds = {**REQUIRED, "upload_folder_path": "/Legacy/Folder"}
        put_url = await _upload(creds, "/", tmp_path)
        assert "/root:/Legacy/Folder/ecm-backup-hn5pn.zip:/content" in put_url

    @pytest.mark.asyncio
    async def test_folder_path_wins_when_both_keys_are_stored(self, tmp_path):
        creds = {
            **REQUIRED,
            "folder_path": "/ECM/Backups",
            "upload_folder_path": "/Legacy/Folder",
        }
        put_url = await _upload(creds, "/", tmp_path)
        assert "/root:/ECM/Backups/ecm-backup-hn5pn.zip:/content" in put_url

    @pytest.mark.asyncio
    async def test_blank_folder_path_falls_back_to_the_old_key(self, tmp_path):
        creds = {**REQUIRED, "folder_path": "", "upload_folder_path": "/Legacy/Folder"}
        put_url = await _upload(creds, "/", tmp_path)
        assert "/root:/Legacy/Folder/ecm-backup-hn5pn.zip:/content" in put_url

    @pytest.mark.asyncio
    async def test_no_folder_uploads_to_the_drive_root(self, tmp_path):
        put_url = await _upload(dict(REQUIRED), "/", tmp_path)
        assert put_url == f"{DRIVE}/root:/ecm-backup-hn5pn.zip:/content", put_url

    @pytest.mark.asyncio
    async def test_list_files_uses_the_editor_folder(self):
        fake = _FakeGraph()
        adapter = get_adapter("onedrive", {**REQUIRED, "folder_path": "/ECM/Backups"})
        with patch("cloud_storage.onedrive_adapter.httpx.AsyncClient", fake):
            await adapter.list_files()
        assert fake.get_urls == [f"{DRIVE}/root:/ECM/Backups:/children"]

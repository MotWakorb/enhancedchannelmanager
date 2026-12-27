"""OneDrive is a supported cloud backup provider (bead td9iy).

OneDrive was deferred: ``cloud_storage.SUPPORTED_PROVIDERS`` left it out, so
Test Connection answered "not supported" without building the adapter and a
scheduled backup failed the target without uploading. The adapter's
outbound path was finished first (bead 73dgw: pinned transport, two fixed
Microsoft hosts, https only, no redirects, fixed failure text; bead 3nwcs:
``@odata.nextLink`` paging and the 400 refused-credentials mapping). This
file pins that every operation now runs through the real adapter:

* Test Connection, inline and for a saved target;
* a refused client secret shows the fixed credentials text, never the
  token endpoint's own error text, and no secret or token reaches the log;
* a scheduled DBAS backup uploads the ZIP and its checksum file, then
  retention lists the folder across every page and deletes the pruned
  backups with their checksum files.

Layer: router or task, factory and adapter are real, as are
``SSRFPinnedTransport`` and the address check. Below them, the socket layer
(``httpx.AsyncHTTPTransport``) is :class:`FakeGraph`, an in-memory Microsoft
Graph and token endpoint, and the resolver is scripted. No real Microsoft
account and no network: this proves ECM's code paths, not behaviour against
the real service.
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, quote, unquote

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

import database
from routers.backup import BackupArtifact
from security import stream_outbound
from tests._outbound_pin_harness import (  # noqa: F401 -- fixtures
    install_resolver,
    socket_guard,
)

MS_IP = "20.190.151.68"
GRAPH_HOST = "graph.microsoft.com"
LOGIN_HOST = "login.microsoftonline.com"
TENANT = "contoso.onmicrosoft.com"
DRIVE = "b!synthetic-drive_01"
CLIENT_SECRET = "synthetic-client-secret-td9iy"
TOKEN = "synthetic-graph-token-td9iy"
# What a real token endpoint puts in a refusal. None of it may reach the operator.
REMOTE_ERROR_TEXT = "AADSTS7000215: Invalid client secret provided. Trace ID: td9iy-remote"
CREDENTIALS_TEXT = "OneDrive did not accept the credentials; check them on the cloud target"

CREDENTIALS = {
    "client_id": "f22c11e7-0000-4000-8000-0000000td9iy",
    "client_secret": CLIENT_SECRET,
    "tenant_id": TENANT,
    "drive_id": DRIVE,
    "folder_path": "/ECM",
}


class FakeGraph:
    """An in-memory token endpoint and Graph drive behind the socket layer.

    Requests arrive as the pinned transport sends them: to the checked
    address, with the host name in ``Host:``. ``files`` holds item paths
    relative to the drive root. A folder's children come back ``page_size``
    at a time with an ``@odata.nextLink`` to the next page.
    """

    def __init__(self, page_size: int = 2):
        self.requests: list[httpx.Request] = []
        self.files: dict[str, bytes] = {}
        self.page_size = page_size
        self.refuse_credentials = False

    def _drive_path(self, request) -> str:
        prefix = f"/v1.0/drives/{DRIVE}"
        path = request.url.path
        assert path.startswith(prefix), path
        return path[len(prefix):]

    @staticmethod
    def _item(rest: str, suffix: str = "") -> str:
        item = rest.split("/root:/", 1)[1]
        return unquote(item.removesuffix(suffix))

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.headers["Host"]
        if host == LOGIN_HOST:
            assert request.method == "POST"
            assert request.url.path == f"/{TENANT}/oauth2/v2.0/token"
            if self.refuse_credentials:
                return self._json(request, 400, {
                    "error": "invalid_client", "error_description": REMOTE_ERROR_TEXT,
                })
            return self._json(request, 200, {"access_token": TOKEN, "token_type": "Bearer"})

        assert host == GRAPH_HOST, host
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        rest = self._drive_path(request)
        if request.method == "GET" and rest == "/root":
            return self._json(request, 200, {"name": "Documents", "id": "root-id"})
        if request.method == "PUT" and rest.endswith(":/content"):
            item = self._item(rest, ":/content")
            self.files[item] = request.content
            return self._json(request, 201, {
                "name": item.rsplit("/", 1)[-1],
                "webUrl": "https://contoso-my.sharepoint.com/personal/ecm/" + quote(item),
            })
        if request.method == "GET" and rest.endswith(":/children"):
            folder = self._item(rest, ":/children")
            names = sorted(
                path.rsplit("/", 1)[-1] for path in self.files
                if path.rsplit("/", 1)[0] == folder
            )
            start = int(parse_qs(request.url.query.decode()).get("$skiptoken", ["0"])[0])
            body = {"value": [{"name": n} for n in names[start:start + self.page_size]]}
            if start + self.page_size < len(names):
                body["@odata.nextLink"] = (
                    f"https://{GRAPH_HOST}/v1.0/drives/{DRIVE}/root:/"
                    f"{quote(folder)}:/children?$skiptoken={start + self.page_size}"
                )
            return self._json(request, 200, body)
        if request.method == "DELETE" and "/root:/" in rest:
            item = self._item(rest)
            if self.files.pop(item, None) is None:
                return self._json(request, 404, {"error": {"code": "itemNotFound"}})
            return httpx.Response(204, request=request)
        return self._json(request, 400, {"error": {"code": "unexpectedRequest"}})

    @staticmethod
    def _json(request, status, body) -> httpx.Response:
        return httpx.Response(status, text=json.dumps(body), request=request)


@pytest.fixture
def graph(monkeypatch, socket_guard):
    """Install :class:`FakeGraph` as the socket layer under the pinned transport."""
    fake = FakeGraph()

    class Transport(httpx.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            pass

        async def handle_async_request(self, request):
            await request.aread()
            fake.requests.append(request)
            return fake.handle(request)

        async def aclose(self):
            return None

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Transport)
    monkeypatch.setattr(httpx._client, "AsyncHTTPTransport", Transport)
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    install_resolver(monkeypatch, [MS_IP])
    return fake


def _assert_only_fixed_hosts_over_the_pin(fake: FakeGraph) -> None:
    assert fake.requests, "no request reached the fake Graph"
    for request in fake.requests:
        assert request.url.scheme == "https"
        assert request.url.host == MS_IP
        assert request.headers["Host"] in {GRAPH_HOST, LOGIN_HOST}
        assert request.extensions["sni_hostname"] == request.headers["Host"]


def _assert_no_secret_logged(caplog) -> None:
    for record in caplog.records:
        text = record.getMessage()
        assert CLIENT_SECRET not in text
        assert TOKEN not in text
        assert REMOTE_ERROR_TEXT not in text
        assert "AADSTS" not in text


# --- the provider list -------------------------------------------------------


def test_onedrive_is_a_supported_provider():
    from cloud_storage import SUPPORTED_PROVIDERS

    assert "onedrive" in SUPPORTED_PROVIDERS


# --- Test Connection -----------------------------------------------------------


@pytest.mark.asyncio
async def test_inline_test_connection_reaches_the_drive_through_the_adapter(
    async_client, graph, caplog,
):
    caplog.set_level(logging.DEBUG)

    response = await async_client.post("/api/cloud-targets/test", json={
        "provider_type": "onedrive", "credentials": CREDENTIALS,
    })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body
    assert body["message"] == "Connected to drive 'Documents'"
    assert [(r.method, r.headers["Host"]) for r in graph.requests] == [
        ("POST", LOGIN_HOST), ("GET", GRAPH_HOST),
    ]
    _assert_only_fixed_hosts_over_the_pin(graph)
    _assert_no_secret_logged(caplog)


@pytest.mark.asyncio
async def test_a_refused_secret_shows_the_credentials_text_and_nothing_remote(
    async_client, graph, caplog,
):
    caplog.set_level(logging.DEBUG)
    graph.refuse_credentials = True

    response = await async_client.post("/api/cloud-targets/test", json={
        "provider_type": "onedrive", "credentials": CREDENTIALS,
    })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["message"] == CREDENTIALS_TEXT
    assert "AADSTS" not in response.text
    assert CLIENT_SECRET not in response.text
    assert [r.headers["Host"] for r in graph.requests] == [LOGIN_HOST]
    _assert_no_secret_logged(caplog)


@pytest.mark.asyncio
@patch("routers.cloud_targets.journal")
async def test_a_saved_target_tests_through_the_adapter(
    _journal, async_client, graph, tmp_path,
):
    from cloud_storage.crypto import reset_key_cache

    reset_key_cache()
    try:
        with patch("cloud_storage.crypto.KEY_FILE", tmp_path / ".test_key"), \
             patch("cloud_storage.crypto.CONFIG_DIR", tmp_path):
            created = await async_client.post("/api/cloud-targets", json={
                "name": "Work OneDrive", "provider_type": "onedrive",
                "credentials": CREDENTIALS, "upload_path": "/daily",
            })
            assert created.status_code == 201, created.text
            response = await async_client.post(f"/api/cloud-targets/{created.json()['id']}/test")
    finally:
        reset_key_cache()

    assert response.status_code == 200, response.text
    assert response.json()["success"] is True, response.json()
    assert response.json()["message"] == "Connected to drive 'Documents'"
    _assert_only_fixed_hosts_over_the_pin(graph)


# --- scheduled backup: upload, paged list, retention delete -------------------


def _backup(days_ago: int) -> str:
    return "ecm-backup-2026-12-%02d_120000.zip" % (26 - days_ago)


@pytest.fixture
def _wire_db(test_engine, monkeypatch):
    monkeypatch.setattr(database, "_SessionLocal", sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False,
    ))


@pytest.mark.asyncio
async def test_a_scheduled_backup_uploads_lists_every_page_and_prunes(
    _wire_db, test_session, graph, tmp_path, caplog,
):
    from export_models import CloudStorageTarget
    from tasks import dbas_backup
    from tasks.dbas_backup import DbasBackupTask

    caplog.set_level(logging.DEBUG)
    # Three older backups in the target's folder, two with checksum files,
    # and a file retention must never touch. With the new backup that is
    # eight names: four pages of two.
    folder = "ECM/daily"
    for days_ago in (1, 2, 3):
        graph.files[f"{folder}/{_backup(days_ago)}"] = b"old"
    for days_ago in (2, 3):
        graph.files[f"{folder}/{_backup(days_ago)}.sha256"] = b"old"
    graph.files[f"{folder}/notes.txt"] = b"keep"

    target = CloudStorageTarget(
        name="Work OneDrive", provider_type="onedrive", credentials="enc-blob",
        upload_path="/daily", enabled=True, credential_version=1,
        token_revoked_at=None, insecure=False,
    )
    test_session.add(target)
    test_session.commit()

    async def _fake_build(dest_dir=None, **_kwargs):
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        zip_path = dest_dir / _backup(0)
        zip_path.write_bytes(b"PK\x03\x04td9iy")
        sha = hashlib.sha256(b"PK\x03\x04td9iy").hexdigest()
        sidecar = Path(str(zip_path) + ".sha256")
        sidecar.write_text("%s  %s\n" % (sha, zip_path.name))
        return BackupArtifact(
            zip_path=zip_path, sidecar_path=sidecar,
            schema_version=1, sha256=sha, file_count=1,
        )

    with patch.object(dbas_backup, "BACKUPS_DIR", tmp_path / "backups"), \
         patch.object(dbas_backup, "build_backup_artifact", side_effect=_fake_build), \
         patch.object(dbas_backup, "create_notification_internal",
                      AsyncMock(return_value={"id": 1})), \
         patch("cloud_storage.crypto.decrypt_credentials", return_value=dict(CREDENTIALS)):
        task = DbasBackupTask()
        task.update_config({
            "cloud_targets": [{"cloud_target_id": target.id, "cloud_credential_version": 1}],
            "retention_enabled": True,
            "retention_last_n": 2,
            "retention_max_age_days": 3650,
        })
        result = await task.execute()

    assert result.details["upload"]["run_result"] == "success", result.details
    # Uploaded, then the two oldest backups pruned with their checksum files.
    assert graph.files == {
        f"{folder}/{_backup(0)}": b"PK\x03\x04td9iy",
        f"{folder}/{_backup(0)}.sha256": ("%s  %s\n" % (
            hashlib.sha256(b"PK\x03\x04td9iy").hexdigest(), _backup(0),
        )).encode(),
        f"{folder}/{_backup(1)}": b"old",
        f"{folder}/notes.txt": b"keep",
    }
    listing = [r for r in graph.requests if r.url.path.endswith(":/children")]
    assert [r.url.params.get("$skiptoken") for r in listing] == [None, "2", "4", "6"]
    deletes = sorted(unquote(r.url.path).rsplit("/", 1)[-1]
                     for r in graph.requests if r.method == "DELETE")
    assert deletes == sorted([
        _backup(2), _backup(2) + ".sha256", _backup(3), _backup(3) + ".sha256",
    ])
    # One token for the whole run: the adapter is built once per target.
    assert [r.headers["Host"] for r in graph.requests].count(LOGIN_HOST) == 1
    _assert_only_fixed_hosts_over_the_pin(graph)
    _assert_no_secret_logged(caplog)


def test_harness_rejects_a_request_off_the_drive():
    """The fake refuses what it does not model, so a wrong URL cannot pass silently."""
    fake = FakeGraph()
    request = httpx.Request(
        "GET", f"https://{MS_IP}/v1.0/drives/{DRIVE}/root/unknown",
        headers={"Host": GRAPH_HOST, "Authorization": f"Bearer {TOKEN}"},
    )
    response = fake.handle(request)
    assert response.status_code == 400

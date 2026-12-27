"""Cloud uploads read the backup from one open file, never by path (bead dn77m).

The DBAS backup task uploads the artifact it just built. Each of the five
adapters used to re-open that artifact by path (S3 handed the path to boto3),
so someone with write access to the backups folder could swap the name for a
symlink between targets, or between the build and the upload, and ECM would
upload another file under the backup's name.

Now the task opens the ZIP and its ``.sha256`` once, with ``O_NOFOLLOW`` and
an ``fstat`` that requires a regular file, and every adapter reads from that
open file in bounded chunks:

* :func:`cloud_storage.types.open_upload_file` refuses a symlink, a
  directory and a FIFO;
* every adapter, given the open file, uploads its bytes even after the path
  has been replaced by a symlink to something else;
* OneDrive's one-request upload (up to 250 MB) streams the file instead of
  reading it whole, with a ``Content-Length``;
* WebDAV streams through an async body, which httpx's ``AsyncClient``
  requires (a sync file object raised ``RuntimeError`` before any byte left);
* S3 uses ``upload_fileobj``, never ``upload_file`` with a path;
* the task opens each file once for all targets, and a symlinked artifact is
  uploaded to none of them.

Layer: the adapters, their pinned transports and the address check are real;
the socket layer is an in-memory fake of each provider, built from the
providers' documented request shapes. Real files and links under tmp_path.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from cloud_storage import get_adapter, onedrive_adapter
from cloud_storage import webdav_adapter as webdav_mod
from cloud_storage.types import UploadResult
from security import stream_outbound
from tests._fake_dropbox import FakeDropbox, serving
from tests._outbound_pin_harness import (  # noqa: F401 -- fixtures
    install_resolver,
    socket_guard,
)
from tests._fake_google_drive import fake_drive  # noqa: F401 -- fixture
from tests.tasks.test_dbas_backup_upload import (  # noqa: F401 -- fixtures
    _make_target,
    _reset_metrics,
    _run,
    _wire_db,
)

PUBLIC_IP = "93.184.216.34"
MS_IP = "20.190.151.68"
GRAPH_HOST = "graph.microsoft.com"
UPLOAD_HOST = "contoso-my.sharepoint.com"
DRIVE = "b!synthetic-drive_dn77m"
GRAPH_TOKEN = "synthetic-graph-token-dn77m"
UPLOAD_URL = f"https://{UPLOAD_HOST}/personal/ecm/_api/v2.0/drives/{DRIVE}/items/x/uploadSession?guid=dn77m"

ORIGINAL = bytes(i % 251 for i in range(5000))
OTHER = b"another file the link points to" * 50


def _artifact(tmp_path: Path, data: bytes = ORIGINAL) -> Path:
    path = tmp_path / "ecm-backup-2026-12-27_120000.zip"
    path.write_bytes(data)
    return path


def _swap_for_link(path: Path) -> None:
    """Replace ``path`` with a symlink to a different file in the same folder."""
    other = path.with_name("elsewhere.bin")
    other.write_bytes(OTHER)
    path.unlink()
    os.symlink(other, path)


def _opened_then_swapped(tmp_path: Path, data: bytes = ORIGINAL):
    """Open the artifact the way the task does, then swap its name for a link."""
    from cloud_storage.types import open_upload_file

    path = _artifact(tmp_path, data)
    handle = open_upload_file(path)
    _swap_for_link(path)
    return handle


class _Recorder(httpx.AsyncBaseTransport):
    """A socket layer that keeps each request and the pieces its body came in."""

    def __init__(self, answer):
        self.answer = answer
        self.requests: list[httpx.Request] = []
        self.parts: list[list[bytes]] = []

    async def handle_async_request(self, request):
        parts = [part async for part in request.stream]
        self.requests.append(request)
        self.parts.append(parts)
        response = self.answer(request, b"".join(parts))
        response.request = request
        return response


# ---------------------------------------------------------------------------
# Opening the artifact
# ---------------------------------------------------------------------------

def test_a_regular_file_opens_for_reading(tmp_path):
    from cloud_storage.types import open_upload_file

    with open_upload_file(_artifact(tmp_path)) as handle:
        data = handle.read()
    assert data == ORIGINAL


def test_a_symlink_is_refused_and_its_target_is_not_opened(tmp_path):
    from cloud_storage.types import UploadFileRefusedError, open_upload_file

    path = _artifact(tmp_path)
    _swap_for_link(path)
    with pytest.raises(UploadFileRefusedError) as caught:
        open_upload_file(path)
    assert str(path) not in str(caught.value)


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_anything_but_a_regular_file_is_refused(tmp_path, kind):
    from cloud_storage.types import UploadFileRefusedError, open_upload_file

    path = tmp_path / "ecm-backup-2026-12-27_120000.zip"
    if kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    with pytest.raises(UploadFileRefusedError):
        open_upload_file(path)


# ---------------------------------------------------------------------------
# Every adapter uploads the open file's bytes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_s3_uploads_the_open_file_with_upload_fileobj(tmp_path):
    adapter = get_adapter("s3", {
        "bucket_name": "b", "access_key_id": "AKIAEXAMPLE", "secret_access_key": "S",
    })
    client = MagicMock()
    sent = {}

    def _upload_fileobj(fileobj, bucket, key, **kwargs):
        sent["data"] = fileobj.read()
        sent["key"] = key
        sent["extra"] = kwargs.get("ExtraArgs")

    client.upload_fileobj.side_effect = _upload_fileobj
    handle = _opened_then_swapped(tmp_path)
    with handle, patch.object(adapter, "_get_client", return_value=client):
        result = await adapter.upload(handle, "backups/ecm-backup-2026-12-27_120000.zip")

    assert result.success is True, result.error
    assert client.upload_file.call_count == 0, "S3 handed boto3 a path"
    assert sent["data"] == ORIGINAL
    assert sent["key"] == "backups/ecm-backup-2026-12-27_120000.zip"
    assert sent["extra"] == {"ContentType": "application/zip"}
    assert result.file_size == len(ORIGINAL)


@pytest.mark.asyncio
async def test_s3_reads_the_open_file_in_bounded_chunks(tmp_path):
    """boto3's upload_fileobj reads its own part size; nothing reads the file whole."""
    adapter = get_adapter("s3", {
        "bucket_name": "b", "access_key_id": "AKIAEXAMPLE", "secret_access_key": "S",
    })
    client = MagicMock()
    reads: list[int] = []

    def _upload_fileobj(fileobj, bucket, key, **kwargs):
        while True:
            piece = fileobj.read(1024)
            reads.append(len(piece))
            if not piece:
                break

    client.upload_fileobj.side_effect = _upload_fileobj
    path = _artifact(tmp_path)
    from cloud_storage.types import open_upload_file

    with open_upload_file(path) as handle, patch.object(adapter, "_get_client", return_value=client):
        result = await adapter.upload(handle, "a.zip")
    assert result.success is True, result.error
    assert sum(reads) == len(ORIGINAL)
    assert max(reads) <= 1024


@pytest.mark.asyncio
async def test_webdav_streams_the_open_file_through_a_real_async_client(monkeypatch, tmp_path):
    install_resolver(monkeypatch, [PUBLIC_IP])
    monkeypatch.setattr("cloud_storage.types.STREAM_CHUNK_BYTES", 1024, raising=False)
    recorder = _Recorder(lambda request, body: httpx.Response(201))
    monkeypatch.setattr(
        webdav_mod, "pinned_async_client",
        lambda target, **kwargs: httpx.AsyncClient(transport=recorder, follow_redirects=False),
    )
    adapter = get_adapter("webdav", {
        "base_url": "https://dav.example.com/remote.php/dav/files/ecm",
        "username": "u", "password": "p",
    })
    handle = _opened_then_swapped(tmp_path)
    with handle:
        result = await adapter.upload(handle, "backups/a.zip")

    assert result.success is True, result.error
    # The "backups" folder is created first (bead 45996), then one PUT.
    (mkcol, request), (_mkcol_parts, parts) = recorder.requests, recorder.parts
    assert mkcol.method == "MKCOL"
    assert request.method == "PUT"
    assert b"".join(parts) == ORIGINAL
    assert request.headers["Content-Length"] == str(len(ORIGINAL))
    assert "Transfer-Encoding" not in request.headers
    assert len(parts) >= 5 and max(len(p) for p in parts) <= 1024
    assert result.file_size == len(ORIGINAL)


def _graph_answer(request, body):
    host = request.headers["Host"]
    if host == GRAPH_HOST:
        if request.method == "POST" and request.url.path.endswith(":/createUploadSession"):
            return httpx.Response(200, text=json.dumps({"uploadUrl": UPLOAD_URL}))
        if request.method == "PUT" and request.url.path.endswith(":/content"):
            return httpx.Response(201, text=json.dumps({"webUrl": "https://example.invalid/x"}))
        return httpx.Response(400, text="{}")
    rng = request.headers["Content-Range"]
    span, _, total = rng.split(" ")[1].partition("/")
    end = int(span.partition("-")[2])
    if end + 1 == int(total):
        return httpx.Response(201, text=json.dumps({"webUrl": "https://example.invalid/s"}))
    return httpx.Response(202, text="{}")


@pytest.fixture
def graph(monkeypatch, socket_guard):
    recorder = _Recorder(_graph_answer)

    class Socket(httpx.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            pass

        async def handle_async_request(self, request):
            return await recorder.handle_async_request(request)

        async def aclose(self):
            return None

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Socket)
    monkeypatch.setattr(httpx._client, "AsyncHTTPTransport", Socket)
    monkeypatch.setattr(stream_outbound, "DNS_RETRY_DELAYS", (0.0, 0.0))
    install_resolver(monkeypatch, [MS_IP])
    return recorder


def _onedrive():
    adapter = get_adapter("onedrive", {
        "client_id": "cid", "client_secret": "synthetic-client-secret",
        "tenant_id": "contoso.onmicrosoft.com", "drive_id": DRIVE, "folder_path": "/ECM",
    })
    adapter._token = GRAPH_TOKEN
    return adapter


@pytest.mark.asyncio
async def test_onedrive_simple_upload_streams_the_open_file(monkeypatch, graph, tmp_path):
    """Up to 250 MB is one PUT; its body now comes off the open file in chunks."""
    monkeypatch.setattr("cloud_storage.types.STREAM_CHUNK_BYTES", 1024, raising=False)
    handle = _opened_then_swapped(tmp_path)
    with handle:
        result = await _onedrive().upload(handle, "daily/a.zip")

    assert result.success is True, result.error
    puts = [(r, p) for r, p in zip(graph.requests, graph.parts) if r.method == "PUT"]
    assert len(puts) == 1
    request, parts = puts[0]
    assert request.url.path.endswith(":/content")
    assert b"".join(parts) == ORIGINAL
    assert request.headers["Content-Length"] == str(len(ORIGINAL))
    assert "Transfer-Encoding" not in request.headers
    assert len(parts) >= 5 and max(len(p) for p in parts) <= 1024


@pytest.mark.asyncio
async def test_onedrive_session_upload_reads_the_open_file(monkeypatch, graph, tmp_path):
    chunk = 320 * 1024
    monkeypatch.setattr(onedrive_adapter, "_SIMPLE_UPLOAD_MAX_BYTES", chunk)
    monkeypatch.setattr(onedrive_adapter, "_SESSION_CHUNK_BYTES", chunk)
    data = bytes(i % 241 for i in range(2 * chunk + 77))
    handle = _opened_then_swapped(tmp_path, data)
    with handle:
        result = await _onedrive().upload(handle, "daily/big.zip")

    assert result.success is True, result.error
    ranges = [b"".join(p) for r, p in zip(graph.requests, graph.parts)
              if r.headers["Host"] == UPLOAD_HOST and r.method == "PUT"]
    assert len(ranges) == 3
    assert b"".join(ranges) == data


@pytest.mark.asyncio
async def test_dropbox_uploads_the_open_file(monkeypatch, tmp_path):
    from cloud_storage import dropbox_adapter

    monkeypatch.setattr(dropbox_adapter, "_CHUNK_SIZE", 2048)
    fake = FakeDropbox()
    handle = _opened_then_swapped(tmp_path)
    with handle, serving(fake):
        adapter = get_adapter("dropbox", {"access_token": fake.access_token})
        result = await adapter.upload(handle, "ecm/a.zip")

    assert result.success is True, result.error
    assert fake.files["ecm/a.zip"] == ORIGINAL
    # 5000 bytes in 2048-byte chunks: an upload session, start + append + finish.
    assert [c[0] for c in fake.calls] == ["start", "append", "finish"]
    assert result.file_size == len(ORIGINAL)


@pytest.mark.asyncio
async def test_gdrive_uploads_the_open_file(fake_drive, tmp_path):  # noqa: F811
    drive = fake_drive()
    handle = _opened_then_swapped(tmp_path)
    with handle:
        result = await drive.adapter().upload(handle, "ecm-backup-1.zip")

    assert result.success is True, result.error
    assert list(drive.contents.values()) == [ORIGINAL]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["s3", "webdav", "onedrive", "dropbox", "gdrive"])
async def test_a_path_given_to_upload_is_opened_without_following_a_link(
    monkeypatch, socket_guard, tmp_path, provider,  # noqa: F811
):
    """A caller that still passes a path gets the same open: a link is refused, nothing is sent."""
    creds = {
        "s3": {"bucket_name": "b", "access_key_id": "A", "secret_access_key": "S"},
        "webdav": {"base_url": "https://dav.example.com/x"},
        "onedrive": {"client_id": "c", "client_secret": "s", "tenant_id": "t", "drive_id": DRIVE},
        "dropbox": {"access_token": "synthetic"},
        "gdrive": None,
    }[provider]
    if provider == "gdrive":
        from tests._fake_google_drive import service_account

        creds = {"service_account_json": json.dumps(service_account()), "folder_id": "FID"}
    install_resolver(monkeypatch, [PUBLIC_IP])
    adapter = get_adapter(provider, creds)
    path = _artifact(tmp_path)
    _swap_for_link(path)
    sockets = MagicMock()
    with patch("httpx.AsyncHTTPTransport", sockets), \
         patch.object(webdav_mod, "pinned_async_client", MagicMock()) as webdav_client, \
         patch("boto3.client", MagicMock()) as boto:
        result = await adapter.upload(path, "a.zip")

    assert result.success is False
    assert "symbolic link or not a regular file" in result.error
    assert sockets.return_value.handle_async_request.call_count == 0
    assert webdav_client.call_count == 0
    assert boto.call_count == 0
    assert str(tmp_path) not in result.error


# ---------------------------------------------------------------------------
# The DBAS task opens the artifact once, for every target
# ---------------------------------------------------------------------------

def _bytes_of(source) -> bytes:
    if isinstance(source, (str, os.PathLike)):
        return Path(source).read_bytes()
    return os.pread(source.fileno(), 1 << 20, 0)


@pytest.mark.asyncio
async def test_the_task_uploads_the_bytes_it_opened_to_every_target(
    _wire_db, _reset_metrics, test_session, tmp_path,  # noqa: F811
):
    from tasks import dbas_backup
    from tasks.dbas_backup import DbasBackupTask

    t1 = _make_target(test_session, name="first")
    t2 = _make_target(test_session, name="second")
    seen: list[tuple[str, object, bytes]] = []
    original: dict[str, bytes] = {}

    def _first(source, remote):
        seen.append(("first", source, _bytes_of(source)))
        if remote.endswith(".zip"):
            # Someone with write access to the backups folder swaps the name
            # for a link while the first target uploads.
            zip_path = next((tmp_path / "backups").glob("*.zip"))
            original["zip"] = zip_path.read_bytes()
            _swap_for_link(zip_path)
        return UploadResult(success=True, remote_url="x", file_size=1, duration_ms=1)

    def _second(source, remote):
        seen.append(("second", source, _bytes_of(source)))
        return UploadResult(success=True, remote_url="x", file_size=1, duration_ms=1)

    first, second = AsyncMock(), AsyncMock()
    first.upload = AsyncMock(side_effect=_first)
    second.upload = AsyncMock(side_effect=_second)
    result, _ = await _run(
        dbas_backup, DbasBackupTask, tmp_path / "backups",
        {"cloud_targets": [
            {"cloud_target_id": t1.id, "cloud_credential_version": 1},
            {"cloud_target_id": t2.id, "cloud_credential_version": 1},
        ]},
        [first, second],
    )

    assert result.details["upload"]["run_result"] == "success", result.details
    assert len(seen) == 4
    for _, source, _ in seen:
        assert not isinstance(source, (str, os.PathLike)), "an adapter was given a path"
    zip_sources = [source for _, source, data in seen if data.startswith(b"PK")]
    assert len(zip_sources) == 2
    assert zip_sources[0] is zip_sources[1], "the artifact was opened once per target"
    second_zip = [data for who, _, data in seen if who == "second" and data.startswith(b"PK")]
    assert second_zip == [original["zip"]]
    assert all(source.closed for _, source, _ in seen)


@pytest.mark.asyncio
async def test_a_symlinked_artifact_is_uploaded_to_no_target(
    _wire_db, _reset_metrics, test_session, tmp_path,  # noqa: F811
):
    from tasks import dbas_backup
    from tasks.dbas_backup import DbasBackupTask

    target = _make_target(test_session, name="only")
    adapter = AsyncMock()
    adapter.upload = AsyncMock(
        return_value=UploadResult(success=True, remote_url="x", file_size=1, duration_ms=1),
    )
    real_open = dbas_backup._open_artifact_files

    def _swap_then_open(artifact):
        _swap_for_link(Path(artifact.zip_path))
        return real_open(artifact)

    with patch.object(dbas_backup, "_open_artifact_files", side_effect=_swap_then_open):
        result, _ = await _run(
            dbas_backup, DbasBackupTask, tmp_path / "backups",
            {"cloud_targets": [{"cloud_target_id": target.id, "cloud_credential_version": 1}]},
            [adapter],
        )

    assert adapter.upload.await_count == 0
    assert result.details["upload"]["run_result"] == "failed"
    (outcome,) = result.details["upload"]["results"]
    assert outcome["success"] is False
    assert "symbolic link or not a regular file" in outcome["reason"]
    assert str(tmp_path) not in outcome["reason"]

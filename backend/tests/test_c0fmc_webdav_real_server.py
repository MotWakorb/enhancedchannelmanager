"""The WebDAV adapter against a real WebDAV server (bead c0fmc).

WebDAV backup uploads failed on every run from 0.17.6-0170 until 0.18.2-0289
(bead qbk4t): the adapter handed httpx's ``AsyncClient`` a sync file object,
which raises before a byte is sent. The tests used a fake client, which
accepted it. These tests run a real WebDAV server, wsgidav, in a thread on
127.0.0.1 with Basic auth, and drive the adapter with the real httpx client,
the real pinned transport and the real SSRF check. Nothing in the request
path is faked.

* Over plain HTTP: upload, list, download (compared byte for byte) and
  delete, and a wrong password fails.
* Over HTTPS with a self-signed certificate made here: the default,
  ``verify=True``, refuses it; the per-target ``insecure`` opt-in accepts it;
  and once the certificate is trusted, ``verify=True`` accepts it too, so the
  refusal is about trust and nothing else.
* A missing Upload Path folder (bead 45996): the upload creates each folder
  with MKCOL, tolerates the answers servers give for one that exists, refuses
  a path that is not plain before any request, and reports a refused MKCOL
  with fixed text.
* Through the DBAS backup task: a scheduled run uploads the artifact and its
  checksum file to the server and prunes older backups there with the
  adapter's real list and delete, and a run into a fresh folder creates it.

wsgidav is a test-only dependency (backend/tests/requirements-test.txt).
CI installs it and scripts/verify_test_deps.py fails the job if it is
missing; elsewhere these tests skip.

Layer: the adapter and the task against a real server over real sockets.
The task's builder is faked (real files under tmp_path) and the stored
credentials are given in place of decrypting them.
"""
from __future__ import annotations

import datetime
import hashlib
import ipaddress
import logging
import ssl
import threading
from pathlib import Path
from socketserver import ThreadingMixIn
from unittest.mock import AsyncMock, patch
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import httpx
import pytest

pytest.importorskip(
    "wsgidav", reason="wsgidav is in backend/tests/requirements-test.txt",
)
from wsgidav.wsgidav_app import WsgiDAVApp  # noqa: E402

from cloud_storage.webdav_adapter import WebDAVAdapter  # noqa: E402

USERNAME = "ecm-backup"
PASSWORD = "<synthetic-webdav-password-c0fmc>"
WRONG_PASSWORD = "<synthetic-wrong-password-c0fmc>"
# Bigger than one 1 MiB streamed piece, and not a multiple of it.
PAYLOAD = bytes(i % 251 for i in range(2 * 1024 * 1024 + 4321))


class _ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _BoundedInput:
    """The request body, ending after ``Content-Length`` bytes.

    wsgidav reads the body until it ends; production WSGI servers (cheroot,
    gunicorn) end it at ``Content-Length``, but wsgiref hands over the raw
    socket, which would wait for more.
    """

    def __init__(self, stream, length: int) -> None:
        self._stream = stream
        self._left = length

    def read(self, size: int = -1) -> bytes:
        if self._left <= 0:
            return b""
        want = self._left if size is None or size < 0 else min(size, self._left)
        data = self._stream.read(want)
        self._left -= len(data)
        return data


def _bounded_body(app, hosts: list):
    """Bound each body by ``Content-Length``; refuse a chunked one with 411.

    Some WebDAV servers refuse a chunked PUT, which is why the adapter sends
    a ``Content-Length`` with its streamed body; this server does the same.
    Each request's ``Host`` header is appended to ``hosts``.
    """
    def wrapped(environ, start_response):
        hosts.append(environ.get("HTTP_HOST", ""))
        if "chunked" in environ.get("HTTP_TRANSFER_ENCODING", "").lower():
            start_response("411 Length Required", [("Content-Length", "0")])
            return [b""]
        length = int(environ.get("CONTENT_LENGTH") or 0)
        environ["wsgi.input"] = _BoundedInput(environ["wsgi.input"], length)
        return app(environ, start_response)

    return wrapped


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, *_args) -> None:
        pass


def _self_signed(tmp_path: Path) -> tuple[Path, Path]:
    """A self-signed certificate for 127.0.0.1; returns (cert, key) paths."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ecm-c0fmc-test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(ski, critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "server.pem"
    key_path = tmp_path / "server.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    return cert_path, key_path


def _intercepting(app, intercept, requests: list):
    """Record each request's method and path; let ``intercept`` answer some.

    ``intercept(method, path)`` returns ``None`` to pass the request to the
    real server, or ``(status line, headers)`` to answer it here instead.
    """
    def wrapped(environ, start_response):
        method = environ.get("REQUEST_METHOD", "")
        path = environ.get("PATH_INFO", "")
        requests.append((method, path))
        answer = intercept(method, path) if intercept is not None else None
        if answer is None:
            return app(environ, start_response)
        status, headers, *rest = answer
        body = rest[0] if rest else b""
        start_response(status, list(headers) + [("Content-Length", str(len(body)))])
        return [body]

    return wrapped


class _DavServer:
    """wsgidav serving ``root`` on 127.0.0.1, in a thread, with Basic auth.

    ``readonly`` makes the real server refuse every write (403).
    ``intercept`` answers chosen requests in place of the server (see
    :func:`_intercepting`; an answer may add a body as a third item). Every request's ``(method, path)`` is appended to
    ``requests``, with ``path`` as the server decoded it.
    """

    def __init__(
        self, root: Path, tls: tuple[Path, Path] | None = None, *,
        readonly: bool = False, intercept=None,
    ) -> None:
        self.root = root
        app = WsgiDAVApp({
            "host": "127.0.0.1",
            "port": 0,
            "provider_mapping": {"/": {"root": str(root), "readonly": readonly}},
            "http_authenticator": {
                "domain_controller": None,
                "accept_basic": True,
                "accept_digest": False,
                "default_to_digest": False,
            },
            "simple_dc": {"user_mapping": {"*": {USERNAME: {"password": PASSWORD}}}},
            "dir_browser": {"enable": False},
            "verbose": 0,
            "logging": {"enable": False},
        })
        self.hosts: list[str] = []
        self.requests: list[tuple[str, str]] = []
        self._server = make_server(
            "127.0.0.1", 0,
            _bounded_body(_intercepting(app, intercept, self.requests), self.hosts),
            server_class=_ThreadingWSGIServer, handler_class=_QuietHandler,
        )
        scheme = "http"
        if tls is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(tls[0]), str(tls[1]))
            # The handshake runs on the first read, in the request's thread,
            # so a client that refuses the certificate cannot stall the server.
            self._server.socket = context.wrap_socket(
                self._server.socket, server_side=True, do_handshake_on_connect=False,
            )
            scheme = "https"
        self.base_url = "%s://127.0.0.1:%d" % (scheme, self._server.server_port)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_DavServer":
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=10)

    def adapter(self, **overrides) -> WebDAVAdapter:
        credentials = {
            "base_url": self.base_url, "username": USERNAME, "password": PASSWORD,
        }
        credentials.update(overrides)
        return WebDAVAdapter(credentials)

    def download(self, remote_path: str, verify=True) -> httpx.Response:
        """GET a file back from the server, independently of the adapter."""
        with httpx.Client(auth=(USERNAME, PASSWORD), verify=verify, timeout=30) as client:
            return client.get("%s/%s" % (self.base_url, remote_path))


@pytest.fixture
def dav(tmp_path):
    root = tmp_path / "dav"
    root.mkdir()
    with _DavServer(root) as server:
        yield server


@pytest.fixture
def dav_tls(tmp_path):
    root = tmp_path / "dav"
    root.mkdir()
    cert, key = _self_signed(tmp_path)
    with _DavServer(root, tls=(cert, key)) as server:
        server.cert_path = cert
        yield server


def _artifact(tmp_path: Path, data: bytes = PAYLOAD) -> Path:
    path = tmp_path / "ecm-backup-2026-12-27_120000.zip"
    path.write_bytes(data)
    return path


# ---------------------------------------------------------------------------
# Plain HTTP: the whole adapter surface.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_upload_list_download_and_delete_over_http(dav, tmp_path):
    adapter = dav.adapter()
    # No folder made on the server first: the upload creates "ecm" (bead 45996).
    local = _artifact(tmp_path)

    connected = await adapter.test_connection()
    assert connected.success is True, connected.message

    uploaded = await adapter.upload(local, "ecm/" + local.name)
    assert uploaded.success is True, uploaded.error
    assert uploaded.file_size == len(PAYLOAD)
    assert (dav.root / "ecm" / local.name).read_bytes() == PAYLOAD

    listed = await adapter.list_files("ecm")
    assert local.name in listed

    downloaded = dav.download("ecm/" + local.name)
    assert downloaded.status_code == 200
    assert hashlib.sha256(downloaded.content).digest() == hashlib.sha256(PAYLOAD).digest()

    deleted = await adapter.delete("ecm/" + local.name)
    assert deleted is True
    assert not (dav.root / "ecm" / local.name).exists()
    listed_after = await adapter.list_files("ecm")
    assert local.name not in listed_after


@pytest.mark.asyncio
async def test_the_adapter_connects_to_the_validated_address_and_keeps_the_host_name(
    dav, tmp_path,
):
    """Resolve once in the SSRF check, then connect by that address (bead qo0uj).

    The server is named by a host name only the SSRF check's resolver knows.
    Connecting by the name would need a second lookup, which the suite's DNS
    guard fails, so the upload can only succeed over the validated address.
    The server still sees the name in ``Host``, for virtual hosting.
    """
    from tests.conftest import patch_ssrf_dns

    port = dav.base_url.rsplit(":", 1)[1]
    adapter = dav.adapter(base_url="http://dav.c0fmc.test:%s" % port)
    local = _artifact(tmp_path)

    with patch_ssrf_dns("127.0.0.1"):
        uploaded = await adapter.upload(local, local.name)

    assert uploaded.success is True, uploaded.error
    assert (dav.root / local.name).read_bytes() == PAYLOAD
    assert dav.hosts == ["dav.c0fmc.test:%s" % port]


@pytest.mark.asyncio
async def test_an_empty_file_uploads(dav, tmp_path):
    adapter = dav.adapter()
    local = _artifact(tmp_path, b"")

    uploaded = await adapter.upload(local, local.name)

    assert uploaded.success is True, uploaded.error
    assert (dav.root / local.name).read_bytes() == b""


@pytest.mark.asyncio
async def test_a_wrong_password_uploads_nothing(dav, tmp_path):
    adapter = dav.adapter(password=WRONG_PASSWORD)
    local = _artifact(tmp_path)

    connected = await adapter.test_connection()
    uploaded = await adapter.upload(local, local.name)

    assert connected.success is False
    assert uploaded.success is False
    assert not (dav.root / local.name).exists()
    assert PASSWORD not in uploaded.error
    assert WRONG_PASSWORD not in uploaded.error


# ---------------------------------------------------------------------------
# HTTPS with a self-signed certificate.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_verified_tls_refuses_a_self_signed_certificate(dav_tls, tmp_path, caplog):
    adapter = dav_tls.adapter()
    local = _artifact(tmp_path)

    with caplog.at_level(logging.WARNING, logger="cloud_storage.webdav_adapter"):
        connected = await adapter.test_connection()
        uploaded = await adapter.upload(local, local.name)

    assert connected.success is False
    assert uploaded.success is False
    assert not (dav_tls.root / local.name).exists()
    # Refused for the certificate, not for some other failure.
    failures = [r.getMessage() for r in caplog.records if "[WEBDAV]" in r.getMessage()]
    assert len(failures) == 2, failures
    assert all("CERTIFICATE_VERIFY_FAILED" in message for message in failures), failures


@pytest.mark.asyncio
async def test_the_insecure_opt_in_accepts_a_self_signed_certificate(dav_tls, tmp_path):
    adapter = dav_tls.adapter(insecure=True)
    local = _artifact(tmp_path)

    uploaded = await adapter.upload(local, local.name)
    assert uploaded.success is True, uploaded.error
    downloaded = dav_tls.download(local.name, verify=False)
    assert downloaded.content == PAYLOAD
    listed = await adapter.list_files("")
    assert local.name in listed
    deleted = await adapter.delete(local.name)
    assert deleted is True
    assert not (dav_tls.root / local.name).exists()


@pytest.mark.asyncio
async def test_verified_tls_accepts_the_certificate_once_trusted(
    dav_tls, tmp_path, monkeypatch,
):
    """The refusal above is about trust: trust the certificate and it passes."""
    monkeypatch.setenv("SSL_CERT_FILE", str(dav_tls.cert_path))
    adapter = dav_tls.adapter()
    local = _artifact(tmp_path)

    uploaded = await adapter.upload(local, local.name)

    assert uploaded.success is True, uploaded.error
    assert (dav_tls.root / local.name).read_bytes() == PAYLOAD


# ---------------------------------------------------------------------------
# A missing Upload Path folder is created (bead 45996).
#
# Before 45996 the adapter only sent PUT, and a PUT into a folder the server
# does not have is 409 Conflict (RFC 4918 9.7.1), so every upload into a new
# Upload Path failed. Now each folder of the path is created with MKCOL, from
# the top down, before the PUT.
# ---------------------------------------------------------------------------
FOLDER_REFUSED_PREFIX = "The upload folder could not be created on the WebDAV server"


def _dav_with(tmp_path, **options):
    root = tmp_path / "dav"
    root.mkdir()
    return _DavServer(root, **options)


@pytest.mark.asyncio
async def test_an_upload_creates_nested_missing_folders(dav, tmp_path):
    """Each missing folder is made, top down, through the validated address.

    The server is named by a host name only the SSRF check's resolver knows,
    as in the qo0uj test above, so a MKCOL that looked the name up again
    would fail the suite's DNS guard.
    """
    from tests.conftest import patch_ssrf_dns

    port = dav.base_url.rsplit(":", 1)[1]
    adapter = dav.adapter(base_url="http://dav.c0fmc.test:%s" % port)
    local = _artifact(tmp_path)

    with patch_ssrf_dns("127.0.0.1"):
        uploaded = await adapter.upload(local, "ecm/nightly/box1/" + local.name)

    assert uploaded.success is True, uploaded.error
    assert (dav.root / "ecm" / "nightly" / "box1" / local.name).read_bytes() == PAYLOAD
    methods = [method for method, _path in dav.requests]
    assert methods == ["MKCOL", "MKCOL", "MKCOL", "PUT"], dav.requests
    assert [path.rstrip("/") for _m, path in dav.requests[:3]] == [
        "/ecm", "/ecm/nightly", "/ecm/nightly/box1",
    ]
    assert set(dav.hosts) == {"dav.c0fmc.test:%s" % port}


@pytest.mark.asyncio
async def test_an_upload_into_an_existing_folder_keeps_what_is_there(dav, tmp_path):
    """wsgidav answers MKCOL on an existing folder with 405 (RFC 4918 9.3.1)."""
    folder = dav.root / "ecm" / "nightly"
    folder.mkdir(parents=True)
    (folder / "notes.txt").write_bytes(b"keep")
    adapter = dav.adapter()
    local = _artifact(tmp_path)

    uploaded = await adapter.upload(local, "/ecm/nightly/" + local.name)

    assert uploaded.success is True, uploaded.error
    assert (folder / local.name).read_bytes() == PAYLOAD
    assert (folder / "notes.txt").read_bytes() == b"keep"
    assert [method for method, _path in dav.requests] == ["MKCOL", "MKCOL", "PUT"]


@pytest.mark.asyncio
async def test_an_upload_to_the_root_sends_no_mkcol(dav, tmp_path):
    adapter = dav.adapter()
    local = _artifact(tmp_path)

    uploaded = await adapter.upload(local, local.name)

    assert uploaded.success is True, uploaded.error
    assert dav.requests == [("PUT", "/" + local.name)]


@pytest.mark.asyncio
async def test_folder_names_are_percent_encoded(dav, tmp_path):
    """A space, ``%``, ``#`` and ``?`` reach the server as part of the name."""
    adapter = dav.adapter()
    local = _artifact(tmp_path, b"small")
    folder = "my backups/50% #1?x"

    uploaded = await adapter.upload(local, folder + "/" + local.name)

    assert uploaded.success is True, uploaded.error
    assert (dav.root / "my backups" / "50% #1?x" / local.name).read_bytes() == b"small"


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [
    "../escape/ecm-backup.zip",
    "ecm/../../ecm-backup.zip",
    "ecm\\nightly\\ecm-backup.zip",
])
async def test_a_path_that_is_not_plain_sends_nothing(dav, tmp_path, remote):
    adapter = dav.adapter()
    local = _artifact(tmp_path, b"small")

    uploaded = await adapter.upload(local, remote)

    assert uploaded.success is False
    assert dav.requests == []
    assert remote not in uploaded.error


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    # Some servers redirect a folder URL; the redirect is never followed,
    # and this one points at another host.
    ("301 Moved Permanently", [("Location", "http://elsewhere.c0fmc.test/ecm/")]),
    # Some servers answer 409 for a folder that is already there.
    ("409 Conflict", []),
])
async def test_other_already_exists_answers_are_tolerated(tmp_path, answer):
    def intercept(method, _path):
        return answer if method == "MKCOL" else None

    with _dav_with(tmp_path, intercept=intercept) as dav:
        (dav.root / "ecm").mkdir()
        adapter = dav.adapter()
        local = _artifact(tmp_path, b"small")

        uploaded = await adapter.upload(local, "ecm/" + local.name)

    assert uploaded.success is True, uploaded.error
    assert (dav.root / "ecm" / local.name).read_bytes() == b"small"
    # Every request went to this server; the redirect was not followed.
    assert [method for method, _path in dav.requests] == ["MKCOL", "PUT"]
    assert len(set(dav.hosts)) == 1


@pytest.mark.asyncio
async def test_a_read_only_server_refuses_the_folder_with_fixed_text(tmp_path):
    """The real server refuses MKCOL with 403; no PUT follows."""
    with _dav_with(tmp_path, readonly=True) as dav:
        adapter = dav.adapter()
        local = _artifact(tmp_path, b"small")

        uploaded = await adapter.upload(local, "ecm/nightly/" + local.name)

    assert uploaded.success is False
    assert uploaded.error.startswith(FOLDER_REFUSED_PREFIX), uploaded.error
    assert "permission" in uploaded.error
    assert [method for method, _path in dav.requests] == ["MKCOL"]
    assert not (dav.root / "ecm").exists()
    for leak in ("127.0.0.1", dav.base_url, "ecm", "nightly"):
        assert leak not in uploaded.error


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "clause"), [
    ("507 Insufficient Storage", "no space"),
    ("403 Forbidden", "permission"),
    ("401 Unauthorized", "credentials"),
])
async def test_a_refused_mkcol_names_the_folder_not_the_server_body(tmp_path, status, clause):
    marker = b"SERVER-BODY-MARKER /secret/path"

    def intercept(method, _path):
        return (status, [("Content-Type", "text/plain")], marker) if method == "MKCOL" else None

    with _dav_with(tmp_path, intercept=intercept) as dav:
        adapter = dav.adapter()
        local = _artifact(tmp_path, b"small")

        uploaded = await adapter.upload(local, "ecm/" + local.name)

    assert uploaded.success is False
    assert uploaded.error.startswith(FOLDER_REFUSED_PREFIX), uploaded.error
    assert clause in uploaded.error
    assert "SERVER-BODY-MARKER" not in uploaded.error
    assert "127.0.0.1" not in uploaded.error
    assert [method for method, _path in dav.requests] == ["MKCOL"]


# ---------------------------------------------------------------------------
# Through the DBAS backup task.
# ---------------------------------------------------------------------------
@pytest.fixture
def _wire_db(test_engine, monkeypatch):
    import database
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setattr(database, "_SessionLocal", sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False,
    ))


@pytest.fixture
def _reset_metrics():
    import observability

    observability.reset_for_tests()
    observability.install_metrics()
    yield
    observability.reset_for_tests()


async def _run_scheduled_backup(dav, tmp_path, test_session, upload_path: str):
    """Run the DBAS backup task once, uploading to ``dav`` under ``upload_path``.

    Retention keeps the newest backup, so older ones in the folder are pruned.
    """
    from export_models import CloudStorageTarget
    from routers.backup import BackupArtifact
    from tasks import dbas_backup
    from tasks.dbas_backup import DbasBackupTask

    target = CloudStorageTarget(
        name="nas", provider_type="webdav", credentials="enc-blob",
        upload_path=upload_path, enabled=True, credential_version=1,
        token_revoked_at=None, insecure=False,
    )
    test_session.add(target)
    test_session.commit()

    async def _build(dest_dir=None, **_kwargs):
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        zip_path = dest_dir / "ecm-backup-2026-12-27_120000.zip"
        zip_path.write_bytes(PAYLOAD)
        sha = hashlib.sha256(PAYLOAD).hexdigest()
        sidecar = Path(str(zip_path) + ".sha256")
        sidecar.write_text("%s  %s\n" % (sha, zip_path.name))
        return BackupArtifact(
            zip_path=zip_path, sidecar_path=sidecar,
            schema_version=1, sha256=sha, file_count=1,
        )

    credentials = {"base_url": dav.base_url, "username": USERNAME, "password": PASSWORD}
    with patch.object(dbas_backup, "BACKUPS_DIR", tmp_path / "backups"), \
         patch.object(dbas_backup, "build_backup_artifact", side_effect=_build), \
         patch.object(dbas_backup, "create_notification_internal",
                      AsyncMock(return_value={"id": 1})), \
         patch("cloud_storage.crypto.decrypt_credentials", return_value=credentials):
        task = DbasBackupTask()
        task.update_config({
            "cloud_targets": [{"cloud_target_id": target.id, "cloud_credential_version": 1}],
            "retention_enabled": True,
            "retention_last_n": 1,
            "retention_max_age_days": 3650,
        })
        return await task.execute()


@pytest.mark.asyncio
async def test_a_scheduled_backup_uploads_to_the_server_and_prunes_there(
    dav, tmp_path, test_session, _wire_db, _reset_metrics,
):
    # The folder is made here because it has to hold older backups to prune.
    folder = dav.root / "ecm"
    folder.mkdir()
    old = ["ecm-backup-2020-01-0%d_000000.zip" % day for day in (1, 2)]
    for name in old:
        (folder / name).write_bytes(b"old")
        (folder / (name + ".sha256")).write_bytes(b"old")
    (folder / "notes.txt").write_bytes(b"keep")

    result = await _run_scheduled_backup(dav, tmp_path, test_session, "/ecm")

    assert result.details["upload"]["run_result"] == "success", result.details
    uploaded = folder / "ecm-backup-2026-12-27_120000.zip"
    assert uploaded.read_bytes() == PAYLOAD
    sidecar_text = (folder / (uploaded.name + ".sha256")).read_text()
    assert sidecar_text.split()[0] == hashlib.sha256(PAYLOAD).hexdigest()
    # The two older backups and their checksum files were pruned on the
    # server through the adapter's list and delete; other files stay.
    remaining = sorted(path.name for path in folder.iterdir())
    assert remaining == sorted([uploaded.name, uploaded.name + ".sha256", "notes.txt"])


@pytest.mark.asyncio
async def test_a_scheduled_backup_into_a_fresh_folder_creates_it(
    dav, tmp_path, test_session, _wire_db, _reset_metrics,
):
    """Nothing is made on the server first (bead 45996): the run creates the folder."""
    assert list(dav.root.iterdir()) == []

    result = await _run_scheduled_backup(dav, tmp_path, test_session, "/ecm/nightly")

    assert result.details["upload"]["run_result"] == "success", result.details
    folder = dav.root / "ecm" / "nightly"
    uploaded = folder / "ecm-backup-2026-12-27_120000.zip"
    assert uploaded.read_bytes() == PAYLOAD
    sidecar_text = (folder / (uploaded.name + ".sha256")).read_text()
    assert sidecar_text.split()[0] == hashlib.sha256(PAYLOAD).hexdigest()
    assert sorted(path.name for path in folder.iterdir()) == sorted(
        [uploaded.name, uploaded.name + ".sha256"],
    )

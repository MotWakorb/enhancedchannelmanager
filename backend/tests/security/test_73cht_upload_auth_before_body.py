"""Upload routes authorize before the body is parsed (bead enhancedchannelmanager-73cht).

FastAPI reads and parses a route's body BEFORE it solves the route's
dependencies, whenever the route declares a body parameter (``File``,
``Form``, ``Body``). On a multipart route that means Starlette spools every
file part to ``tempfile.gettempdir()`` before ``RequireAdminIfEnabled`` and its
siblings run. Verified on the pinned FastAPI 0.168.0 (``routing.py`` reads the
form at line 475 and solves dependencies at line 535) and on 0.136.1 (406 and
457). The body is read only ``if body_field``.

The fix: no upload route declares a body parameter, so its dependencies run
first, and the handler reads the form itself after they pass. The restore
routes stream the file part straight into the restore pool instead of the
temp directory, so the upload is written once.

These tests drive a real multipart request through ``main.app`` and count:

* body bytes the server hands the application (``_Body.bytes_served``),
* Starlette spool files created (``spool_files``), and
* files left in the temp directory and the restore pool.
"""

import asyncio
import errno
import io
import json
import os
import tempfile
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import params

import main
import request_body_limit
from auth.tokens import create_access_token
from models import User
from route_resolution import iter_api_routes

BOUNDARY = "73chtboundary"
CHUNK = 64 * 1024


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------
def _part(name, payload: bytes, *, filename=None, content_type="application/octet-stream"):
    disposition = 'form-data; name="%s"' % name
    if filename is not None:
        disposition += '; filename="%s"' % filename
    head = "--%s\r\nContent-Disposition: %s\r\n" % (BOUNDARY, disposition)
    if filename is not None:
        head += "Content-Type: %s\r\n" % content_type
    return head.encode() + b"\r\n" + payload + b"\r\n"


def _multipart(*parts: bytes) -> bytes:
    return b"".join(parts) + ("--%s--\r\n" % BOUNDARY).encode()


def _file_head(name="file", filename="backup.zip") -> bytes:
    """The start of a multipart body: one file part's headers, no data yet."""
    return _part(name, b"", filename=filename)[: -len(b"\r\n")]


class _Body:
    """An ASGI ``receive`` that serves body chunks and counts what it served."""

    def __init__(self, parts=None, *, head: bytes = b"", chunk: int = CHUNK):
        self._parts = parts
        self._head = head
        self._chunk = chunk
        self._index = 0
        self.bytes_served = 0
        self.calls = 0
        self.done = asyncio.Event()

    async def receive(self):
        self.calls += 1
        if self._parts is None:
            piece = self._head if self._index == 0 and self._head else b"x" * self._chunk
            more = True
        elif self._index < len(self._parts):
            piece = self._parts[self._index]
            more = self._index < len(self._parts) - 1
        else:
            await self.done.wait()
            return {"type": "http.disconnect"}
        self._index += 1
        self.bytes_served += len(piece)
        return {"type": "http.request", "body": piece, "more_body": more}


def _finite(body: bytes, chunk: int = CHUNK) -> _Body:
    return _Body([body[i:i + chunk] for i in range(0, len(body), chunk)] or [b""])


def _endless(head: bytes = b"", chunk: int = CHUNK) -> _Body:
    return _Body(None, head=head, chunk=chunk)


async def _post(path, receiver: _Body, *, token=None, content_length=None, query=b"",
                content_type="multipart/form-data; boundary=" + BOUNDARY):
    headers = [(b"host", b"test"), (b"content-type", content_type.encode())]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    if token:
        headers.append((b"authorization", ("Bearer %s" % token).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query,
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
    }
    sent = []

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            receiver.done.set()

    await asyncio.wait_for(main.app(scope, receiver.receive, send), timeout=60)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], body


def _seed_user(session, username, *, is_admin) -> User:
    user = User(
        username=username,
        email="%s@example.com" % username,
        is_admin=is_admin,
        is_active=True,
        auth_provider="local",
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def _posture(require_auth=True, setup_complete=True):
    stub = MagicMock()
    stub.require_auth = require_auth
    stub.setup_complete = setup_complete
    return stub


@pytest.fixture
def posture(monkeypatch):
    """Set the auth posture everywhere it is read; enforcing by default."""

    def apply(require_auth=True, setup_complete=True):
        stub = _posture(require_auth, setup_complete)
        monkeypatch.setattr(main, "get_auth_settings", lambda: stub)
        monkeypatch.setattr("auth.dependencies.get_auth_settings", lambda: stub)
        return stub

    apply()
    return apply


class _Spooled(list):
    """A list of spool files that also carries the temp directory."""

    dir = None


@pytest.fixture
def spool_files(monkeypatch, tmp_path):
    """Every Starlette spool file created, with the temp dir pointed at tmp_path.

    ``SpooledTemporaryFile`` rolls over to an anonymous file (``O_TMPFILE`` on
    Linux), so listing the directory alone would see nothing. The recorder
    counts the files and the bytes written to them as well.
    """
    import starlette.formparsers as formparsers

    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spool_dir))
    created = _Spooled()
    original = formparsers.SpooledTemporaryFile

    class Recording(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.bytes_written = 0
            created.append(self)

        def write(self, data):
            self.bytes_written += len(data)
            return super().write(data)

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", Recording)
    created.dir = spool_dir
    return created


@pytest.fixture
def restore_pool(tmp_path, monkeypatch):
    import routers.backup as backup

    pool = tmp_path / "restore_uploads"
    monkeypatch.setattr(backup, "_DBAS_RESTORE_TMP_DIR", pool)
    return pool


def _pool_files(pool):
    return sorted(p.name for p in pool.iterdir()) if pool.exists() else []


# Every route that takes a file upload, with the field its file arrives in.
# ``admin`` routes carry a route-level admin dependency; ``authenticated``
# routes rely on the global auth middleware alone.
UPLOAD_ROUTES = {
    "/api/backup/restore": "file",
    "/api/backup/restore-initial": "file",
    "/api/backup/restore-dbas": "file",
    "/api/backup/validate": "file",
    "/api/backup/restore-yaml": "file",
    "/api/channels/logos/upload": "file",
    "/api/channels/import-csv": "file",
    "/api/m3u/upload": "file",
    "/api/tls/upload-cert": "cert_file",
    "/api/channel-pipeline/rules/analyze/from-bundle": "file",
    "/api/auto-creation/rules/analyze/from-bundle": "file",
}

ADMIN_GATED_UPLOADS = [
    "/api/backup/restore",
    "/api/backup/restore-dbas",
    "/api/backup/validate",
    "/api/backup/restore-yaml",
    "/api/channels/logos/upload",
    "/api/channels/import-csv",
    "/api/m3u/upload",
    "/api/tls/upload-cert",
    # Bead w6nrx: admin-only since 0.18.2-0277.
    "/api/channel-pipeline/rules/analyze/from-bundle",
    "/api/auto-creation/rules/analyze/from-bundle",
]


# ---------------------------------------------------------------------------
# Structure: no upload route lets FastAPI parse its body before its dependencies
# ---------------------------------------------------------------------------
class TestNoRouteParsesAFileBodyBeforeItsDependencies:
    def test_no_route_declares_a_form_or_file_body(self):
        """A ``File``/``Form`` parameter makes FastAPI spool the body first."""
        offenders = []
        for route in iter_api_routes(main.app.routes):
            if route.body_field is None:
                continue
            if isinstance(route.body_field.field_info, (params.Form, params.File)):
                offenders.append("%s %s" % (sorted(route.methods), route.path))
        assert offenders == []

    def test_every_upload_route_is_registered_and_has_a_body_limit(self):
        paths = {r.path for r in iter_api_routes(main.app.routes)}
        for path in UPLOAD_ROUTES:
            assert path in paths, path
            assert path in request_body_limit.ROUTE_BODY_LIMITS, path

    def test_upload_routes_still_document_their_multipart_body(self):
        spec = main.app.openapi()
        for path, field in UPLOAD_ROUTES.items():
            if path.startswith("/api/auto-creation/"):
                continue  # the deprecated alias is mounted include_in_schema=False
            body = spec["paths"][path]["post"]["requestBody"]
            schema = body["content"]["multipart/form-data"]["schema"]
            assert field in schema["properties"], path
            assert schema["properties"][field]["format"] == "binary", path


# ---------------------------------------------------------------------------
# A non-admin is refused before a single body byte is read
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
class TestNonAdminRefusedBeforeSpool:
    @pytest.mark.parametrize("path", ADMIN_GATED_UPLOADS)
    async def test_non_admin_endless_upload_is_refused_unread(
        self, path, async_client, test_session, posture, spool_files, restore_pool
    ):
        user = _seed_user(test_session, "viewer", is_admin=False)
        token = create_access_token(user.id, user.username)
        receiver = _endless(head=_file_head(UPLOAD_ROUTES[path]))

        status, _ = await _post(path, receiver, token=token)

        assert status == 403
        assert receiver.bytes_served == 0
        assert spool_files == []
        assert list(spool_files.dir.iterdir()) == []
        assert _pool_files(restore_pool) == []

    async def test_non_admin_declared_two_gib_restore_is_refused_unread(
        self, async_client, test_session, posture, spool_files, restore_pool
    ):
        user = _seed_user(test_session, "viewer", is_admin=False)
        token = create_access_token(user.id, user.username)
        receiver = _endless(head=_file_head())

        status, _ = await _post(
            "/api/backup/restore", receiver, token=token, content_length=2 * 1024 ** 3,
        )

        assert status == 403
        assert receiver.calls == 0
        assert spool_files == []

    async def test_anonymous_tls_upload_on_owned_auth_disabled_instance_is_refused_unread(
        self, async_client, test_session, posture, spool_files
    ):
        """``enforce_when_auth_disabled``: the gate the middleware cannot apply."""
        posture(require_auth=False, setup_complete=True)
        _seed_user(test_session, "owner", is_admin=True)
        receiver = _endless(head=_file_head("cert_file", "cert.pem"))

        status, _ = await _post("/api/tls/upload-cert", receiver)

        # No credential at all: get_current_user's 401, before the body.
        assert status == 401
        assert receiver.bytes_served == 0
        assert spool_files == []


# ---------------------------------------------------------------------------
# restore-initial: its gate refuses before spooling
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
class TestRestoreInitialGateBeforeSpool:
    async def test_owned_instance_refuses_anonymous_restore_initial_unread(
        self, async_client, test_session, posture, spool_files, restore_pool
    ):
        # setup_complete False: the global middleware is inactive, so only the
        # handler's own gate stands between the caller and the spool.
        posture(require_auth=True, setup_complete=False)
        _seed_user(test_session, "owner", is_admin=True)
        unconfigured = MagicMock()
        unconfigured.is_configured.return_value = False
        receiver = _endless(head=_file_head())

        with patch("routers.backup.get_settings", return_value=unconfigured):
            status, body = await _post("/api/backup/restore-initial", receiver)

        assert status == 403
        assert b"already has an operator account" in body
        assert receiver.bytes_served == 0
        assert spool_files == []
        assert _pool_files(restore_pool) == []

    async def test_non_admin_token_restore_initial_refused_unread(
        self, async_client, test_session, posture, spool_files, restore_pool
    ):
        posture(require_auth=True, setup_complete=False)
        user = _seed_user(test_session, "viewer", is_admin=False)
        token = create_access_token(user.id, user.username)
        unconfigured = MagicMock()
        unconfigured.is_configured.return_value = False
        receiver = _endless(head=_file_head())

        with patch("routers.backup.get_settings", return_value=unconfigured):
            status, _ = await _post("/api/backup/restore-initial", receiver, token=token)

        assert status == 403
        assert receiver.bytes_served == 0
        assert spool_files == []

    async def test_configured_instance_refuses_restore_initial_unread(
        self, async_client, posture, spool_files, restore_pool
    ):
        posture(require_auth=False, setup_complete=False)
        configured = MagicMock()
        configured.is_configured.return_value = True
        receiver = _endless(head=_file_head())

        with patch("routers.backup.get_settings", return_value=configured):
            status, _ = await _post("/api/backup/restore-initial", receiver)

        assert status == 403
        assert receiver.bytes_served == 0
        assert spool_files == []


# ---------------------------------------------------------------------------
# Size: declared and streamed bodies over the cap
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
class TestOversizeBodies:
    async def test_admin_declared_length_over_restore_cap_is_413_unread(
        self, async_client, test_session, posture, spool_files, restore_pool
    ):
        import routers.backup as backup

        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        cap = backup._RESTORE_MAX_UPLOAD_BYTES + request_body_limit.MULTIPART_ENVELOPE_BYTES
        assert backup._RESTORE_MAX_UPLOAD_BYTES == 2 * 1024 ** 3
        receiver = _endless(head=_file_head())

        status, body = await _post(
            "/api/backup/restore", receiver, token=token, content_length=cap + 1,
        )

        assert status == 413
        assert b"too large" in body.lower()
        assert receiver.calls == 0
        assert spool_files == []
        assert _pool_files(restore_pool) == []

    @pytest.mark.parametrize(
        "path", ["/api/backup/restore", "/api/backup/restore-dbas"]
    )
    async def test_admin_chunked_restore_over_cap_is_aborted_without_partial(
        self, path, async_client, test_session, posture, spool_files, restore_pool,
        monkeypatch,
    ):
        import routers.backup as backup

        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        cap = 512 * 1024
        monkeypatch.setattr(backup, "_RESTORE_MAX_UPLOAD_BYTES", cap)
        # The route limit sits far above the handler cap, so the 413 below can
        # only be the handler's own (its detail says so), not the ASGI limit's.
        limit = 8 * cap
        monkeypatch.setitem(request_body_limit.ROUTE_BODY_LIMITS, path, limit)
        receiver = _endless(head=_file_head())

        status, body = await _post(path, receiver, token=token)

        assert status == 413
        assert json.loads(body)["detail"] == "Uploaded artifact is too large"
        assert receiver.bytes_served <= cap + 2 * CHUNK
        # Streamed into the restore pool, never through the temp directory,
        # and the partial copy is gone.
        assert spool_files == []
        assert _pool_files(restore_pool) == []

    async def test_admin_chunked_restore_over_route_limit_leaves_no_partial(
        self, async_client, test_session, posture, spool_files, restore_pool,
        monkeypatch,
    ):
        """The ASGI limit, not the handler cap, cuts this one off."""
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        limit = 256 * 1024
        monkeypatch.setitem(request_body_limit.ROUTE_BODY_LIMITS, "/api/backup/restore", limit)
        receiver = _endless(head=_file_head())

        status, _ = await _post("/api/backup/restore", receiver, token=token)

        assert status == 413
        assert receiver.bytes_served <= limit + CHUNK
        assert spool_files == []
        assert _pool_files(restore_pool) == []

    async def test_admin_chunked_form_upload_over_limit_closes_its_spool(
        self, async_client, test_session, posture, spool_files, monkeypatch,
    ):
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        limit = 2 * 1024 * 1024  # past Starlette's 1 MiB in-memory threshold
        monkeypatch.setitem(request_body_limit.ROUTE_BODY_LIMITS, "/api/backup/validate", limit)
        receiver = _endless(head=_file_head(filename="export.yaml"))

        status, _ = await _post("/api/backup/validate", receiver, token=token)

        assert status == 413
        assert receiver.bytes_served <= limit + CHUNK
        assert spool_files, "the form path still spools; the test must see it"
        assert all(f.closed for f in spool_files)


# ---------------------------------------------------------------------------
# Free space is checked against Content-Length before a byte is read
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
class TestFreeSpaceBeforeRead:
    async def test_restore_without_room_for_declared_length_is_507_unread(
        self, async_client, test_session, posture, spool_files, restore_pool,
    ):
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        declared = 900 * 1024 * 1024
        receiver = _endless(head=_file_head())

        with patch("routers.backup.volume_free_bytes", return_value=declared // 2):
            status, body = await _post(
                "/api/backup/restore", receiver, token=token, content_length=declared,
            )

        assert status == 507
        assert b"Insufficient free disk" in body
        assert receiver.calls == 0
        assert _pool_files(restore_pool) == []

    async def test_form_upload_without_temp_room_is_507_unread(
        self, async_client, test_session, posture, spool_files,
    ):
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        declared = 100 * 1024 * 1024
        receiver = _endless(head=_file_head(filename="export.yaml"))
        checked = []

        def tiny(path):
            checked.append(path)
            return 1024

        with patch("routers.backup.volume_free_bytes", side_effect=tiny):
            status, body = await _post(
                "/api/backup/validate", receiver, token=token, content_length=declared,
            )

        assert status == 507
        assert b"Insufficient free disk" in body
        assert receiver.calls == 0
        assert spool_files == []
        assert checked == [str(spool_files.dir)]

    async def test_small_form_upload_skips_the_temp_check(
        self, async_client, test_session, posture, spool_files,
    ):
        """Under Starlette's in-memory threshold nothing reaches the temp volume."""
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        body = _multipart(_part("file", b"ecm_export: {version: '0.18.2'}\n",
                                filename="export.yaml"))

        with patch("routers.backup.volume_free_bytes", return_value=0):
            status, _ = await _post(
                "/api/backup/validate", _finite(body), token=token, content_length=len(body),
            )

        assert status == 200


# ---------------------------------------------------------------------------
# An admin upload under the cap still works end to end
# ---------------------------------------------------------------------------
def _restore_patches(tmp_path):
    return [
        patch("routers.backup.CONFIG_DIR", tmp_path),
        patch("routers.backup.CONFIG_FILE", tmp_path / "settings.json"),
        patch("routers.backup.JOURNAL_DB_FILE", tmp_path / "journal.db"),
        patch("routers.backup.close_db"),
        patch("routers.backup.init_db"),
        patch("routers.backup.clear_settings_cache"),
        patch("routers.backup.reset_client"),
    ]


@pytest.mark.asyncio
class TestAdminUploadsStillWork:
    async def test_admin_restore_end_to_end_writes_once_and_cleans_up(
        self, async_client, test_session, posture, spool_files, restore_pool, tmp_path,
    ):
        from tests.routers.test_backup import _make_backup_zip

        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        patches = _restore_patches(tmp_path)
        for p in patches:
            p.start()
        try:
            response = await async_client.post(
                "/api/backup/restore",
                files={"file": ("backup.zip", _make_backup_zip(), "application/zip")},
                headers={"Authorization": "Bearer %s" % token},
            )
        finally:
            for p in reversed(patches):
                p.stop()

        assert response.status_code == 200, response.text
        assert "settings.json" in response.json()["restored_files"]
        # One copy, in the restore pool, and it is gone afterwards.
        assert spool_files == []
        assert _pool_files(restore_pool) == []

    async def test_admin_restore_dbas_forwards_passphrase_and_query(
        self, async_client, test_session, posture, spool_files, restore_pool,
    ):
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        engine = MagicMock()
        staged = {}

        async def run_task(task_id, parameters, run_id):
            # Read while the run owns the copy: it is removed once the run is
            # done (bead uzoii).
            with open(parameters["artifact_path"], "rb") as fh:
                staged["bytes"] = fh.read()

        engine.run_task = AsyncMock(side_effect=run_task)
        payload = b"PK\x03\x04" + b"z" * (3 * 1024 * 1024)

        with patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post(
                "/api/backup/restore-dbas?confirm_apply=true&channel_reattach_mode=overwrite",
                files={"file": ("artifact.zip", payload, "application/zip")},
                data={"passphrase": "correct horse"},
                headers={"Authorization": "Bearer %s" % token},
            )
            await asyncio.sleep(0)

        assert response.status_code == 200, response.text
        assert response.json()["is_dry_run"] is False
        assert response.json()["channel_reattach_mode"] == "overwrite"
        parameters = engine.run_task.call_args.kwargs["parameters"]
        assert parameters["passphrase"] == "correct horse"
        artifact = parameters["artifact_path"]
        assert artifact.startswith(str(restore_pool))
        assert staged["bytes"] == payload
        assert spool_files == []

    async def test_admin_restore_missing_file_part_is_422(
        self, async_client, test_session, posture, restore_pool,
    ):
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        response = await async_client.post(
            "/api/backup/restore",
            files={"other": ("x.zip", b"PK", "application/zip")},
            headers={"Authorization": "Bearer %s" % token},
        )
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "file"]
        assert _pool_files(restore_pool) == []

    async def test_admin_restore_yaml_reads_sections_field(
        self, async_client, test_session, posture,
    ):
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        response = await async_client.post(
            "/api/backup/restore-yaml",
            files={"file": ("export.yaml", b"ecm_export: {version: '0.18.2'}\n",
                            "application/x-yaml")},
            data={"sections": '["not-a-section"]'},
            headers={"Authorization": "Bearer %s" % token},
        )
        # The handler read the field and judged it: past auth and the parse.
        assert response.status_code == 400
        assert "not-a-section" in response.text

    async def test_admin_validate_spools_after_auth_and_closes(
        self, async_client, test_session, posture, spool_files,
    ):
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        response = await async_client.post(
            "/api/backup/validate",
            files={"file": ("export.yaml", b"ecm_export: {version: '0.18.2'}\n",
                            "application/x-yaml")},
            headers={"Authorization": "Bearer %s" % token},
        )
        assert response.status_code == 200, response.text
        assert response.json()["valid"] is True
        assert all(f.closed for f in spool_files)


@pytest.mark.asyncio
class TestRestoreStreamParser:
    """The restore routes parse multipart themselves; malformed bodies leave nothing."""

    async def _admin_token(self, session):
        admin = _seed_user(session, "admin", is_admin=True)
        return create_access_token(admin.id, admin.username)

    async def test_body_without_closing_boundary_is_400_and_leaves_no_file(
        self, async_client, test_session, posture, restore_pool,
    ):
        token = await self._admin_token(test_session)
        truncated = _file_head() + b"PK\x03\x04" + b"y" * 200_000
        status, body = await _post("/api/backup/restore", _finite(truncated), token=token)
        assert status == 400
        assert b"error parsing the body" in body
        assert _pool_files(restore_pool) == []

    async def test_two_file_parts_are_400_and_leave_no_file(
        self, async_client, test_session, posture, restore_pool,
    ):
        token = await self._admin_token(test_session)
        two = _multipart(
            _part("file", b"PK\x03\x04 one", filename="a.zip"),
            _part("file", b"PK\x03\x04 two", filename="b.zip"),
        )
        status, _ = await _post("/api/backup/restore", _finite(two), token=token)
        assert status == 400
        assert _pool_files(restore_pool) == []

    async def test_empty_file_part_is_400(self, async_client, test_session, posture, restore_pool):
        token = await self._admin_token(test_session)
        empty = _multipart(_part("file", b"", filename="a.zip"))
        status, body = await _post("/api/backup/restore", _finite(empty), token=token)
        assert status == 400
        assert b"empty" in body
        assert _pool_files(restore_pool) == []

    async def test_not_multipart_is_422_and_writes_nothing(
        self, async_client, test_session, posture, restore_pool,
    ):
        token = await self._admin_token(test_session)
        status, _ = await _post(
            "/api/backup/restore", _finite(b'{"file": "x"}'), token=token,
            content_type="application/json",
        )
        assert status == 422
        assert _pool_files(restore_pool) == []

    async def test_oversize_passphrase_field_is_413_and_leaves_no_file(
        self, async_client, test_session, posture, restore_pool, monkeypatch,
    ):
        import routers.backup as backup

        token = await self._admin_token(test_session)
        monkeypatch.setattr(backup, "_RESTORE_PASSPHRASE_MAX_BYTES", 16)
        body = _multipart(
            _part("file", b"PK\x03\x04 artifact", filename="a.zip"),
            _part("passphrase", b"p" * 64),
        )
        status, _ = await _post("/api/backup/restore-dbas", _finite(body), token=token)
        assert status == 413
        assert _pool_files(restore_pool) == []


def _full_on_close(pool, monkeypatch):
    """Make the restore-pool copy's final flush fail with ENOSPC.

    Writes are buffered, so the last bytes of an upload reach the disk only
    when the copy is closed. The fake keeps every byte in its buffer and
    raises from ``close()``, leaving a partial file behind for the code under
    test to remove. Any other descriptor gets the real ``os.fdopen``.
    """
    import routers.backup as backup

    real_fdopen = os.fdopen
    wrapped = []

    class _FullOnClose:
        def __init__(self, fh):
            self.fh = fh
            self.closed = False

        def write(self, data):
            return len(data)  # buffered, never flushed

        def close(self):
            if self.closed:
                return
            self.closed = True
            self.fh.write(b"partial")
            self.fh.close()
            raise OSError(errno.ENOSPC, "No space left on device")

    def fdopen(descriptor, *args, **kwargs):
        handle = real_fdopen(descriptor, *args, **kwargs)
        try:
            target = os.readlink("/proc/self/fd/%d" % descriptor)
        except OSError:
            return handle
        if not target.startswith(str(pool)):
            return handle
        fake = _FullOnClose(handle)
        wrapped.append(fake)
        return fake

    monkeypatch.setattr(backup.os, "fdopen", fdopen)
    return wrapped


@pytest.mark.asyncio
class TestFinalFlushOutOfSpace:
    """Review B1: the copy's close() can hit ENOSPC; that is a 507, no partial."""

    async def test_restore_upload_final_flush_enospc_is_507_with_no_partial(
        self, async_client, test_session, posture, restore_pool, monkeypatch,
    ):
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        restore_pool.mkdir(parents=True)
        wrapped = _full_on_close(restore_pool, monkeypatch)
        body = _multipart(_part("file", b"PK\x03\x04" + b"z" * 4096, filename="a.zip"))

        status, detail = await _post("/api/backup/restore", _finite(body), token=token)

        assert wrapped, "the fake must have wrapped the pool copy"
        assert status == 507
        assert b"ran out of space" in detail
        assert _pool_files(restore_pool) == []

    async def test_saved_snapshot_final_flush_enospc_is_507_with_no_partial(
        self, restore_pool, monkeypatch,
    ):
        import routers.backup as backup
        from fastapi import HTTPException
        from starlette.datastructures import UploadFile

        restore_pool.mkdir(parents=True)
        wrapped = _full_on_close(restore_pool, monkeypatch)
        upload = UploadFile(file=io.BytesIO(b"PK\x03\x04" + b"z" * 4096), size=4100)

        with pytest.raises(HTTPException) as info:
            await backup._stream_upload_to_temp(upload, restore_pool, source="saved")

        assert wrapped
        assert info.value.status_code == 507
        assert "ran out of space" in info.value.detail
        assert _pool_files(restore_pool) == []


@pytest.mark.asyncio
class TestValidationErrorDoesNotReadTheUpload:
    """Review F1 / bead lz2ef: a 422 must not buffer the unread upload."""

    async def test_bad_query_on_restore_dbas_is_422_without_reading_the_body(
        self, async_client, test_session, posture, spool_files, restore_pool,
    ):
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        receiver = _endless(head=_file_head())

        status, body = await _post(
            "/api/backup/restore-dbas", receiver, token=token,
            query=b"confirm_apply=zzz", content_length=2 * 1024 ** 3,
        )

        assert status == 422
        assert json.loads(body)["detail"][0]["loc"] == ["query", "confirm_apply"]
        assert receiver.bytes_served == 0
        assert spool_files == []
        assert _pool_files(restore_pool) == []

    async def test_bad_query_with_chunked_body_is_422_without_reading_it(
        self, async_client, test_session, posture,
    ):
        admin = _seed_user(test_session, "admin", is_admin=True)
        token = create_access_token(admin.id, admin.username)
        receiver = _endless(head=_file_head())

        status, _ = await _post(
            "/api/backup/restore-dbas", receiver, token=token, query=b"confirm_apply=zzz",
        )

        assert status == 422
        assert receiver.bytes_served == 0


@pytest.mark.asyncio
class TestRestoreInitialFirstRun:
    async def test_first_run_restore_initial_succeeds_through_the_asgi_stack(
        self, async_client, posture, spool_files, restore_pool, tmp_path,
    ):
        """No user rows, setup not complete, Dispatcharr unconfigured: the
        endpoint's reason to exist. Real multipart through main.app."""
        from tests.routers.test_backup import _make_backup_zip

        posture(require_auth=True, setup_complete=False)
        unconfigured = MagicMock()
        unconfigured.is_configured.return_value = False
        body = _multipart(
            _part("file", _make_backup_zip().getvalue(), filename="backup.zip",
                  content_type="application/zip")
        )
        patches = _restore_patches(tmp_path) + [
            patch("routers.backup.get_settings", return_value=unconfigured)
        ]
        for p in patches:
            p.start()
        try:
            status, response = await _post(
                "/api/backup/restore-initial", _finite(body), content_length=len(body),
            )
        finally:
            for p in reversed(patches):
                p.stop()

        assert status == 200, response
        assert "settings.json" in json.loads(response)["restored_files"]
        assert spool_files == []
        assert _pool_files(restore_pool) == []


def test_backup_zip_fixture_is_a_zip():
    """Guard the fixture the end-to-end case relies on."""
    from tests.routers.test_backup import _make_backup_zip

    assert zipfile.is_zipfile(_make_backup_zip())


# Bead 1pqgo: a restore looks up an archived outbound host; never on the network.
pytestmark = pytest.mark.usefixtures("no_real_dns")

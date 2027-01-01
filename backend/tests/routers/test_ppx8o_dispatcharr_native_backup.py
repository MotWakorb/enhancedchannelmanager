"""bead enhancedchannelmanager-ppx8o: Dispatcharr-native backups.

Policy:

* ECM creates, reports the status of, lists and downloads Dispatcharr's own
  backups (``/api/backups/``, Dispatcharr 0.15+). No restore, upload, delete
  or schedule from ECM.
* Downloads stream through an ECM admin-only proxy. No Dispatcharr download
  token is ever requested, and no token (download or task) reaches a
  response, the logs or the journal. ECM keeps no copy of an archive.
* MCP may create and list, not download.
* A DBAS restore apply always takes a backup first; a bulk channel edit
  touching 50 or more channels takes one first. The operation starts only
  after Dispatcharr reports the backup complete (bounded wait).
* A failed backup blocks the operation with the reason; the caller may
  explicitly proceed without one, and that choice is journaled.
* ECM keeps its newest 5 automatic backups and prunes only backups it
  recorded taking.
* Before Dispatcharr 0.15 the feature is disabled with the reason.

Upstream shapes are the ones recorded live on 0.35.1
(``fixtures/dispatcharr_v019_shapes_recorded.json``, section ``backups``).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import io
import json
import logging
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import dispatcharr_backups as backups
from auth.mcp_capabilities import MCP_ALLOWED_ROUTES
from auth.mcp_service import MCP_CLAIM_HEADER, ensure_mcp_service_credentials, issue_test_claim
from auth.settings import AuthSettings
from auth.tokens import create_access_token
from models import DispatcharrBackupRecord, JournalEntry, User

pytestmark = pytest.mark.real_dispatcharr_backup

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
SECTION = json.loads(FIXTURE.read_text())["shapes"]["backups"]["exchanges"]
CREATE_202 = SECTION["backup_create"]["body"]
STATUS_DONE = SECTION["backup_status_final"]["body"]
STATUS_UNKNOWN = SECTION["backup_status_unknown_task"]["body"]
LIST_AFTER = SECTION["backups_list_after_create"]["body"]

# Made-up values planted so a leak is detectable. Never real.
CANARY_TASK_TOKEN = "canary-task-handle-zz-ppx8o"
CANARY_DOWNLOAD_TOKEN = "canary-download-handle-zz-ppx8o"
CANARY_ARCHIVE_TEXT = "synthetic-provider-login-zz-ppx8o"

LIST_PATH = "/api/dispatcharr-backups"
STATUS_TEMPLATE = "/api/dispatcharr-backups/status/{task_id}"
DOWNLOAD_TEMPLATE = "/api/dispatcharr-backups/{filename}/download"
PUBLIC_KEY = "synthetic-inbound-client-key-ppx8o"

POSTURES = {
    "auth-enabled": dict(require_auth=True, setup_complete=True),
    "auth-disabled": dict(require_auth=False, setup_complete=True),
    "first-run": dict(require_auth=True, setup_complete=False),
}


def _archive_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(zipfile.ZipInfo("database.sql", date_time=(2026, 1, 1, 0, 0, 0)),
                    f"-- synthetic dump\nINSERT INTO m3u VALUES ('{CANARY_ARCHIVE_TEXT}');\n")
    return buf.getvalue()


ARCHIVE = _archive_bytes()


def _status_error(status: int, method="GET", path="/api/backups/"):
    request = httpx.Request(method, f"http://dispatcharr.invalid{path}")
    return httpx.HTTPStatusError(f"{status}", request=request, response=httpx.Response(status, request=request))


class FakeStream:
    def __init__(self, status: int, body: bytes):
        self.status_code = status
        self.headers = {"Content-Length": str(len(body)), "Content-Type": "application/zip"}
        self._body = body
        self.closed = False

    async def aiter_raw(self, chunk_size=65536):
        for i in range(0, len(self._body), 7):
            yield self._body[i:i + 7]


class FakeDispatcharr:
    """A stand-in for DispatcharrClient's backup methods, recorded shapes."""

    def __init__(self, *, version="0.35.1", outcome="completed", polls_before_done=1):
        self.base_url = "http://dispatcharr-a.example.invalid"
        self.files: list[dict] = [copy.deepcopy(item) for item in LIST_AFTER]
        self.outcome = outcome
        self.polls_before_done = polls_before_done
        self.polls: dict[str, int] = {}
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.delete_status: dict[str, int] = {}
        self.download_status = 200
        self.stream: FakeStream | None = None
        self.client = MagicMock()
        self.client.base_url = self.base_url
        self.client.get_version = AsyncMock(return_value={"version": version, "timestamp": None})
        self.client.list_backups = AsyncMock(side_effect=lambda: copy.deepcopy(self.files))
        self.client.create_backup = AsyncMock(side_effect=self._create)
        self.client.get_backup_status = AsyncMock(side_effect=self._status)
        self.client.delete_backup = AsyncMock(side_effect=self._delete)
        self.client.stream_backup_download = self._download
        # Never present: a call would be a test failure, not a mock answer.
        del self.client.get_backup_download_token

    async def _create(self):
        task_id = str(uuid.uuid4())
        self.created.append(task_id)
        return {"task_id": task_id}

    async def _status(self, task_id):
        if task_id not in self.created:
            return copy.deepcopy(STATUS_UNKNOWN)
        self.polls[task_id] = self.polls.get(task_id, 0) + 1
        if self.outcome == "pending" or self.polls[task_id] < self.polls_before_done:
            return {"state": "pending"}
        if self.outcome == "failed":
            return {"state": "failed", "error": "pg_dump: connection to server at \"db\" failed for user \"dispatch\""}
        index = self.created.index(task_id)
        name = f"dispatcharr-backup-2026.12.31.02.00.{index:02d}.zip"
        self.files.insert(0, {"name": name, "size": len(ARCHIVE), "created": "2026-12-31T02:00:00+00:00"})
        body = copy.deepcopy(STATUS_DONE)
        body["result"]["filename"] = name
        body["result"]["size"] = len(ARCHIVE)
        return body

    async def _delete(self, filename):
        status = self.delete_status.get(filename)
        if status:
            raise _status_error(status, "DELETE", f"/api/backups/{filename}/delete/")
        self.deleted.append(filename)
        self.files = [f for f in self.files if f["name"] != filename]

    @contextlib.asynccontextmanager
    async def _download(self, filename):
        self.stream = FakeStream(self.download_status, ARCHIVE)
        try:
            yield self.stream
        finally:
            self.stream.closed = True


@pytest.fixture(autouse=True)
def _fresh_state():
    import dispatcharr_feature_gates

    dispatcharr_feature_gates._version_cache.clear()
    backups._coverage.clear()
    backups._last_create["at"] = 0.0
    with patch.object(backups, "BACKUP_POLL_INTERVAL_SECONDS", 0), \
            patch.object(backups, "_CREATE_SPACING_SECONDS", 0):
        yield
    dispatcharr_feature_gates._version_cache.clear()
    backups._coverage.clear()


@pytest.fixture
def dispatcharr():
    fake = FakeDispatcharr()
    with patch("routers.dispatcharr_backups.get_client", return_value=fake.client), \
            patch("dispatcharr_client.get_client", return_value=fake.client):
        yield fake


def _token(test_session, *, admin: bool) -> str:
    user = User(username=f"user-{uuid.uuid4().hex[:8]}", is_admin=admin, is_active=True, auth_provider="local")
    test_session.add(user)
    test_session.commit()
    return create_access_token(user.id, user.username, auth_epoch=user.auth_epoch)


def _assert_no_token(text: str):
    assert CANARY_TASK_TOKEN not in text
    assert CANARY_DOWNLOAD_TOKEN not in text
    assert "task_token" not in text
    assert "<redacted:task_token>" not in text


def _journal(test_session, category="dispatcharr_backup"):
    test_session.expire_all()
    return test_session.query(JournalEntry).filter(JournalEntry.category == category).order_by(JournalEntry.id).all()


def _record(test_session, **fields):
    row = DispatcharrBackupRecord(
        task_id=fields.pop("task_id", str(uuid.uuid4())),
        kind=fields.pop("kind", "automatic"),
        trigger=fields.pop("trigger", "bulk_channel_edit"),
        status=fields.pop("status", "completed"),
        destination=fields.pop("destination", None) or backups.destination_fingerprint(SimpleNamespace(base_url="http://dispatcharr-a.example.invalid")),
        **fields,
    )
    test_session.add(row)
    test_session.commit()
    return row


# ---------------------------------------------------------------------------
# The client: recorded shapes, tokens dropped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestTheClient:

    def _client(self):
        from config import DispatcharrSettings
        from dispatcharr_client import DispatcharrClient

        return DispatcharrClient(DispatcharrSettings(url="http://dispatcharr.example.invalid"))

    def _response(self, status, body):
        request = httpx.Request("GET", "http://dispatcharr.example.invalid/api/backups/")
        return httpx.Response(status, json=body, request=request)

    async def test_create_drops_the_task_token(self):
        client = self._client()
        body = dict(CREATE_202, task_token=CANARY_TASK_TOKEN)
        with patch.object(client, "_request", AsyncMock(return_value=self._response(202, body))) as req:
            created = await client.create_backup()
        assert created == {"task_id": CREATE_202["task_id"]}
        req.assert_awaited_once_with("POST", "/api/backups/create/")

    async def test_list_and_status_parse_the_recorded_shapes(self):
        client = self._client()
        with patch.object(client, "_request", AsyncMock(return_value=self._response(200, LIST_AFTER))):
            assert await client.list_backups() == LIST_AFTER
        with patch.object(client, "_request", AsyncMock(return_value=self._response(200, STATUS_DONE))) as req:
            assert await client.get_backup_status("abc") == STATUS_DONE
        req.assert_awaited_once_with("GET", "/api/backups/status/abc/")

    async def test_download_uses_ecm_auth_never_a_token(self):
        """The download request carries ECM's own credential and no ``token``
        query parameter, and the download-token route is never called."""
        client = self._client()
        client.access_token = "<synthetic-access-token>"
        seen = []

        def handler(request: httpx.Request):
            seen.append(request)
            return httpx.Response(200, stream=httpx.ByteStream(ARCHIVE), headers={"Content-Type": "application/zip"})

        real_build = client._build_http_client

        def build():
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with patch.object(client, "_build_http_client", side_effect=build):
            async with client.stream_backup_download(LIST_AFTER[0]["name"]) as response:
                body = b"".join([chunk async for chunk in response.aiter_raw()])
        assert real_build is not None
        assert body == ARCHIVE
        assert len(seen) == 1
        assert seen[0].url.path == f"/api/backups/{LIST_AFTER[0]['name']}/download/"
        assert "token" not in seen[0].url.params
        assert seen[0].headers["Authorization"] == "Bearer <synthetic-access-token>"
        assert "download-token" not in str(seen[0].url)


# ---------------------------------------------------------------------------
# Version gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestOlderDispatcharr:

    async def test_list_is_disabled_with_the_reason_before_015(self, async_client):
        fake = FakeDispatcharr(version="0.14.0")
        with patch("routers.dispatcharr_backups.get_client", return_value=fake.client):
            response = await async_client.get(LIST_PATH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["support"]["supported"] is False
        assert "0.15" in body["support"]["reason"] and "0.14.0" in body["support"]["reason"]
        assert body["backups"] == []
        fake.client.list_backups.assert_not_called()

    async def test_create_is_refused_with_the_reason_before_015(self, async_client):
        fake = FakeDispatcharr(version="0.14.0")
        with patch("routers.dispatcharr_backups.get_client", return_value=fake.client):
            response = await async_client.post(LIST_PATH)
        assert response.status_code == 409
        assert "0.15" in response.json()["detail"]
        fake.client.create_backup.assert_not_called()

    async def test_an_unreadable_version_blocks_a_guarded_operation_with_the_reason(self, async_client):
        fake = FakeDispatcharr()
        fake.client.get_version = AsyncMock(side_effect=httpx.ConnectError("down"))
        with pytest.raises(Exception) as caught:
            await backups.ensure_backup_before(
                "The DBAS restore", trigger=backups.TRIGGER_DBAS_RESTORE,
                proceed_without_backup=False, override="x", client=fake.client,
            )
        assert caught.value.status_code == 409
        assert "could not read the Dispatcharr version" in caught.value.detail["reason"]
        fake.client.create_backup.assert_not_called()


# ---------------------------------------------------------------------------
# List, create, status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestListCreateStatus:

    async def test_list_marks_the_backups_ecm_took(self, async_client, test_session, dispatcharr):
        _record(test_session, filename=LIST_AFTER[0]["name"], kind="automatic", trigger="dbas_restore")
        dispatcharr.files.append({"name": "dispatcharr-backup-2026.12.30.03.00.00.zip", "size": 10,
                                  "created": "2026-12-30T03:00:00+00:00"})
        response = await async_client.get(LIST_PATH)
        assert response.status_code == 200, response.text
        rows = {row["name"]: row for row in response.json()["backups"]}
        assert rows[LIST_AFTER[0]["name"]]["taken_by_ecm"] == {"kind": "automatic", "trigger": "dbas_restore"}
        assert rows["dispatcharr-backup-2026.12.30.03.00.00.zip"]["taken_by_ecm"] is None
        assert response.json()["settings"]["automatic_retention"] == 5
        assert response.json()["settings"]["bulk_channel_threshold"] == 50

    async def test_create_answers_the_task_id_and_no_token(self, async_client, test_session, dispatcharr):
        response = await async_client.post(LIST_PATH)
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["task_id"] == dispatcharr.created[0]
        assert body["status"] == "pending"
        _assert_no_token(response.text)
        row = test_session.query(DispatcharrBackupRecord).one()
        assert (row.kind, row.trigger, row.status) == ("manual", "manual", "pending")
        entry = _journal(test_session)[-1]
        assert entry.action_type == "start"
        _assert_no_token(json.dumps(entry.to_dict()))

    async def test_status_follows_a_backup_to_completion(self, async_client, test_session, dispatcharr):
        task_id = (await async_client.post(LIST_PATH)).json()["task_id"]
        response = await async_client.get(STATUS_TEMPLATE.format(task_id=task_id))
        assert response.status_code == 200
        body = response.json()
        assert body["state"] == "completed"
        assert body["filename"].startswith("dispatcharr-backup-")
        test_session.expire_all()
        assert test_session.query(DispatcharrBackupRecord).one().filename == body["filename"]

    async def test_status_of_a_task_ecm_did_not_start_is_404(self, async_client, dispatcharr):
        response = await async_client.get(STATUS_TEMPLATE.format(task_id=CREATE_202["task_id"]))
        assert response.status_code == 404
        dispatcharr.client.get_backup_status.assert_not_called()

    async def test_a_failed_backup_does_not_relay_dispatcharrs_error_text(self, async_client, dispatcharr):
        dispatcharr.outcome = "failed"
        task_id = (await async_client.post(LIST_PATH)).json()["task_id"]
        body = (await async_client.get(STATUS_TEMPLATE.format(task_id=task_id))).json()
        assert body["state"] == "failed"
        assert "pg_dump" not in body["reason"] and "dispatch" not in body["reason"].split("Dispatcharr")[0]
        assert "[BACKUP]" in body["reason"]

    async def test_create_refused_by_dispatcharr_is_ours_not_relayed(self, async_client, dispatcharr):
        dispatcharr.client.create_backup = AsyncMock(side_effect=_status_error(403, "POST"))
        response = await async_client.post(LIST_PATH)
        assert response.status_code == 502
        assert "admin user" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Download through ECM's proxy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDownload:

    async def test_streams_the_archive_with_no_token_and_no_copy(self, async_client, test_session, dispatcharr, tmp_path, caplog):
        import config

        name = LIST_AFTER[0]["name"]
        before = sorted(p for p in Path(config.CONFIG_DIR).rglob("*")) if Path(config.CONFIG_DIR).exists() else []
        caplog.set_level(logging.DEBUG)
        response = await async_client.get(DOWNLOAD_TEMPLATE.format(filename=name))
        assert response.status_code == 200, response.text
        assert response.content == ARCHIVE
        assert response.headers["content-disposition"] == f'attachment; filename="{name}"'
        assert response.headers["cache-control"] == "no-store"
        assert dispatcharr.stream.closed
        after = sorted(p for p in Path(config.CONFIG_DIR).rglob("*")) if Path(config.CONFIG_DIR).exists() else []
        new_files = [p for p in after if p not in before and p.is_file() and p.suffix != ".db" and "journal" not in p.name]
        assert new_files == []
        assert CANARY_ARCHIVE_TEXT not in caplog.text
        _assert_no_token(caplog.text)
        entry = _journal(test_session)[-1]
        assert entry.action_type == "download" and entry.entity_name == name

    async def test_a_name_dispatcharr_does_not_list_is_404(self, async_client, dispatcharr):
        response = await async_client.get(DOWNLOAD_TEMPLATE.format(filename="dispatcharr-backup-1999.01.01.00.00.00.zip"))
        assert response.status_code == 404
        assert dispatcharr.stream is None

    @pytest.mark.parametrize("name", ["..%2Fsecret.zip", "a b.zip", "backup.tar", ".hidden.zip"])
    async def test_a_name_that_is_not_a_backup_file_name_is_refused(self, async_client, dispatcharr, name):
        response = await async_client.get(DOWNLOAD_TEMPLATE.format(filename=name))
        assert response.status_code in (400, 404)
        assert dispatcharr.stream is None

    async def test_an_upstream_refusal_is_ours(self, async_client, dispatcharr):
        dispatcharr.download_status = 403
        response = await async_client.get(DOWNLOAD_TEMPLATE.format(filename=LIST_AFTER[0]["name"]))
        assert response.status_code == 502
        assert "admin user" in response.json()["detail"]
        assert dispatcharr.stream.closed

    async def test_disabled_with_the_reason_before_015(self, async_client):
        fake = FakeDispatcharr(version="0.14.0")
        with patch("routers.dispatcharr_backups.get_client", return_value=fake.client):
            response = await async_client.get(DOWNLOAD_TEMPLATE.format(filename=LIST_AFTER[0]["name"]))
        assert response.status_code == 409
        assert "0.15" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Retention: newest five automatic backups ECM recorded, nothing else
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestRetention:

    async def test_prunes_only_ecm_automatic_backups_beyond_five(self, test_session, async_client, dispatcharr):
        from datetime import datetime, timedelta

        base = datetime(2026, 12, 1)
        auto = []
        for day in range(7):
            name = f"dispatcharr-backup-2026.12.0{day + 1}.00.00.00.zip"
            dispatcharr.files.append({"name": name, "size": 1, "created": ""})
            _record(test_session, filename=name, completed_at=base + timedelta(days=day))
            auto.append(name)
        manual = "dispatcharr-backup-2026.11.01.00.00.00.zip"
        _record(test_session, filename=manual, kind="manual", trigger="manual", completed_at=base - timedelta(days=30))
        foreign = "dispatcharr-backup-2026.11.02.00.00.00.zip"
        _record(test_session, filename=foreign, destination="0" * 32, completed_at=base - timedelta(days=29))
        unrecorded = "dispatcharr-backup-2026.10.01.00.00.00.zip"
        dispatcharr.files.append({"name": unrecorded, "size": 1, "created": ""})

        pruned = await backups.prune_automatic_backups(dispatcharr.client)

        assert sorted(pruned) == sorted(auto[:2])
        assert sorted(dispatcharr.deleted) == sorted(auto[:2])
        for keep in (manual, foreign, unrecorded, *auto[2:]):
            assert keep not in dispatcharr.deleted
        test_session.expire_all()
        statuses = {r.filename: r.status for r in test_session.query(DispatcharrBackupRecord)}
        assert statuses[auto[0]] == "pruned" and statuses[auto[6]] == "completed"
        assert {e.action_type for e in _journal(test_session)} == {"delete"}

    async def test_a_file_already_gone_counts_as_pruned_and_other_failures_wait(self, test_session, async_client, dispatcharr):
        from datetime import datetime, timedelta

        names = [f"dispatcharr-backup-2026.12.1{d}.00.00.00.zip" for d in range(7)]
        for day, name in enumerate(names):
            _record(test_session, filename=name, completed_at=datetime(2026, 12, 10) + timedelta(days=day))
        dispatcharr.delete_status = {names[0]: 404, names[1]: 500}
        pruned = await backups.prune_automatic_backups(dispatcharr.client)
        assert pruned == [names[0]]
        test_session.expire_all()
        statuses = {r.filename: r.status for r in test_session.query(DispatcharrBackupRecord)}
        assert statuses[names[0]] == "pruned"
        assert statuses[names[1]] == "completed"

    async def test_a_sixth_automatic_backup_prunes_the_oldest(self, test_session, async_client, dispatcharr):
        for _ in range(6):
            await backups.ensure_backup_before(
                "Test", trigger=backups.TRIGGER_BULK_CHANNEL_EDIT, proceed_without_backup=False,
                override="x", client=dispatcharr.client,
            )
        assert len(dispatcharr.created) == 6
        assert len(dispatcharr.deleted) == 1
        test_session.expire_all()
        first = test_session.query(DispatcharrBackupRecord).filter_by(task_id=dispatcharr.created[0]).one()
        assert first.status == "pruned" and first.filename == dispatcharr.deleted[0]


# ---------------------------------------------------------------------------
# The pre-operation guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestTheGuard:

    async def test_waits_for_completion_before_returning(self, async_client, test_session):
        fake = FakeDispatcharr(polls_before_done=3)
        outcome = await backups.ensure_backup_before(
            "Test", trigger=backups.TRIGGER_DBAS_RESTORE, proceed_without_backup=False,
            override="x", client=fake.client,
        )
        assert outcome["status"] == "taken"
        assert fake.polls[fake.created[0]] == 3
        assert outcome["filename"] == fake.files[0]["name"]
        entry = _journal(test_session)[-1]
        assert entry.action_type == "create" and entry.entity_name == outcome["filename"]

    async def test_a_backup_that_never_finishes_is_bounded(self, async_client):
        fake = FakeDispatcharr(outcome="pending")
        with patch.object(backups, "BACKUP_WAIT_SECONDS", 0.05):
            with pytest.raises(Exception) as caught:
                await backups.ensure_backup_before(
                    "The DBAS restore", trigger=backups.TRIGGER_DBAS_RESTORE,
                    proceed_without_backup=False, override="proceed_without_dispatcharr_backup",
                    client=fake.client,
                )
        detail = caught.value.detail
        assert caught.value.status_code == 409
        assert detail["code"] == "dispatcharr_backup_failed"
        assert detail["override"] == "proceed_without_dispatcharr_backup"
        assert "did not finish the backup within" in detail["reason"]
        assert detail["message"].startswith("The DBAS restore was not started")

    async def test_proceeding_without_a_backup_is_journaled_and_takes_none(self, async_client, test_session):
        fake = FakeDispatcharr()
        outcome = await backups.ensure_backup_before(
            "The DBAS restore", trigger=backups.TRIGGER_DBAS_RESTORE, proceed_without_backup=True,
            override="x", client=fake.client,
        )
        assert outcome == {"status": "skipped"}
        fake.client.create_backup.assert_not_called()
        entry = _journal(test_session)[-1]
        assert entry.action_type == "backup_skipped"
        assert "without a Dispatcharr backup" in entry.description

    async def test_one_batch_takes_one_backup(self, async_client):
        fake = FakeDispatcharr()
        for _ in range(3):
            await backups.ensure_backup_before(
                "Test", trigger=backups.TRIGGER_BULK_CHANNEL_EDIT, proceed_without_backup=False,
                override="x", coverage_key="bulk-commit:ui-abc", client=fake.client,
            )
        assert len(fake.created) == 1

    async def test_no_token_reaches_the_logs(self, async_client, caplog):
        fake = FakeDispatcharr()
        caplog.set_level(logging.DEBUG)
        await backups.ensure_backup_before(
            "Test", trigger=backups.TRIGGER_DBAS_RESTORE, proceed_without_backup=False,
            override="x", client=fake.client,
        )
        _assert_no_token(caplog.text)


# ---------------------------------------------------------------------------
# Bulk commit: 50 or more channels
# ---------------------------------------------------------------------------


def _update_ops(count: int) -> list[dict]:
    return [{"type": "updateChannel", "channelId": 1000 + i, "data": {"name": f"Synthetic {i}"}} for i in range(count)]


@pytest.mark.asyncio
class TestBulkCommit:

    @pytest.fixture
    def runner(self):
        calls = []

        async def _fake_run(request, batch_id=None, **kwargs):
            calls.append(len(request.operations))
            return {"success": True, "operationsApplied": len(request.operations), "operationsFailed": 0,
                    "tempIdMap": {}, "groupIdMap": {}, "errors": []}

        with patch("routers.channels._run_bulk_commit", side_effect=_fake_run):
            yield calls

    async def test_49_channels_take_no_backup(self, async_client, dispatcharr, runner):
        response = await async_client.post("/api/channels/bulk-commit", json={"operations": _update_ops(49)})
        assert response.status_code == 202, response.text
        dispatcharr.client.create_backup.assert_not_called()
        assert "dispatcharrBackup" not in response.json()

    async def test_50_channels_take_one_before_anything_is_enqueued(self, async_client, dispatcharr, runner):
        order = []
        original = dispatcharr.client.create_backup.side_effect

        async def create():
            order.append(("backup", len(runner)))
            return await original()

        dispatcharr.client.create_backup.side_effect = create
        response = await async_client.post("/api/channels/bulk-commit", json={"operations": _update_ops(50)})
        assert response.status_code == 202, response.text
        await asyncio.sleep(0)
        assert order == [("backup", 0)]
        assert response.json()["dispatcharrBackup"]["status"] == "taken"

    async def test_operations_on_the_same_channel_count_once(self, async_client, dispatcharr, runner):
        ops = _update_ops(30) + [
            {"type": "addStreamToChannel", "channelId": 1000 + i, "streamId": 5} for i in range(30)
        ]
        response = await async_client.post("/api/channels/bulk-commit", json={"operations": ops})
        assert response.status_code == 202, response.text
        dispatcharr.client.create_backup.assert_not_called()

    async def test_a_failed_backup_blocks_the_commit(self, async_client, dispatcharr, runner):
        dispatcharr.outcome = "failed"
        response = await async_client.post("/api/channels/bulk-commit", json={"operations": _update_ops(60)})
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "dispatcharr_backup_failed"
        assert detail["override"] == "proceedWithoutDispatcharrBackup"
        assert "60 channels" in detail["message"]
        await asyncio.sleep(0)
        assert runner == []

    async def test_the_caller_may_proceed_without_one(self, async_client, test_session, dispatcharr, runner):
        response = await async_client.post(
            "/api/channels/bulk-commit",
            json={"operations": _update_ops(60), "proceedWithoutDispatcharrBackup": True},
        )
        assert response.status_code == 202, response.text
        dispatcharr.client.create_backup.assert_not_called()
        assert _journal(test_session)[-1].action_type == "backup_skipped"

    async def test_one_apply_all_takes_one_backup_and_counts_the_whole_session(self, async_client, dispatcharr, runner):
        headers = {"X-ECM-Batch-Id": "ui-ppx8o-session"}
        first = await async_client.post(
            "/api/channels/bulk-commit",
            json={"operations": _update_ops(10), "sessionChannelCount": 250}, headers=headers,
        )
        assert first.status_code == 202, first.text
        second = await async_client.post(
            "/api/channels/bulk-commit",
            json={"operations": _update_ops(200), "sessionChannelCount": 250}, headers=headers,
        )
        assert second.status_code == 202, second.text
        assert len(dispatcharr.created) == 1
        assert second.json()["dispatcharrBackup"]["status"] == "covered"

    async def test_a_session_count_cannot_lower_the_requests_own(self, async_client, dispatcharr, runner):
        response = await async_client.post(
            "/api/channels/bulk-commit", json={"operations": _update_ops(60), "sessionChannelCount": 1},
        )
        assert response.status_code == 202
        assert len(dispatcharr.created) == 1

    async def test_validate_only_takes_no_backup(self, async_client, dispatcharr):
        with patch("routers.channels._run_bulk_commit", AsyncMock(return_value={"success": True})):
            response = await async_client.post(
                "/api/channels/bulk-commit", json={"operations": _update_ops(60), "validateOnly": True},
            )
        assert response.status_code == 200
        dispatcharr.client.create_backup.assert_not_called()


# ---------------------------------------------------------------------------
# DBAS restore apply
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDbasRestore:

    @pytest.fixture
    def saved(self, tmp_path):
        d = tmp_path / "backups"
        d.mkdir()
        name = "ecm-backup-2026-01-01_000000.zip"
        (d / name).write_bytes(ARCHIVE)
        engine = MagicMock()
        engine.run_task = AsyncMock(return_value=None)
        engine.get_status = MagicMock(return_value={"active_tasks": []})

        def fake_create_task(coro):
            try:
                coro.send(None)
            except StopIteration:
                pass
            else:
                coro.close()
            return MagicMock()

        with patch("routers.backup.BACKUPS_DIR", d), patch("task_engine.get_engine", return_value=engine), \
                patch("asyncio.create_task", side_effect=fake_create_task):
            yield SimpleNamespace(name=name, engine=engine)

    async def test_an_apply_takes_a_backup_first(self, async_client, dispatcharr, saved):
        order = []
        original = dispatcharr.client.create_backup.side_effect

        async def create():
            order.append(("backup", saved.engine.run_task.await_count))
            return await original()

        dispatcharr.client.create_backup.side_effect = create
        response = await async_client.post(
            "/api/backup/restore-dbas-saved", json={"filename": saved.name, "confirm_apply": True},
        )
        assert response.status_code == 200, response.text
        assert order == [("backup", 0)]
        saved.engine.run_task.assert_awaited_once()
        assert response.json()["dispatcharr_backup"]["status"] == "taken"

    async def test_a_dry_run_takes_none(self, async_client, dispatcharr, saved):
        response = await async_client.post("/api/backup/restore-dbas-saved", json={"filename": saved.name})
        assert response.status_code == 200, response.text
        dispatcharr.client.create_backup.assert_not_called()
        assert response.json()["dispatcharr_backup"] is None

    async def test_a_failed_backup_blocks_the_apply(self, async_client, dispatcharr, saved):
        dispatcharr.outcome = "failed"
        response = await async_client.post(
            "/api/backup/restore-dbas-saved", json={"filename": saved.name, "confirm_apply": True},
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["override"] == "proceed_without_dispatcharr_backup"
        saved.engine.run_task.assert_not_called()

    async def test_proceeding_without_a_backup(self, async_client, test_session, dispatcharr, saved):
        dispatcharr.outcome = "failed"
        response = await async_client.post(
            "/api/backup/restore-dbas-saved",
            json={"filename": saved.name, "confirm_apply": True, "proceed_without_dispatcharr_backup": True},
        )
        assert response.status_code == 200, response.text
        saved.engine.run_task.assert_awaited_once()
        assert response.json()["dispatcharr_backup"] == {"status": "skipped"}
        assert _journal(test_session)[-1].action_type == "backup_skipped"

    async def test_the_upload_route_blocks_too_and_leaves_no_temp(self, async_client, dispatcharr, tmp_path):
        dispatcharr.outcome = "failed"
        pool = tmp_path / "pool"
        pool.mkdir()
        engine = MagicMock()
        engine.run_task = AsyncMock(return_value=None)
        with patch("routers.backup._DBAS_RESTORE_TMP_DIR", pool), patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post(
                "/api/backup/restore-dbas?confirm_apply=true",
                files={"file": ("artifact.zip", ARCHIVE, "application/zip")},
            )
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["override"] == "proceed_without_dispatcharr_backup"
        engine.run_task.assert_not_called()
        assert [p for p in pool.rglob("*") if p.is_file()] == []

    # A refused restore takes no Dispatcharr backup. Dispatcharr keeps only 3,
    # so an extra one would also push an older backup out.

    async def test_a_saved_apply_refused_as_already_running_takes_no_backup(self, async_client, dispatcharr, saved):
        from routers.backup import DBAS_RESTORE_TASK_ID

        saved.engine.get_status.return_value = {"active_tasks": [DBAS_RESTORE_TASK_ID]}
        response = await async_client.post(
            "/api/backup/restore-dbas-saved", json={"filename": saved.name, "confirm_apply": True},
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "Task is already running"
        dispatcharr.client.create_backup.assert_not_called()
        saved.engine.run_task.assert_not_called()

    async def test_a_saved_apply_refused_while_another_is_prepared_takes_no_backup(
        self, async_client, dispatcharr, saved,
    ):
        from routers.backup import _SAVED_RESTORE_SNAPSHOT_LOCK

        await _SAVED_RESTORE_SNAPSHOT_LOCK.acquire()
        try:
            response = await async_client.post(
                "/api/backup/restore-dbas-saved", json={"filename": saved.name, "confirm_apply": True},
            )
        finally:
            _SAVED_RESTORE_SNAPSHOT_LOCK.release()
        assert response.status_code == 409, response.text
        dispatcharr.client.create_backup.assert_not_called()

    async def test_a_saved_apply_refused_as_too_large_takes_no_backup(self, async_client, dispatcharr, saved):
        with patch("routers.backup._RESTORE_MAX_UPLOAD_BYTES", 1):
            response = await async_client.post(
                "/api/backup/restore-dbas-saved", json={"filename": saved.name, "confirm_apply": True},
            )
        assert response.status_code == 413, response.text
        dispatcharr.client.create_backup.assert_not_called()

    async def test_an_upload_apply_refused_as_already_running_takes_no_backup(
        self, async_client, dispatcharr, tmp_path,
    ):
        from routers.backup import DBAS_RESTORE_TASK_ID

        pool = tmp_path / "pool"
        pool.mkdir()
        engine = MagicMock()
        engine.run_task = AsyncMock(return_value=None)
        engine.get_status = MagicMock(return_value={"active_tasks": [DBAS_RESTORE_TASK_ID]})
        with patch("routers.backup._DBAS_RESTORE_TMP_DIR", pool), patch("task_engine.get_engine", return_value=engine):
            response = await async_client.post(
                "/api/backup/restore-dbas?confirm_apply=true",
                files={"file": ("artifact.zip", ARCHIVE, "application/zip")},
            )
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "Task is already running"
        dispatcharr.client.create_backup.assert_not_called()
        engine.run_task.assert_not_called()
        assert [p for p in pool.rglob("*") if p.is_file()] == []


# ---------------------------------------------------------------------------
# Who may: admin only; MCP may list, create and follow status, never download
# ---------------------------------------------------------------------------


@pytest.fixture
def sidecar(tmp_path):
    projection = tmp_path / "mcp-service.json"
    credentials = ensure_mcp_service_credentials(projection)
    state = {"settings": AuthSettings(**POSTURES["auth-enabled"])}
    runtime = SimpleNamespace(mcp_api_key=PUBLIC_KEY)

    def _current():
        return state["settings"]

    with (
        patch("main.get_auth_settings", side_effect=_current),
        patch("auth.dependencies.get_auth_settings", side_effect=_current),
        patch("main.get_settings", return_value=runtime),
        patch("auth.dependencies.get_settings", return_value=runtime),
        patch("main.MCP_SERVICE_FILE", projection),
        patch("auth.dependencies.MCP_SERVICE_FILE", projection),
    ):
        yield SimpleNamespace(
            credentials=credentials,
            set_posture=lambda name: state.__setitem__("settings", AuthSettings(**POSTURES[name])),
        )


def _sidecar_headers(credentials, method, path, body=None):
    return {
        "Authorization": f"Bearer {credentials.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(credentials, method, path, body),
    }


class TestTheMcpTable:

    def test_list_create_and_status_are_allow_listed(self):
        assert ("GET", "/api/dispatcharr-backups") in MCP_ALLOWED_ROUTES
        assert ("POST", "/api/dispatcharr-backups") in MCP_ALLOWED_ROUTES
        assert ("GET", "/api/dispatcharr-backups/status/{task_id}") in MCP_ALLOWED_ROUTES

    def test_download_is_not(self):
        assert not any(path.startswith("/api/dispatcharr-backups/{filename}") for _m, path in MCP_ALLOWED_ROUTES)


@pytest.mark.asyncio
class TestWhoMay:

    @pytest.mark.parametrize("method,path", [
        ("get", LIST_PATH), ("post", LIST_PATH),
        ("get", DOWNLOAD_TEMPLATE.format(filename=LIST_AFTER[0]["name"])),
    ])
    async def test_a_non_admin_is_refused_by_name(self, async_client, test_session, sidecar, dispatcharr, method, path):
        response = await getattr(async_client, method)(
            path, headers={"Authorization": f"Bearer {_token(test_session, admin=False)}"},
        )
        assert response.status_code == 403, response.text
        assert "Dispatcharr backups" in response.json()["detail"]
        dispatcharr.client.create_backup.assert_not_called()

    async def test_an_admin_may_download(self, async_client, test_session, sidecar, dispatcharr):
        response = await async_client.get(
            DOWNLOAD_TEMPLATE.format(filename=LIST_AFTER[0]["name"]),
            headers={"Authorization": f"Bearer {_token(test_session, admin=True)}"},
        )
        assert response.status_code == 200
        assert response.content == ARCHIVE

    async def test_anonymous_download_is_refused_with_auth_off_once_an_operator_exists(
        self, async_client, test_session, sidecar, dispatcharr,
    ):
        _token(test_session, admin=True)
        sidecar.set_posture("auth-disabled")
        response = await async_client.get(DOWNLOAD_TEMPLATE.format(filename=LIST_AFTER[0]["name"]))
        assert response.status_code in (401, 403)
        assert dispatcharr.stream is None

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_the_sidecar_may_list(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        response = await async_client.get(LIST_PATH, headers=_sidecar_headers(sidecar.credentials, "GET", LIST_PATH))
        assert response.status_code == 200, response.text

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_the_sidecar_may_create_and_follow_it_journaled_as_mcp(
        self, async_client, test_session, sidecar, dispatcharr, posture,
    ):
        sidecar.set_posture(posture)
        response = await async_client.post(LIST_PATH, headers=_sidecar_headers(sidecar.credentials, "POST", LIST_PATH))
        assert response.status_code == 202, response.text
        _assert_no_token(response.text)
        assert _journal(test_session)[-1].mutation_source == "mcp_ai"
        status_path = STATUS_TEMPLATE.format(task_id=response.json()["task_id"])
        status = await async_client.get(status_path, headers=_sidecar_headers(sidecar.credentials, "GET", status_path))
        assert status.status_code == 200, status.text
        assert status.json()["state"] == "completed"

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_the_sidecar_may_not_download(self, async_client, sidecar, dispatcharr, posture):
        sidecar.set_posture(posture)
        path = DOWNLOAD_TEMPLATE.format(filename=LIST_AFTER[0]["name"])
        response = await async_client.get(path, headers=_sidecar_headers(sidecar.credentials, "GET", path))
        assert response.status_code == 403, response.text
        assert "cannot download Dispatcharr backups" in response.json()["detail"]
        assert dispatcharr.stream is None
        dispatcharr.client.list_backups.assert_not_called()

    @pytest.mark.parametrize("posture", sorted(POSTURES))
    async def test_the_sidecars_proceed_without_a_backup_is_journaled_as_mcp(
        self, async_client, test_session, sidecar, dispatcharr, posture,
    ):
        sidecar.set_posture(posture)
        body = {"operations": _update_ops(60), "proceedWithoutDispatcharrBackup": True}
        with patch("routers.channels._run_bulk_commit", AsyncMock(return_value={"success": True})):
            response = await async_client.post(
                "/api/channels/bulk-commit", json=body,
                headers=_sidecar_headers(sidecar.credentials, "POST", "/api/channels/bulk-commit", body),
            )
        assert response.status_code == 202, response.text
        entry = _journal(test_session)[-1]
        assert entry.action_type == "backup_skipped"
        assert entry.mutation_source == "mcp_ai"
        dispatcharr.client.create_backup.assert_not_called()

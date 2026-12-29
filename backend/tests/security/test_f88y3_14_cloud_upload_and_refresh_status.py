"""Security review follow-ups on bead enhancedchannelmanager-f88y3.14.

S8-3. The Dropbox and OneDrive adapters returned ``UploadResult(error=str(e))``
and ``ConnectionTestResult(message=str(e))`` raw. The DBAS backup task put that
error into the ``cloud_upload_failed`` journal description and the "Upload
Failed" notification, under a comment claiming adapter errors were "masked at
source". An SDK or HTTP error can carry the access token, a registered secret
or a URL with credentials.

S8-4. ``RefreshOutcomeError`` interpolated the raw upstream account
``status`` into the stored per-account M3U refresh error. Only the statuses
Dispatcharr defines are rendered now; anything else is "unknown".
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from tests._fake_dropbox import FakeDropbox, serving
from tests.security.test_channels_router_log_redaction import (
    REGISTERED,
    SECRETS,
    UNREGISTERED_URL,
    _error,
)


# The fake Dropbox HTTP API (bead nponj) for this module's tests; ``_dropbox``
# makes its upload and account endpoints raise the test error at the socket.
_DROPBOX_API: list[FakeDropbox] = []


@pytest.fixture(autouse=True)
def _dropbox_api():
    fake = FakeDropbox(access_token="test-only-dropbox-token")
    with serving(fake):
        _DROPBOX_API.append(fake)
        try:
            yield fake
        finally:
            _DROPBOX_API.remove(fake)


def _assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked: {text[:400]!r}"


def _dropbox():
    from cloud_storage.dropbox_adapter import DropboxAdapter

    adapter = DropboxAdapter({"access_token": "test-only-dropbox-token"})
    api = _DROPBOX_API[-1]
    api.fail["files/upload"] = _error()
    api.fail["users/get_current_account"] = _error()
    return adapter


def _onedrive(error_factory=_error):
    from cloud_storage.onedrive_adapter import OneDriveAdapter

    adapter = OneDriveAdapter({
        "client_id": "cid", "client_secret": "test-only-onedrive-secret",
        "tenant_id": "common", "drive_id": "b!synthetic-drive",
    })
    adapter._get_token = AsyncMock(side_effect=error_factory())
    return adapter


def _http_401():
    request = httpx.Request("PUT", f"{UNREGISTERED_URL}&tok={REGISTERED}")
    return httpx.HTTPStatusError(
        f"Client error '401 Unauthorized' for url '{request.url}'",
        request=request,
        response=httpx.Response(401, text=f"bad token {REGISTERED}"),
    )


# ---------------------------------------------------------------------------
# S8-3: the adapters
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(("make", "provider"), [
    (_dropbox, "Dropbox"), (_onedrive, "OneDrive"),
], ids=["dropbox", "onedrive"])
async def test_upload_error_carries_no_raw_exception_text(tmp_path, caplog, make, provider):
    local = tmp_path / "artifact.zip"
    local.write_bytes(b"PK")
    with caplog.at_level("DEBUG"):
        result = await make().upload(local, "/backups/artifact.zip")

    assert result.success is False
    _assert_clean(result.error)
    # Fixed category text since bead uhk8o (was the exception type name).
    assert result.error == f"{provider} request failed; see the server log for details"
    # The scrubbed chain is still logged.
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "outer-marker" in logged
    _assert_clean(logged)


@pytest.mark.asyncio
@pytest.mark.parametrize(("make", "provider"), [
    (_dropbox, "Dropbox"), (_onedrive, "OneDrive"),
], ids=["dropbox", "onedrive"])
async def test_connection_test_message_carries_no_raw_exception_text(make, provider):
    result = await make().test_connection()
    assert result.success is False
    _assert_clean(result.message)
    assert result.message.startswith(provider)


@pytest.mark.asyncio
async def test_onedrive_http_error_keeps_only_the_category(tmp_path):
    local = tmp_path / "artifact.zip"
    local.write_bytes(b"PK")
    result = await _onedrive(_http_401).upload(local, "/backups/artifact.zip")
    # A 401 is the credentials category since bead uhk8o (was the bare status).
    assert result.error == (
        "OneDrive did not accept the credentials; check them on the cloud target"
    )
    _assert_clean(result.error)


# ---------------------------------------------------------------------------
# S8-3: through the DBAS backup task's journal and notification writers
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_factory", [
    _dropbox,
    _onedrive,
    # Any adapter: the task scrubs the returned error again before storing it.
    lambda: MagicMock(upload=AsyncMock(return_value=__import__(
        "cloud_storage.types", fromlist=["UploadResult"]
    ).UploadResult(success=False, error=f"refused {REGISTERED} {UNREGISTERED_URL}"))),
], ids=["dropbox", "onedrive", "any_adapter"])
async def test_upload_failure_journal_and_notification_are_clean(
    test_engine, test_session, monkeypatch, tmp_path, adapter_factory,
):
    from sqlalchemy.orm import sessionmaker

    import database
    from models import JournalEntry
    from tests.tasks.test_dbas_backup_upload import _make_target, _run
    from tasks import dbas_backup
    from tasks.dbas_backup import DbasBackupTask

    monkeypatch.setattr(database, "_SessionLocal", sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False,
    ))
    target = _make_target(test_session, name="t-cloud")
    result, notify = await _run(
        dbas_backup, DbasBackupTask, Path(tmp_path) / "backups",
        {"cloud_targets": [{"cloud_target_id": target.id, "cloud_credential_version": 1}]},
        [adapter_factory()],
    )

    assert result.details["upload"]["run_result"] == "failed"
    test_session.expire_all()
    entries = test_session.query(JournalEntry).filter(
        JournalEntry.action_type == "cloud_upload_failed",
    ).all()
    assert entries
    for entry in entries:
        _assert_clean(entry.description)
    assert any("t-cloud" in entry.description for entry in entries)
    messages = [c.kwargs.get("message", "") for c in notify.await_args_list]
    assert messages
    for message in messages:
        _assert_clean(message)


def test_fail_target_comment_no_longer_claims_masking_at_source():
    source = (Path(__file__).resolve().parents[2] / "tasks" / "dbas_backup.py").read_text()
    assert "masked at source" not in source


# ---------------------------------------------------------------------------
# S8-4: the upstream refresh status in the stored M3U refresh error
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status", [
    f"weird {REGISTERED} {UNREGISTERED_URL}",
    "x" * 5000,
    {"nested": REGISTERED},
], ids=["secret", "huge", "non_string"])
def test_unknown_refresh_status_is_rendered_as_unknown(status):
    from tasks.m3u_refresh import refresh_status_label

    assert refresh_status_label(status) == "unknown"


@pytest.mark.parametrize("status", [
    "idle", "fetching", "parsing", "error", "success", "pending_setup", "disabled",
])
def test_known_refresh_status_is_kept(status):
    from tasks.m3u_refresh import refresh_status_label

    assert refresh_status_label(status) == status


@pytest.mark.asyncio
async def test_stored_refresh_timeout_error_carries_no_raw_status():
    from tests.tasks.test_hjtln12_scheduled_refresh_completion import (
        INITIAL,
        _run_dead_and_good,
    )

    stale = {"id": 1, "status": f"weird {REGISTERED} {UNREGISTERED_URL}",
             "updated_at": INITIAL}
    result, _watermark, _polls = await _run_dead_and_good(stale, stale)

    dead_errors = [e for e in result.details["errors"] if e.startswith("Dead:")]
    assert len(dead_errors) == 1
    _assert_clean(dead_errors[0])
    assert "no refresh was observed within 900s" in dead_errors[0]
    assert "unknown" in dead_errors[0]

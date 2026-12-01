"""bead enhancedchannelmanager-f88y3.12: ``routers/backup.py`` logs never carry
raw exception text.

WHAT WAS WRONG
--------------

f88y3.11 put the ``_exception_text_ast`` TEXT guard over ``routers/backup.py``
(what leaves the process in a response or an export), but not the 3hob5 LOG
guard. Run over this module, the log guard reported 51 hits across 46 log
calls: 40 passing an exception as a bare ``%s`` argument, and six
``logger.exception`` calls that re-attach the original, unscrubbed traceback
(five of them also passed the exception bare).
The exceptions in question include sqlite errors from the journal.db scrub
and the alert-method capture, merge and legacy carry-over around a restore,
OS errors naming temp paths, and task-engine failures when a DBAS restore is
scheduled. Any of them can quote text ECM did not write.

Each site now logs ``redact_exception_text(e)`` where it logged message
text (scrubbed, and rendered inside a ``try`` so an exception whose
``__str__`` raises cannot escape the ``except`` that logs it), and ``logger.error(..., redact_exception(e))`` (the whole chain,
scrubbed, as a normal argument) where it used ``logger.exception``, following
``test_channels_router_log_redaction`` and
``docs/security/credential-error-boundaries.md``.

WHAT THIS PINS
--------------

The log guard runs over this module and finds nothing. A sample of paths is
driven with an exception holding a REGISTERED secret and a credential URL (the
3hob5 fixture), and no captured ``routers.backup`` record carries any fragment
of either: the journal.db scrub, the free-disk check, the alert-method
capture/merge/carry-over reads, the restore's account capture, and the DBAS
restore scheduling route. The Dispatcharr section fetch was already redacted
by f88y3.11 and is pinned by its own test; it is re-checked here at the route
that builds the export.
"""
from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import routers.backup as backup_mod
from tests.security.test_channels_router_log_redaction import (
    REGISTERED,
    SECRETS,
    UNREGISTERED_URL,
    _error,
    _raw_exception_log_calls,
)

ROUTER_SOURCE = Path(__file__).resolve().parents[2] / "routers" / "backup.py"
SECRET_TEXT = f"marker {REGISTERED} {UNREGISTERED_URL}"


def _backup_records(caplog) -> list:
    return [r for r in caplog.records if r.name == "routers.backup"]


def _assert_logs_clean(caplog, expected_fragment: str) -> list[str]:
    """No ``routers.backup`` record carries a secret or a raw traceback, and
    the record for this failure is still written."""
    records = _backup_records(caplog)
    messages = [r.getMessage() for r in records]
    assert any(expected_fragment in m for m in messages), messages
    for record in records:
        message = record.getMessage()
        for secret in SECRETS:
            assert secret not in message, f"{secret!r} leaked: {message[:400]!r}"
        assert record.exc_info is None or record.exc_info == (None, None, None)
        assert record.exc_text is None
    return messages


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------
def test_no_backup_router_log_passes_a_raw_exception():
    assert _raw_exception_log_calls(ROUTER_SOURCE.read_text()) == []


# ---------------------------------------------------------------------------
# The journal.db scrub
# ---------------------------------------------------------------------------
def test_scrub_temp_cleanup_failure_is_scrubbed(tmp_path, caplog):
    src = tmp_path / "journal.db"
    src.write_bytes(b"not really sqlite")
    real_mkstemp = tempfile.mkstemp

    def _mkstemp(**kwargs):
        return real_mkstemp(dir=tmp_path, **kwargs)

    with patch.object(backup_mod.tempfile, "mkstemp", side_effect=_mkstemp), \
            patch.object(backup_mod, "_scrub_journal_db_in_place",
                         side_effect=backup_mod.BackupScrubError("fixed scrub failure")), \
            patch.object(Path, "unlink", side_effect=OSError(SECRET_TEXT)), \
            caplog.at_level("DEBUG", logger="routers.backup"):
        with pytest.raises(backup_mod.BackupScrubError):
            backup_mod._scrub_journal_db_to_temp(src)

    messages = _assert_logs_clean(caplog, "Could not remove the unscrubbed journal.db temp copy")
    assert any("marker" in m for m in messages), "the diagnostic survives the scrub"


def test_free_disk_check_failure_is_scrubbed(tmp_path, caplog):
    with patch.object(backup_mod.shutil, "disk_usage", side_effect=OSError(SECRET_TEXT)), \
            caplog.at_level("DEBUG", logger="routers.backup"):
        backup_mod._check_free_disk(tmp_path, 1)
    _assert_logs_clean(caplog, "Could not check free disk")


# ---------------------------------------------------------------------------
# An exception whose __str__ raises (security review R1)
# ---------------------------------------------------------------------------
# ``redact_log_diagnostic(str(e))`` evaluated ``str(e)`` before the redactor's
# own ``try``, so the log line itself raised from inside the ``except`` that
# was meant to absorb the failure, turning a best-effort warning into a crash.
class _UnprintableOSError(OSError):
    def __str__(self):
        raise RuntimeError(f"__str__ failed {SECRET_TEXT}")


class _UnprintableSqliteError(sqlite3.OperationalError):
    def __str__(self):
        raise RuntimeError(f"__str__ failed {SECRET_TEXT}")


def test_unprintable_exception_does_not_escape_the_free_disk_check(tmp_path, caplog):
    with patch.object(backup_mod.shutil, "disk_usage", side_effect=_UnprintableOSError()), \
            caplog.at_level("DEBUG", logger="routers.backup"):
        backup_mod._check_free_disk(tmp_path, 1)
    messages = _assert_logs_clean(caplog, "Could not check free disk")
    assert any("_UnprintableOSError" in m for m in messages)


def test_unprintable_exception_does_not_escape_the_carry_over_capture(tmp_path, caplog):
    journal = tmp_path / "journal.db"
    journal.write_bytes(b"")
    with patch.object(backup_mod.sqlite3, "connect", side_effect=_UnprintableSqliteError()), \
            caplog.at_level("DEBUG", logger="routers.backup"):
        assert backup_mod._capture_live_alert_method_rows(["discord"], journal) == []
    _assert_logs_clean(caplog, "Could not open journal.db to capture alert methods")


# ---------------------------------------------------------------------------
# journal.db alert-method capture, merge and legacy carry-over
# ---------------------------------------------------------------------------
_OPEN_FAILURES = [
    ("capture_configs", lambda p: backup_mod._capture_existing_alert_method_configs(p),
     "Could not open journal.db for pre-restore capture"),
    ("merge_creds", lambda p: backup_mod._merge_alert_method_creds_after_restore({}, p),
     "Could not open restored journal.db for cred merge"),
    ("carry_over_capture", lambda p: backup_mod._capture_live_alert_method_rows(["discord"], p),
     "Could not open journal.db to capture alert methods"),
    ("capture_auth_rows", lambda p: backup_mod._capture_existing_auth_rows(p),
     "Could not open journal.db to capture accounts"),
    ("reassert_auth_rows",
     lambda p: backup_mod._reassert_auth_rows_after_restore({"users": (["id"], [(1,)])}, p),
     "Could not open the restored journal.db to reinstate"),
]


@pytest.mark.parametrize(("call", "fragment"), [(c, f) for _, c, f in _OPEN_FAILURES],
                         ids=[i for i, _, _ in _OPEN_FAILURES])
def test_journal_open_failure_is_scrubbed(tmp_path, caplog, call, fragment):
    journal = tmp_path / "journal.db"
    journal.write_bytes(b"")
    with patch.object(backup_mod.sqlite3, "connect",
                      side_effect=sqlite3.OperationalError(SECRET_TEXT)), \
            caplog.at_level("DEBUG", logger="routers.backup"):
        call(journal)
    messages = _assert_logs_clean(caplog, fragment)
    assert any("marker" in m for m in messages)


def test_carry_over_read_failure_is_scrubbed(tmp_path, caplog):
    journal = tmp_path / "journal.db"
    journal.write_bytes(b"")
    conn = MagicMock()
    conn.execute.side_effect = sqlite3.DatabaseError(SECRET_TEXT)
    with patch.object(backup_mod.sqlite3, "connect", return_value=conn), \
            caplog.at_level("DEBUG", logger="routers.backup"):
        assert backup_mod._capture_live_alert_method_rows(["discord"], journal) == []
    _assert_logs_clean(caplog, "Could not read alert_methods for the legacy carry-over")


def test_capture_configs_read_failure_is_scrubbed(tmp_path, caplog):
    journal = tmp_path / "journal.db"
    journal.write_bytes(b"")
    conn = MagicMock()
    conn.cursor.return_value.execute.side_effect = sqlite3.DatabaseError(SECRET_TEXT)
    with patch.object(backup_mod.sqlite3, "connect", return_value=conn), \
            caplog.at_level("DEBUG", logger="routers.backup"):
        assert backup_mod._capture_existing_alert_method_configs(journal) == {}
    _assert_logs_clean(caplog, "Could not read alert_methods for pre-restore capture")


# ---------------------------------------------------------------------------
# The DBAS section fetch (already redacted by f88y3.11; re-checked here)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_dbas_section_fetch_failure_is_scrubbed(caplog):
    client = MagicMock()
    client.get_m3u_accounts = AsyncMock(side_effect=_error())
    with patch("routers.backup.get_client", return_value=client), \
            caplog.at_level("DEBUG", logger="routers.backup"):
        await backup_mod._gather_dispatcharr_sections({"m3u_accounts"})
    messages = _assert_logs_clean(caplog, "Failed to fetch m3u_accounts")
    assert any("cause-marker" in m for m in messages)


# ---------------------------------------------------------------------------
# Restore: scheduling a DBAS restore task
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_dbas_restore_schedule_failure_logs_a_scrubbed_chain(
    async_client, tmp_path, monkeypatch, caplog,
):
    monkeypatch.setattr(backup_mod, "_DBAS_RESTORE_TMP_DIR", tmp_path)
    with patch("task_engine.get_engine", side_effect=_error()), \
            caplog.at_level("DEBUG", logger="routers.backup"):
        files = {"file": ("artifact.zip", b"PK\x03\x04 body", "application/zip")}
        response = await async_client.post("/api/backup/restore-dbas", files=files)

    assert response.status_code == 500, response.text
    for secret in SECRETS:
        assert secret not in response.text
    messages = _assert_logs_clean(caplog, "Failed to schedule DBAS restore task")
    (logged,) = [m for m in messages if "Failed to schedule DBAS restore task" in m]
    # The traceback and the cause survive, scrubbed.
    assert "Traceback" in logged
    assert "outer-marker" in logged and "cause-marker" in logged
    # The temp upload is still cleaned up.
    assert list(tmp_path.glob("ecm-restore-*")) == []

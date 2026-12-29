"""A gate-aborted sync records the same outcome as its journal row (bead xyfdv).

Both run_sync gates, the freshness re-read and the destination-readback probe,
journal the cycle with ``result="aborted"``. The task wrapper then derived
``details.outcome`` from the report alone: an aborted APPLY matched
(``aborted``), but an aborted PREVIEW is ``is_dry_run=True`` with no outcome,
the same shape as a finished preview, so it recorded ``dry_run`` beside an
``aborted`` journal row. The only thing telling a gate abort apart from a
preview that lost a read later was free notes text.

Every case here runs the REAL ``run_sync``, captures the REAL journal row it
writes, and passes the REAL report to ``DbasSyncTask._result_from_report``, so
the two records are compared with each other rather than each with a literal.
"""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from routers import backup as backup_mod
from tasks import dbas_sync_engine as engine
from tasks.dbas_sync import DbasSyncTask
from tasks.dbas_sync_engine import run_sync
from tests.tasks.test_dbas_sync_destination_readable import (
    _http_error,
    _refusing_dest_client,
)
from tests.tasks.test_dbas_sync_engine import (
    _empty_dest_client,
    _source_client,
    _sync_target,
)

REVOKED = "credentials for sync target 'DR Box' (id=7) were revoked"


async def _run(tmp_path, *, confirm_apply: bool, gate: str | None, dest=None):
    """Run one real cycle; return (report, journalled after_value)."""
    if dest is None:
        dest = (
            _refusing_dest_client(_http_error(401))
            if gate == "destination_read"
            else _empty_dest_client()
        )
    freshness = REVOKED if gate == "freshness" else None
    with patch.object(backup_mod, "get_client", return_value=_source_client()), \
         patch.object(engine, "make_remote_client", return_value=dest), \
         patch.object(engine, "sync_freshness_reason", return_value=freshness), \
         patch.object(engine.journal, "log_entry") as log_entry:
        report = await run_sync(
            _sync_target(),
            confirm_apply=confirm_apply,
            session=MagicMock(),
            ledger_dir=tmp_path,
        )
    rows = [
        c.kwargs for c in log_entry.call_args_list
        if c.kwargs.get("category") == "sync_outbound"
        and c.kwargs.get("action_type") == "sync_run"
    ]
    assert len(rows) == 1, rows
    return report, rows[0]["after_value"]


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm_apply", [False, True], ids=["preview", "apply"])
@pytest.mark.parametrize("gate", ["freshness", "destination_read"])
async def test_gate_abort_outcome_matches_the_journal(tmp_path, gate, confirm_apply):
    report, journalled = await _run(tmp_path, confirm_apply=confirm_apply, gate=gate)

    assert journalled["result"] == "aborted"
    # The structured marker, not the notes text, says which gate stopped it.
    assert report.aborted_by_gate == gate
    assert report.model_dump(mode="json")["aborted_by_gate"] == gate

    result = DbasSyncTask()._result_from_report(datetime.now(UTC), report)
    assert result.details["outcome"] == journalled["result"]
    assert result.details["is_dry_run"] is (not confirm_apply)
    assert result.success is False


@pytest.mark.asyncio
async def test_finished_preview_still_records_dry_run(tmp_path):
    report, journalled = await _run(tmp_path, confirm_apply=False, gate=None)

    assert report.aborted_by_gate is None
    assert journalled["result"] == "dry_run"
    result = DbasSyncTask()._result_from_report(datetime.now(UTC), report)
    assert result.details["outcome"] == "dry_run"


@pytest.mark.asyncio
async def test_preview_that_loses_a_read_after_the_gates_is_not_gate_aborted(tmp_path):
    """Past both gates, a failed importer read marks the destination unread but
    the cycle completes: the journal says ``dry_run``, and so must the task."""
    dest = _empty_dest_client()
    dest.get_m3u_accounts = AsyncMock(side_effect=_http_error(503))

    report, journalled = await _run(
        tmp_path, confirm_apply=False, gate=None, dest=dest,
    )

    assert report.destination_unreadable is not None
    assert report.aborted_by_gate is None
    assert journalled["result"] == "dry_run"
    result = DbasSyncTask()._result_from_report(datetime.now(UTC), report)
    assert result.details["outcome"] == "dry_run"
    assert result.success is False

"""A preview that pre-flight refused is a failed preview (bead lfv4g).

PR #1049 made a pre-flight-refused APPLY report ``SYNC_PREFLIGHT_REFUSED`` /
``RESTORE_PREFLIGHT_REFUSED``. The same refusal on a DRY RUN still came back
``success=True`` with "would create 0" counts, which is the shape of a preview
that read the destination and found nothing to do. The sync Settings card
unlocks Apply on ``success`` and the restore modals unlock it on any dry-run
report, so a preview that predicted nothing offered to apply it.

These tests drive the real orchestrator into its pre-flight refusal (an entity
cap of zero), so the report under test is the one ``run_restore`` actually
returns. The guards next to them pin the two cases that must NOT change: a
preview that predicted changes, and a preview that predicted none because the
destination already matches.
"""

import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from dbas import restore_orchestrator
from dbas.restore_contracts import EntityType, RestoreReport
from tasks.dbas_sync import DbasSyncTask

# The restore cases run DbasRestoreTask, which reads only in-pool artifacts
# (bead iuf0f).
pytestmark = pytest.mark.usefixtures("restore_pool_is_tmp_path")

_real_run_restore = restore_orchestrator.run_restore


async def _refused_by_preflight(**kwargs):
    # run_dry_run passes max_entities_per_category itself, so override it in
    # the mapping rather than as a second keyword.
    return await _real_run_restore(**{**kwargs, "max_entities_per_category": 0})


async def _sync_preview(tmp_path, *, refuse: bool):
    from tasks import dbas_sync_engine as engine
    from tests.tasks.test_dbas_sync_destination_readable import _preview
    from tests.tasks.test_dbas_sync_engine import _empty_dest_client, _sync_target

    if not refuse:
        return await _preview(_sync_target(), _empty_dest_client(), tmp_path)
    with patch.object(engine, "run_restore", side_effect=_refused_by_preflight):
        return await _preview(_sync_target(), _empty_dest_client(), tmp_path)


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_preview_refused_by_preflight_is_a_failed_preview(tmp_path, caplog):
    report = await _sync_preview(tmp_path, refuse=True)
    assert report.is_dry_run is True
    assert report.preflight_refused is True
    assert report.destination_unreadable is None

    with caplog.at_level(logging.INFO, logger="tasks.dbas_sync"):
        result = DbasSyncTask()._result_from_report(datetime.now(UTC), report)

    assert result.success is False
    assert result.error == "SYNC_PREFLIGHT_REFUSED"
    assert result.completed_degraded is False
    assert result.details["is_dry_run"] is True
    # The run WAS a preview; the mode label stays true (bead c7ll3).
    assert result.details["outcome"] == "dry_run"
    assert result.details["sync_report"]["preflight_refused"] is True
    assert "mode=dry-run" in caplog.text


@pytest.mark.asyncio
async def test_sync_preview_refused_by_preflight_does_not_report_predictions(tmp_path):
    report = await _sync_preview(tmp_path, refuse=True)
    result = DbasSyncTask()._result_from_report(datetime.now(UTC), report)

    message = result.message.lower()
    assert "would create" not in message
    assert "dry-run complete" not in message
    assert "pre-flight refused" in message
    # The operator sees why, not only that it stopped.
    assert "more than the maximum of 0" in result.message


@pytest.mark.asyncio
async def test_sync_preview_that_passed_preflight_still_succeeds(tmp_path):
    report = await _sync_preview(tmp_path, refuse=False)
    assert report.preflight_refused is False

    result = DbasSyncTask()._result_from_report(datetime.now(UTC), report)

    assert result.success is True
    assert result.error is None
    assert result.details["outcome"] == "dry_run"
    assert result.message.startswith("Sync dry-run complete: would create ")
    assert result.success_count > 0


def test_sync_preview_that_predicts_no_changes_still_succeeds():
    """Nothing differs is a real answer from a destination that was read."""
    report = RestoreReport(is_dry_run=True)
    report.category(EntityType.M3U_ACCOUNT).would_skip = 3
    report.category(EntityType.CHANNEL).would_skip = 12

    result = DbasSyncTask()._result_from_report(datetime.now(UTC), report)

    assert result.success is True
    assert result.error is None
    assert result.success_count == 0
    assert result.skipped_count == 15
    assert "would create 0, update 0, skip 15" in result.message


# ---------------------------------------------------------------------------
# Archive restore
# ---------------------------------------------------------------------------


async def _restore_preview(tmp_path, caplog, *, refuse: bool):
    from tests.tasks.test_dbas_restore_task import _make_task, _write_artifact

    task = _make_task(_write_artifact(tmp_path), confirm_apply=False)
    run_restore = _refused_by_preflight if refuse else _real_run_restore
    with patch("dbas.restore_orchestrator.run_restore", side_effect=run_restore), \
         patch("dispatcharr_client.get_client", return_value=AsyncMock()), \
         caplog.at_level(logging.INFO, logger="tasks.dbas_restore"):
        return await task.execute()


@pytest.mark.asyncio
async def test_restore_preview_refused_by_preflight_is_a_failed_preview(tmp_path, caplog):
    result = await _restore_preview(tmp_path, caplog, refuse=True)

    restore_report = result.details["restore_report"]
    assert restore_report["preflight_refused"] is True
    assert restore_report["outcome"] is None
    assert result.details["is_dry_run"] is True
    assert result.success is False
    assert result.error == "RESTORE_PREFLIGHT_REFUSED"
    assert result.completed_degraded is False
    assert result.details["outcome"] == "dry_run"
    assert "mode=dry-run, outcome=dry_run" in caplog.text


@pytest.mark.asyncio
async def test_restore_preview_refused_by_preflight_does_not_report_predictions(
    tmp_path, caplog
):
    result = await _restore_preview(tmp_path, caplog, refuse=True)

    message = result.message.lower()
    assert "would create" not in message
    assert "dry-run complete" not in message
    assert "pre-flight refused" in message
    assert "more than the maximum of 0" in result.message


@pytest.mark.asyncio
async def test_restore_preview_that_passed_preflight_still_succeeds(tmp_path, caplog):
    result = await _restore_preview(tmp_path, caplog, refuse=False)

    assert result.details["restore_report"]["preflight_refused"] is False
    assert result.success is True
    assert result.error is None
    assert result.details["outcome"] == "dry_run"
    assert result.message.startswith("Dry-run complete: would create 1,")

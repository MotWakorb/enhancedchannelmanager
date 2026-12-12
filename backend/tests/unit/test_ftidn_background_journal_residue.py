"""Scheduled and background paths account for a journal row they could not write.

Bead ``enhancedchannelmanager-ftidn``, PO split of 2026-08-16. Every case
injects the failure at the call site's own ``journal.log_entry`` (it returns
``None`` on failure, which is the real contract) and drives the real path:

* RULE 2, upstream mutations: the smart-sort reorder after a probe, local
  retention deletion (PO 2026-09-14: a mutation warning on the existing
  completion alert), a landed cloud upload, an applied cross-instance sync,
  and the M3U/EPG refresh pollers. Inside a task run the count lands on the
  run, which amends the run's one completion alert
  (``tests/integration/test_ftidn_task_journal_residue.py``). Outside a run the
  path alerts itself, once.
* RULE 1, ECM's own execution: skipped runs, failed uploads, insecure-TLS
  audit rows and dry-run/aborted sync rows count as lifecycle residue on the
  run, and never alert.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import journal_residue


def _failing_journal():
    journal = MagicMock()
    journal.log_entry.return_value = None
    return journal


@pytest.fixture
def run():
    residue, token = journal_residue.open_run()
    yield residue
    journal_residue.close_run(token)


# -- Rule 2: smart sort after a probe ---------------------------------------

def _prober(channel_count: int = 1):
    from stream_prober import StreamProber

    client = AsyncMock()
    client.get_channels.return_value = {
        "results": [
            {"id": cid, "name": f"Channel {cid}", "streams": [20, 10]}
            for cid in range(1, channel_count + 1)
        ],
        "next": None,
    }
    prober = StreamProber(client=client, stream_sort_strategy="priority")
    prober._persist_probe_history = lambda: None
    stats = [
        SimpleNamespace(stream_id=20, stream_name="720p", probe_status="success", resolution="1280x720"),
        SimpleNamespace(stream_id=10, stream_name="1080p", probe_status="success", resolution="1920x1080"),
    ]
    session = MagicMock()
    session.__enter__.return_value.query.return_value.filter.return_value.all.return_value = stats
    return prober, client, session


class TestSmartSortAfterProbe:

    @pytest.mark.asyncio
    async def test_inside_a_run_the_lost_row_rides_on_the_run(self, run):
        prober, client, session = _prober()
        notify = AsyncMock()
        with patch("stream_prober.get_session", return_value=session), \
             patch("stream_prober.journal", _failing_journal()), \
             patch("services.notification_service.create_notification_internal", notify):
            reordered = await prober._auto_reorder_channels_for_streams([20])

        client.update_channel.assert_awaited_once_with(1, {"streams": [10, 20]})
        assert len(reordered) == 1
        assert run.mutation == 1
        assert run.mutation_contexts == ["smart_sort channel 1"]
        notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_outside_a_run_many_lost_rows_raise_exactly_one_warning(self):
        """Review B1: a UI-started probe is not a task run. Five channels whose
        rows are lost must produce ONE aggregated alert, not five."""
        prober, client, session = _prober(channel_count=5)
        notify = AsyncMock()
        with patch("stream_prober.get_session", return_value=session), \
             patch("stream_prober.journal", _failing_journal()), \
             patch("services.notification_service.create_notification_internal", notify):
            reordered = await prober._auto_reorder_channels_for_streams([20])

        assert len(reordered) == 5
        assert client.update_channel.await_count == 5
        notify.assert_awaited_once()
        kwargs = notify.await_args.kwargs
        assert kwargs["notification_type"] == "warning"
        assert kwargs["send_alerts"] is True
        assert kwargs["message"].startswith("5 Journal row(s)")

    @pytest.mark.asyncio
    async def test_a_probe_with_a_notification_amends_it_and_sends_nothing_else(self):
        """The probe's own completion notification carries the residue, the way
        the M3U and EPG pollers amend theirs."""
        prober, _client, session = _prober(channel_count=3)
        prober._probe_notification_id = 77
        prober._notification_update_callback = AsyncMock()
        notify = AsyncMock()
        send_alert = AsyncMock()
        with patch("stream_prober.get_session", return_value=session), \
             patch("stream_prober.journal", _failing_journal()), \
             patch("services.notification_service.create_notification_internal", notify), \
             patch("alert_methods.send_alert", send_alert):
            await prober._auto_reorder_channels_for_streams([20])
            await prober._finalize_probe_notification(send_alerts=True)

        notify.assert_not_awaited()
        update = prober._notification_update_callback.await_args.kwargs
        assert update["notification_type"] == "warning"
        assert "3 Journal row(s) recording changes this run made could not be written" in update["message"]
        send_alert.assert_awaited_once()
        assert send_alert.await_args.kwargs["notification_type"] == "warning"
        assert "3 Journal row(s)" in send_alert.await_args.kwargs["message"]

    @pytest.mark.asyncio
    async def test_a_cancelled_probe_still_raises_one_warning(self):
        """Cancellation deletes the probe notification, so the residue cannot
        ride on it; it is raised once instead."""
        prober, _client, session = _prober(channel_count=2)
        prober._probe_notification_id = 77
        prober._notification_update_callback = AsyncMock()
        prober._notification_delete_by_source_callback = AsyncMock()
        notify = AsyncMock()
        with patch("stream_prober.get_session", return_value=session), \
             patch("stream_prober.journal", _failing_journal()), \
             patch("services.notification_service.create_notification_internal", notify):
            await prober._auto_reorder_channels_for_streams([20])
            prober._probe_cancelled = True
            await prober._finalize_probe_notification(send_alerts=True)

        notify.assert_awaited_once()
        assert notify.await_args.kwargs["message"].startswith("2 Journal row(s)")

    # Confirmation review: a locked DB is the usual reason journal writes fail,
    # and the notification store shares it, so the callbacks fail together.

    @pytest.mark.asyncio
    async def test_a_cancelled_probe_whose_delete_raises_still_raises_one_warning(self):
        prober, _client, session = _prober(channel_count=2)
        prober._probe_notification_id = 77
        prober._notification_update_callback = AsyncMock()
        prober._notification_delete_by_source_callback = AsyncMock(
            side_effect=RuntimeError("database is locked"),
        )
        notify = AsyncMock()
        with patch("stream_prober.get_session", return_value=session), \
             patch("stream_prober.journal", _failing_journal()), \
             patch("services.notification_service.create_notification_internal", notify):
            await prober._auto_reorder_channels_for_streams([20])
            prober._probe_cancelled = True
            await prober._finalize_probe_notification(send_alerts=True)

        notify.assert_awaited_once()
        assert notify.await_args.kwargs["message"].startswith("2 Journal row(s)")

    @pytest.mark.asyncio
    async def test_a_probe_whose_update_raises_still_raises_one_warning(self):
        prober, _client, session = _prober(channel_count=3)
        prober._probe_notification_id = 77
        prober._notification_update_callback = AsyncMock(
            side_effect=RuntimeError("database is locked"),
        )
        notify = AsyncMock()
        send_alert = AsyncMock()
        with patch("stream_prober.get_session", return_value=session), \
             patch("stream_prober.journal", _failing_journal()), \
             patch("services.notification_service.create_notification_internal", notify), \
             patch("alert_methods.send_alert", send_alert):
            await prober._auto_reorder_channels_for_streams([20])
            await prober._finalize_probe_notification(send_alerts=True)

        # The amended alert never went out, so exactly one fallback does.
        send_alert.assert_not_awaited()
        notify.assert_awaited_once()
        assert notify.await_args.kwargs["message"].startswith("3 Journal row(s)")

    @pytest.mark.asyncio
    async def test_a_probe_whose_alert_dispatch_raises_still_raises_one_warning(self):
        prober, _client, session = _prober(channel_count=2)
        prober._probe_notification_id = 77
        prober._notification_update_callback = AsyncMock()
        notify = AsyncMock()
        send_alert = AsyncMock(side_effect=RuntimeError("smtp down"))
        with patch("stream_prober.get_session", return_value=session), \
             patch("stream_prober.journal", _failing_journal()), \
             patch("services.notification_service.create_notification_internal", notify), \
             patch("alert_methods.send_alert", send_alert):
            await prober._auto_reorder_channels_for_streams([20])
            await prober._finalize_probe_notification(send_alerts=True)

        notify.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancelled", [False, True])
    async def test_no_callback_failure_means_no_second_alert(self, cancelled):
        prober, _client, session = _prober(channel_count=2)
        prober._probe_notification_id = 77
        prober._notification_update_callback = AsyncMock()
        prober._notification_delete_by_source_callback = AsyncMock()
        notify = AsyncMock()
        send_alert = AsyncMock()
        with patch("stream_prober.get_session", return_value=session), \
             patch("stream_prober.journal", _failing_journal()), \
             patch("services.notification_service.create_notification_internal", notify), \
             patch("alert_methods.send_alert", send_alert):
            await prober._auto_reorder_channels_for_streams([20])
            prober._probe_cancelled = cancelled
            await prober._finalize_probe_notification(send_alerts=True)

        alerts = notify.await_count + send_alert.await_count
        assert alerts == 1, (notify.await_args_list, send_alert.await_args_list)

    @pytest.mark.asyncio
    async def test_a_written_row_raises_nothing(self, run):
        prober, _client, session = _prober()
        notify = AsyncMock()
        with patch("stream_prober.get_session", return_value=session), \
             patch("stream_prober.journal"), \
             patch("services.notification_service.create_notification_internal", notify):
            await prober._auto_reorder_channels_for_streams([20])
        assert run.total == 0
        notify.assert_not_awaited()


# -- Rule 2: retention deletion ----------------------------------------------

def test_local_retention_counts_every_unrecorded_deletion(tmp_path, monkeypatch, run):
    from dbas import retention

    now = datetime(2026, 8, 1, 12, 0, 0, tzinfo=timezone.utc)
    backups = tmp_path / "backups"
    backups.mkdir()
    for days in range(4):
        stamp = (now - timedelta(days=days)).strftime("%Y-%m-%d_%H%M%S")
        (backups / f"ecm-backup-{stamp}.zip").write_bytes(b"zip")
    monkeypatch.setattr(retention, "BACKUPS_DIR", backups)
    monkeypatch.setattr(retention, "journal", _failing_journal())

    result = retention.prune_local_backups(
        verified_success=True, last_n=1, max_age_days=30, now=now,
    )

    # The deletions are untouched; each lost row is a mutation on the run.
    assert result["deleted"] == 3
    assert run.mutation == 3
    assert run.lifecycle == 0


# -- Rule 2 and rule 1: backup uploads, insecure audit, sync -----------------

class TestBackupAndSyncRows:

    def test_a_landed_upload_is_a_mutation_and_a_failed_one_is_not(self, run):
        from tasks.dbas_backup import DbasBackupTask

        ok = SimpleNamespace(success=True)
        with patch("tasks.dbas_backup.journal", _failing_journal()):
            DbasBackupTask._audit_upload(None, 4, "S3", "s3", True, ok, ok, False)
            DbasBackupTask._audit_upload(None, 4, "S3", "s3", False, ok, ok, False)
            DbasBackupTask._audit_insecure(None, 4, "S3", "s3")
        assert (run.mutation, run.lifecycle) == (1, 2)

    @pytest.mark.asyncio
    async def test_skipped_and_failed_backup_rows_are_lifecycle(self, run):
        from tasks.dbas_backup import DbasBackupTask

        task = DbasBackupTask()
        with patch("tasks.dbas_backup.journal", _failing_journal()), \
             patch("tasks.dbas_backup.create_notification_internal", new=AsyncMock()):
            result = await task._abort_skip(datetime.utcnow(), "no target")
            await task._fail_target(4, "S3", "refused", "s3")
        assert result.success is False
        assert (run.mutation, run.lifecycle) == (0, 2)

    @pytest.mark.parametrize(
        ("confirm_apply", "dry_run", "aborted", "kind"),
        [
            (True, False, None, "mutation"),
            (False, True, None, "lifecycle"),
            (True, False, "destination unreadable", "lifecycle"),
        ],
    )
    def test_sync_run_row_is_a_mutation_only_when_it_applied(
        self, run, confirm_apply, dry_run, aborted, kind,
    ):
        from tasks import dbas_sync_engine

        report = SimpleNamespace(
            categories=[], outcome=SimpleNamespace(value="success"),
            is_dry_run=dry_run, provider_credential_transmission_details=[],
        )
        target = SimpleNamespace(id=9, name="Peer", insecure=False)
        with patch.object(dbas_sync_engine, "journal", _failing_journal()):
            dbas_sync_engine._journal_sync_run(
                target, report, confirm_apply=confirm_apply, aborted_reason=aborted,
            )
        assert getattr(run, kind) == 1
        assert run.total == 1

    def test_insecure_sync_cycle_row_is_lifecycle(self, run):
        from tasks import dbas_sync_client

        with patch.object(dbas_sync_client, "journal", _failing_journal()):
            dbas_sync_client.audit_insecure_cycle(9, "Peer")
        assert (run.mutation, run.lifecycle) == (0, 1)

    @pytest.mark.asyncio
    async def test_a_skipped_sync_is_lifecycle(self, run):
        from tasks.dbas_sync import DbasSyncTask

        task = DbasSyncTask()
        with patch("tasks.dbas_sync.journal", _failing_journal()), \
             patch("tasks.dbas_sync.create_notification_internal", new=AsyncMock()):
            await task._emit_abort("credentials rotated")
        assert (run.mutation, run.lifecycle) == (0, 1)

    @pytest.mark.asyncio
    async def test_a_suppressed_pipeline_run_is_lifecycle(self, run):
        from tasks.channel_pipeline import ChannelPipelineTask

        task = ChannelPipelineTask()
        with patch("tasks.channel_pipeline.journal", _failing_journal()), \
             patch("services.notification_service.create_notification_internal", new=AsyncMock()):
            result = await task._handle_suppressed(
                "circuit_breaker", datetime.utcnow(),
                refresh_at="2026-01-02T00:00:00+00:00", rule_names=["R1"],
            )
        assert result.success is True
        assert (run.mutation, run.lifecycle) == (0, 1)


# -- Rule 2: refresh pollers amend their own alert ---------------------------

class TestRefreshPollers:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("journal_fails", [True, False])
    async def test_m3u_refresh_alert_carries_the_lost_row(self, journal_fails):
        from routers import m3u as m3u_router

        client = MagicMock()
        client.get_m3u_account = AsyncMock(return_value={"id": 1, "updated_at": "2026-08-05T12:00:00Z"})
        send_alert = AsyncMock()
        journal = _failing_journal() if journal_fails else MagicMock()
        with patch.object(m3u_router, "get_client", return_value=client), \
             patch.object(m3u_router, "get_cache", return_value=MagicMock()), \
             patch.object(m3u_router, "send_alert", new=send_alert), \
             patch.object(m3u_router, "send_immediate_digest", new=AsyncMock()), \
             patch.object(m3u_router, "journal", journal), \
             patch.object(m3u_router, "_advance_refresh_watermark", MagicMock()), \
             patch.object(m3u_router, "_capture_m3u_changes_after_refresh", new=AsyncMock()), \
             patch.object(m3u_router, "_rebind_restore_placeholders", new=AsyncMock()), \
             patch.object(m3u_router, "_reconcile_profiles_after_refresh", new=AsyncMock(return_value=None)), \
             patch.object(m3u_router.asyncio, "sleep", new=AsyncMock()):
            await m3u_router._poll_m3u_refresh_completion(1, "Provider XC", None)

        send_alert.assert_awaited_once()
        kwargs = send_alert.await_args.kwargs
        if journal_fails:
            assert kwargs["notification_type"] == "warning"
            assert "could not be written" in kwargs["message"]
            assert kwargs["message"].startswith("Successfully refreshed M3U account 'Provider XC'")
        else:
            assert kwargs["notification_type"] == "success"
            assert "Journal" not in kwargs["message"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("journal_fails", [True, False])
    async def test_epg_refresh_alert_carries_the_lost_row(self, journal_fails):
        from routers.epg import _poll_epg_refresh_completion

        client = AsyncMock()
        client.get_epg_source.return_value = {"id": 1, "name": "XMLTV", "updated_at": "2026-06-30T12:00:00Z"}
        send_alert = AsyncMock()
        journal = _failing_journal() if journal_fails else MagicMock()
        with patch("routers.epg.get_client", return_value=client), \
             patch("routers.epg.asyncio.sleep", new=AsyncMock()), \
             patch("routers.epg.send_alert", new=send_alert), \
             patch("routers.epg.journal", journal):
            await _poll_epg_refresh_completion(1, "XMLTV", "2026-06-30T11:00:00Z")

        send_alert.assert_awaited_once()
        kwargs = send_alert.await_args.kwargs
        if journal_fails:
            assert kwargs["notification_type"] == "warning"
            assert "could not be written" in kwargs["message"]
        else:
            assert kwargs["notification_type"] == "success"

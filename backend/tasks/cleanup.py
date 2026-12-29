"""
Cleanup Task.

Scheduled task to clean up old data:
- Probe history
- Task execution history
- Journal entries
- ChannelPipelineExecution BLOB columns (bd-ia28g)
- health_checks rows (bd-ia28g)
- Notifications (bd-ia28g)
- ChannelPipelineSnapshot rows (ADR-010 §D7 / uc51o.3)
- M3USnapshot and M3UChangeLog rows (bd-wehek), and the snapshots and
  change-log rows of M3U accounts no longer in Dispatcharr (beads e75e9,
  s9k0z)
- UniqueClientConnection rows (bd-1wi3y)
- Orphaned data
"""
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, inspect, select, text, update
from sqlalchemy.orm import aliased

from config import (
    DEFAULT_M3U_CHANGE_LOG_DAYS,
    DEFAULT_M3U_SNAPSHOT_DAYS,
    DEFAULT_UNIQUE_CLIENT_CONNECTION_DAYS,
)
from database import get_session, vacuum_if_space_allows
from journal import rollback_held_execution_ids
from log_utils import redact_exception, stored_exception_text
from models import (
    ChannelPipelineExecution,
    ChannelPipelineSnapshot,
    JournalEntry,
    M3UAccountBaseline,
    M3UChangeLog,
    M3USnapshot,
    Notification,
    StreamStats,
    TaskExecution,
    UniqueClientConnection,
    journal_purgeable,
)
from operator_names import REMOVED_M3U_ACCOUNT, usable_name
from task_scheduler import TaskScheduler, TaskResult, ScheduleConfig, ScheduleType
from task_registry import register_task
from services.event_sync_review_store import (
    EVENT_SYNC_REVIEW_PURGE_BATCH_SIZE,
    purge_stale_pending_reviews,
    validate_review_retention_days,
)

logger = logging.getLogger(__name__)


def _prune_m3u_snapshots(session, cutoff: datetime) -> int:
    """Delete ``m3u_snapshots`` rows older than ``cutoff``, keeping each
    account's newest snapshot whatever its age (bead qbd8j).

    The change detector diffs every refresh against the account's latest
    snapshot by ``snapshot_time`` (``M3UChangeDetector.get_latest_snapshot``).
    A provider that has not changed within the window has only old
    snapshots; deleting all of them leaves the next refresh without a
    baseline, and it then logs every group as added.

    A row is deleted only when it is past the cutoff AND the same account has
    a strictly newer snapshot, so the newest always survives. Two rows tied
    at an account's newest ``snapshot_time`` both survive; that keeps
    whichever one the detector reads, and ``snapshot_time`` is written with
    microsecond precision, so ties do not occur in practice. The correlated
    EXISTS is an index seek on ``idx_m3u_snapshot_account_time``
    (account, snapshot_time), and the outer scan uses
    ``idx_m3u_snapshot_time``, so no extra index is needed.

    Returns the number of rows deleted. The caller commits.
    """
    newer = aliased(M3USnapshot)
    has_newer = (
        select(newer.id)
        .where(
            newer.m3u_account_id == M3USnapshot.m3u_account_id,
            newer.snapshot_time > M3USnapshot.snapshot_time,
        )
        .exists()
    )
    return session.query(M3USnapshot).filter(
        M3USnapshot.snapshot_time < cutoff,
        has_newer,
    ).delete(synchronize_session=False)


#: Bound on the Dispatcharr account-list request; a cleanup pass must not hang.
DISPATCHARR_ACCOUNT_LIST_TIMEOUT_SECONDS = 60


async def _fetch_dispatcharr_m3u_accounts():
    """Dispatcharr's M3U account list, as ``GET /api/m3u/accounts/`` returns it.

    Raises when Dispatcharr is not configured, the request fails, the status
    is not 2xx (``raise_for_status``), the body is not JSON, or the request
    outlasts ``DISPATCHARR_ACCOUNT_LIST_TIMEOUT_SECONDS``.
    """
    from dispatcharr_client import get_client

    client = get_client()
    if not client.settings.is_configured():
        raise RuntimeError("Dispatcharr is not configured")
    return await asyncio.wait_for(
        client.get_m3u_accounts(), timeout=DISPATCHARR_ACCOUNT_LIST_TIMEOUT_SECONDS,
    )


def _complete_account_ids(accounts) -> tuple[Optional[set[int]], Optional[str]]:
    """The account ids in a Dispatcharr account list, or why it is not usable.

    Returns ``(ids, None)`` for a list ECM can treat as complete, else
    ``(None, reason)``. Dispatcharr's ``M3UAccountViewSet`` sets no pagination
    and its REST settings set no default paginator (checked against Dispatcharr
    9914e65), so the endpoint returns one bare JSON list of every account.
    Anything else (a paged ``{"results": ...}`` envelope, null, an entry
    without an integer id) cannot be proven complete. An empty list is
    refused too: a Dispatcharr with no accounts and one returning nothing by
    mistake look the same.
    """
    if not isinstance(accounts, list):
        return None, "Dispatcharr's account list was not a complete list"
    if not accounts:
        return None, "Dispatcharr returned an empty account list"
    ids: set[int] = set()
    for account in accounts:
        account_id = account.get("id") if isinstance(account, dict) else None
        if type(account_id) is not int or account_id <= 0:
            return None, "an entry in Dispatcharr's account list has no account id"
        ids.add(account_id)
    return ids, None


def _removed_accounts_phrase(names: list[Optional[str]]) -> str:
    """``'Beta TV', 'Gamma' and an account removed in Dispatcharr``.

    Accounts with no recorded name are counted, never shown by id.
    """
    named = [f"'{name}'" for name in names if name]
    unnamed = len(names) - len(named)
    if unnamed == 1:
        named.append(REMOVED_M3U_ACCOUNT)
    elif unnamed > 1:
        named.append(f"{unnamed} accounts removed in Dispatcharr")
    if len(named) == 1:
        return named[0]
    return f"{', '.join(named[:-1])} and {named[-1]}"


async def _remove_deleted_account_snapshots(session) -> dict:
    """Delete the M3U snapshots (bead e75e9) and change-log rows (bead s9k0z)
    of accounts that are no longer in Dispatcharr.

    Acts only on a list ``_complete_account_ids`` accepts, and refuses one
    that shares no account with ECM's records: a Dispatcharr that answers
    with none of them is more likely a different or reset server than one
    whose every provider was deleted. Only accounts ECM had recorded before
    the list was requested are candidates, so an account created and
    captured while the request was in flight is not mistaken for a deleted
    one. The accounts'
    ``m3u_account_baselines`` rows are kept: if an account judged gone is in
    fact still in Dispatcharr, its next capture is then a lost baseline,
    stored quietly, rather than every group and stream logged as added.

    Returns ``{"deleted": int, "change_logs_deleted": int, "removed": [names],
    "not_checked": reason}``; ``reason`` is None when the list was used. The
    caller commits.
    """
    outcome = {"deleted": 0, "change_logs_deleted": 0, "removed": [], "not_checked": None}
    # Read before the request: see the docstring on accounts captured meanwhile.
    # idx_m3u_snapshot_account_time and idx_m3u_change_account cover both reads.
    known = {
        row[0] for row in session.query(M3USnapshot.m3u_account_id).distinct()
    } | {
        row[0] for row in session.query(M3UChangeLog.m3u_account_id).distinct()
    }
    if not known:
        return outcome
    # The reads above opened a transaction; end it before the network wait.
    session.commit()

    try:
        accounts = await _fetch_dispatcharr_m3u_accounts()
    except Exception as exc:  # noqa: BLE001 - any failure means no complete list
        logger.warning(
            "[cleanup] Not removing M3U data of accounts deleted in Dispatcharr: "
            "the account list could not be fetched: %s",
            redact_exception(exc),
        )
        outcome["not_checked"] = "Dispatcharr's account list could not be fetched"
        return outcome

    present, reason = _complete_account_ids(accounts)
    if present is not None and not known & present:
        reason = (
            f"none of the {len(known)} accounts ECM has M3U change data for is in "
            "Dispatcharr's account list"
        )
        present = None
    if present is None:
        logger.warning(
            "[cleanup] Not removing M3U data of accounts deleted in Dispatcharr: %s",
            reason,
        )
        outcome["not_checked"] = reason
        return outcome

    gone = sorted(known - present)
    if not gone:
        return outcome
    names = {
        row.m3u_account_id: row.account_name
        for row in session.query(M3UAccountBaseline).filter(
            M3UAccountBaseline.m3u_account_id.in_(gone),
        )
    }
    snapshot_rows = dict(
        session.query(M3USnapshot.m3u_account_id, func.count(M3USnapshot.id))
        .filter(M3USnapshot.m3u_account_id.in_(gone))
        .group_by(M3USnapshot.m3u_account_id)
        .all()
    )
    change_rows = dict(
        session.query(M3UChangeLog.m3u_account_id, func.count(M3UChangeLog.id))
        .filter(M3UChangeLog.m3u_account_id.in_(gone))
        .group_by(M3UChangeLog.m3u_account_id)
        .all()
    )
    # Change rows first, so the snapshot delete has no ON DELETE SET NULL
    # updates to make on them.
    outcome["change_logs_deleted"] = session.query(M3UChangeLog).filter(
        M3UChangeLog.m3u_account_id.in_(gone),
    ).delete(synchronize_session=False)
    outcome["deleted"] = session.query(M3USnapshot).filter(
        M3USnapshot.m3u_account_id.in_(gone),
    ).delete(synchronize_session=False)
    removed = [
        account_id for account_id in gone
        if snapshot_rows.get(account_id) or change_rows.get(account_id)
    ]
    outcome["removed"] = [usable_name(names.get(account_id)) for account_id in removed]
    logger.info(
        "[cleanup] Removed %s m3u_snapshots and %s m3u_change_logs of %s "
        "account(s) no longer in Dispatcharr (ids %s)",
        outcome["deleted"], outcome["change_logs_deleted"], len(removed), removed,
    )
    return outcome

@register_task
class CleanupTask(TaskScheduler):
    """
    Task to clean up old data from the database.

    Configuration options (stored in task config JSON):
    - probe_history_days: Keep probe history for this many days (default: 30)
    - task_history_days: Keep task execution history for this many days (default: 30)
    - journal_days: Keep journal entries for this many days (default: 90).
      A Channel Pipeline run whose rollback is incomplete keeps the journal
      rows its retry reads until the rollback completes (bead hjtln.35).
    - auto_creation_blob_days: NULL out ChannelPipelineExecution BLOB columns
      older than this many days (default: 30) — see bd-ia28g
    - health_checks_days: Delete health_checks rows older than this many days
      (default: 7) — see bd-ia28g
    - notifications_days: Delete notifications older than this many days
      (default: 30) — see bd-ia28g; uses ``expires_at`` if set, else ``created_at``
    - event_sync_review_retention_days: Delete stale pending Event Sync review
      rows after this many days (default: 0, disabled; valid: 0 or 1-3650)
    - vacuum_db: Run VACUUM after cleanup (default: True)

    ChannelPipelineSnapshot retention (ADR-010 §D7, uc51o.3) is bounded by TWO
    config knobs read from the global Settings (config.py), whichever fires
    first — NOT from this task's own config, so they sit alongside the other
    ``auto_creation_*`` settings and are operator-configurable there:
    - auto_creation_snapshot_days (default 30): age window — prune snapshots
      older than this many days by ``snapshot_time``.
    - auto_creation_snapshot_max (default 50): count cap — keep at most this
      many newest snapshots; older ones pruned regardless of age. This bounds
      the hourly-refresh worst case (50 x up-to-3 MB ~= 150 MB ceiling)
      independent of the age window.
    The prune runs BEFORE the VACUUM step so the freed pages are reclaimed in
    the same maintenance pass. Snapshot counts are bounded (tens, not millions)
    by the count cap, so a single DELETE is fine (no batched-delete-to-dodge-
    the-write-lock concern — ADR-010 §D7).

    M3USnapshot / M3UChangeLog retention (bd-wehek / bd-f9gd8 DBA spike) is
    age-based, from the global Settings (config.py):
    - m3u_snapshot_days (default 30): prune m3u_snapshots rows older than this
      by ``snapshot_time``, except each account's newest snapshot, which is
      always kept (bead qbd8j; see ``_prune_m3u_snapshots``).
    - m3u_change_log_days (default 90): prune m3u_change_logs rows older than
      this by ``change_time``.
    Both prune steps run BEFORE the VACUUM step (steps 8 and 9 below). Step 8
    also removes the snapshots and change-log rows of accounts no longer in
    Dispatcharr, when Dispatcharr returns a complete account list (beads
    e75e9, s9k0z; see ``_remove_deleted_account_snapshots``).

    UniqueClientConnection retention (bd-1wi3y / bd-f9gd8 DBA spike) is
    age-only, from the global Settings (config.py):
    - unique_client_connection_days (default 90): prune rows older than this
      by ``connected_at``.
    Runs BEFORE the VACUUM step (step 9 below).

    Retention rationale (bd-dmu8w): the journal default is 90 days because
    bulk auto-creation now produces per-entity rows (bd-91mcq), amplifying
    journal growth N-fold per run. 90 days is the documented hot-retention
    window and matches ``journal.purge_old_entries``' own default. Operators
    who need a longer audit trail should override this via the task config.

    Retention rationale (bd-ia28g, per bd-p5b8i DBA spike re-attribution):
    auto_creation_executions BLOBs were 77% of the operator DB (127MB / 165MB);
    health_checks was 14% (20MB / 53k rows); notifications 2.2MB. None had
    retention. The bd-f9gd8 spike's session_telemetry headline was the wrong
    target — session_telemetry has its own retention via StatsV2RollupTask
    (bd-7i2vv). This task now covers the three actual large tables.

    The auto_creation_executions prune NULLs out only the four large BLOB
    columns (execution_log, dry_run_results, created_entities,
    modified_entities) — the summary row (id, task_id, status, started_at,
    completed_at, statistics counts) is preserved for audit history per DBA
    recommendation. Operators keep their "what ran when, what was the result"
    audit trail while the multi-MB per-row payloads age out.
    """

    task_id = "cleanup"
    task_name = "Database Cleanup"
    task_description = (
        "Clean up old probe history, task execution history, journal entries, "
        "and configured retained data"
    )

    def __init__(self, schedule_config: Optional[ScheduleConfig] = None):
        # bd-ygoqr (follow-up to bd-f9gd8 DBA spike): fresh installs now default
        # the cleanup task to CRON (Sunday 02:00 UTC), not MANUAL. Without this
        # default, a long-running install never runs the journal/task-execution
        # prune unless the operator explicitly schedules it from the UI — and
        # the journal grows unboundedly (bd-dmu8w noted the 90d hot window but
        # could not enforce it without a default schedule).
        #
        # Existing operators who have explicitly set their own ScheduleConfig
        # (persisted in the ScheduledTask DB row) are NOT clobbered: see
        # `task_registry.TaskRegistry.sync_from_database` — it reconstructs
        # `ScheduleConfig` from the DB row and passes it as `schedule_config`
        # here, so this `if schedule_config is None` branch is hit ONLY on
        # fresh installs that have no DB row yet.
        if schedule_config is None:
            schedule_config = ScheduleConfig(
                schedule_type=ScheduleType.CRON,
                cron_expression="0 2 * * 0",  # Weekly on Sunday at 02:00 UTC
            )
        super().__init__(schedule_config)

        # Task-specific config - retention periods in days
        self.probe_history_days: int = 30
        self.task_history_days: int = 30
        # bd-dmu8w: 90 days hot retention for journal entries.
        # See class docstring for rationale.
        self.journal_days: int = 90
        # bd-ia28g: see class docstring for the DBA spike re-attribution
        # that motivated these three new retention blocks.
        self.auto_creation_blob_days: int = 30
        self.health_checks_days: int = 7
        self.notifications_days: int = 30
        self.event_sync_review_retention_days: int = 0
        self.vacuum_db: bool = True

    @staticmethod
    def _reverts_in_progress() -> list[int]:
        """Executions whose rollback or snapshot restore is in flight
        (bead hjtln.19, review F3). The claim set lives in this process."""
        from channel_pipeline_engine import _REVERTS_IN_PROGRESS

        return sorted(_REVERTS_IN_PROGRESS)

    def get_config(self) -> dict:
        """Get cleanup task configuration."""
        return {
            "probe_history_days": self.probe_history_days,
            "task_history_days": self.task_history_days,
            "journal_days": self.journal_days,
            "auto_creation_blob_days": self.auto_creation_blob_days,
            "health_checks_days": self.health_checks_days,
            "notifications_days": self.notifications_days,
            "event_sync_review_retention_days": self.event_sync_review_retention_days,
            "vacuum_db": self.vacuum_db,
        }

    def update_config(self, config: dict) -> None:
        """Update cleanup task configuration."""
        if "probe_history_days" in config:
            self.probe_history_days = config["probe_history_days"]
        if "task_history_days" in config:
            self.task_history_days = config["task_history_days"]
        if "journal_days" in config:
            self.journal_days = config["journal_days"]
        if "auto_creation_blob_days" in config:
            self.auto_creation_blob_days = config["auto_creation_blob_days"]
        if "health_checks_days" in config:
            self.health_checks_days = config["health_checks_days"]
        if "notifications_days" in config:
            self.notifications_days = config["notifications_days"]
        if "event_sync_review_retention_days" in config:
            self.event_sync_review_retention_days = validate_review_retention_days(
                config["event_sync_review_retention_days"]
            )
        if "vacuum_db" in config:
            self.vacuum_db = config["vacuum_db"]

    @classmethod
    def validate_run_parameters(cls, parameters: dict | None) -> None:
        """Validate destructive retention overrides before task activation."""
        if parameters and "event_sync_review_retention_days" in parameters:
            validate_review_retention_days(
                parameters["event_sync_review_retention_days"]
            )

    validate_schedule_parameters = validate_run_parameters

    async def execute(self) -> TaskResult:
        """Execute the cleanup task."""
        started_at = datetime.utcnow()
        deleted_counts = {}
        errors = []
        deleted_accounts = {"removed": [], "not_checked": None}
        removed_accounts_phrase = None

        # 11 prune operations total:
        # 1. stream_stats failed/pending probes
        # 2. task_executions
        # 3. journal_entries
        # 4. auto_creation_executions BLOB null-out (bd-ia28g)
        # 5. health_checks (bd-ia28g)
        # 6. notifications (bd-ia28g)
        # 7. auto_creation_snapshots age + count prune (ADR-010 §D7, uc51o.3)
        # 8. m3u_snapshots + m3u_change_logs age prune (bd-wehek); keeps
        #    each account's newest snapshot (qbd8j), then removes the
        #    snapshots of accounts no longer in Dispatcharr (e75e9)
        # 9. unique_client_connections age prune (bd-1wi3y)
        # 10. stale pending Event Sync reviews (opt-in)
        # 11. VACUUM (must remain LAST — runs after all prune steps so freed
        #     pages are reclaimed in the same maintenance pass)
        total_steps = 11

        self._set_progress(
            total=total_steps,
            current=0,
            status="cleaning",
        )

        try:
            session = get_session()
            try:
                # 1. Clean up old failed/pending probe entries
                self._set_progress(current=1, current_item="Cleaning old probe data")
                probe_cutoff = datetime.utcnow() - timedelta(days=self.probe_history_days)

                try:
                    # Delete stream stats that haven't been probed in a while
                    # and have failed/pending status (keep successful probes)
                    result = session.query(StreamStats).filter(
                        StreamStats.last_probed < probe_cutoff,
                        StreamStats.probe_status.in_(["failed", "timeout", "pending"]),
                    ).delete(synchronize_session=False)
                    deleted_counts["probe_failed"] = result
                    session.commit()
                    logger.info("[%s] Deleted %s old failed/pending probe entries", self.task_id, result)
                except Exception as e:
                    logger.error("[%s] Failed to clean probe history: %s", self.task_id, redact_exception(e))
                    errors.append(f"Probe cleanup: {stored_exception_text(e)}")
                    session.rollback()

                if self._cancel_requested:
                    session.close()
                    return self._cancelled_result(started_at, deleted_counts)

                # 2. Clean up old task execution history
                self._set_progress(current=2, current_item="Cleaning task execution history")
                task_cutoff = datetime.utcnow() - timedelta(days=self.task_history_days)

                try:
                    result = session.query(TaskExecution).filter(
                        TaskExecution.started_at < task_cutoff,
                    ).delete(synchronize_session=False)
                    deleted_counts["task_executions"] = result
                    session.commit()
                    logger.info("[%s] Deleted %s old task execution records", self.task_id, result)
                except Exception as e:
                    logger.error("[%s] Failed to clean task history: %s", self.task_id, redact_exception(e))
                    errors.append(f"Task history cleanup: {stored_exception_text(e)}")
                    session.rollback()

                if self._cancel_requested:
                    session.close()
                    return self._cancelled_result(started_at, deleted_counts)

                # 3. Clean up old journal entries
                self._set_progress(current=3, current_item="Cleaning journal entries")
                journal_cutoff = datetime.utcnow() - timedelta(days=self.journal_days)

                try:
                    # Bead hjtln.35: keep the journal rows a rollback retry
                    # reads (models.ROLLBACK_JOURNAL_ACTION_TYPES) for a
                    # run whose rollback is incomplete, and, as for its
                    # saved changes (hjtln.19 review F3), for a run whose
                    # rollback is in flight in this process and not flagged
                    # yet. The ids are read with no await before the delete,
                    # so no rollback can claim a run in between. Once the
                    # flag is cleared the next pass takes them.
                    result = session.query(JournalEntry).filter(
                        JournalEntry.timestamp < journal_cutoff,
                        journal_purgeable(rollback_held_execution_ids(session)),
                    ).delete(synchronize_session=False)
                    deleted_counts["journal_entries"] = result
                    session.commit()
                    logger.info("[%s] Deleted %s old journal entries", self.task_id, result)
                except Exception as e:
                    logger.error("[%s] Failed to clean journal: %s", self.task_id, redact_exception(e))
                    errors.append(f"Journal cleanup: {stored_exception_text(e)}")
                    session.rollback()

                if self._cancel_requested:
                    session.close()
                    return self._cancelled_result(started_at, deleted_counts)

                # 4. bd-ia28g: NULL out BLOB columns in old auto_creation_executions
                # rows. KEEP the summary row (id, status, started_at, counts, etc.)
                # for audit history per DBA recommendation — only the multi-MB
                # JSON BLOB payloads age out. The idempotency gate ORs across
                # all four BLOB columns: a row is eligible if ANY of them is
                # non-NULL. Filtering on execution_log alone would miss rows
                # whose per-stream log was empty (channel_pipeline_engine writes
                # ``execution_log = json.dumps(log) if log else None`` — see
                # ``models.ChannelPipelineExecution.set_execution_log``) but whose
                # created_entities / modified_entities / dry_run_results
                # payloads were populated. After one prune all four columns are
                # NULL, so the next pass naturally returns 0 rows (idempotent)
                # and the log message reflects only rows actually pruned this
                # run.
                #
                # Bead hjtln.19: a run whose last rollback is incomplete
                # (rollback_incomplete) is skipped. Its created/modified
                # entities are what the retry reverts; nulling them would
                # leave the operator no way to finish the rollback. Once a
                # retry finishes, the flag is cleared and the next pass
                # prunes the run like any other.
                self._set_progress(
                    current=4,
                    current_item="Pruning auto_creation_executions BLOB columns",
                )
                auto_creation_blob_cutoff = datetime.utcnow() - timedelta(
                    days=self.auto_creation_blob_days
                )
                # Bead hjtln.19, review F3: a run whose rollback or snapshot
                # restore is in flight in this process is not flagged yet,
                # but that revert needs its saved changes and snapshot.
                # Skip it in both prunes; a later pass takes it if the
                # revert finished.
                reverting_ids = self._reverts_in_progress()

                try:
                    result = session.execute(
                        update(ChannelPipelineExecution)
                        .where(ChannelPipelineExecution.started_at < auto_creation_blob_cutoff)
                        .where(ChannelPipelineExecution.rollback_incomplete.is_(False))
                        .where(ChannelPipelineExecution.id.notin_(reverting_ids))
                        .where(
                            ChannelPipelineExecution.execution_log.isnot(None)
                            | ChannelPipelineExecution.dry_run_results.isnot(None)
                            | ChannelPipelineExecution.created_entities.isnot(None)
                            | ChannelPipelineExecution.modified_entities.isnot(None)
                        )
                        .values(
                            execution_log=None,
                            dry_run_results=None,
                            created_entities=None,
                            modified_entities=None,
                        )
                    )
                    deleted_counts["auto_creation_blobs_pruned"] = result.rowcount
                    session.commit()
                    logger.info(
                        "[%s] Pruned BLOB columns from %s auto_creation_executions row(s) older than %s days",
                        self.task_id,
                        result.rowcount,
                        self.auto_creation_blob_days,
                    )
                except Exception as e:
                    logger.error(
                        "[%s] Failed to prune auto_creation_executions BLOBs: %s",
                        self.task_id,
                        redact_exception(e),
                    )
                    errors.append(f"AutoCreation BLOB prune: {stored_exception_text(e)}")
                    session.rollback()

                if self._cancel_requested:
                    session.close()
                    return self._cancelled_result(started_at, deleted_counts)

                # 5. bd-ia28g: delete old health_checks rows. The health_checks
                # table is NOT defined in models.py — it's a legacy table
                # created by the v0.11.6 Background Health Check Service spec
                # (bd-lq8dq.1.13). The service itself is no longer in the
                # codebase, but the table persists on long-running installs
                # (53k rows / 20MB on the GH #243 operator). Use raw SQL with
                # an inspect()-based existence check so fresh installs (which
                # never had the table) are silent no-ops, not error noise.
                self._set_progress(
                    current=5,
                    current_item="Cleaning health_checks history",
                )
                health_cutoff = datetime.utcnow() - timedelta(days=self.health_checks_days)

                try:
                    inspector = inspect(session.bind)
                    if "health_checks" in inspector.get_table_names():
                        # Legacy schema didn't standardize a timestamp column
                        # name. Try the common variants in order; fall back to
                        # skipping the prune (and logging) if none match.
                        columns = {c["name"] for c in inspector.get_columns("health_checks")}
                        ts_column = next(
                            (c for c in ("created_at", "checked_at", "timestamp") if c in columns),
                            None,
                        )
                        if ts_column is None:
                            logger.warning(
                                "[%s] health_checks table present but no recognized timestamp column (created_at/checked_at/timestamp); skipping prune",
                                self.task_id,
                            )
                            deleted_counts["health_checks"] = 0
                        else:
                            # Safe: ts_column is drawn from a hardcoded allowlist tuple above, not user input.
                            result = session.execute(
                                text(
                                    f"DELETE FROM health_checks WHERE {ts_column} < :cutoff"
                                ),
                                {"cutoff": health_cutoff},
                            )
                            deleted_counts["health_checks"] = result.rowcount
                            session.commit()
                            logger.info(
                                "[%s] Deleted %s old health_checks rows (older than %s days, by %s)",
                                self.task_id,
                                result.rowcount,
                                self.health_checks_days,
                                ts_column,
                            )
                    else:
                        # Fresh installs never had this table — silent no-op.
                        deleted_counts["health_checks"] = 0
                except Exception as e:
                    logger.error("[%s] Failed to clean health_checks: %s", self.task_id, redact_exception(e))
                    errors.append(f"Health checks cleanup: {stored_exception_text(e)}")
                    session.rollback()

                if self._cancel_requested:
                    session.close()
                    return self._cancelled_result(started_at, deleted_counts)

                # 6. bd-ia28g: delete old notifications. Per DBA recommendation,
                # use the row's ``expires_at`` if set (auto-expiring notifications
                # honor their own TTL); otherwise fall back to ``created_at`` +
                # notifications_days. This avoids deleting a notification that
                # was deliberately given a long ``expires_at`` ("keep this for 90
                # days") just because it happens to be older than 30 days by
                # created_at.
                self._set_progress(
                    current=6,
                    current_item="Cleaning notifications",
                )
                notifications_cutoff = datetime.utcnow() - timedelta(
                    days=self.notifications_days
                )

                try:
                    now = datetime.utcnow()
                    result = session.query(Notification).filter(
                        # Row qualifies for deletion when:
                        # - expires_at IS NOT NULL AND expires_at < now (TTL expired), OR
                        # - expires_at IS NULL AND created_at < cutoff (age-based fallback)
                        (
                            (Notification.expires_at.isnot(None) & (Notification.expires_at < now))
                            | (Notification.expires_at.is_(None) & (Notification.created_at < notifications_cutoff))
                        )
                    ).delete(synchronize_session=False)
                    deleted_counts["notifications"] = result
                    session.commit()
                    logger.info(
                        "[%s] Deleted %s old notifications (expired or older than %s days)",
                        self.task_id,
                        result,
                        self.notifications_days,
                    )
                except Exception as e:
                    logger.error("[%s] Failed to clean notifications: %s", self.task_id, redact_exception(e))
                    errors.append(f"Notifications cleanup: {stored_exception_text(e)}")
                    session.rollback()

                if self._cancel_requested:
                    session.close()
                    return self._cancelled_result(started_at, deleted_counts)

                # 7. ADR-010 §D7 (uc51o.3): prune ChannelPipelineSnapshot rows by
                # BOTH an age window and a count cap (whichever fires first),
                # BEFORE the VACUUM step below so the freed pages are reclaimed
                # in this pass. Without retention, a per-run ~570-channel
                # snapshot captured on every execute (incl. hourly
                # run_on_refresh) grows SQLite unbounded — the same growth-bomb
                # class the bd-ia28g blocks above exist to defuse.
                #
                # Knobs come from the global Settings (config.py), NOT this
                # task's own config, so they live alongside the other
                # auto_creation_* settings: auto_creation_snapshot_days (age,
                # default 30) and auto_creation_snapshot_max (count cap,
                # default 50). The age delete and the count-cap delete are
                # separate statements: the age pass removes anything past the
                # window; the count-cap pass then keeps only the newest N of
                # whatever remains. A single DELETE per pass is fine — the cap
                # bounds the table to tens of rows, so the ADR-007 batched-
                # delete-to-dodge-the-write-lock concern does not apply.
                self._set_progress(
                    current=7,
                    current_item="Pruning auto_creation_snapshots",
                )

                try:
                    from config import get_settings
                    settings = get_settings()
                    snapshot_days = getattr(settings, "auto_creation_snapshot_days", 30)
                    snapshot_max = getattr(settings, "auto_creation_snapshot_max", 50)

                    snapshots_pruned = 0

                    # 7a. Age window — prune snapshots older than the window by
                    # snapshot_time (the idx_auto_snapshot_time index covers
                    # this scan).
                    #
                    # Bead hjtln.19: neither pass touches the snapshot of a run
                    # whose rollback is incomplete. A retry of that rollback
                    # restores from it; without it the retry would fall back
                    # to the narrower no-snapshot rollback. Such snapshots do
                    # not count toward the cap either, so they never push out
                    # a newer one. They are pruned normally once the flag is
                    # cleared.
                    held_open = select(ChannelPipelineExecution.id).where(
                        ChannelPipelineExecution.rollback_incomplete.is_(True)
                    )
                    prunable = (
                        ChannelPipelineSnapshot.execution_id.notin_(held_open)
                        & ChannelPipelineSnapshot.execution_id.notin_(
                            self._reverts_in_progress()
                        )
                    )
                    snapshot_cutoff = datetime.utcnow() - timedelta(days=snapshot_days)
                    aged = session.query(ChannelPipelineSnapshot).filter(
                        ChannelPipelineSnapshot.snapshot_time < snapshot_cutoff,
                        prunable,
                    ).delete(synchronize_session=False)
                    snapshots_pruned += aged

                    # 7b. Count cap — of whatever survived the age pass, keep
                    # only the newest ``snapshot_max``; delete the rest. Find
                    # the cutoff ids by ordering newest-first, skipping the cap,
                    # and deleting the remainder by id.
                    surplus_ids = [
                        row.id
                        for row in session.query(ChannelPipelineSnapshot.id)
                        .filter(prunable)
                        .order_by(ChannelPipelineSnapshot.snapshot_time.desc())
                        .offset(snapshot_max)
                        .all()
                    ]
                    if surplus_ids:
                        capped = session.query(ChannelPipelineSnapshot).filter(
                            ChannelPipelineSnapshot.id.in_(surplus_ids),
                        ).delete(synchronize_session=False)
                        snapshots_pruned += capped

                    deleted_counts["auto_creation_snapshots"] = snapshots_pruned
                    session.commit()

                    # Metric: publish the current retained snapshot count + size
                    # so growth is observable (ADR-010 §D7). Best-effort —
                    # never breaks the prune.
                    try:
                        from observability import update_auto_creation_snapshot_metrics
                        update_auto_creation_snapshot_metrics(session=session)
                    except Exception as exc:  # pragma: no cover — observability is best-effort
                        logger.debug(
                            "[%s] Snapshot metric publish failed: %s",
                            self.task_id, exc,
                        )

                    logger.info(
                        "[%s] Pruned %s auto_creation_snapshots (older than %s days "
                        "or beyond newest %s)",
                        self.task_id,
                        snapshots_pruned,
                        snapshot_days,
                        snapshot_max,
                    )
                except Exception as e:
                    logger.error(
                        "[%s] Failed to prune auto_creation_snapshots: %s",
                        self.task_id,
                        redact_exception(e),
                    )
                    errors.append(f"AutoCreation snapshot prune: {stored_exception_text(e)}")
                    session.rollback()

                if self._cancel_requested:
                    session.close()
                    return self._cancelled_result(started_at, deleted_counts)

                # 8. bd-wehek: prune m3u_snapshots and m3u_change_logs by age.
                # Both tables grow with every Dispatcharr upstream change (every
                # 5-min poll if upstream churns): m3u_snapshots stores the whole
                # groups_data JSON per row (~650 KB on a large provider, GH
                # #1254); m3u_change_logs ~500 B per change. Knobs from global
                # Settings (config.py), editable in this task's Retention
                # Settings: ``m3u_snapshot_days`` (default 30) and
                # ``m3u_change_log_days`` (default 90).
                # Change-log rows are pruned first (they FK to snapshots via
                # SET NULL on delete, so snapshot deletion is safe either way,
                # but pruning change-logs first keeps the FK FK audit trail
                # cleaner for operators who set different age windows).
                self._set_progress(
                    current=8,
                    current_item="Pruning M3U snapshots and change logs",
                )

                try:
                    from config import get_settings as _get_settings
                    _settings = _get_settings()
                    m3u_snapshot_days = getattr(
                        _settings, "m3u_snapshot_days", DEFAULT_M3U_SNAPSHOT_DAYS
                    )
                    m3u_change_log_days = getattr(
                        _settings, "m3u_change_log_days", DEFAULT_M3U_CHANGE_LOG_DAYS
                    )

                    m3u_pruned = 0

                    # 8a. Prune m3u_change_logs by change_time.
                    change_log_cutoff = datetime.utcnow() - timedelta(days=m3u_change_log_days)
                    change_logs_deleted = session.query(M3UChangeLog).filter(
                        M3UChangeLog.change_time < change_log_cutoff,
                    ).delete(synchronize_session=False)
                    m3u_pruned += change_logs_deleted

                    # 8b. Prune m3u_snapshots by snapshot_time, keeping each
                    # account's newest. The FK from m3u_change_logs to
                    # m3u_snapshots uses ON DELETE SET NULL, so surviving
                    # change-log rows are not cascade-deleted.
                    snapshot_cutoff = datetime.utcnow() - timedelta(days=m3u_snapshot_days)
                    snapshots_deleted = _prune_m3u_snapshots(session, snapshot_cutoff)
                    m3u_pruned += snapshots_deleted

                    deleted_counts["m3u_snapshots"] = snapshots_deleted
                    deleted_counts["m3u_change_logs"] = change_logs_deleted
                    session.commit()
                    logger.info(
                        "[%s] Pruned %s m3u_snapshots (older than %s days) and "
                        "%s m3u_change_logs (older than %s days)",
                        self.task_id,
                        snapshots_deleted,
                        m3u_snapshot_days,
                        change_logs_deleted,
                        m3u_change_log_days,
                    )
                except Exception as e:
                    logger.error(
                        "[%s] Failed to prune M3U snapshots/change logs: %s",
                        self.task_id,
                        redact_exception(e),
                    )
                    errors.append(f"M3U snapshot/change-log prune: {stored_exception_text(e)}")
                    session.rollback()

                # 8c. Beads e75e9 and s9k0z: the snapshots and change-log rows
                # of accounts deleted directly in Dispatcharr. 8b keeps every
                # account's newest snapshot, so without this pass theirs stay
                # forever. Its own commit, so a failure here leaves 8a/8b's
                # deletes in place. Baseline markers of those accounts are kept.
                self._set_progress(
                    current=8,
                    current_item="Removing M3U data of accounts deleted in Dispatcharr",
                )
                try:
                    outcome = await _remove_deleted_account_snapshots(session)
                    session.commit()
                    deleted_counts["m3u_deleted_account_snapshots"] = outcome["deleted"]
                    deleted_counts["m3u_deleted_account_change_logs"] = (
                        outcome["change_logs_deleted"]
                    )
                    deleted_accounts = {
                        "removed": [
                            name or REMOVED_M3U_ACCOUNT for name in outcome["removed"]
                        ],
                        "not_checked": outcome["not_checked"],
                    }
                    removed_accounts_phrase = (
                        _removed_accounts_phrase(outcome["removed"])
                        if outcome["removed"] else None
                    )
                except Exception as e:
                    logger.error(
                        "[%s] Failed to remove M3U data of accounts deleted in Dispatcharr: %s",
                        self.task_id,
                        redact_exception(e),
                    )
                    errors.append(
                        f"M3U data of deleted accounts: {stored_exception_text(e)}"
                    )
                    session.rollback()

                if self._cancel_requested:
                    session.close()
                    return self._cancelled_result(started_at, deleted_counts)

                # 9. bd-1wi3y: prune unique_client_connections by age.
                # High write rate (one row per (channel, IP) connection start)
                # + 6 indexes makes this table grow quickly. Currently no
                # retention beyond manual stats reset. Knob from global Settings
                # (config.py): ``unique_client_connection_days`` (default 90).
                self._set_progress(
                    current=9,
                    current_item="Pruning unique client connections",
                )

                try:
                    from config import get_settings as _get_settings_ucc
                    _settings_ucc = _get_settings_ucc()
                    ucc_days = getattr(
                        _settings_ucc,
                        "unique_client_connection_days",
                        DEFAULT_UNIQUE_CLIENT_CONNECTION_DAYS,
                    )
                    ucc_cutoff = datetime.utcnow() - timedelta(days=ucc_days)

                    ucc_deleted = session.query(UniqueClientConnection).filter(
                        UniqueClientConnection.connected_at < ucc_cutoff,
                    ).delete(synchronize_session=False)
                    deleted_counts["unique_client_connections"] = ucc_deleted
                    session.commit()
                    logger.info(
                        "[%s] Deleted %s unique_client_connections older than %s days",
                        self.task_id,
                        ucc_deleted,
                        ucc_days,
                    )
                except Exception as e:
                    logger.error(
                        "[%s] Failed to prune unique_client_connections: %s",
                        self.task_id,
                        redact_exception(e),
                    )
                    errors.append(f"UniqueClientConnection prune: {stored_exception_text(e)}")
                    session.rollback()

                if self._cancel_requested:
                    session.close()
                    return self._cancelled_result(started_at, deleted_counts)

                # 10. Prune stale pending Event Sync review questions. Terminal
                # decisions stay load-bearing; last_seen_at protects questions
                # still encountered by active runs. Zero is the explicit
                # disabled default, and each pass is capped to bound write-lock
                # duration.
                self._set_progress(
                    current=10,
                    current_item="Pruning stale pending Event Sync reviews",
                )
                try:
                    review_outcome = purge_stale_pending_reviews(
                        session,
                        retention_days=self.event_sync_review_retention_days,
                    )
                    deleted_counts["event_sync_reviews"] = review_outcome["deleted"]
                    if review_outcome["enabled"]:
                        logger.info(
                            "[%s] Deleted %s stale pending Event Sync reviews "
                            "older than %s days (batch limit %s)",
                            self.task_id,
                            review_outcome["deleted"],
                            self.event_sync_review_retention_days,
                            EVENT_SYNC_REVIEW_PURGE_BATCH_SIZE,
                        )
                    else:
                        logger.info(
                            "[%s] Event Sync review retention disabled; no rows deleted",
                            self.task_id,
                        )
                except Exception as e:
                    logger.error(
                        "[%s] Failed to prune Event Sync reviews: %s",
                        self.task_id, redact_exception(e),
                    )
                    errors.append(f"Event Sync review cleanup: {stored_exception_text(e)}")
                    session.rollback()

                if self._cancel_requested:
                    session.close()
                    return self._cancelled_result(started_at, deleted_counts)

                # 11. VACUUM the database
                self._set_progress(current=11, current_item="Vacuuming database")

                if self.vacuum_db:
                    try:
                        # VACUUM must run OUTSIDE any transaction. SQLAlchemy
                        # 2.0 sessions use implicit transactions: even after
                        # ``session.commit()``, the next ``session.execute()``
                        # opens a NEW transaction and SQLite raises
                        # ``OperationalError: cannot VACUUM from within a
                        # transaction``. ``vacuum_if_space_allows`` runs it on
                        # its own connection from the engine (``session.bind``
                        # is the bound ``Engine``). The ``session.commit()``
                        # below flushes pending session-level writes first.
                        session.commit()
                        # Bead ykq87 / GH #1254: skip when the database volume
                        # lacks room, and truncate the WAL if a VACUUM fails
                        # anyway, so this step can never fill the disk.
                        if vacuum_if_space_allows(session.bind, log_prefix=f"[{self.task_id}]"):
                            deleted_counts["vacuum"] = "completed"
                            logger.info("[%s] Database vacuum completed", self.task_id)
                        else:
                            deleted_counts["vacuum"] = "skipped: not enough free space"
                    except Exception as e:
                        logger.error("[%s] Failed to vacuum database: %s", self.task_id, redact_exception(e))
                        errors.append(f"Vacuum: {stored_exception_text(e)}")

                    # bd-ygoqr: publish post-VACUUM file size onto the
                    # ecm_database_size_bytes / ecm_database_wal_size_bytes
                    # gauges. Done unconditionally after the VACUUM block
                    # (success OR failure) so a failed VACUUM still gets
                    # the current size onto the gauge — operators care more
                    # about "what is it now?" than "did the most recent
                    # VACUUM succeed?" (the latter is in the task result).
                    try:
                        from observability import update_database_size_metrics
                        update_database_size_metrics()
                    except Exception as exc:  # pragma: no cover — observability is best-effort
                        logger.debug("[%s] DB size metric publish failed: %s", self.task_id, exc)

            finally:
                session.close()

            # Calculate totals. ``auto_creation_blobs_pruned`` is intentionally
            # excluded from ``total_deleted`` and reported separately — those
            # rows are BLOB-nulled (summary rows preserved), not deleted, so
            # bundling them into the "deleted N records" headline would
            # mislead an operator reading the log into thinking summary rows
            # were removed.
            total_deleted = sum(
                v for k, v in deleted_counts.items()
                if isinstance(v, int) and k != "auto_creation_blobs_pruned"
            )
            total_blobs_nulled = deleted_counts.get("auto_creation_blobs_pruned", 0)
            if not isinstance(total_blobs_nulled, int):
                total_blobs_nulled = 0

            self._set_progress(
                success_count=total_deleted + total_blobs_nulled,
                failed_count=len(errors),
                status="completed",
            )

            summary_line = (
                f"deleted {total_deleted} records, "
                f"nulled {total_blobs_nulled} auto-creation BLOBs"
            )
            accounts_line = ""
            if removed_accounts_phrase:
                snapshots = deleted_counts.get("m3u_deleted_account_snapshots", 0)
                change_logs = deleted_counts.get("m3u_deleted_account_change_logs", 0)
                accounts = len(deleted_accounts["removed"])
                removed_parts = []
                if snapshots:
                    removed_parts.append(
                        f"{snapshots} M3U snapshot{'' if snapshots == 1 else 's'}"
                    )
                if change_logs:
                    removed_parts.append(
                        f"{change_logs} M3U change-log row{'' if change_logs == 1 else 's'}"
                    )
                accounts_line = (
                    f" Removed {' and '.join(removed_parts)} "
                    f"of {accounts} account{'' if accounts == 1 else 's'} no longer "
                    f"in Dispatcharr: {removed_accounts_phrase}."
                )
            elif deleted_accounts["not_checked"]:
                accounts_line = (
                    " M3U snapshots and change-log rows of accounts deleted in "
                    f"Dispatcharr were not checked: {deleted_accounts['not_checked']}."
                )

            if errors:
                return TaskResult(
                    success=len(errors) < total_steps,  # Partial success if some operations worked
                    message=(
                        f"Cleanup completed with {len(errors)} errors. "
                        f"{summary_line}.{accounts_line}"
                    ),
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=total_steps,
                    success_count=total_steps - len(errors),
                    failed_count=len(errors),
                    details={
                        "deleted": deleted_counts,
                        "errors": errors,
                        "m3u_deleted_accounts": deleted_accounts,
                    },
                )

            return TaskResult(
                success=True,
                message=f"Cleanup completed. {summary_line.capitalize()}.{accounts_line}",
                started_at=started_at,
                completed_at=datetime.utcnow(),
                total_items=total_steps,
                success_count=total_steps,
                failed_count=0,
                details={"deleted": deleted_counts, "m3u_deleted_accounts": deleted_accounts},
            )

        except Exception as e:
            logger.error("[%s] Cleanup failed: %s", self.task_id, redact_exception(e))
            return TaskResult(
                success=False,
                message=f"Cleanup failed: {stored_exception_text(e)}",
                error=stored_exception_text(e),
                started_at=started_at,
                completed_at=datetime.utcnow(),
            )

    def _cancelled_result(self, started_at: datetime, deleted_counts: dict) -> TaskResult:
        """Create a cancelled result with partial progress.

        Mirrors the main execute() reporting: ``auto_creation_blobs_pruned`` is
        a NULL-out, not a delete, so it gets its own counter rather than being
        folded into the "deleted N" headline.
        """
        total_deleted = sum(
            v for k, v in deleted_counts.items()
            if isinstance(v, int) and k != "auto_creation_blobs_pruned"
        )
        total_blobs_nulled = deleted_counts.get("auto_creation_blobs_pruned", 0)
        if not isinstance(total_blobs_nulled, int):
            total_blobs_nulled = 0
        return TaskResult(
            success=False,
            message=(
                f"Cleanup cancelled. Deleted {total_deleted} records, "
                f"nulled {total_blobs_nulled} auto-creation BLOBs before cancellation."
            ),
            error="CANCELLED",
            started_at=started_at,
            completed_at=datetime.utcnow(),
            details={"deleted": deleted_counts},
        )

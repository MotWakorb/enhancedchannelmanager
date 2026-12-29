"""
Stream Probe Task.

Scheduled task wrapper for the existing StreamProber functionality.
Integrates the StreamProber with the task scheduler framework.
"""
import logging
from datetime import UTC, datetime
from typing import Optional

from log_utils import redact_exception, stored_exception_text
from task_scheduler import TaskScheduler, TaskResult, ScheduleConfig, ScheduleType
from task_registry import register_task

logger = logging.getLogger(__name__)

# Task parameter that routers.tasks sets on every stream_probe run, schedule
# and config write a non-admin makes (bead enhancedchannelmanager-f88y3.10).
REQUESTED_BY_NON_ADMIN = "requested_by_non_admin"
NON_ADMIN_REFRESH_REASON = (
    "requested by a non-admin; the M3U refresh before probing requires "
    "administrator access"
)


@register_task
class StreamProbeTask(TaskScheduler):
    """
    Task wrapper for the StreamProber service.

    This task integrates the existing StreamProber with the task scheduler framework.
    The StreamProber itself maintains its own configuration (from settings) and handles
    all the complex probing logic. This task simply delegates to it.

    Channel groups to probe are now configured per-schedule via task parameters,
    not via a global setting. This allows different schedules to probe different groups.

    Note: Scheduled probing is controlled by the Task Engine.
    """

    task_id = "stream_probe"
    task_name = "Stream Probe"
    task_description = "Probe streams to collect metadata (resolution, bitrate, codecs)"

    def __init__(self, schedule_config: Optional[ScheduleConfig] = None):
        # Default schedule - will be overridden by settings
        if schedule_config is None:
            schedule_config = ScheduleConfig(
                schedule_type=ScheduleType.MANUAL,
                schedule_time="03:00",
            )
        super().__init__(schedule_config)

        # The actual prober is obtained from main.py where it's initialized
        self._prober = None
        # Schedule parameter overrides
        self._channel_groups: Optional[list] = None  # None = not configured (probe all), [] = explicitly empty (probe nothing)
        self._auto_sync_groups: bool = False  # Probe all current groups at runtime
        self._allow_reorder_after_probe: bool = True
        self._timeout_override: Optional[int] = None
        self._max_concurrent_override: Optional[int] = None
        # Set by routers.tasks on every run, schedule or config write a
        # non-admin makes (bead enhancedchannelmanager-f88y3.10; a
        # trade-off). Such a run skips the M3U refresh before probing, which
        # is admin-only like POST /api/m3u/refresh.
        self._requested_by_non_admin: bool = False

    def get_config(self) -> dict:
        """Get stream probe configuration."""
        return {
            "channel_groups": self._channel_groups,
            "auto_sync_groups": self._auto_sync_groups,
            "allow_reorder_after_probe": self._allow_reorder_after_probe,
            "timeout": self._timeout_override,
            "max_concurrent": self._max_concurrent_override,
            REQUESTED_BY_NON_ADMIN: self._requested_by_non_admin,
        }

    @classmethod
    def validate_schedule_parameters(cls, parameters: Optional[dict]) -> None:
        cls.validate_run_parameters(parameters)

    @classmethod
    def validate_run_parameters(cls, parameters: Optional[dict]) -> None:
        if (
            parameters is not None
            and "allow_reorder_after_probe" in parameters
            and type(parameters["allow_reorder_after_probe"]) is not bool
        ):
            raise ValueError("allow_reorder_after_probe must be a boolean")
        if (
            parameters is not None
            and REQUESTED_BY_NON_ADMIN in parameters
            and type(parameters[REQUESTED_BY_NON_ADMIN]) is not bool
        ):
            raise ValueError(f"{REQUESTED_BY_NON_ADMIN} must be a boolean")

    def prepare_invocation_parameters(self, triggered_by, schedule_id, parameters):
        """Scope the requester flag to the invocation that carries it.

        A run or TaskSchedule without the key was requested by an admin, so it
        refreshes even when a non-admin's task-level PATCH stamped the stored
        config. That stamped config still governs the legacy task-level
        schedule (``triggered_by == "scheduled"`` with no schedule id), which
        is the schedule that config drives. The engine restores the baseline
        after the run.
        """
        legacy_scheduled = triggered_by == "scheduled" and schedule_id is None
        if not legacy_scheduled and not (parameters and REQUESTED_BY_NON_ADMIN in parameters):
            self._requested_by_non_admin = False
        return parameters

    def update_config(self, config: dict) -> None:
        """Update stream probe configuration from schedule parameters.

        Supported parameters:
        - channel_groups: list[str] - which channel groups to probe
        - allow_reorder_after_probe: bool - allow the global reorder setting for this run
        - timeout: int - probe timeout in seconds
        - max_concurrent: int - max concurrent probe operations
        """
        if "channel_groups" in config:
            # Preserve distinction: None = not configured, [] = explicitly empty
            val = config["channel_groups"]
            self._channel_groups = val if val is not None else []
        if "auto_sync_groups" in config:
            self._auto_sync_groups = bool(config["auto_sync_groups"])
        if "allow_reorder_after_probe" in config:
            # A present malformed value must remain fail-closed if a hydration
            # caller catches validation errors and keeps this instance alive.
            self._allow_reorder_after_probe = False
            self.validate_run_parameters(config)
            self._allow_reorder_after_probe = config["allow_reorder_after_probe"]
        if "timeout" in config:
            self._timeout_override = config["timeout"]
        if "max_concurrent" in config:
            self._max_concurrent_override = config["max_concurrent"]
        if REQUESTED_BY_NON_ADMIN in config:
            # Fail closed: a malformed value skips the refresh.
            self._requested_by_non_admin = True
            self.validate_run_parameters(config)
            self._requested_by_non_admin = config[REQUESTED_BY_NON_ADMIN]

        logger.info("[%s] Config updated: channel_groups=%s, auto_sync_groups=%s, timeout=%s, max_concurrent=%s",
                   self.task_id, self._channel_groups, self._auto_sync_groups,
                   self._timeout_override, self._max_concurrent_override)

    def restore_invocation_config(self, config: dict) -> None:
        """Restore the exact baseline, preserving ``None`` as probe-all."""
        self._channel_groups = config["channel_groups"]
        self._auto_sync_groups = config["auto_sync_groups"]
        self._allow_reorder_after_probe = config["allow_reorder_after_probe"]
        self._timeout_override = config["timeout"]
        self._max_concurrent_override = config["max_concurrent"]
        self._requested_by_non_admin = config.get(REQUESTED_BY_NON_ADMIN, False)

    def _refresh_note(self) -> dict:
        """Result details saying the refresh was skipped, and why (or nothing)."""
        if not (
            self._requested_by_non_admin
            and getattr(self._prober, "refresh_m3us_before_probe", False)
        ):
            return {}
        return {
            "m3u_refresh_skipped": True,
            "m3u_refresh_skipped_reason": NON_ADMIN_REFRESH_REASON,
        }

    def set_prober(self, prober):
        """Set the StreamProber instance to delegate to.

        When a new prober is set (e.g., after settings update), clear any cached
        channel groups so the task uses the prober's updated settings.
        """
        self._prober = prober
        # Clear cached channel groups - will be set by schedule parameters on next run
        self._channel_groups = None
        logger.info("[%s] Prober updated, cleared channel groups cache", self.task_id)

    def set_channel_groups(self, groups: list[str]):
        """Set channel groups to filter by for this run."""
        self._channel_groups = groups

    async def _create_progress_notification(self):
        """Skip task engine notification — StreamProber creates its own."""
        pass

    async def validate_config(self) -> tuple[bool, str]:
        """Validate that we have a prober instance."""
        if self._prober is None:
            return False, "StreamProber not initialized"
        return True, ""

    async def execute(self) -> TaskResult:
        """Execute the stream probe by delegating to StreamProber."""
        started_at = datetime.utcnow()

        if self._prober is None:
            return TaskResult(
                success=False,
                message="StreamProber not initialized",
                error="NOT_INITIALIZED",
                started_at=started_at,
                completed_at=datetime.utcnow(),
            )

        # Check if a probe is already running
        if self._prober._probing_in_progress:
            return TaskResult(
                success=False,
                message="A probe is already in progress",
                error="ALREADY_RUNNING",
                started_at=started_at,
                completed_at=datetime.utcnow(),
            )

        self._set_progress(status="starting", current_item="Initializing probe...")

        # Save original prober settings so we can restore them after
        original_timeout = self._prober.probe_timeout
        original_max_concurrent = self._prober.max_concurrent_probes

        try:
            # Apply schedule parameter overrides if set
            if self._timeout_override is not None:
                self._prober.probe_timeout = self._timeout_override
                logger.info("[%s] Using schedule timeout: %ss", self.task_id, self._timeout_override)
            if self._max_concurrent_override is not None:
                self._prober.max_concurrent_probes = max(1, min(16, self._max_concurrent_override))
                logger.info("[%s] Using schedule max_concurrent: %s", self.task_id, self._prober.max_concurrent_probes)

            channel_groups = None
            channel_group_ids = None

            if self._auto_sync_groups:
                # Auto-sync mode: always probe ALL current groups, ignore stored list
                logger.info("[%s] Auto-sync enabled, probing all current groups", self.task_id)
            elif self._channel_groups is not None:
                if all(isinstance(group, int) for group in self._channel_groups):
                    channel_group_ids = frozenset(self._channel_groups)
                else:
                    channel_groups = list(self._channel_groups)

            # Start the probe in background so we can poll for progress
            logger.info("[%s] Starting stream probe (group names: %s, group IDs: %s)", self.task_id, channel_groups, channel_group_ids)

            import asyncio
            # Run probe_all_streams as a background task
            probe_task = asyncio.create_task(
                self._prober.probe_all_streams(
                    channel_groups_override=channel_groups,
                    channel_group_ids_override=channel_group_ids,
                    # Scheduled probes refresh, unless a non-admin requested
                    # this run (bead enhancedchannelmanager-f88y3.10).
                    skip_m3u_refresh=self._requested_by_non_admin,
                    # The "probe started" alert is info-level; only dispatch it
                    # externally when this task opted into info alerts. self._send_alerts
                    # is the engine-gated (send_alerts AND alert_on_info) value (GH #462).
                    start_send_alerts=self._send_alerts,
                    completion_send_alerts=False,
                    allow_reorder_after_probe=self._allow_reorder_after_probe,
                )
            )

            # Poll for progress while the probe runs
            while not probe_task.done():
                # Check for cancellation
                if self._cancel_requested:
                    self._prober.cancel_probe()
                    break

                # Update our progress from prober's progress
                self._set_progress(
                    total=self._prober._probe_progress_total,
                    current=self._prober._probe_progress_current,
                    status=self._prober._probe_progress_status,
                    current_item=self._prober._probe_progress_current_stream,
                    success_count=self._prober._probe_progress_success_count,
                    failed_count=self._prober._probe_progress_failed_count,
                    skipped_count=self._prober._probe_progress_skipped_count,
                )

                await asyncio.sleep(1)  # Poll every second

            # Wait for the task to complete (in case of cancellation, this ensures cleanup)
            probe_result = await probe_task

            from stream_prober import probe_run_summary

            # Get final results from prober
            success_count = self._prober._probe_progress_success_count
            failed_count = self._prober._probe_progress_failed_count
            skipped_count = self._prober._probe_progress_skipped_count
            total = self._prober._probe_progress_total
            # Accounts for every scheduled stream, including any never started.
            summary = probe_run_summary(total, success_count, failed_count, skipped_count)
            run_status = probe_result.get("status") if isinstance(probe_result, dict) else None

            if run_status == "failed":
                error = probe_result.get("error", "Unknown probe failure")
                self._set_progress(status="failed", current_item="")
                return TaskResult(
                    success=False,
                    message=f"Stream probe failed: {error} ({summary})",
                    error=error,
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=total,
                    success_count=success_count,
                    failed_count=failed_count,
                    skipped_count=skipped_count,
                    details=self._refresh_note(),
                )

            # A cancel from the probe page stops the prober without going
            # through this task, so the run's own status decides too.
            cancelled = self._cancel_requested or run_status == "cancelled"

            if run_status == "deferred" and not cancelled:
                from stream_prober import PROBE_DEFERRED_REASON

                self._set_progress(status="deferred", current_item="", skipped_count=skipped_count)
                return TaskResult(
                    success=False, message=PROBE_DEFERRED_REASON, error="PROBE_DEFERRED",
                    started_at=started_at, completed_at=datetime.now(UTC).replace(tzinfo=None),
                    total_items=total, success_count=success_count, failed_count=failed_count,
                    skipped_count=skipped_count,
                    details={"deferred_reason": PROBE_DEFERRED_REASON, **self._refresh_note()},
                )

            self._set_progress(
                success_count=success_count,
                failed_count=failed_count,
                skipped_count=skipped_count,
                status="completed" if not cancelled else "cancelled",
                current_item="",
            )

            black_screen = self._prober._probe_progress_black_screen_count
            low_fps = self._prober._probe_progress_low_fps_count
            low_bitrate = self._prober._probe_progress_low_bitrate_count

            # Why the failures happened, not just how many (bead
            # enhancedchannelmanager-3dn59). ``failed_streams`` below is capped
            # at 50 for storage, so on a run where a whole provider fails the
            # cause would otherwise be invisible in this report -- which is the
            # surface the operator reads after a scheduled run.
            failure_breakdown = self._prober._failure_breakdown()
            failure_summary = (
                f" — most common failure: {failure_breakdown[0]['reason']} "
                f"({failure_breakdown[0]['count']})"
                if failed_count and failure_breakdown
                else ""
            )

            # Build result details
            details = {
                "black_screen_count": black_screen,
                "low_fps_count": low_fps,
                "low_bitrate_count": low_bitrate,
                "failure_breakdown": failure_breakdown,
                "success_streams": [
                    {"id": s.get("id"), "name": s.get("name")}
                    for s in self._prober._probe_success_streams[:50]  # Limit for storage
                ],
                "failed_streams": [
                    {"id": s.get("id"), "name": s.get("name"), "error": s.get("error")}
                    for s in self._prober._probe_failed_streams[:50]
                ],
                **self._refresh_note(),
            }
            refresh_suffix = (
                " (M3U refresh skipped: %s)" % NON_ADMIN_REFRESH_REASON
                if details.get("m3u_refresh_skipped")
                else ""
            )

            if cancelled:
                return TaskResult(
                    success=False,
                    message=f"Stream probe cancelled: {summary}",
                    error="CANCELLED",
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=total,
                    success_count=success_count,
                    failed_count=failed_count,
                    skipped_count=skipped_count,
                    details=details,
                )

            if failed_count > 0 and success_count == 0:
                return TaskResult(
                    success=False,
                    message=(
                        f"Stream probe completed: {failed_count} failed, {skipped_count} skipped "
                        f"(of {total} scheduled; {black_screen} black screen, {low_fps} low FPS)"
                        + failure_summary
                        + refresh_suffix
                    ),
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=total,
                    success_count=success_count,
                    failed_count=failed_count,
                    skipped_count=skipped_count,
                    details=details,
                )

            return TaskResult(
                success=True,
                message=(
                    f"Probed {summary}"
                    + (
                        f" ({black_screen} black screen, {low_fps} low FPS)"
                        if (black_screen or low_fps)
                        else ""
                    )
                    + failure_summary
                    + (f" ({low_bitrate} low bitrate)" if low_bitrate else "")
                    + refresh_suffix
                ),
                started_at=started_at,
                completed_at=datetime.utcnow(),
                total_items=total,
                success_count=success_count,
                failed_count=failed_count,
                skipped_count=skipped_count,
                details=details,
            )

        except Exception as e:
            logger.error("[%s] Stream probe failed: %s", self.task_id, redact_exception(e))
            return TaskResult(
                success=False,
                message=f"Stream probe failed: {stored_exception_text(e)}",
                error=stored_exception_text(e),
                started_at=started_at,
                completed_at=datetime.utcnow(),
            )
        finally:
            # Restore original prober settings
            self._prober.probe_timeout = original_timeout
            self._prober.max_concurrent_probes = original_max_concurrent

            # Clear all schedule parameter overrides
            self._channel_groups = None
            self._auto_sync_groups = False
            self._allow_reorder_after_probe = True
            self._timeout_override = None
            self._max_concurrent_override = None

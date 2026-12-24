"""
Black Screen Scan Task.

Standalone task that runs black screen detection on already-probed streams
without repeating the full probe (ffprobe/bitrate). Uses the prober's shared
admission and owned cleanup with a black-screen-only measurement.
"""
import asyncio
import logging
from datetime import UTC, datetime
from typing import Optional

from database import get_session
from log_utils import redact_exception, stored_exception_text
from stream_prober import PROBE_MAX_IN_FLIGHT
from models import StreamStats
from task_scheduler import TaskScheduler, TaskResult, ScheduleConfig, ScheduleType
from task_registry import register_task

logger = logging.getLogger(__name__)

# Most streams the scan lets inside probe admission at once, across all M3U
# accounts (capacity wait plus media). At least the 1-10 max_concurrent range,
# and half the shared Dispatcharr client's 20 connections, so admission reads
# leave room for the rest of ECM. When several accounts are scanned, one
# account gets at most half of it (run_account_queues); a single-account scan
# uses the full max_concurrent. The same cap as probe-all and bulk probe, which
# share the prober run claim with the scan (stream_prober.PROBE_MAX_IN_FLIGHT).
SCAN_MAX_IN_FLIGHT = PROBE_MAX_IN_FLIGHT


@register_task
class BlackScreenScanTask(TaskScheduler):
    """
    Scan previously-probed streams for black screen without running a full probe.

    Only targets streams with probe_status='success' in StreamStats.
    Ignores the global black_screen_detection_enabled setting — if the user
    schedules or runs this task, they explicitly want black screen checks.
    """

    task_id = "black_screen_scan"
    task_name = "Black Screen Scan"
    task_description = "Scan probed streams for black screens without re-probing"

    def __init__(self, schedule_config: Optional[ScheduleConfig] = None):
        if schedule_config is None:
            schedule_config = ScheduleConfig(
                schedule_type=ScheduleType.MANUAL,
                schedule_time="05:00",
            )
        super().__init__(schedule_config)

        self._prober = None
        self._sample_duration_override: Optional[int] = None
        self._max_concurrent_override: Optional[int] = None
        self._channel_groups: Optional[list] = None
        self._auto_sync_groups: bool = False

    def get_config(self) -> dict:
        return {
            "sample_duration": self._sample_duration_override,
            "max_concurrent": self._max_concurrent_override,
            "channel_groups": self._channel_groups,
            "auto_sync_groups": self._auto_sync_groups,
        }

    def update_config(self, config: dict) -> None:
        if "sample_duration" in config:
            self._sample_duration_override = config["sample_duration"]
        if "max_concurrent" in config:
            self._max_concurrent_override = config["max_concurrent"]
        if "channel_groups" in config:
            val = config["channel_groups"]
            self._channel_groups = val if val is not None else []
        if "auto_sync_groups" in config:
            self._auto_sync_groups = bool(config["auto_sync_groups"])
        logger.info("[%s] Config updated: sample_duration=%s, max_concurrent=%s, channel_groups=%s, auto_sync=%s",
                    self.task_id, self._sample_duration_override, self._max_concurrent_override,
                    self._channel_groups, self._auto_sync_groups)

    def restore_invocation_config(self, config: dict) -> None:
        """Restore the exact baseline, preserving ``None`` as scan-all."""
        self._sample_duration_override = config["sample_duration"]
        self._max_concurrent_override = config["max_concurrent"]
        self._channel_groups = config["channel_groups"]
        self._auto_sync_groups = config["auto_sync_groups"]

    def set_prober(self, prober):
        """Set the StreamProber instance to use for black screen detection."""
        self._prober = prober
        logger.info("[%s] Prober set", self.task_id)

    async def validate_config(self) -> tuple[bool, str]:
        if self._prober is None:
            return False, "StreamProber not initialized"
        return True, ""

    async def execute(self) -> TaskResult:
        """Execute the black screen scan.

        The prober is captured once, so a settings restart that installs a new
        one with ``set_prober`` cannot move the claim or the cancel flag mid-run.
        The scan claims the prober's run ownership (``claim_probe_run``), the
        same ownership a stream probe takes, so neither runs beside the other,
        ``cancel_probe`` cancels an in-flight detection and ``stop()`` joins its
        ffmpeg before returning.
        """
        started_at = datetime.utcnow()
        prober = self._prober

        if prober is None:
            return TaskResult(
                success=False,
                message="StreamProber not initialized",
                error="NOT_INITIALIZED",
                started_at=started_at,
                completed_at=datetime.utcnow(),
            )

        owner = prober.claim_probe_run(self.task_name)
        if owner is None:
            return TaskResult(
                success=False,
                message="A probe is already in progress — cannot run black screen scan concurrently",
                error="PROBE_RUNNING",
                started_at=started_at,
                completed_at=datetime.utcnow(),
            )

        try:
            return await self._scan(prober, owner, started_at)
        finally:
            prober.release_probe_run(owner)

    async def _scan(self, prober, owner, started_at: datetime) -> TaskResult:
        """Scan probed streams while the caller holds the prober's run claim.

        Pause holds each stream in shared admission, before any provider
        connection is reserved; a running detection is not interrupted.
        """
        self._set_progress(status="starting", current_item="Finding probed streams...")

        # 1. Get successfully-probed stream IDs from StreamStats
        session = get_session()
        try:
            probed_stats = session.query(StreamStats).filter(
                StreamStats.probe_status == "success"
            ).all()
            probed_stream_ids = {s.stream_id for s in probed_stats}
        finally:
            session.close()

        if not probed_stream_ids:
            return TaskResult(
                success=True,
                message="No successfully probed streams to scan",
                started_at=started_at,
                completed_at=datetime.utcnow(),
                total_items=0,
                success_count=0,
                failed_count=0,
                skipped_count=0,
            )

        # 2. Fetch streams from Dispatcharr to get URLs
        self._set_progress(status="fetching", current_item="Fetching stream URLs from Dispatcharr...")
        all_streams = await prober._fetch_all_streams()
        stream_map = {s["id"]: s for s in all_streams}

        # 3. Intersect: only scan streams we have both probe data and URLs for
        candidate_ids = probed_stream_ids & set(stream_map.keys())

        # 4. Filter by channel groups if configured
        if self._auto_sync_groups:
            logger.info("[%s] Auto-sync enabled, scanning all probed streams", self.task_id)
        elif self._channel_groups:
            try:
                group_names = await self._resolve_group_names(prober)
                channel_stream_ids, _, _ = await prober._fetch_channel_stream_ids(
                    channel_groups_override=group_names
                )
                candidate_ids = candidate_ids & channel_stream_ids
            except Exception as e:
                logger.warning("[%s] Failed to filter by channel groups: %s", self.task_id, e)

        if not candidate_ids:
            return TaskResult(
                success=True,
                message="No matching streams to scan for black screens",
                started_at=started_at,
                completed_at=datetime.utcnow(),
                total_items=0,
                success_count=0,
                failed_count=0,
                skipped_count=0,
            )

        # Build work list
        work_items = []
        for sid in candidate_ids:
            stream = stream_map[sid]
            url = stream.get("url")
            if url:
                work_items.append((sid, stream.get("name", f"Stream {sid}"), url))

        total = len(work_items)
        logger.info("[%s] Scanning %d streams for black screens", self.task_id, total)
        self._set_progress(status="scanning", total=total, current=0,
                           current_item=f"Scanning {total} streams...")

        # 5. Save/restore prober sample duration
        original_sample_duration = prober.black_screen_sample_duration
        if self._sample_duration_override is not None:
            prober.black_screen_sample_duration = max(3, min(30, self._sample_duration_override))
            logger.info("[%s] Using sample_duration=%ss", self.task_id, prober.black_screen_sample_duration)

        max_concurrent = max(1, min(10, self._max_concurrent_override or 3))
        semaphore = asyncio.Semaphore(max_concurrent)

        black_count = 0
        clear_count = 0
        error_count = 0
        deferred_count = 0
        completed = 0
        black_streams = []
        error_streams = []

        def stop_requested() -> bool:
            return self._cancel_requested or prober.probe_run_cancelled(owner)

        # Accounts on which a capacity wait has run out because the PROVIDER
        # account was busy (viewers, tuner, rate-limit backoff, ramp) in this
        # scan. Their remaining streams are deferred at the first provider
        # refusal instead of waiting it out, so a saturated account costs
        # about one wait window, not streams x window, while the scan holds
        # the run. They still wait normally for ECM's own limits (global probe
        # capacity, the media semaphore); waits that ran out on those, or on
        # a failed status read, never mark an account.
        saturated_accounts: set = set()

        async def scan_one(stream_id: int, name: str, url: str):
            nonlocal black_count, clear_count, error_count, completed, deferred_count
            if not stop_requested():
                account_id = prober._extract_m3u_account_id(stream_map[stream_id].get("m3u_account"))
                try:
                    result = await prober.probe_stream_in_run(
                        stream_id, url, name, black_screen_only=True,
                        _media_semaphore=semaphore,
                        _cancel_check=stop_requested,
                        _provider_wait_timeout=0 if account_id in saturated_accounts else None,
                    )
                    if result.get("probe_status") == "cancelled":
                        return
                    if result.get("probe_status") == "skipped":
                        if result.get("capacity_wait_expired"):
                            saturated_accounts.add(account_id)
                        deferred_count += 1
                        return
                    is_black = result["is_black_screen"]

                    # None = indeterminate (ffmpeg timed out or returned no
                    # YAVG samples). Count as an error and leave the existing
                    # is_black_screen value in the DB alone — overwriting it
                    # with False on timeout was erasing findings from manual
                    # probes earlier in the pipeline.
                    if is_black is None:
                        error_count += 1
                        error_streams.append({
                            "id": stream_id,
                            "name": name,
                            "error": "detection indeterminate (timeout or no video samples)",
                        })
                    else:
                        db = get_session()
                        try:
                            stats = db.query(StreamStats).filter_by(stream_id=stream_id).first()
                            if stats:
                                stats.is_black_screen = is_black
                                db.commit()
                        finally:
                            db.close()
                        # GH-1062: mirror the definitive result into Dispatcharr's
                        # stream_stats as blank_detected (opt-in, change-only,
                        # never raises). Indeterminate results never reach here.
                        await prober.push_blank_detected_to_dispatcharr(stream_id, is_black)

                        if is_black:
                            black_count += 1
                            black_streams.append({"id": stream_id, "name": name})
                        else:
                            clear_count += 1
                except Exception as e:
                    from stream_prober import log_safe_detail, operator_safe_detail
                    # The log may name a refused host and address; the report may not (bead sfmql).
                    detail = operator_safe_detail(e) or "Black screen detection failed"
                    error_count += 1
                    error_streams.append({"id": stream_id, "name": name, "error": detail})
                    logger.warning("[%s] Black screen check failed for stream %s: %s", self.task_id, stream_id,
                                   log_safe_detail(e) or detail)
                finally:
                    completed += 1
                    self._set_progress(
                        current=completed,
                        total=total,
                        status="scanning",
                        current_item=name,
                        success_count=clear_count,
                        failed_count=black_count,
                        skipped_count=error_count + deferred_count,
                    )

        # Save group names before finally block clears them (needed for post-scan reorder)
        reorder_group_names = None
        if self._channel_groups and not self._auto_sync_groups:
            try:
                reorder_group_names = await self._resolve_group_names(prober)
            except Exception as resolve_err:
                # Group-name lookup failure is non-fatal: post-scan reorder is a
                # convenience step. Leaving reorder_group_names=None means the
                # reorder block below is skipped — preferable to aborting the scan.
                logger.warning(
                    "[%s] Failed to resolve group names for post-scan reorder: %s",
                    self.task_id,
                    resolve_err,
                )

        try:
            # Bounded fan-out, mirroring probe_streams_by_ids: a few workers per
            # M3U account pull streams one at a time. Starting one coroutine per
            # stream (2000+) made every one of them run probe admission at once,
            # i.e. thousands of concurrent get_stream/get_channel_stats calls
            # against a 20-connection Dispatcharr client. Those calls are wrapped
            # in asyncio.wait_for(timeout=10); cancelling queued/in-flight httpx
            # requests en masse leaked pool slots until every Dispatcharr call in
            # ECM failed with PoolTimeout (CLOSE-WAIT sockets) until a restart.
            #
            # Bounded per account (max_concurrent, at most half of
            # SCAN_MAX_IN_FLIGHT when several accounts have work) and overall
            # (SCAN_MAX_IN_FLIGHT): the overall
            # cap keeps many accounts from multiplying the per-account bound
            # back up, and no single saturated account can hold every slot.
            # Media concurrency stays max_concurrent (the media semaphore).
            # Workers are joined before this returns, so a cancelled holder
            # leaves none behind.
            await prober.run_account_queues(
                work_items, lambda item: scan_one(*item),
                account_of=lambda item: stream_map[item[0]].get("m3u_account"),
                per_account=max_concurrent, total=SCAN_MAX_IN_FLIGHT, stop=stop_requested,
            )
        except Exception as e:
            logger.error(
                "[%s] Black screen scan failed: %s", self.task_id, redact_exception(e)
            )
            stored = stored_exception_text(e)
            return TaskResult(
                success=False,
                message=f"Black screen scan failed: {stored}",
                error=stored,
                started_at=started_at,
                completed_at=datetime.utcnow(),
            )
        finally:
            # Restore original sample duration
            prober.black_screen_sample_duration = original_sample_duration

            # Clear overrides
            self._sample_duration_override = None
            self._max_concurrent_override = None
            self._channel_groups = None
            self._auto_sync_groups = False

        cancelled = stop_requested()
        status = "cancelled" if cancelled else "deferred" if deferred_count else "completed"
        self._set_progress(
            status=status,
            current=completed,
            total=total,
            success_count=clear_count,
            failed_count=black_count,
            skipped_count=error_count + deferred_count,
        )

        # Re-sort channels if black screens were found and auto-reorder is enabled
        reorder_count = 0
        if black_count > 0 and not cancelled and not deferred_count and prober.auto_reorder_after_probe:
            logger.info("[%s] %d black screen streams found, triggering smart sort reorder", self.task_id, black_count)
            self._set_progress(status="reordering", current_item="Reordering streams after black screen scan...")
            try:
                reordered = await prober._auto_reorder_channels(reorder_group_names)
                reorder_count = len(reordered)
                logger.info("[%s] Reordered %d channels after black screen scan", self.task_id, reorder_count)
            except Exception as e:
                logger.error("[%s] Auto-reorder after black screen scan failed: %s", self.task_id, e)

        details = {
            "black_screen_streams": black_streams[:50],
            "error_streams": error_streams[:50],
            "sample_duration": prober.black_screen_sample_duration,
            "reordered_channels": reorder_count,
        }

        if cancelled:
            return TaskResult(
                success=False,
                message="Black screen scan cancelled",
                error="CANCELLED",
                started_at=started_at,
                completed_at=datetime.utcnow(),
                total_items=total,
                success_count=clear_count,
                failed_count=black_count,
                skipped_count=error_count + deferred_count,
                details=details,
            )

        if deferred_count:
            from stream_prober import PROBE_DEFERRED_REASON

            details["deferred_reason"] = PROBE_DEFERRED_REASON
            return TaskResult(
                success=False, message=PROBE_DEFERRED_REASON, error="PROBE_DEFERRED",
                started_at=started_at, completed_at=datetime.now(UTC).replace(tzinfo=None), total_items=total,
                success_count=clear_count, failed_count=black_count,
                skipped_count=error_count + deferred_count, details=details,
            )

        reorder_msg = f", reordered {reorder_count} channels" if reorder_count else ""
        return TaskResult(
            success=True,
            message=f"Scanned {total} streams: {black_count} black screen, {clear_count} clear, {error_count} errors{reorder_msg}",
            started_at=started_at,
            completed_at=datetime.utcnow(),
            total_items=total,
            success_count=clear_count,
            failed_count=black_count,
            skipped_count=error_count,
            details=details,
        )

    async def _resolve_group_names(self, prober) -> list[str]:
        """Resolve channel_groups (which may be IDs or names) to group names."""
        if not self._channel_groups:
            return []
        # If already strings, return as-is
        if isinstance(self._channel_groups[0], str):
            return self._channel_groups
        # IDs → names
        try:
            all_groups = await prober.client.get_channel_groups()
            id_to_name = {g["id"]: g.get("name") for g in all_groups}
            return [id_to_name[gid] for gid in self._channel_groups if gid in id_to_name]
        except Exception as e:
            logger.warning("[%s] Failed to resolve group IDs to names: %s", self.task_id, e)
            return []

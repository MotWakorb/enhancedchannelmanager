"""
Tasks router — scheduled tasks, cron, and task schedule management endpoints.

Extracted from main.py (Phase 2 of v0.13.0 backend refactor).
"""
import logging
import time
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, model_validator

from auth import ResolveIsAdminIfEnabled, ResolveIsMcpServicePrincipalIfEnabled, require_admin_for
from database import get_session
from dispatcharr_client import get_client
from log_utils import redact_exception, redact_exception_text, validator_refusal_text

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Tasks"])

# bead vrjwg: tasks and their schedules are shared by every user, so every task
# write, run and cancel is admin-only at the route. The MCP principal is
# admitted by this gate (the run_task, cancel_task and schedule tools call
# these routes) and refused the privileged tasks below in the handler.
#
# Before vrjwg the routes were open to every signed-in user and the handler
# admin-gated only the task ids below, so the checks on ``is_admin`` in the
# handlers now refuse nobody the route gate has not already refused. They are
# kept as defence in depth, with the MCP refusals they share a helper with.
_ADMIN_TASK_CHANGE = require_admin_for("change scheduled tasks")
_ADMIN_TASK_RUN = require_admin_for("run or cancel scheduled tasks")

# Task ids that may ONLY be driven by an admin (or in auth-disabled setup mode).
# These tasks delete application data, restore/produce credential-bearing backup
# artifacts, or push config OUTBOUND to another instance. Since bead vrjwg every
# task route is admin-only, so this set matters for the MCP refusal below.
#
# 7ipq2.3: cross-instance sync tasks are registered PER TARGET as
# ``dbas_sync_<sync_target_id>`` (ADR-013 S6 — dynamic ids, one per SyncTarget
# row), so exact-set membership cannot cover them; use
# :func:`is_privileged_task_id`, which also matches the per-target prefix.
# The legacy ``dbas_sync`` id stays in the set as defence in depth (it is no
# longer registered, so a run attempt 404s — but it must never be less gated).
PRIVILEGED_TASK_IDS = frozenset({
    "cleanup", "dbas_restore", "dbas_backup", "dbas_sync",
})

# Prefixes of dynamically registered privileged task-id families (currently
# only per-target cross-instance sync). Dynamic ids come from code-controlled
# registration (SyncTarget rows), never raw user input — matching the prefix
# conservatively over-gates at worst.
PRIVILEGED_TASK_ID_PREFIXES = ("dbas_sync_",)


def is_privileged_task_id(task_id: str) -> bool:
    """Whether this task id requires an admin to run/cancel (O8TBV-1)."""
    return task_id in PRIVILEGED_TASK_IDS or task_id.startswith(
        PRIVILEGED_TASK_ID_PREFIXES
    )


# Task ids that need an admin to run, cancel or configure, but that the MCP
# service principal may still drive (bead enhancedchannelmanager-f88y3.10;
# a trade-off). ``m3u_refresh`` makes Dispatcharr
# re-fetch provider playlists, the same effect as ``POST /api/m3u/refresh``,
# which is admin-gated. The principal is admitted there by the capability
# matrix and the shipped ``run_task`` tool names this task, so it is not put in
# PRIVILEGED_TASK_IDS, which also refuses the principal and fails closed when
# the task registry is unavailable.
ADMIN_TASK_IDS = frozenset({"m3u_refresh"})


def requires_admin_task_id(task_id: str) -> bool:
    """Whether an authenticated non-admin is refused for this task id."""
    return is_privileged_task_id(task_id) or task_id in ADMIN_TASK_IDS


# Tasks that ordinary users may run and schedule, but whose run also refreshes
# every M3U account first when ``refresh_m3us_before_probe`` is on (bead
# enhancedchannelmanager-f88y3.10; a trade-off). Every write a
# non-admin makes to one records that in the task parameter
# ``tasks.stream_probe.REQUESTED_BY_NON_ADMIN``, and the run then skips the
# refresh and says so. A non-admin cannot clear it; an admin's write leaves it
# as sent.
NON_ADMIN_REFRESH_TASK_IDS = frozenset({"stream_probe"})


def _stamp_non_admin_request(
    task_id: str, parameters: Optional[dict], is_admin: bool
) -> Optional[dict]:
    """Return ``parameters`` with the non-admin requester flag set, if it applies."""
    if is_admin or task_id not in NON_ADMIN_REFRESH_TASK_IDS:
        return parameters
    from tasks.stream_probe import REQUESTED_BY_NON_ADMIN

    stamped = dict(parameters or {})
    stamped[REQUESTED_BY_NON_ADMIN] = True
    return stamped


def _schedule_parameters(task_id: str, schedule_id: int) -> Optional[dict]:
    """The stored parameters of one of ``task_id``'s schedules, or ``None``."""
    from models import TaskSchedule

    session = get_session()
    try:
        schedule = session.query(TaskSchedule).filter(
            TaskSchedule.id == schedule_id, TaskSchedule.task_id == task_id
        ).first()
        return schedule.get_parameters() if schedule else None
    finally:
        session.close()


def _reject_mcp_privileged_task(task_id: str, caller_is_mcp: bool) -> None:
    """Keep destructive and credential-bearing tasks under human authority."""
    if caller_is_mcp and is_privileged_task_id(task_id):
        raise HTTPException(
            status_code=403,
            detail=(
                "The MCP service principal cannot activate or configure this "
                "privileged task; a human operator admin is required"
            ),
        )


def _authorize_privileged_task_write(
    task_id: str, is_admin: bool, caller_is_mcp: bool
) -> None:
    """Require a human admin for privileged task configuration or activation."""
    if requires_admin_task_id(task_id) and not is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    _reject_mcp_privileged_task(task_id, caller_is_mcp)


# -------------------------------------------------------------------------
# Request / Response models
# -------------------------------------------------------------------------

class TaskConfigUpdate(BaseModel):
    """Request model for updating task configuration."""
    enabled: Optional[bool] = None
    schedule_type: Optional[str] = None
    interval_seconds: Optional[int] = None
    cron_expression: Optional[str] = None
    schedule_time: Optional[str] = None
    timezone: Optional[str] = None
    config: Optional[dict] = None  # Task-specific configuration (source_ids, account_ids, etc.)
    # Alert configuration
    send_alerts: Optional[bool] = None  # Master toggle for external alerts (email, etc.)
    alert_on_success: Optional[bool] = None  # Alert when task succeeds
    alert_on_warning: Optional[bool] = None  # Alert on partial failures
    alert_on_error: Optional[bool] = None  # Alert on complete failures
    alert_on_info: Optional[bool] = None  # Alert on info messages
    # Notification channels
    send_to_email: Optional[bool] = None  # Send alerts via email
    send_to_discord: Optional[bool] = None  # Send alerts via Discord
    send_to_telegram: Optional[bool] = None  # Send alerts via Telegram
    send_to_webhook: Optional[bool] = None  # Send alerts to every generic webhook alert method
    show_notifications: Optional[bool] = None  # Show in NotificationCenter (bell icon)


class TaskRunRequest(BaseModel):
    """Request body for running a task."""
    schedule_id: Optional[int] = None  # Run with parameters from a specific schedule
    parameters: Optional[dict] = None  # Ad-hoc parameters for one-off runs


class CronValidateRequest(BaseModel):
    """Request to validate a cron expression."""
    expression: str


class TaskScheduleCreate(BaseModel):
    """Request body for creating a task schedule."""
    name: Optional[str] = None
    enabled: bool = True
    schedule_type: Literal['interval', 'daily', 'weekly', 'biweekly', 'monthly']
    interval_seconds: Optional[int] = None
    schedule_time: Optional[str] = None  # HH:MM format
    timezone: Optional[str] = None
    days_of_week: Optional[list] = None  # List of day numbers (0=Sunday, 6=Saturday)
    day_of_month: Optional[int] = None  # 1-31, or -1 for last day
    parameters: Optional[dict] = None  # Task-specific parameters (e.g., channel_groups, batch_size)

    @model_validator(mode="after")
    def _validate_interval_seconds_positive(self):
        """Reject interval schedules with NULL/<=0 ``interval_seconds`` (bd-lbkck).

        Defense in depth for bd-p5b8i: the placeholder bug wrote
        ``task_schedules`` rows with ``schedule_type='interval'`` and
        ``interval_seconds=0``/``NULL``, which surfaces as a fatal
        "no next-run" condition in the calculator. The DBA spike's
        verbatim conclusion: "interval/0 as a valid state is always a
        bug". This validator surfaces a 422 with a clear message at the
        API surface so the bad shape never reaches the DB. Alembic
        migration 0012 adds the matching CHECK constraint for the
        backup-restore and future-code-path attack surfaces.
        """
        if self.schedule_type == "interval" and (
            self.interval_seconds is None or self.interval_seconds <= 0
        ):
            raise ValueError(
                "interval_seconds must be > 0 when schedule_type is 'interval'"
            )
        return self


class TaskScheduleUpdate(BaseModel):
    """Request body for updating a task schedule."""
    name: Optional[str] = None
    enabled: Optional[bool] = None
    schedule_type: Optional[Literal['interval', 'daily', 'weekly', 'biweekly', 'monthly']] = None
    interval_seconds: Optional[int] = None
    schedule_time: Optional[str] = None
    timezone: Optional[str] = None
    days_of_week: Optional[list] = None
    day_of_month: Optional[int] = None
    parameters: Optional[dict] = None  # Task-specific parameters

    @model_validator(mode="after")
    def _validate_interval_seconds_positive(self):
        """Reject updates that would set interval schedule to <=0 (bd-lbkck).

        Two cases must be rejected:

        1. Both ``schedule_type='interval'`` and ``interval_seconds`` provided
           in the same PATCH, where ``interval_seconds`` is NULL/<=0.
        2. ``schedule_type='interval'`` provided alone without
           ``interval_seconds`` — the existing DB row may have a NULL
           ``interval_seconds`` (in which case the result is interval/NULL
           = the bug). Rejecting forces the operator to supply both fields
           together, which is the correct posture for a schema invariant.

        Cases the validator deliberately does NOT block (insufficient
        context at this layer):

        - ``interval_seconds`` provided alone with NULL/<=0 value but no
          ``schedule_type`` — the existing row's ``schedule_type`` may be
          'daily' (in which case NULL interval_seconds is correct). The
          PATCH handler in ``update_task_schedule`` cross-checks against
          the loaded row after this validator runs; the DB CHECK
          constraint (migration 0012) is the backstop for fresh installs.

        The router's PATCH handler must do a final cross-check against
        the loaded row's ``schedule_type`` because case 1 above can also
        be triggered by ``interval_seconds=0`` patched onto a row that
        is currently interval — this validator catches the
        ``schedule_type='interval'`` half; the handler catches the
        update-against-existing-interval half.
        """
        # Case 1: explicit interval type + bad interval_seconds in same PATCH.
        if self.schedule_type == "interval" and (
            self.interval_seconds is None or self.interval_seconds <= 0
        ):
            raise ValueError(
                "interval_seconds must be > 0 when schedule_type is 'interval'"
            )
        # Case 2 is the same condition expressed differently — the
        # short-circuit above catches both. (When schedule_type='interval'
        # is provided alone, interval_seconds is None by default → fails
        # the check.)
        return self


# Task parameter schemas - defines what parameters each task type accepts
# This is used by the frontend to render appropriate form fields
TASK_PARAMETER_SCHEMAS = {
    "stream_probe": {
        "description": "Stream health probing parameters",
        "parameters": [
            {
                "name": "auto_sync_groups",
                "type": "boolean",
                "label": "Auto-sync groups",
                "description": "Automatically probe all current groups at runtime (ignores group selection below)",
                "default": False,
            },
            {
                "name": "channel_groups",
                "type": "number_array",
                "label": "Channel Groups",
                "description": "Which channel groups to include in the probe",
                "default": [],
                "source": "channel_groups",  # Tells UI to fetch from channel groups API
            },
            {
                "name": "allow_reorder_after_probe",
                "type": "boolean",
                "label": "Allow stream reordering",
                "description": "Allow this schedule to apply the global auto-reorder setting after probing",
                "default": True,
            },
            {
                "name": "timeout",
                "type": "number",
                "label": "Timeout (seconds)",
                "description": "Timeout per stream probe in seconds",
                "default": 30,
                "min": 5,
                "max": 300,
            },
            {
                "name": "max_concurrent",
                "type": "number",
                "label": "Max Concurrent",
                "description": "Maximum concurrent probe operations",
                "default": 3,
                "min": 1,
                "max": 20,
            },
        ],
    },
    "m3u_refresh": {
        "description": "M3U account refresh parameters",
        "parameters": [
            {
                "name": "account_ids",
                "type": "number_array",
                "label": "M3U Accounts",
                "description": "Which M3U accounts to refresh (empty = all accounts)",
                "default": [],
                "source": "m3u_accounts",  # Tells UI to fetch from M3U accounts API
            },
        ],
    },
    "epg_refresh": {
        "description": "EPG data refresh parameters",
        "parameters": [
            {
                "name": "source_ids",
                "type": "number_array",
                "label": "EPG Sources",
                "description": "Which EPG sources to refresh (empty = all sources)",
                "default": [],
                "source": "epg_sources",  # Tells UI to fetch from EPG sources API
            },
        ],
    },
    "cleanup": {
        "description": "Cleanup task parameters",
        "parameters": [
            {
                "name": "retention_days",
                "type": "number",
                "label": "Retention Days",
                "description": "Keep data for this many days (0 = use default)",
                "default": 0,
                "min": 0,
                "max": 365,
            },
        ],
    },
    "failed_stream_reprobe": {
        "description": "Re-probe failed/timed-out streams",
        "parameters": [
            {
                "name": "timeout",
                "type": "number",
                "label": "Timeout (seconds)",
                "description": "Timeout per stream probe in seconds",
                "default": 30,
                "min": 5,
                "max": 300,
            },
            {
                "name": "max_concurrent",
                "type": "number",
                "label": "Max Concurrent",
                "description": "Maximum concurrent probe operations",
                "default": 3,
                "min": 1,
                "max": 20,
            },
        ],
    },
    "struck_stream_cleanup": {
        "description": "Remove struck-out streams from channels",
        "parameters": [],
    },
    "auto_creation": {
        "description": "Auto-create channels from streams based on rules",
        "parameters": [
            {
                "name": "rule_ids",
                "type": "number_array",
                "label": "Rules",
                "description": "Exact rules to run; empty selections are rejected",
                "required": True,
                "source": "auto_creation_rules",
            },
        ],
    },
    "black_screen_scan": {
        "description": "Scan probed streams for black screens",
        "parameters": [
            {
                "name": "sample_duration",
                "type": "number",
                "label": "Sample Duration (seconds)",
                "description": "How long to sample each stream for black screen detection",
                "default": 5,
                "min": 3,
                "max": 30,
            },
            {
                "name": "max_concurrent",
                "type": "number",
                "label": "Max Concurrent",
                "description": "Maximum concurrent black screen checks",
                "default": 3,
                "min": 1,
                "max": 10,
            },
            {
                "name": "auto_sync_groups",
                "type": "boolean",
                "label": "Auto-sync groups",
                "description": "Scan all probed streams regardless of group selection",
                "default": False,
            },
            {
                "name": "channel_groups",
                "type": "number_array",
                "label": "Channel Groups",
                "description": "Only scan streams in these channel groups",
                "default": [],
                "source": "channel_groups",
            },
        ],
    },
    "playback_probe": {
        "description": "Play top watched channels' streams and count in-place reconnects and failed starts",
        "parameters": [
            {
                "name": "top_channels",
                "type": "number",
                "label": "Top Channels",
                "description": "Number of most-watched channels (by watch time) to sample",
                "default": 10,
                "min": 1,
                "max": 100,
            },
            {
                "name": "sample_minutes",
                "type": "number",
                "label": "Sample Length (minutes)",
                "description": (
                    "How long to play each stream (at least 4 minutes, so three samples reach the "
                    "10 minutes needed to classify a stream); streams are sampled one at a time"
                ),
                "default": 5,
                "min": 4,
                "max": 30,
            },
            {
                "name": "playback_retest_days",
                "type": "number",
                "label": "Retest After (days)",
                "description": "Also sample a channel's other streams when their last playback sample is older than this",
                "default": 7,
                "min": 1,
                "max": 90,
            },
            {
                "name": "run_budget_minutes",
                "type": "number",
                "label": "Run Budget (minutes)",
                "description": (
                    "Wall-clock limit for one run. A sample starts only if it fits in what is left; "
                    "streams not reached are sampled first on the next run"
                ),
                "default": 60,
                "min": 1,
                "max": 720,
            },
        ],
    },
    "yaml_backup": {
        "description": "YAML backup parameters",
        "parameters": [
            {
                "name": "sections",
                "type": "string_array",
                "label": "Sections to Include",
                "description": "Which sections to include in the backup (empty = all sections)",
                "default": [],
                "source": "backup_sections",
            },
            {
                "name": "retention_count",
                "type": "number",
                "label": "Backups to Keep",
                "description": "Number of backup files to retain (oldest are deleted)",
                "default": 10,
                "min": 1,
                "max": 100,
            },
        ],
    },
}


# -------------------------------------------------------------------------
# Scheduled Tasks API
# -------------------------------------------------------------------------

# NOTE: Non-parameterized routes (/engine/status, /history/all,
# /parameter-schemas) are defined BEFORE /{task_id} so they are not
# shadowed by the path parameter.

@router.get("/api/tasks/engine/status", tags=["Tasks"])
async def get_engine_status():
    """Get task engine status."""
    logger.debug("[TASKS] GET /api/tasks/engine/status")
    try:
        from task_engine import get_engine
        engine = get_engine()
        return engine.get_status()
    except Exception as e:
        logger.error("[TASKS] Failed to get engine status: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/tasks/history/all", tags=["Tasks"])
async def get_all_task_history(limit: int = 100, offset: int = 0):
    """Get execution history for all tasks."""
    logger.debug("[TASKS] GET /api/tasks/history/all - limit=%s offset=%s", limit, offset)
    try:
        from task_engine import get_engine
        engine = get_engine()
        history = engine.get_task_history(task_id=None, limit=limit, offset=offset)
        return {"history": history}
    except Exception as e:
        logger.error("[TASKS] Failed to get all task history: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/tasks/parameter-schemas", tags=["Tasks"])
async def get_all_task_parameter_schemas():
    """Get parameter schemas for all task types."""
    logger.debug("[TASKS] GET /api/tasks/parameter-schemas")
    return {"schemas": TASK_PARAMETER_SCHEMAS}


@router.get("/api/tasks", tags=["Tasks"])
async def list_tasks():
    """Get all registered tasks with their status, including schedules."""
    start_time = time.time()
    try:
        from task_registry import get_registry
        from models import TaskSchedule, ScheduledTask
        from schedule_calculator import describe_schedule

        registry = get_registry()
        tasks = registry.get_all_task_statuses()

        # Include schedules and alert config for each task
        session = get_session()
        try:
            for task in tasks:
                task_id = task.get('task_id')
                if task_id:
                    # Get alert configuration from ScheduledTask
                    db_task = session.query(ScheduledTask).filter(ScheduledTask.task_id == task_id).first()
                    if db_task:
                        task['send_alerts'] = db_task.send_alerts
                        task['alert_on_success'] = db_task.alert_on_success
                        task['alert_on_warning'] = db_task.alert_on_warning
                        task['alert_on_error'] = db_task.alert_on_error
                        task['alert_on_info'] = db_task.alert_on_info
                        task['send_to_email'] = db_task.send_to_email
                        task['send_to_discord'] = db_task.send_to_discord
                        task['send_to_telegram'] = db_task.send_to_telegram
                        task['send_to_webhook'] = db_task.send_to_webhook
                        task['show_notifications'] = db_task.show_notifications

                    # Get schedules
                    schedules = session.query(TaskSchedule).filter(TaskSchedule.task_id == task_id).all()
                    task['schedules'] = []
                    for schedule in schedules:
                        schedule_dict = schedule.to_dict()
                        schedule_dict['description'] = describe_schedule(
                            schedule_type=schedule.schedule_type,
                            interval_seconds=schedule.interval_seconds,
                            schedule_time=schedule.schedule_time,
                            timezone=schedule.timezone,
                            days_of_week=schedule.get_days_of_week_list(),
                            day_of_month=schedule.day_of_month,
                        )
                        selection_error = _schedule_parameter_error(
                            task_id, schedule.get_parameters()
                        )
                        if selection_error:
                            schedule_dict['selection_error'] = selection_error
                        task['schedules'].append(schedule_dict)

                    # Source "Next Run" from the child schedule rows (the real
                    # firing source) instead of the registry's stale in-memory
                    # value (issue #468 / bd-a80u2). Only override when schedule
                    # rows exist — legacy/manual tasks with none keep the
                    # in-memory fallback.
                    if schedules:
                        task['next_run'] = _earliest_enabled_next_run(schedules)

                    # vkktd.3: ``enabled`` here is the PARENT scheduled_tasks
                    # gate (registry ``_enabled``). Firing also needs >=1 enabled
                    # CHILD schedule (task_engine requires BOTH), so a task can
                    # read enabled=True yet never fire (next_run=null). Surface an
                    # explicit ``effective_enabled`` so a client can present the
                    # true firing state and never show a bare "Enabled". Tasks
                    # with no child schedules mirror ``enabled`` (they don't fire
                    # via the multi-schedule path).
                    effective = bool(task.get('enabled'))
                    if schedules:
                        effective = effective and any(s.enabled for s in schedules)
                    task['effective_enabled'] = effective
        finally:
            session.close()

        duration_ms = (time.time() - start_time) * 1000
        running_tasks = [t.get('task_id') for t in tasks if t.get('status') == 'running']
        logger.debug(
            "[TASKS] Listed %s tasks in %.1fms%s",
            len(tasks), duration_ms,
            " - running: %s" % running_tasks if running_tasks else ""
        )
        return {"tasks": tasks}
    except Exception as e:
        logger.error("[TASKS] Failed to list tasks: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/tasks/{task_id}", tags=["Tasks"])
async def get_task(task_id: str):
    """Get status for a specific task, including all schedules."""
    logger.debug("[TASKS] GET /api/tasks/%s", task_id)
    try:
        from task_registry import get_registry
        from models import TaskSchedule, ScheduledTask
        from schedule_calculator import describe_schedule

        registry = get_registry()
        status = registry.get_task_status(task_id)
        if status is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found")

        # Include schedules and alert config in the response
        session = get_session()
        try:
            # Get alert configuration from ScheduledTask
            db_task = session.query(ScheduledTask).filter(ScheduledTask.task_id == task_id).first()
            if db_task:
                status['send_alerts'] = db_task.send_alerts
                status['alert_on_success'] = db_task.alert_on_success
                status['alert_on_warning'] = db_task.alert_on_warning
                status['alert_on_error'] = db_task.alert_on_error
                status['alert_on_info'] = db_task.alert_on_info
                status['send_to_email'] = db_task.send_to_email
                status['send_to_discord'] = db_task.send_to_discord
                status['send_to_telegram'] = db_task.send_to_telegram
                status['send_to_webhook'] = db_task.send_to_webhook
                status['show_notifications'] = db_task.show_notifications

            # Get schedules
            schedules = session.query(TaskSchedule).filter(TaskSchedule.task_id == task_id).all()
            status['schedules'] = []
            for schedule in schedules:
                schedule_dict = schedule.to_dict()
                schedule_dict['description'] = describe_schedule(
                    schedule_type=schedule.schedule_type,
                    interval_seconds=schedule.interval_seconds,
                    schedule_time=schedule.schedule_time,
                    timezone=schedule.timezone,
                    days_of_week=schedule.get_days_of_week_list(),
                    day_of_month=schedule.day_of_month,
                )
                selection_error = _schedule_parameter_error(
                    task_id, schedule.get_parameters()
                )
                if selection_error:
                    schedule_dict['selection_error'] = selection_error
                status['schedules'].append(schedule_dict)

            # Source "Next Run" from the child schedule rows (the real firing
            # source) instead of the registry's stale in-memory value
            # (issue #468 / bd-a80u2).
            if schedules:
                status['next_run'] = _earliest_enabled_next_run(schedules)

            # vkktd.3: expose the true firing gate alongside the parent-only
            # ``enabled`` (see /api/tasks for rationale).
            effective = bool(status.get('enabled'))
            if schedules:
                effective = effective and any(s.enabled for s in schedules)
            status['effective_enabled'] = effective
        finally:
            session.close()

        return status
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[TASKS] Failed to get task %s: %s", task_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.patch("/api/tasks/{task_id}", tags=["Tasks"], dependencies=[_ADMIN_TASK_CHANGE])
async def update_task(
    task_id: str,
    config: TaskConfigUpdate,
    is_admin: bool = ResolveIsAdminIfEnabled,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Update task configuration."""
    _authorize_privileged_task_write(task_id, is_admin, caller_is_mcp)
    logger.debug("[TASKS] PATCH /api/tasks/%s", task_id)
    # The legacy task-level schedule runs on this config (bead f88y3.10).
    config.config = _stamp_non_admin_request(task_id, config.config, is_admin)
    try:
        if (
            task_id == "cleanup"
            and config.config is not None
            and "event_sync_review_retention_days" in config.config
        ):
            from services.event_sync_review_store import validate_review_retention_days
            try:
                validate_review_retention_days(
                    config.config["event_sync_review_retention_days"]
                )
            except ValueError as e:
                raise HTTPException(status_code=422, detail=validator_refusal_text(e)) from e
        from task_registry import get_registry
        registry = get_registry()

        result = registry.update_task_config(
            task_id=task_id,
            enabled=config.enabled,
            schedule_type=config.schedule_type,
            interval_seconds=config.interval_seconds,
            cron_expression=config.cron_expression,
            schedule_time=config.schedule_time,
            timezone=config.timezone,
            task_config=config.config,
            send_alerts=config.send_alerts,
            alert_on_success=config.alert_on_success,
            alert_on_warning=config.alert_on_warning,
            alert_on_error=config.alert_on_error,
            alert_on_info=config.alert_on_info,
            send_to_email=config.send_to_email,
            send_to_discord=config.send_to_discord,
            send_to_telegram=config.send_to_telegram,
            send_to_webhook=config.send_to_webhook,
            show_notifications=config.show_notifications,
        )

        if result is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found")

        return result
    except HTTPException:
        raise
    except ValueError as e:
        # The registry's config validation: ECM's own refusal text, or the
        # safe mapping for a ValueError a dependency raised (f88y3.18, S8-5).
        raise HTTPException(status_code=422, detail=validator_refusal_text(e)) from e
    except Exception as e:
        logger.error("[TASKS] Failed to update task %s: %s", task_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


def _validate_run_parameters(task_id: str, parameters: Optional[dict]) -> None:
    """Apply task-specific invariants before ad-hoc parameters reach the engine."""
    try:
        from task_registry import get_registry
        task_class = get_registry().get_task_class(task_id)
    except Exception as e:
        # A privileged task's validator is a security boundary (dbas_restore
        # refuses artifact_path, bead iuf0f), so an unavailable registry fails
        # closed for it, as _validate_schedule_parameters does.
        if is_privileged_task_id(task_id):
            logger.error(
                "[TASKS] Cannot validate privileged task run parameters for %s: %s",
                task_id,
                redact_exception_text(e),
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    f"Cannot validate privileged task run for {task_id}: "
                    "task registry is unavailable"
                ),
            ) from e
        logger.debug(
            "[TASKS] Could not validate run parameters for %s: %s",
            task_id, redact_exception_text(e),
        )
        return
    # An unregistered task (task_class None) is not refused here: the engine
    # resolves its instance from the same registry and returns 404 without
    # running anything, so no unvalidated parameters can reach a task.

    validator = getattr(task_class, "validate_run_parameters", None) if task_class else None
    if validator:
        try:
            validator(parameters)
        except ValueError as e:
            # ECM's own refusal text, or the safe mapping for a ValueError a
            # dependency raised (enhancedchannelmanager-f88y3.18, S8-5).
            raise HTTPException(status_code=422, detail=validator_refusal_text(e)) from e


@router.post("/api/tasks/{task_id}/run", tags=["Tasks"], dependencies=[_ADMIN_TASK_RUN])
async def run_task(
    task_id: str,
    request: Optional[TaskRunRequest] = None,
    is_admin: bool = ResolveIsAdminIfEnabled,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Manually trigger a task execution.

    Ordinary, user-triggerable tasks are unchanged. Privileged tasks are refused
    for authenticated non-admins; this includes Database Cleanup because its
    retention parameters directly delete persisted application data.
    """
    logger.debug("[TASKS] POST /api/tasks/%s/run", task_id)
    if requires_admin_task_id(task_id) and not is_admin:
        logger.warning(
            "[TASKS] Refusing privileged task run for non-admin: task=%s", task_id
        )
        raise HTTPException(status_code=403, detail="Admin access required")
    # DBAS backup is human-only as a whole. Its ad-hoc parameters can activate
    # outbound uploads, retention pruning, or credential export; filtering a
    # few truthy spellings would leave coercion and future-parameter bypasses.
    _reject_mcp_privileged_task(task_id, caller_is_mcp)
    try:
        _validate_run_parameters(task_id, request.parameters if request else None)
        from task_engine import get_engine
        engine = get_engine()
        schedule_id = request.schedule_id if request else None
        ad_hoc_parameters = request.parameters if request else None
        if not is_admin and task_id in NON_ADMIN_REFRESH_TASK_IDS:
            # Ad-hoc parameters replace a schedule's in the engine, so the
            # requester flag is merged onto the schedule's own parameters.
            if not ad_hoc_parameters and schedule_id:
                ad_hoc_parameters = _schedule_parameters(task_id, schedule_id)
            ad_hoc_parameters = _stamp_non_admin_request(task_id, ad_hoc_parameters, is_admin)
        result = await engine.run_task(task_id, schedule_id=schedule_id, parameters=ad_hoc_parameters)

        if result is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found")

        return result.to_dict()
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[TASKS] Failed to run task %s: %s", task_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/api/tasks/{task_id}/cancel", tags=["Tasks"], dependencies=[_ADMIN_TASK_RUN])
async def cancel_task(
    task_id: str,
    is_admin: bool = ResolveIsAdminIfEnabled,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Cancel a running task.

    Privileged tasks (:data:`PRIVILEGED_TASK_IDS`) and :data:`ADMIN_TASK_IDS`
    are refused for non-admins, mirroring :func:`run_task` (O8TBV-1) so a
    non-admin can neither start nor interfere with them.
    """
    logger.debug("[TASKS] POST /api/tasks/%s/cancel", task_id)
    if requires_admin_task_id(task_id) and not is_admin:
        logger.warning(
            "[TASKS] Refusing privileged task cancel for non-admin: task=%s", task_id
        )
        raise HTTPException(status_code=403, detail="Admin access required")
    _reject_mcp_privileged_task(task_id, caller_is_mcp)
    try:
        from task_engine import get_engine
        engine = get_engine()
        result = await engine.cancel_task(task_id)
        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result.get("message", f"Task {task_id} not found"))
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[TASKS] Failed to cancel task %s: %s", task_id, redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/tasks/{task_id}/history", tags=["Tasks"])
async def get_task_history(task_id: str, limit: int = 50, offset: int = 0):
    """Get execution history for a task."""
    logger.debug("[TASKS] GET /api/tasks/%s/history - limit=%s offset=%s", task_id, limit, offset)
    try:
        from task_engine import get_engine
        engine = get_engine()
        history = engine.get_task_history(task_id=task_id, limit=limit, offset=offset)
        return {"history": history}
    except Exception as e:
        logger.error(
            "[TASKS] Failed to get history for task %s: %s", task_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


def _run_parameter_schema(task_id: str) -> Optional[dict]:
    """The task's own declaration of its ad-hoc run parameters, or None.

    Read off the registered task CLASS (never instantiated here) so this stays a
    cheap read on a GET. See :attr:`task_scheduler.TaskScheduler.run_parameter_schema`.
    """
    try:
        from task_registry import get_registry
        task_class = get_registry().get_task_class(task_id)
    except Exception as e:  # pragma: no cover — registry lookup is best-effort
        logger.debug(
            "[TASKS] Could not read run parameters for %s: %s", task_id, redact_exception_text(e)
        )
        return None
    schema = getattr(task_class, "run_parameter_schema", None) if task_class else None
    if not schema or not schema.get("parameters"):
        return None
    return schema


def _schedule_parameter_schema(task_id: str) -> Optional[dict]:
    """Return schedule-only parameters declared by the registered task class."""
    try:
        from task_registry import get_registry
        task_class = get_registry().get_task_class(task_id)
    except Exception as e:  # pragma: no cover - registry lookup is best-effort
        logger.debug(
            "[TASKS] Could not read schedule parameters for %s: %s",
            task_id, redact_exception_text(e),
        )
        return None
    schema = (
        getattr(task_class, "schedule_parameter_schema", None)
        if task_class
        else None
    )
    if not schema or not schema.get("parameters"):
        return None
    return schema


def _validate_playback_probe_parameters(parameters: dict) -> None:
    """Refuse Playback Probe schedule values the task cannot use as given.

    Sample Length below 4 minutes cannot reach the unstable classifier's
    10-minute minimum exposure within the three-sample window (bead
    enhancedchannelmanager-0m06f.6.5). Stored older values are clamped at
    runtime by the task instead.
    """
    def whole_number(name):
        value = parameters.get(name)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
            raise HTTPException(status_code=422, detail=f"{name} must be a whole number")
        return int(value)

    sample = whole_number("sample_minutes")
    if sample is not None and not 4 <= sample <= 30:
        raise HTTPException(
            status_code=422,
            detail=(
                "Sample Length must be at least 4 minutes (and at most 30): three samples must reach "
                "the 10 minutes of playback needed to classify a stream"
            ),
        )
    budget = whole_number("run_budget_minutes")
    if budget is not None and not 1 <= budget <= 720:
        raise HTTPException(status_code=422, detail="Run Budget must be between 1 and 720 minutes")


def _validate_schedule_parameters(task_id: str, parameters: Optional[dict]) -> None:
    """Apply task-specific invariants before a schedule can be persisted."""
    if (
        task_id == "stream_probe"
        and parameters is not None
        and "allow_reorder_after_probe" in parameters
        and type(parameters["allow_reorder_after_probe"]) is not bool
    ):
        raise HTTPException(
            status_code=422,
            detail="allow_reorder_after_probe must be a boolean",
        )
    if task_id == "playback_probe" and parameters:
        _validate_playback_probe_parameters(parameters)

    try:
        from task_registry import get_registry
        task_class = get_registry().get_task_class(task_id)
    except Exception as e:
        if is_privileged_task_id(task_id):
            logger.error(
                "[TASKS] Cannot validate privileged task schedule for %s: %s",
                task_id,
                redact_exception_text(e),
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    f"Cannot validate privileged task schedule for {task_id}: "
                    "task registry is unavailable"
                ),
            ) from e
        logger.debug(
            "[TASKS] Could not validate schedule parameters for %s: %s",
            task_id, redact_exception_text(e),
        )
        return
    if task_class is None and is_privileged_task_id(task_id):
        raise HTTPException(
            status_code=503,
            detail=(
                f"Cannot validate privileged task schedule for {task_id}: "
                "task is not registered"
            ),
        )
    validator = getattr(task_class, "validate_schedule_parameters", None) if task_class else None
    if validator:
        try:
            validator(parameters)
        except ValueError as e:
            # ECM's own refusal text, or the safe mapping for a ValueError a
            # dependency raised (enhancedchannelmanager-f88y3.18, S8-5).
            raise HTTPException(status_code=422, detail=validator_refusal_text(e)) from e


def _schedule_parameter_error(task_id: str, parameters: Optional[dict]) -> Optional[str]:
    """Return a visible stale-schedule error without mutating stored scope."""
    try:
        _validate_schedule_parameters(task_id, parameters)
    except HTTPException as error:
        return str(error.detail)
    return None


def _bind_sync_schedule_credential_version(
    session, task_id: str, parameters: dict
) -> dict:
    """Bind confirmed sync apply to the target's current server-side version."""
    if not task_id.startswith(PRIVILEGED_TASK_ID_PREFIXES):
        return parameters

    from export_models import SyncTarget
    from task_registry import get_registry

    task_class = get_registry().get_task_class(task_id)
    target_id = getattr(task_class, "bound_sync_target_id", None)
    if target_id is None:
        raise HTTPException(
            status_code=422,
            detail="Cannot authorize sync schedule: task has no bound sync target",
        )

    target = session.query(SyncTarget).filter(SyncTarget.id == target_id).first()
    if target is None or target.credential_version is None:
        raise HTTPException(
            status_code=422,
            detail="Cannot authorize sync schedule: sync target is unavailable",
        )

    bound = dict(parameters)
    bound["cloud_credential_version"] = int(target.credential_version)
    return bound


@router.get("/api/tasks/{task_id}/parameter-schema", tags=["Tasks"])
async def get_task_parameter_schema(task_id: str):
    """Get the parameter schema for a task type.

    ``parameters`` are the SCHEDULE-configurable parameters (rendered by the
    schedule editor and persisted with the schedule). ``run_parameters``, when
    present, are ad-hoc parameters the task honours only in the ``parameters``
    body of ``POST /api/tasks/{task_id}/run`` and that must NOT be persisted to a
    schedule (bead ``enhancedchannelmanager-sdpzy``). The two lists share the same
    per-entry shape; the keys are separate because their lifetimes are.
    """
    logger.debug("[TASKS] GET /api/tasks/%s/parameter-schema", task_id)
    declared_schedule_schema = _schedule_parameter_schema(task_id)
    schema = declared_schedule_schema or TASK_PARAMETER_SCHEMAS.get(task_id)
    run_schema = _run_parameter_schema(task_id)
    if not schema and not run_schema:
        # Return empty schema for tasks without special parameters
        return {"task_id": task_id, "description": "No configurable parameters", "parameters": []}
    if schema:
        response = {"task_id": task_id, **schema}
    else:
        response = {
            "task_id": task_id,
            "description": run_schema["description"],
            "parameters": [],
        }
    if run_schema:
        response["run_parameters"] = run_schema["parameters"]
    return response


# -------------------------------------------------------------------------
# Cron API
# -------------------------------------------------------------------------

@router.get("/api/cron/presets", tags=["Cron"])
async def get_cron_presets():
    """Get available cron presets for task scheduling."""
    logger.debug("[TASKS] GET /api/cron/presets")
    try:
        from cron_parser import get_preset_list
        return {"presets": get_preset_list()}
    except Exception as e:
        logger.error("[TASKS] Failed to get cron presets: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/api/cron/validate", tags=["Cron"])
async def validate_cron(request: CronValidateRequest):
    """Validate a cron expression."""
    logger.debug("[TASKS] POST /api/cron/validate - expression=%s", request.expression)
    try:
        from cron_parser import validate_cron_expression, describe_cron_expression, get_next_n_run_times

        is_valid, error = validate_cron_expression(request.expression)

        if not is_valid:
            return {
                "valid": False,
                "error": error,
            }

        # Get next run times for valid expressions
        next_times = get_next_n_run_times(request.expression, n=5)

        return {
            "valid": True,
            "description": describe_cron_expression(request.expression),
            "next_runs": [t.isoformat() + "Z" for t in next_times],
        }
    except Exception as e:
        logger.error("[TASKS] Failed to validate cron expression: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


# =========================================================================
# Task Schedule API - Multiple schedules per task
# =========================================================================

@router.get("/api/tasks/{task_id}/schedules", tags=["Tasks"])
async def list_task_schedules(task_id: str):
    """Get all schedules for a task."""
    logger.debug("[TASKS] GET /api/tasks/%s/schedules", task_id)
    try:
        from models import TaskSchedule, ScheduledTask
        from schedule_calculator import describe_schedule

        session = get_session()
        try:
            # Verify task exists
            task = session.query(ScheduledTask).filter(ScheduledTask.task_id == task_id).first()
            if not task:
                raise HTTPException(status_code=404, detail=f"Task {task_id} not found")

            # Get all schedules for this task
            schedules = session.query(TaskSchedule).filter(TaskSchedule.task_id == task_id).all()

            # For stream_probe, validate channel_groups against current groups
            current_groups_data = None
            if task_id == "stream_probe":
                try:
                    client = get_client()
                    current_groups_data = await client.get_channel_groups()
                except Exception as e:
                    logger.debug(
                        "[TASKS] Could not fetch current groups for validation: %s",
                        redact_exception_text(e),
                    )

            result = []
            schedules_fixed = False
            current_by_id = {g["id"]: g.get("name") for g in current_groups_data} if current_groups_data else {}

            for schedule in schedules:
                schedule_dict = schedule.to_dict()
                # Add human-readable description
                schedule_dict['description'] = describe_schedule(
                    schedule_type=schedule.schedule_type,
                    interval_seconds=schedule.interval_seconds,
                    schedule_time=schedule.schedule_time,
                    timezone=schedule.timezone,
                    days_of_week=schedule.get_days_of_week_list(),
                    day_of_month=schedule.day_of_month,
                )
                selection_error = _schedule_parameter_error(
                    task_id, schedule.get_parameters()
                )
                if selection_error:
                    schedule_dict['selection_error'] = selection_error
                # Auto-cleanup: remove stale groups (deleted from Dispatcharr).
                # Do NOT auto-add new groups — users control which groups to probe
                # via the schedule editor. Use auto_sync_groups for "probe all".
                if current_groups_data is not None and schedule_dict.get("parameters"):
                    params = schedule_dict["parameters"]
                    stored = params.get("channel_groups", [])
                    if stored:  # Only cleanup if schedule has an explicit group list
                        if isinstance(stored[0], int):
                            valid = [gid for gid in stored if gid in current_by_id]
                            stale = [gid for gid in stored if gid not in current_by_id]
                        else:
                            current_by_name = {g.get("name"): g["id"] for g in current_groups_data}
                            valid = [current_by_name[n] for n in stored if n in current_by_name]
                            stale = [n for n in stored if n not in current_by_name]

                        if stale:
                            params["channel_groups"] = valid
                            params.pop("_stale_groups", None)

                            # Persist fix to DB
                            db_params = schedule.get_parameters()
                            db_params["channel_groups"] = valid
                            db_params.pop("_stale_groups", None)
                            schedule.set_parameters(db_params)
                            session.add(schedule)
                            schedules_fixed = True

                            logger.info("[TASKS] Auto-removed %s stale group(s) from probe schedule %s", len(stale), schedule.id)
                result.append(schedule_dict)

            # Commit any auto-fixes
            if schedules_fixed:
                session.commit()

            # Always clean up stale group notifications since we auto-fix now
            from models import Notification as NotificationModel
            stale_notifs = session.query(NotificationModel).filter(
                NotificationModel.source_id == "stream_probe_stale_groups",
            ).all()
            for n in stale_notifs:
                session.delete(n)
            if stale_notifs:
                session.commit()

            return {"schedules": result}
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[TASKS] Failed to list schedules for task %s: %s", task_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/api/tasks/{task_id}/schedules", tags=["Tasks"], dependencies=[_ADMIN_TASK_CHANGE])
async def create_task_schedule(
    task_id: str,
    data: TaskScheduleCreate,
    is_admin: bool = ResolveIsAdminIfEnabled,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Create a new schedule for a task."""
    _authorize_privileged_task_write(task_id, is_admin, caller_is_mcp)
    logger.debug("[TASKS] POST /api/tasks/%s/schedules - type=%s", task_id, data.schedule_type)
    data.parameters = _stamp_non_admin_request(task_id, data.parameters, is_admin)
    try:
        from models import TaskSchedule, ScheduledTask
        from schedule_calculator import calculate_next_run, describe_schedule

        session = get_session()
        try:
            # Verify task exists
            task = session.query(ScheduledTask).filter(ScheduledTask.task_id == task_id).first()
            if not task:
                raise HTTPException(status_code=404, detail=f"Task {task_id} not found")

            if task_id == "auto_creation" and not (
                isinstance(data.parameters, dict)
                and (data.parameters.get("rule_ids") or data.parameters.get("run_all_rules") is True)
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Channel Pipeline schedules require selected rules or explicit run_all_rules",
                )
            _validate_schedule_parameters(task_id, data.parameters)

            # Create the schedule
            schedule = TaskSchedule(
                task_id=task_id,
                name=data.name,
                enabled=data.enabled,
                schedule_type=data.schedule_type,
                interval_seconds=data.interval_seconds,
                schedule_time=data.schedule_time,
                timezone=data.timezone or "UTC",
                day_of_month=data.day_of_month,
            )

            # Set days_of_week if provided
            if data.days_of_week:
                schedule.set_days_of_week_list(data.days_of_week)

            # Set task-specific parameters if provided (strip internal metadata keys)
            if data.parameters:
                clean_params = {k: v for k, v in data.parameters.items() if not k.startswith("_")}
                clean_params = _bind_sync_schedule_credential_version(
                    session, task_id, clean_params
                )
                schedule.set_parameters(clean_params)

            # Calculate next run time
            if data.enabled:
                schedule.next_run_at = calculate_next_run(
                    schedule_type=data.schedule_type,
                    interval_seconds=data.interval_seconds,
                    schedule_time=data.schedule_time,
                    timezone=data.timezone or "UTC",
                    days_of_week=data.days_of_week,
                    day_of_month=data.day_of_month,
                )

            session.add(schedule)
            session.commit()
            session.refresh(schedule)

            # Build response
            result = schedule.to_dict()
            result['description'] = describe_schedule(
                schedule_type=schedule.schedule_type,
                interval_seconds=schedule.interval_seconds,
                schedule_time=schedule.schedule_time,
                timezone=schedule.timezone,
                days_of_week=schedule.get_days_of_week_list(),
                day_of_month=schedule.day_of_month,
            )

            # Update the parent task's next_run_at to be the earliest of all schedules
            _update_task_next_run(session, task_id)
            session.commit()

            return result
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[TASKS] Failed to create schedule for task %s: %s", task_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.patch("/api/tasks/{task_id}/schedules/{schedule_id}", tags=["Tasks"], dependencies=[_ADMIN_TASK_CHANGE])
async def update_task_schedule(
    task_id: str,
    schedule_id: int,
    data: TaskScheduleUpdate,
    is_admin: bool = ResolveIsAdminIfEnabled,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Update a task schedule."""
    _authorize_privileged_task_write(task_id, is_admin, caller_is_mcp)
    logger.debug("[TASKS] PATCH /api/tasks/%s/schedules/%s", task_id, schedule_id)
    try:
        from models import TaskSchedule, ScheduledTask
        from schedule_calculator import calculate_next_run, describe_schedule

        session = get_session()
        try:
            # Verify schedule exists and belongs to task
            schedule = session.query(TaskSchedule).filter(
                TaskSchedule.id == schedule_id,
                TaskSchedule.task_id == task_id
            ).first()

            if not schedule:
                raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found for task {task_id}")

            # A stale schedule must remain possible to disable. Any new scope,
            # or transition back to enabled, is revalidated before persistence.
            existing_parameters = schedule.get_parameters()
            if not is_admin and task_id in NON_ADMIN_REFRESH_TASK_IDS:
                # Re-enabling or re-timing an admin's schedule makes it the
                # non-admin's, so it is stamped even with no parameters sent.
                data.parameters = _stamp_non_admin_request(
                    task_id,
                    data.parameters if data.parameters is not None else existing_parameters,
                    is_admin,
                )
            disabling_unchanged_pipeline_scope = (
                task_id == "auto_creation"
                and data.enabled is False
                and (
                    data.parameters is None
                    or data.parameters == existing_parameters
                )
            )
            if not disabling_unchanged_pipeline_scope:
                effective_parameters = (
                    data.parameters
                    if data.parameters is not None
                    else existing_parameters
                )
                _validate_schedule_parameters(task_id, effective_parameters)

            # Update fields if provided
            if data.name is not None:
                schedule.name = data.name
            if data.enabled is not None:
                schedule.enabled = data.enabled
            if data.schedule_type is not None:
                schedule.schedule_type = data.schedule_type
            if data.interval_seconds is not None:
                schedule.interval_seconds = data.interval_seconds
            # bd-lbkck cross-check: after applying the PATCH, if the row
            # would end up as interval/NULL or interval/<=0, reject before
            # commit. Covers the case where the request body has
            # ``interval_seconds=0`` alone (no ``schedule_type``) and the
            # existing row is already an interval schedule — the validator
            # on ``TaskScheduleUpdate`` only catches the half where
            # ``schedule_type='interval'`` is in the request body. The
            # DB CHECK constraint (migration 0012) is the backstop for
            # fresh installs; this guard prevents fast-path-stamped
            # operators from re-introducing the bug via the API.
            if schedule.schedule_type == "interval" and (
                schedule.interval_seconds is None or schedule.interval_seconds <= 0
            ):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "interval_seconds must be > 0 when schedule_type "
                        "is 'interval'"
                    ),
                )
            if data.schedule_time is not None:
                schedule.schedule_time = data.schedule_time
            if data.timezone is not None:
                schedule.timezone = data.timezone
            if data.days_of_week is not None:
                schedule.set_days_of_week_list(data.days_of_week)
            if data.day_of_month is not None:
                schedule.day_of_month = data.day_of_month
            if data.parameters is not None:
                clean_params = {k: v for k, v in data.parameters.items() if not k.startswith("_")}
                clean_params = _bind_sync_schedule_credential_version(
                    session, task_id, clean_params
                )
                schedule.set_parameters(clean_params)

            # Recalculate next run time
            if schedule.enabled:
                schedule.next_run_at = calculate_next_run(
                    schedule_type=schedule.schedule_type,
                    interval_seconds=schedule.interval_seconds,
                    schedule_time=schedule.schedule_time,
                    timezone=schedule.timezone,
                    days_of_week=schedule.get_days_of_week_list(),
                    day_of_month=schedule.day_of_month,
                )
            else:
                schedule.next_run_at = None

            session.commit()
            session.refresh(schedule)

            # Build response
            result = schedule.to_dict()
            result['description'] = describe_schedule(
                schedule_type=schedule.schedule_type,
                interval_seconds=schedule.interval_seconds,
                schedule_time=schedule.schedule_time,
                timezone=schedule.timezone,
                days_of_week=schedule.get_days_of_week_list(),
                day_of_month=schedule.day_of_month,
            )

            # Update the parent task's next_run_at
            _update_task_next_run(session, task_id)
            session.commit()

            return result
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[TASKS] Failed to update schedule %s for task %s: %s",
            schedule_id, task_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/api/tasks/{task_id}/schedules/{schedule_id}", tags=["Tasks"], dependencies=[_ADMIN_TASK_CHANGE])
async def delete_task_schedule(
    task_id: str,
    schedule_id: int,
    is_admin: bool = ResolveIsAdminIfEnabled,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Delete a task schedule."""
    _authorize_privileged_task_write(task_id, is_admin, caller_is_mcp)
    logger.debug("[TASKS] DELETE /api/tasks/%s/schedules/%s", task_id, schedule_id)
    try:
        from models import TaskSchedule

        session = get_session()
        try:
            # Verify schedule exists and belongs to task
            schedule = session.query(TaskSchedule).filter(
                TaskSchedule.id == schedule_id,
                TaskSchedule.task_id == task_id
            ).first()

            if not schedule:
                raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found for task {task_id}")

            session.delete(schedule)
            session.commit()

            # Update the parent task's next_run_at
            _update_task_next_run(session, task_id)
            session.commit()

            return {"status": "deleted", "id": schedule_id}
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[TASKS] Failed to delete schedule %s for task %s: %s",
            schedule_id, task_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


# -------------------------------------------------------------------------
# Helper functions
# -------------------------------------------------------------------------

def _earliest_enabled_next_run(schedules) -> Optional[str]:
    """Return the earliest enabled schedule's ``next_run_at`` as an ISO-8601 'Z' string.

    The "Next Run" the UI shows must reflect the rows the task engine actually
    fires from (``task_schedules``), NOT the registry's in-memory
    ``instance._next_run`` — that value only refreshes at startup
    (``sync_from_database``), so for tasks whose schedule is added/edited at
    runtime it goes stale and the UI shows "Never" (issue #468 / bd-a80u2).

    Returns ``None`` when no enabled schedule has a ``next_run_at`` set.
    """
    candidates = [s.next_run_at for s in schedules if s.enabled and s.next_run_at is not None]
    if not candidates:
        return None
    return min(candidates).isoformat() + "Z"


def _update_task_next_run(session, task_id: str) -> None:
    """Update a task's next_run_at based on its schedules."""
    from models import TaskSchedule, ScheduledTask

    # Get the earliest next_run_at from all enabled schedules
    schedules = session.query(TaskSchedule).filter(
        TaskSchedule.task_id == task_id,
        TaskSchedule.enabled == True,
        TaskSchedule.next_run_at != None
    ).order_by(TaskSchedule.next_run_at).all()

    task = session.query(ScheduledTask).filter(ScheduledTask.task_id == task_id).first()
    if task:
        if schedules:
            task.next_run_at = schedules[0].next_run_at
        else:
            task.next_run_at = None

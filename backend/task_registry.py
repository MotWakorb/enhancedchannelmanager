"""
Task Registry System.

Provides a central registry for all scheduled tasks with:
- Task registration and discovery
- Task lookup and validation
- Database synchronization for task configurations
"""
import json
import logging
from datetime import datetime
from typing import Optional, Type

from database import get_session
from models import ScheduledTask, TaskSchedule
from task_scheduler import TaskScheduler, ScheduleConfig, ScheduleType

logger = logging.getLogger(__name__)

# Only explicitly removed product tasks are retired. Unknown IDs retain their
# state and warning, and a registered implementation takes precedence.
_RETIRED_TASK_IDS = frozenset({"export_publish"})


def auto_creation_parent_enabled() -> Optional[bool]:
    """Whether the ``auto_creation`` PARENT ``scheduled_tasks.enabled`` gate is on.

    Firing auto-creation after an M3U refresh requires this parent gate AND an
    enabled child schedule AND an enabled ``run_on_refresh`` rule (see epic
    ``vkktd``). The M3U-refresh watermark log uses this to avoid cheerfully
    claiming "auto-creation picks it up on its next tick" when the task is
    actually gated OFF and will never pick it up.

    Lives here (a neutral, task-system module) rather than in
    ``tasks.channel_pipeline`` so the ADR-011 decoupling invariant — that
    ``tasks.m3u_refresh`` never imports the auto-creation pipeline module —
    still holds.

    Returns ``True``/``False`` for the parent gate, or ``None`` when the state
    can't be read — the annotation is advisory and must never raise into the
    best-effort watermark-write path (vkktd.1).
    """
    try:
        session = get_session()
        try:
            row = (
                session.query(ScheduledTask.enabled)
                .filter(ScheduledTask.task_id == "auto_creation")
                .first()
            )
            return bool(row[0]) if row is not None else None
        finally:
            session.close()
    except Exception as e:  # pragma: no cover — advisory annotation only
        logger.debug("[TASK-REGISTRY] Failed to read auto_creation parent gate: %s", e)
        return None


def _strip_unset_config_keys(config: dict) -> dict:
    """Drop None-valued keys from a task-config dict.

    In every task's config surface, None marks "unset — use the code
    default", and that state must be expressed by the key's ABSENCE
    (merge-over-defaults), never by replaying an explicit None through
    ``update_config``: several setters coerce an explicit None differently
    from an absent key (e.g. stream_probe maps channel_groups=None to [],
    which would flip "probe all" into "probe nothing" across a restart).

    Shared by BOTH sides of persistence (gjb01 final-delta review): the
    write side strips None values out of the merged snapshot (an explicit
    None in a PATCH thereby UNSETS the stored key), and hydration strips
    field-level nulls from previously stored snapshots (rows written by the
    intermediate pre-omit head) before applying them.
    """
    return {k: v for k, v in config.items() if v is not None}


class TaskRegistry:
    """
    Central registry for all scheduled task types.

    Tasks are registered by their task_id and can be looked up at runtime.
    The registry synchronizes with the database to persist task configurations.
    """

    def __init__(self):
        self._tasks: dict[str, Type[TaskScheduler]] = {}
        self._instances: dict[str, TaskScheduler] = {}
        self._initialized = False

    def register(self, task_class: Type[TaskScheduler]) -> None:
        """
        Register a task class with the registry.

        Args:
            task_class: A TaskScheduler subclass to register
        """
        if not task_class.task_id:
            raise ValueError(f"Task class {task_class.__name__} has no task_id defined")

        if task_class.task_id in self._tasks:
            logger.warning("[TASK-REGISTRY] Task %s already registered, replacing", task_class.task_id)

        self._tasks[task_class.task_id] = task_class
        logger.debug("[TASK-REGISTRY] Registered task: %s (%s)", task_class.task_id, task_class.task_name)

    def unregister(self, task_id: str) -> bool:
        """
        Unregister a task from the registry.

        Args:
            task_id: The task ID to unregister

        Returns:
            True if task was removed, False if not found
        """
        if task_id in self._tasks:
            del self._tasks[task_id]
            if task_id in self._instances:
                del self._instances[task_id]
            logger.debug("[TASK-REGISTRY] Unregistered task: %s", task_id)
            return True
        return False

    def get_task_class(self, task_id: str) -> Optional[Type[TaskScheduler]]:
        """Get a registered task class by ID."""
        return self._tasks.get(task_id)

    def get_task_instance(self, task_id: str) -> Optional[TaskScheduler]:
        """Get a task instance by ID (creates if needed)."""
        if task_id not in self._instances and task_id in self._tasks:
            self._instances[task_id] = self._tasks[task_id]()
        return self._instances.get(task_id)

    def list_tasks(self) -> list[dict]:
        """
        List all registered tasks with their metadata.

        Returns:
            List of task info dictionaries
        """
        return [
            {
                "task_id": task_class.task_id,
                "task_name": task_class.task_name,
                "description": task_class.task_description,
            }
            for task_class in self._tasks.values()
        ]

    def list_task_ids(self) -> list[str]:
        """Get list of all registered task IDs."""
        return list(self._tasks.keys())

    def is_registered(self, task_id: str) -> bool:
        """Check if a task ID is registered."""
        return task_id in self._tasks

    # -------------------------------------------------------------------------
    # Database Synchronization
    # -------------------------------------------------------------------------

    def sync_from_database(self) -> None:
        """
        Load task configurations from database and create instances.

        This should be called on startup to restore saved configurations.
        """
        logger.info("[TASK-REGISTRY] Syncing tasks from database")

        try:
            session = get_session()
            try:
                retired = _RETIRED_TASK_IDS.difference(self._tasks)
                retired_changed = set()
                for model in (ScheduledTask, TaskSchedule):
                    for row in session.query(model).filter(model.task_id.in_(retired)).all():
                        if row.enabled or row.next_run_at is not None:
                            row.enabled = False
                            row.next_run_at = None
                            retired_changed.add(row.task_id)
                db_tasks = session.query(ScheduledTask).all()

                for db_task in db_tasks:
                    if db_task.task_id in self._tasks:
                        # Create instance with saved configuration
                        schedule_config = ScheduleConfig(
                            schedule_type=ScheduleType(db_task.schedule_type),
                            interval_seconds=db_task.interval_seconds or 0,
                            cron_expression=db_task.cron_expression or "",
                            schedule_time=db_task.schedule_time or "",
                            timezone=db_task.timezone or "",
                        )
                        instance = self._tasks[db_task.task_id](schedule_config)
                        instance._enabled = db_task.enabled
                        instance._last_run = db_task.last_run_at
                        instance._next_run = db_task.next_run_at

                        # Rehydrate the persisted task-specific config (gjb01
                        # review blocker) through the SAME update_config path
                        # the live PATCH uses — one apply path. update_config
                        # implementations only touch keys present in the dict,
                        # so a stored config missing a newer key merges over
                        # the code default; config=None (all pre-persistence
                        # rows) skips cleanly to pure defaults. Field-level
                        # nulls (snapshots written by the pre-omit head) are
                        # stripped before applying — None means unset,
                        # expressed by absence, never replayed through a
                        # setter (gjb01 final-delta BLOCK 2). Malformed JSON
                        # must never break startup.
                        if instance.persist_config and db_task.config:
                            try:
                                stored_config = json.loads(db_task.config)
                                if isinstance(stored_config, dict):
                                    stored_config = _strip_unset_config_keys(
                                        stored_config
                                    )
                                if isinstance(stored_config, dict) and stored_config:
                                    instance.update_config(stored_config)
                            except Exception as e:
                                logger.warning(
                                    "[TASK-REGISTRY] Ignoring invalid stored "
                                    "config for %s (using defaults): %s",
                                    db_task.task_id, e,
                                )

                        self._instances[db_task.task_id] = instance
                        logger.debug("[TASK-REGISTRY] Loaded task config from DB: %s", db_task.task_id)

                        # Ensure non-manual tasks have a TaskSchedule entry
                        if instance.schedule_config.schedule_type != ScheduleType.MANUAL:
                            self._create_default_task_schedule(session, instance)
                    elif db_task.task_id not in retired:
                        logger.warning("[TASK-REGISTRY] Task %s in DB but not registered", db_task.task_id)

                # Create instances for registered tasks not in DB. The row
                # is created with config=NULL — pure code defaults are
                # expressed by ABSENCE, so the write side never reads any
                # instance's config surface and the stored snapshot only
                # ever accumulates explicit operator saves (gjb01
                # final-delta invariant).
                for task_id, task_class in self._tasks.items():
                    if task_id not in self._instances:
                        self._instances[task_id] = task_class()
                        self._save_task_to_db(session, self._instances[task_id])
                        logger.debug("[TASK-REGISTRY] Created default config for task: %s", task_id)

                session.commit()
                for task_id in sorted(retired_changed):
                    logger.info("[TASK-REGISTRY] Disabled retired task %s and its schedules; saved configuration and history retained", task_id)
                self._initialized = True
                logger.info("[TASK-REGISTRY] Synced %s tasks from database", len(self._instances))
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
        except Exception as e:
            logger.exception("[TASK-REGISTRY] Failed to sync tasks from database: %s", e)
            # Create instances without DB config
            for task_id, task_class in self._tasks.items():
                if task_id not in self._instances:
                    self._instances[task_id] = task_class()
            self._initialized = True

        # bd-qxi02 (SRE recommendation from bd-p5b8i spike): re-emit the
        # next_run_at IS NULL gauge after sync_from_database so a heal
        # that ran during sync_from_database (or Bundle H's heal that
        # runs in a sibling code path on this same startup) is visible
        # on the next scrape without waiting for the next container
        # restart. Defensive — observability MUST NOT break the
        # registry sync path.
        try:
            from observability import update_task_schedule_null_count
            update_task_schedule_null_count()
        except Exception as obs_err:  # pragma: no cover — best-effort
            logger.debug(
                "[TASK-REGISTRY] Failed to update task_schedule null-count gauge: %s",
                obs_err,
            )

    def sync_to_database(
        self,
        task_id: Optional[str] = None,
        config_intent: Optional[dict] = None,
    ) -> None:
        """
        Save task configuration(s) to database.

        Args:
            task_id: Specific task to sync, or None to sync all
            config_intent: The EXPLICIT task-config intent of this save (the
                PATCH's ``task_config`` dict), merged into the stored
                ``ScheduledTask.config`` snapshot. Only the operator save
                path (``update_task_config`` / the router PATCH) passes it,
                and only for a specific ``task_id``. The live instance's
                config surface is never read for persistence, so
                execution-time schedule-parameter overlays structurally
                cannot leak into the stored snapshot — the post-run sync in
                ``task_engine`` (and every other caller) omits it, updating
                run bookkeeping (last_run etc.) while leaving the stored
                snapshot untouched. See ``_persist_task_config``.
        """
        try:
            session = get_session()
            try:
                if task_id:
                    if task_id in self._instances:
                        self._save_task_to_db(
                            session, self._instances[task_id],
                            config_intent=config_intent,
                        )
                else:
                    for instance in self._instances.values():
                        self._save_task_to_db(session, instance)
                session.commit()
                logger.debug("[TASK-REGISTRY] Synced task(s) to database: %s", task_id or "all")
            finally:
                session.close()
        except Exception as e:
            logger.exception("[TASK-REGISTRY] Failed to sync task to database: %s", e)

    def _save_task_to_db(
        self,
        session,
        instance: TaskScheduler,
        config_intent: Optional[dict] = None,
    ) -> None:
        """Save a single task instance to the database.

        ``config_intent`` is the explicit task-config intent of THIS save
        (or None for bookkeeping-only saves) and gates the stored-config
        write in BOTH branches (update and create): the live instance may
        carry execution-time schedule-parameter overlays and is never read
        for persistence — even a first-ever save that happens post-run
        against a missing row creates that row with no config, so restart
        yields clean code defaults. See ``_persist_task_config``.
        """
        db_task = session.query(ScheduledTask).filter(
            ScheduledTask.task_id == instance.task_id
        ).first()

        if db_task:
            # Update existing — persist in-memory task state (including enabled)
            db_task.task_name = instance.task_name
            db_task.description = instance.task_description
            db_task.enabled = instance._enabled
            db_task.schedule_type = instance.schedule_config.schedule_type.value
            db_task.interval_seconds = instance.schedule_config.interval_seconds or None
            db_task.cron_expression = instance.schedule_config.cron_expression or None
            db_task.schedule_time = instance.schedule_config.schedule_time or None
            db_task.timezone = instance.schedule_config.timezone or None
            db_task.last_run_at = instance._last_run
            # Do NOT clobber a DB-managed next_run_at with the in-memory value.
            # For tasks driven by the multi-schedule system (``task_schedules``
            # rows), next_run_at is maintained by the schedule endpoints and
            # task_engine from the child schedules. ``instance._next_run`` only
            # refreshes at startup, so writing it here can overwrite a correct
            # value with a stale ``None`` — leaving the UI stuck on "Never" even
            # across restarts (issue #468 / bd-a80u2).
            has_schedules = (
                session.query(TaskSchedule.id)
                .filter(TaskSchedule.task_id == instance.task_id)
                .first()
                is not None
            )
            if not has_schedules:
                db_task.next_run_at = instance._next_run
            db_task.updated_at = datetime.utcnow()
            if config_intent:
                self._persist_task_config(db_task, instance, config_intent)
        else:
            # Create new
            db_task = ScheduledTask(
                task_id=instance.task_id,
                task_name=instance.task_name,
                description=instance.task_description,
                enabled=instance._enabled,
                schedule_type=instance.schedule_config.schedule_type.value,
                interval_seconds=instance.schedule_config.interval_seconds or None,
                cron_expression=instance.schedule_config.cron_expression or None,
                schedule_time=instance.schedule_config.schedule_time or None,
                timezone=instance.schedule_config.timezone or None,
                last_run_at=instance._last_run,
                next_run_at=instance._next_run,
            )
            if config_intent:
                self._persist_task_config(db_task, instance, config_intent)
            session.add(db_task)

            # If the task has a non-manual default schedule, create a TaskSchedule entry
            # so users can edit it through the UI
            if instance.schedule_config.schedule_type != ScheduleType.MANUAL:
                self._create_default_task_schedule(session, instance)

    def _persist_task_config(
        self,
        db_task: ScheduledTask,
        instance: TaskScheduler,
        explicit_config: dict,
    ) -> None:
        """Merge this save's EXPLICIT task-config intent into ``ScheduledTask.config``.

        gjb01 review blocker: the UI save path applied ``task_config`` only to
        the live instance — ``ScheduledTask.config`` was never written, so every
        task's settings-surface config silently reverted to code defaults on
        restart. ``sync_from_database`` is the read side (see the hydration
        block there); together they make operator saves durable.

        INVARIANT (gjb01 final-delta review): the stored snapshot is the
        ACCUMULATION of explicit operator config saves — the merge of PATCHed
        ``task_config`` keys over the previous stored snapshot — never a
        reading of the live instance. The live singleton can carry
        execution-time schedule-parameter overlays (``task_engine._execute_task``
        applying ``TaskSchedule.parameters``), so its ``get_config()`` is not
        consulted here at all: overlays structurally cannot leak into the
        stored config regardless of PATCH shape (config PATCH, partial config
        PATCH, or enabled/alert-only PATCH — the latter passes no intent and
        leaves the snapshot untouched). Fresh startup rows store config=NULL
        (pure defaults by absence). A None value in the intent UNSETS the
        stored key (``_strip_unset_config_keys``); restart restores the
        operator's accumulated saves and code defaults for everything else.

        Tasks with ``persist_config = False`` (per-invocation/ephemeral or
        externally-stored config surfaces) are skipped entirely. A failure to
        merge/serialize leaves the previously stored value in place rather
        than aborting the whole task save.
        """
        if not instance.persist_config:
            return
        try:
            previous: dict = {}
            if db_task.config:
                try:
                    loaded = json.loads(db_task.config)
                    if isinstance(loaded, dict):
                        previous = loaded
                except (TypeError, ValueError):
                    # A malformed previous snapshot must not block the
                    # operator's save — start over from this save's intent.
                    logger.warning(
                        "[TASK-REGISTRY] Discarding malformed stored config "
                        "for %s on operator save", instance.task_id,
                    )
            merged = _strip_unset_config_keys({**previous, **explicit_config})
            db_task.config = json.dumps(merged) if merged else None
        except Exception as e:
            logger.warning(
                "[TASK-REGISTRY] Failed to persist config intent for %s "
                "(keeping previously stored value): %s",
                instance.task_id, e,
            )

    def _create_default_task_schedule(self, session, instance: TaskScheduler) -> None:
        """Create a default TaskSchedule entry for a task with a non-manual schedule.

        Translates the task's in-memory ``ScheduleConfig`` into the column shape
        ``task_schedules`` expects (``schedule_type`` in
        ``{"interval", "daily", "weekly", "monthly"}`` plus the matching
        ``interval_seconds`` / ``schedule_time`` / ``days_of_week`` / ``day_of_month``
        fields), then computes ``next_run_at`` so ``task_engine.check_and_run_tasks``
        (which filters ``WHERE next_run_at IS NOT NULL``) will actually fire the task.

        bd-1weac / bd-p5b8i regression context: prior to v0.17.0-0042, the CRON
        branch of this function fell through to a default that wrote
        ``schedule_type='interval', interval_seconds=0``. ``calculate_next_run``
        returns ``None`` for ``interval_seconds <= 0`` (see
        ``schedule_calculator._calculate_interval_next_run``), so every CRON-default
        task (CleanupTask post-bd-ygoqr, StatsV2RollupTask post-bd-7i2vv, etc.)
        got a row that ``task_engine`` silently filtered out for 4 months.
        The fix delegates CRON parsing to ``database._convert_cron_to_schedule``
        — already battle-tested by ``_migrate_task_schedules`` for the v0.8.7
        ``scheduled_tasks → task_schedules`` migration. Reusing the helper
        (vs reimplementing cron parsing here) keeps the two write paths
        — boot-time schedule creation and the v0.8.7 backfill migration —
        producing identical column shapes for the same cron expression.
        """
        from schedule_calculator import calculate_next_run

        # Check if a TaskSchedule already exists for this task
        existing = session.query(TaskSchedule).filter(
            TaskSchedule.task_id == instance.task_id
        ).first()

        if existing:
            return  # Already has a schedule entry

        schedule_config = instance.schedule_config
        schedule_type = schedule_config.schedule_type.value

        # Defaults for the cron branch (overridden when cron translation succeeds).
        cron_fields = None

        if schedule_type == "interval":
            task_schedule_type = "interval"
        elif schedule_type == "cron" and schedule_config.cron_expression:
            # Delegate to the helper that handles the cron → task_schedules
            # column shape, including 0 2 * * 0 → weekly Sunday 02:00 and
            # 30 3 * * * → daily 03:30.
            from database import _convert_cron_to_schedule
            cron_fields = _convert_cron_to_schedule(
                schedule_config.cron_expression,
                schedule_config.timezone or "UTC",
            )
            if cron_fields:
                task_schedule_type = cron_fields["schedule_type"]
            else:
                # Cron expression we couldn't translate — fall back to daily at
                # the configured schedule_time if any, otherwise daily at 03:00 UTC.
                # This avoids the pre-fix interval/0 silent-skip trap.
                # Note: ScheduleConfig.schedule_time defaults to "" for CRON
                # tasks (they carry their time inside cron_expression), so the
                # `or` below effectively always picks "03:00" in practice. The
                # branch exists for the legitimate edge case where an operator
                # subclass populates BOTH cron_expression and schedule_time.
                task_schedule_type = "daily"
                cron_fields = {
                    "schedule_type": "daily",
                    "interval_seconds": None,
                    "schedule_time": schedule_config.schedule_time or "03:00",
                    "timezone": schedule_config.timezone or "UTC",
                    "days_of_week": None,
                    "day_of_month": None,
                }
                logger.warning(
                    "[TASK-REGISTRY] Could not parse cron expression %r for %s; "
                    "falling back to daily at %s (bd-1weac)",
                    schedule_config.cron_expression,
                    instance.task_id,
                    cron_fields["schedule_time"],
                )
        else:
            # Non-interval, non-cron with a schedule_time set: daily.
            # Anything else with no schedule_time falls back to interval
            # (preserves v0.8.7-0023 behaviour for unknown shapes).
            task_schedule_type = "daily" if schedule_config.schedule_time else "interval"

        if cron_fields is not None:
            # Cron branch: use the translated columns directly.
            interval_seconds = cron_fields["interval_seconds"]
            schedule_time = cron_fields["schedule_time"]
            days_of_week = cron_fields["days_of_week"]
            day_of_month = cron_fields["day_of_month"]
            timezone = cron_fields["timezone"]
        else:
            interval_seconds = schedule_config.interval_seconds if task_schedule_type == "interval" else None
            schedule_time = schedule_config.schedule_time if task_schedule_type != "interval" else None
            days_of_week = None
            day_of_month = None
            timezone = schedule_config.timezone or "UTC"

        # ``calculate_next_run`` expects ``days_of_week`` as a list of ints;
        # the column stores a comma-separated string. Translate at the boundary.
        days_of_week_list = (
            [int(d.strip()) for d in days_of_week.split(",") if d.strip()]
            if days_of_week else None
        )

        next_run = calculate_next_run(
            schedule_type=task_schedule_type,
            interval_seconds=interval_seconds,
            schedule_time=schedule_time,
            timezone=timezone,
            days_of_week=days_of_week_list,
            day_of_month=day_of_month,
        )

        task_schedule = TaskSchedule(
            task_id=instance.task_id,
            name="Default Schedule",
            # The child schedule row represents the cadence ("every 60s") and is
            # always seeded enabled. FIRING is gated by the PARENT
            # ``scheduled_tasks.enabled``: task_engine requires BOTH the child
            # schedule's ``enabled`` AND the parent task's ``enabled`` to fire.
            # For an opt-in task (``default_enabled = False`` — currently only
            # ``auto_creation``, enhancedchannelmanager-i2xad) the PARENT row is
            # seeded disabled by ``_save_task_to_db`` (it writes
            # ``enabled=instance._enabled``), so the task does not fire until an
            # operator flips the single task "Enabled" toggle in the UI. Seeding
            # the child disabled too would break that single-action opt-in — the
            # prominent task toggle only enables the parent, so the child would
            # stay off and the task would read "Enabled" yet never run.
            enabled=True,
            schedule_type=task_schedule_type,
            interval_seconds=interval_seconds,
            schedule_time=schedule_time,
            days_of_week=days_of_week,
            day_of_month=day_of_month,
            timezone=timezone,
            next_run_at=next_run,
        )
        session.add(task_schedule)
        logger.info(
            "[TASK-REGISTRY] Created default TaskSchedule for %s: %s",
            instance.task_id,
            task_schedule_type,
        )

    # -------------------------------------------------------------------------
    # Task Configuration API
    # -------------------------------------------------------------------------

    def update_task_config(
        self,
        task_id: str,
        enabled: Optional[bool] = None,
        schedule_type: Optional[str] = None,
        interval_seconds: Optional[int] = None,
        cron_expression: Optional[str] = None,
        schedule_time: Optional[str] = None,
        timezone: Optional[str] = None,
        task_config: Optional[dict] = None,
        send_alerts: Optional[bool] = None,
        alert_on_success: Optional[bool] = None,
        alert_on_warning: Optional[bool] = None,
        alert_on_error: Optional[bool] = None,
        alert_on_info: Optional[bool] = None,
        send_to_email: Optional[bool] = None,
        send_to_discord: Optional[bool] = None,
        send_to_telegram: Optional[bool] = None,
        send_to_webhook: Optional[bool] = None,
        show_notifications: Optional[bool] = None,
    ) -> Optional[dict]:
        """
        Update configuration for a task.

        Args:
            task_id: Task to update
            enabled: Enable/disable the task
            schedule_type: "interval", "cron", or "manual"
            interval_seconds: Interval for interval scheduling
            cron_expression: Cron expression for cron scheduling
            schedule_time: HH:MM for daily scheduling
            timezone: IANA timezone name
            task_config: Task-specific configuration dict
            send_alerts: Master toggle for alerts
            alert_on_success: Alert when task succeeds
            alert_on_warning: Alert on partial failures
            alert_on_error: Alert on complete failures
            alert_on_info: Alert on info messages
            send_to_email: Send alerts via email
            send_to_discord: Send alerts via Discord
            send_to_telegram: Send alerts via Telegram
            send_to_webhook: Send alerts to every generic webhook alert method
            show_notifications: Show in NotificationCenter (bell icon)

        Returns:
            Updated task status dict, or None if task not found
        """
        instance = self.get_task_instance(task_id)
        if not instance:
            return None

        normalized_schedule_type = (
            ScheduleType(schedule_type) if schedule_type is not None else None
        )

        # Validate/apply task-specific configuration before changing any other
        # task state. A rejected combined PATCH must not leave the task enabled.
        if task_config is not None:
            # An operator config write may be narrower than the engine's own
            # per-run overlay, which also goes through update_config (bead
            # iuf0f: dbas_restore refuses a staged artifact_path or an armed
            # confirm_apply here). ValueError maps to 422 in the PATCH route.
            validate_task_config = getattr(instance, "validate_task_config", None)
            if validate_task_config:
                validate_task_config(task_config)
            instance.update_config(task_config)

        # Update enabled state
        if enabled is not None:
            if enabled:
                instance.enable()
            else:
                instance.disable()

        # Update schedule config
        if normalized_schedule_type is not None:
            instance.schedule_config.schedule_type = normalized_schedule_type
        if interval_seconds is not None:
            instance.schedule_config.interval_seconds = interval_seconds
        if cron_expression is not None:
            instance.schedule_config.cron_expression = cron_expression
        if schedule_time is not None:
            instance.schedule_config.schedule_time = schedule_time
        if timezone is not None:
            instance.schedule_config.timezone = timezone

        # vkktd.3: enabling a task flips ONLY the parent scheduled_tasks.enabled
        # gate. Firing also needs >=1 enabled CHILD task_schedules row (the
        # engine requires BOTH), so a task whose only child schedule is disabled
        # reads "Enabled" yet never fires (next_run=null). Reconcile that here so
        # the operator's single "Enabled" action actually makes the task run.
        # This MUST run AFTER the schedule-config updates above: PATCH accepts
        # ``enabled`` + ``schedule_type`` together, and the reconcile's MANUAL
        # guard reads ``instance.schedule_config.schedule_type`` — it has to see
        # the FINAL intended type, not the pre-PATCH one (review Warn 1).
        if enabled is True:
            self._reconcile_child_schedule_on_enable(task_id, instance)

        # Recalculate next run if needed
        if instance._enabled and instance.schedule_config.schedule_type != ScheduleType.MANUAL:
            instance._calculate_next_run()

        # Update alert configuration in database (stored on ScheduledTask, not instance)
        alert_fields = [send_alerts, alert_on_success, alert_on_warning, alert_on_error,
                        alert_on_info, send_to_email, send_to_discord, send_to_telegram,
                        send_to_webhook, show_notifications]
        if any(x is not None for x in alert_fields):
            try:
                session = get_session()
                try:
                    db_task = session.query(ScheduledTask).filter(
                        ScheduledTask.task_id == task_id
                    ).first()
                    if db_task:
                        if send_alerts is not None:
                            db_task.send_alerts = send_alerts
                        if alert_on_success is not None:
                            db_task.alert_on_success = alert_on_success
                        if alert_on_warning is not None:
                            db_task.alert_on_warning = alert_on_warning
                        if alert_on_error is not None:
                            db_task.alert_on_error = alert_on_error
                        if alert_on_info is not None:
                            db_task.alert_on_info = alert_on_info
                        if send_to_email is not None:
                            db_task.send_to_email = send_to_email
                        if send_to_discord is not None:
                            db_task.send_to_discord = send_to_discord
                        if send_to_telegram is not None:
                            db_task.send_to_telegram = send_to_telegram
                        if send_to_webhook is not None:
                            db_task.send_to_webhook = send_to_webhook
                        if show_notifications is not None:
                            db_task.show_notifications = show_notifications
                        session.commit()
                        logger.debug("[TASK-REGISTRY] Updated alert config for %s", task_id)
                finally:
                    session.close()
            except Exception as e:
                logger.error("[TASK-REGISTRY] Failed to update alert config for %s: %s", task_id, e)

        # Persist schedule config to database. The PATCH's explicit
        # task_config dict — and ONLY that dict — is the config intent that
        # reaches the stored snapshot; an enabled/alert/bookkeeping-only
        # PATCH (task_config None or empty) leaves the snapshot untouched.
        # The live instance is never read for persistence, so a run's
        # schedule-parameter overlay cannot leak (gjb01 final-delta review).
        self.sync_to_database(
            task_id,
            config_intent=task_config if task_config else None,
        )

        return instance.get_status_dict()

    def _reconcile_child_schedule_on_enable(self, task_id: str, instance: TaskScheduler) -> None:
        """When a task is enabled, ensure it has a firing-capable child schedule.

        Enabling a task flips only the PARENT ``scheduled_tasks.enabled`` gate;
        firing also requires >=1 enabled CHILD ``task_schedules`` row (the engine
        needs BOTH). Without this, a task whose only child schedule is disabled
        reads "Enabled" yet never fires with ``next_run=null`` — the exact vkktd
        trap. This makes the single "Enabled" action actually make the task run
        (epic vkktd, .3).

        Guardrails (per resolved UX decision):
          * MANUAL tasks are never reconciled — they are not meant to auto-fire.
          * If any child schedule is already enabled, do nothing — never
            override an operator's intentional per-schedule config.
          * Exactly one child → enable it.
          * Multiple children, none enabled → enable the most-recently-created
            one (deterministic: newest == latest operator intent).
          * No child schedules at all → nothing to enable (the not-registered /
            no-schedule observability paths flag that separately).

        Disabling a task deliberately does NOT touch children (inert, no data
        loss) — this runs only on the enable path.
        """
        from schedule_calculator import calculate_next_run

        # MANUAL tasks don't auto-fire on a cadence; nothing to reconcile.
        if instance.schedule_config.schedule_type == ScheduleType.MANUAL:
            return

        try:
            session = get_session()
            try:
                children = (
                    session.query(TaskSchedule)
                    .filter(TaskSchedule.task_id == task_id)
                    .all()
                )
                if not children:
                    return  # nothing to enable
                if any(c.enabled for c in children):
                    return  # already firing-capable; respect operator config

                # None enabled → pick a deterministic child to enable.
                if len(children) == 1:
                    target = children[0]
                else:
                    target = max(
                        children,
                        key=lambda c: (c.created_at or datetime.min, c.id or 0),
                    )

                target.enabled = True
                target.next_run_at = calculate_next_run(
                    schedule_type=target.schedule_type,
                    interval_seconds=target.interval_seconds,
                    schedule_time=target.schedule_time,
                    timezone=target.timezone,
                    days_of_week=target.get_days_of_week_list(),
                    day_of_month=target.day_of_month,
                )
                session.commit()
                if target.next_run_at is None:
                    # calculate_next_run returned None (e.g. interval_seconds<=0
                    # or an unparseable schedule). task_engine filters
                    # ``next_run_at IS NOT NULL``, so the child is enabled yet
                    # still won't fire — the very "enabled but silent" state we
                    # are killing. Surface it loudly (review Minor 2).
                    logger.warning(
                        "[TASK-REGISTRY] Task %s enabled and child schedule %s "
                        "(type=%s) was reconciled ON, but its next_run computed to "
                        "None — the task will still NOT fire; fix the schedule "
                        "(e.g. interval_seconds must be > 0)",
                        task_id, target.id, target.schedule_type,
                    )
                else:
                    logger.info(
                        "[TASK-REGISTRY] Task %s enabled — also enabled child schedule %s "
                        "(had no enabled schedule) so it will fire; next_run=%s",
                        task_id, target.id, target.next_run_at,
                    )
            finally:
                session.close()
        except Exception:  # pragma: no cover — reconcile must never break enable
            logger.exception(
                "[TASK-REGISTRY] Failed to reconcile child schedule on enable for %s",
                task_id,
            )

    def get_task_status(self, task_id: str) -> Optional[dict]:
        """Get status for a specific task."""
        instance = self.get_task_instance(task_id)
        if instance:
            return instance.get_status_dict()
        return None

    def get_all_task_statuses(self) -> list[dict]:
        """Get status for all registered tasks."""
        return [
            instance.get_status_dict()
            for instance in self._instances.values()
        ]


# Global registry instance
_registry: Optional[TaskRegistry] = None


def get_registry() -> TaskRegistry:
    """Get the global task registry instance."""
    global _registry
    if _registry is None:
        _registry = TaskRegistry()
    return _registry


def register_task(task_class: Type[TaskScheduler]) -> Type[TaskScheduler]:
    """
    Decorator to register a task class with the global registry.

    Usage:
        @register_task
        class MyTask(TaskScheduler):
            task_id = "my_task"
            ...
    """
    get_registry().register(task_class)
    return task_class

"""Operator-facing text for the run-on-refresh circuit breaker (GH #1206).

The breaker (bd-exo4j / GH #473) pauses every ``run_on_refresh`` Channel
Pipeline rule after ECM stops without a clean shutdown while a run was in
progress. It never resets itself, so the operator has to be told, once and
clearly, that it tripped, why, and how to reset it. The hourly "skipped"
notification repeats the same three facts.

Text names rules by name, never by ID number (``operator_names``).
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Iterable, Sequence

from operator_names import usable_name

logger = logging.getLogger(__name__)

#: Canonical mount of the reset route. ``/api/auto-creation/...`` is the
#: deprecated alias of the same handler (main.py mounts the router twice).
RESET_PATH = "/api/channel-pipeline/reset-circuit-breaker"

TRIPPED_TITLE = "Auto-Creation: Circuit breaker tripped (run-on-refresh paused)"
SKIPPED_TITLE = "Auto-Creation: Skipped (circuit breaker tripped)"

REASON = (
    "a Channel Pipeline run was still in progress when ECM stopped without a "
    "clean shutdown (for example an out-of-memory kill, a crash, or a power loss)"
)

RESET_GUIDANCE = (
    "Check the abandoned run in the Channel Pipeline tab's execution history "
    "first: it may have applied some changes, and Recover from snapshot can "
    "undo them. Then reset the breaker with the Reset button on the circuit "
    f"breaker banner in the Channel Pipeline tab, or with POST {RESET_PATH}. "
    "Manual runs are not affected."
)

UNNAMED_RULE = "a rule with no name"

#: Rule names listed before the rest are summarised as a count.
MAX_NAMED_RULES = 10

_TRIGGER_LABELS = {
    "m3u_refresh": "after an M3U refresh",
    "manual": "by a manual run",
    "api": "through the API",
    "scheduled_selected": "by a schedule",
    "scheduled_all": "by a schedule",
}


def rules_phrase(rule_names: Sequence[object]) -> str:
    """Join rule names for a sentence, capped at :data:`MAX_NAMED_RULES`.

    Args:
        rule_names: Rule names as stored; blank or non-string names read as
            :data:`UNNAMED_RULE`.

    Returns:
        ``'A, B'``, ``'A, B and 3 more'``, or ``'none right now'`` when empty.
    """
    names = [usable_name(name) or UNNAMED_RULE for name in rule_names]
    if not names:
        return "none right now"
    shown = ", ".join(names[:MAX_NAMED_RULES])
    hidden = len(names) - MAX_NAMED_RULES
    return f"{shown} and {hidden} more" if hidden > 0 else shown


def paused_rule_names() -> list[str]:
    """Names of the rules an M3U refresh would run now; empty on any error."""
    from database import get_session
    from tasks.channel_pipeline import select_refresh_eligible_rules

    session = None
    try:
        session = get_session()
        _ids, names = select_refresh_eligible_rules(session)
        return list(names)
    except Exception as error:  # noqa: BLE001 - names are best-effort detail
        logger.warning(
            "[AUTO-CREATION] Could not list run-on-refresh rules for the circuit "
            "breaker notification: %s", type(error).__name__,
        )
        return []
    finally:
        if session is not None:
            session.close()


def describe_run(triggered_by: object, started_at: datetime | None) -> str:
    """One abandoned run as ``'started 2026-12-10 03:57 UTC after an M3U refresh'``."""
    when = (
        f"started {started_at.strftime('%Y-%m-%d %H:%M')} UTC"
        if isinstance(started_at, datetime) else "start time unknown"
    )
    trigger = _TRIGGER_LABELS.get(triggered_by) if isinstance(triggered_by, str) else None
    return f"{when} {trigger}" if trigger else when


def tripped_message(runs: Iterable[str], rule_names: Sequence[object]) -> str:
    """Message for the one notification raised when the breaker trips.

    Args:
        runs: :func:`describe_run` text for each abandoned run.
        rule_names: Names of the rules the breaker now pauses.

    Returns:
        The notification body.
    """
    runs_text = "; ".join(runs) or "start time unknown"
    return (
        f"The run-on-refresh circuit breaker tripped because {REASON}. "
        f"Abandoned run: {runs_text}. "
        "Until the breaker is reset, these rules will not run automatically "
        f"after an M3U refresh: {rules_phrase(rule_names)}. {RESET_GUIDANCE}"
    )


def skipped_message(rule_names: Sequence[object]) -> str:
    """Message for the notification raised each time the breaker skips a run.

    Args:
        rule_names: Names of the rules the skipped run would have executed.

    Returns:
        The notification body.
    """
    return (
        "Auto-creation after M3U refresh was skipped: the run-on-refresh circuit "
        f"breaker is tripped because {REASON}. "
        f"Rules not run: {rules_phrase(rule_names)}. {RESET_GUIDANCE}"
    )


async def notify_tripped(runs: Sequence[str]) -> None:
    """Raise the single trip notification, alerting configured alert methods.

    Best-effort: a failure is logged and never blocks startup.

    Args:
        runs: :func:`describe_run` text for each abandoned run.
    """
    from services.notification_service import create_notification_internal

    try:
        await create_notification_internal(
            notification_type="warning",
            title=TRIPPED_TITLE,
            message=tripped_message(runs, paused_rule_names()),
            source="auto_creation",
            source_id="circuit_breaker_tripped",
            alert_category="channel_pipeline",
            send_alerts=True,
        )
    except Exception as error:  # noqa: BLE001 - must not block startup
        logger.warning(
            "[AUTO-CREATION] Failed to raise the circuit breaker notification: %s",
            type(error).__name__,
        )

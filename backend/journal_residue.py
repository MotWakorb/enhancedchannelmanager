"""Unwritten journal rows on paths that have no synchronous caller to tell.

Bead ``enhancedchannelmanager-ftidn``. ``journal.log_entry`` reports a failed
write by RETURNING ``None`` and ``journal.log_entries`` by returning ``False``;
neither raises. A caller that drops the return value cannot tell a journalled
change from an unjournalled one. Request handlers answer that on their
response envelope (``journalRowsUnwritten``, see ``journal_rows_for`` in
``routers/channels.py``). This module is the other half: the scheduled and
background paths, where nobody is waiting for a response.

THE PO SPLIT (2026-08-16), which this module implements and does not extend:

* **Rule 1, ECM's own execution** (:data:`LIFECYCLE`): a row that records what
  ECM itself did and is already carried by the run's own artifacts (task
  start, cancel, fail, complete, error; a run skipped by a gate). The residue
  is counted on the active run, which the task engine persists on the
  ``TaskExecution`` row as ``journal_rows_unwritten``, and logged at ERROR. It
  never fails the task and never raises an alert of its own: alerting on rows
  the history row and the completion notification already carry would teach
  operators to ignore the alert channel.
* **Rule 2, an upstream mutation on a fire-and-forget path**
  (:data:`MUTATION`): the audit trail for a real change is gone and nobody is
  watching. Inside a task run the count rides on the run and the task engine
  amends that run's ONE completion alert. Outside any run the path amends
  its OWN completion alert when it has one (:func:`amend_alert_by`), or calls
  :func:`alert_unwritten` once for the whole batch. Never once per row: that
  is the alert-everything the split rejected. Log-only is not enough.

Log lines carry identifiers only (bead ``enhancedchannelmanager-ej4um``): the
row's description and values are row content and stay out of the log.

Tests: ``tests/unit/test_journal_residue.py`` and the per-path failure
injection tests named in ``docs/api.md`` under ``journalRowsUnwritten``.
"""
from __future__ import annotations

import contextvars
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)

LIFECYCLE = "lifecycle"
MUTATION = "mutation"


@dataclass
class RunResidue:
    """The journal rows one task run could not write, by rule."""

    lifecycle: int = 0
    mutation: int = 0
    # What each unwritten mutation row was about, by identifier, so the
    # amended completion alert can say where to look.
    mutation_contexts: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.lifecycle + self.mutation


_active_run: contextvars.ContextVar[Optional[RunResidue]] = contextvars.ContextVar(
    "journal_run_residue", default=None,
)


def open_run() -> tuple[RunResidue, contextvars.Token]:
    """Start counting for one task run; pass the token to :func:`close_run`.

    A context variable, so every coroutine the run awaits, and every task it
    creates while open, counts against the same run.
    """
    residue = RunResidue()
    return residue, _active_run.set(residue)


def close_run(token: contextvars.Token) -> None:
    _active_run.reset(token)


def active_run() -> Optional[RunResidue]:
    return _active_run.get()


def written(result: Any) -> bool:
    """Whether a ``log_entry`` / ``log_entries`` return value is a written row."""
    return result is not None and result is not False


def note(result: Any, *, kind: str, context: str, log_tag: str) -> bool:
    """Account for one journal write; return whether it was written.

    ``context`` names the row by identifiers (action, entity id, task id),
    never by its description. On failure the row is logged at ERROR and
    counted on the active run, if there is one. Synchronous, so a call site
    that cannot await (a sync helper, a ``finally``) can still account.
    """
    if written(result):
        return True
    logger.error("[%s] Journal row not written (%s): %s", log_tag, kind, context)
    run = _active_run.get()
    if run is not None:
        if kind == MUTATION:
            run.mutation += 1
            run.mutation_contexts.append(context)
        else:
            run.lifecycle += 1
    return False


def respond(response: Any, results: list, *, context: str, log_tag: str) -> Any:
    """The synchronous tail: hang ``journalRowsUnwritten`` on ``response``.

    For a request handler that called ``journal.log_entry`` itself: ``results``
    are those calls' return values. The established contract of
    ``journal_rows_for`` in ``routers/channels.py``: the count is ALWAYS set on
    an object response, so a caller checks a number rather than probing for a
    key, and it rides on the ``2xx`` because the change landed. A response
    that is not an object has nowhere to carry it; that is logged by name.
    """
    unwritten = sum(
        0 if note(r, kind=MUTATION, context=context, log_tag=log_tag) else 1
        for r in results
    )
    if isinstance(response, dict):
        response["journalRowsUnwritten"] = unwritten
    elif unwritten:
        logger.error(
            "[%s] %s journal row(s) unwritten for %s and the response is not an "
            "object, so the caller cannot be told: %s",
            log_tag, unwritten, context, type(response).__name__,
        )
    return response


def mutation_alert_line(count: int) -> str:
    """The sentence the amended alert carries for ``count`` unwritten rows."""
    return (
        f"{count} Journal row(s) recording changes this run made could not be "
        "written. The changes landed; the Journal has no record of them. "
        "See the ECM log for which ones."
    )


def amend_alert(
    written_: bool, notification_type: str, message: str,
) -> tuple[str, str]:
    """An alert a fire-and-forget path already sends, carrying its lost row.

    For a path that raises its OWN completion alert outside any task run (the
    M3U and EPG refresh pollers): rule 2 is met by amending that alert, so the
    operator gets one alert rather than two. A success becomes a warning.
    """
    return amend_alert_by(0 if written_ else 1, notification_type, message)


def amend_alert_by(
    unwritten: int, notification_type: str, message: str,
) -> tuple[str, str]:
    """:func:`amend_alert` for a batch: ``unwritten`` rows, one sentence."""
    if not unwritten:
        return notification_type, message
    if notification_type not in ("warning", "error"):
        notification_type = "warning"
    return notification_type, f"{message}\n\n{mutation_alert_line(unwritten)}"


async def alert_unwritten(
    unwritten: int, *, context: str, log_tag: str, source: str, alert_category: str,
) -> bool:
    """Raise ONE warning for a batch's ``unwritten`` mutation rows, if needed.

    ``alert_category`` (one of ``alert_methods.ALERT_CATEGORIES``) is required
    so each destination's category filter can route the warning with the
    feature that produced the batch (GH #1026). Without it the alert was
    filed under "other".

    For a batch with no completion alert of its own to amend and no task run
    to amend it for it. Never called per row: the PO split rejected
    alert-everything, and one probe over 200 channels against a locked
    journal must be one alert, not 200 (review B1 on bead ftidn). Inside a
    task run nothing is sent, because the task engine amends that run's
    completion alert from the counts :func:`note` already recorded. Returns
    whether an alert was raised. A failure to raise it is logged and
    swallowed, because the changes it reports have already landed.
    """
    if not unwritten or _active_run.get() is not None:
        return False
    try:
        from services.notification_service import create_notification_internal

        await create_notification_internal(
            notification_type="warning",
            title="Journal Rows Not Written",
            message=f"{mutation_alert_line(unwritten)} ({context})",
            source=source,
            source_id="journal_residue",
            send_alerts=True,
            alert_category=alert_category,
        )
    except Exception as exc:  # noqa: BLE001 - the changes already landed; say so in the log
        logger.error(
            "[%s] Could not raise the unwritten-journal alert for %s: %s",
            log_tag, context, type(exc).__name__,
        )
        return False
    return True

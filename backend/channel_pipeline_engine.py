"""
Auto-Creation Rules Engine

The main orchestrator for the auto-creation pipeline. Coordinates:
- Loading and prioritizing rules
- Fetching streams from M3U accounts
- Evaluating conditions against streams
- Executing actions when conditions match
- Tracking changes for audit and rollback
- Conflict detection and resolution
"""
import asyncio
import copy
import itertools
import json
import logging
import math
import re
import resource
from collections import Counter, defaultdict
from datetime import datetime
from numbers import Real
from time import monotonic
from typing import Optional

import safe_regex
import journal
from sqlalchemy import or_
from config import (
    DEFAULT_MAX_AUTO_CREATED_CHANNELS_PER_RUN,
    DEFAULT_MAX_AUTO_CREATION_LOG_ENTRIES,
    get_settings,
    stream_sort_point_rules_for_evaluator,
)
from database import get_session
from models import (
    ChannelPipelineRule,
    ChannelPipelineExecution,
    ChannelPipelineConflict,
    ChannelPipelineSnapshot,
    StreamStats
)
from channel_pipeline_event_window import (
    SKIP_ACTION_TYPE as EVENT_WINDOW_SKIP_ACTION_TYPE,
    departure_text as event_window_departure_text,
    evaluate_event_window,
    event_date_window_for_actions,
    event_schedule_warnings,
)
from channel_pipeline_schema import (
    Action,
    ActionType,
)
from channel_pipeline_evaluator import (
    ConditionEvaluator,
    StreamContext,
)
from channel_pipeline_executor import (
    ActionExecutor,
    ExecutionContext,
    _action_error,
)
from channel_pipeline_sort import sort_channels_by_name
from channel_number_apply import _slot_key, numbers_match_baseline
from group_delete_refusals import is_m3u_association_refusal
from log_utils import redact_exception, redact_log_diagnostic, stored_exception_text
from operator_names import UNNAMED_M3U_ACCOUNT, display_name, name_phrase
from operator_time import operator_now, operator_today
from smart_sort_evaluator import (
    StreamFacts,
    bitrate_rank,
    health_deprioritization_category,
    health_deprioritization_label,
    health_deprioritization_reason,
    sort_streams,
    sort_streams_by_priority,
    stream_metadata_criteria,
)


logger = logging.getLogger(__name__)


def non_reversible_radio_warnings(channel_ids) -> list[dict]:
    """The run warning for radio flags set on auto-created channels (bead svpj0).

    Such a flag lives on Dispatcharr's channel override. The pre-run snapshot
    leaves auto-created channels out and the field rollback does not restore an
    override, so the run says plainly that rollback will not undo it.
    """
    ids = sorted(channel_ids or [])
    if not ids:
        return []
    return [{
        "type": "non_reversible_radio_changes",
        "count": len(ids),
        "channel_ids": ids,
        "message": (
            f"This run set the radio flag on {len(ids)} channel(s) Dispatcharr "
            "auto-created. That flag is kept on the channel override, so "
            "Rollback and Undo will NOT restore it; change it back in the "
            "channel editor."
        ),
    }]

#: A rule's required M3U account that Dispatcharr no longer lists. The rule
#: keeps its ID (``missing_provider_ids``); the operator text has no number.
MISSING_M3U_ACCOUNT = "an M3U account that is not in Dispatcharr"


class _PipelineWorkBudget:
    """Cooperate between sync work items without moving ORM/client state."""

    _SLICE_SECONDS = 0.01

    def __init__(self) -> None:
        self._deadline = monotonic() + self._SLICE_SECONDS

    async def checkpoint(self) -> None:
        if monotonic() >= self._deadline:
            await asyncio.sleep(0)
            self._deadline = monotonic() + self._SLICE_SECONDS


# enhancedchannelmanager-ti939.2.1 (Event Sync Phase 1B): the ONLY
# triggered_by values allowed to execute event_sync rules. ``scheduled_selected``
# is admitted for the exact, validated Scheduled Tasks selection added by #873;
# ``scheduled_all`` identifies the explicit broad operator scope from #975.
# the watermark task remains the separately gated ``m3u_refresh`` path below.
# Deny-by-default: anything not in this set is treated as unattended.
EVENT_SYNC_ALLOWED_TRIGGERS = frozenset({"manual", "api", "scheduled_selected", "scheduled_all"})

# Deny-by-default sentinel for run_pipeline/run_rule's triggered_by
# (PR #616 review, bead ti939.2.2): a caller that does not IDENTIFY its
# trigger runs as "unspecified", which is deliberately NOT in
# EVENT_SYNC_ALLOWED_TRIGGERS — a future call site that forgets to thread
# triggered_by can never execute event_sync rules by accident. Every
# production caller passes its trigger explicitly (the routers pass "api",
# the watermark task passes "m3u_refresh").
TRIGGERED_BY_UNSPECIFIED = "unspecified"

# Phase 2 (bead ti939.3.1): the ONE unattended trigger that can execute
# event_sync rules — and only for rules whose config carries the explicit
# auto_run=true opt-in. Everything else keeps the deny-by-default posture
# above: the unspecified sentinel stays denied even for opted-in rules.
EVENT_SYNC_AUTO_RUN_TRIGGER = "m3u_refresh"


def _required_provider_ids(rule) -> list[int]:
    getter = getattr(rule, "get_required_provider_ids", None)
    return getter() if callable(getter) else []


def _required_provider_ids_error(rule) -> str | None:
    getter = getattr(rule, "get_required_provider_ids_error", None)
    return getter() if callable(getter) else None


def event_sync_trigger_allowed(triggered_by: str, config: dict | None) -> bool:
    """Per-rule event_sync trigger gate (ti939.3.1).

    Manual triggers (EVENT_SYNC_ALLOWED_TRIGGERS) are always allowed. The
    refresh-watermark trigger is allowed ONLY when the rule's validated
    ``event_sync_config`` carries the literal ``auto_run: true`` — absent,
    false, or any non-bool value all read as "not opted in", so stored
    configs that predate the flag keep manual-run-only behavior exactly.
    Every other trigger is denied.
    """
    if triggered_by in EVENT_SYNC_ALLOWED_TRIGGERS:
        return True
    if triggered_by == EVENT_SYNC_AUTO_RUN_TRIGGER:
        return bool(config) and config.get("auto_run") is True
    return False


def build_channel_profile_membership(
    profiles: list[dict],
) -> dict[int, set[int]]:
    """Invert a Dispatcharr ``get_channel_profiles()`` response into a
    ``channel_id -> set(profile_ids the channel is ENABLED in)`` map
    (y3m6o.1 review follow-up).

    CONTRACT (proven against a live v0.27.x instance and pinned by
    ``tests/fixtures/y3m6o1/dispatcharr_channel_profiles_mixed_membership.json``):
    each profile's ``channels`` list enumerates EXACTLY the channels ENABLED in
    that profile — a channel disabled in a profile is ABSENT from that profile's
    ``channels`` (verified by mixed enable/disable writes on one channel). So a
    channel absent from every ``channels`` list is enabled in zero profiles, and
    ``assign_channel_profile`` may safely diff against this map (skip no-op
    writes) WITHOUT recreating the GH #720 over-inclusion regression.

    This is the ONE builder the engine and the fixture-backed contract test both
    use, so the premise the optimization rests on is exercised by real data — a
    future serializer change that stops enumerating enabled membership breaks the
    fixture test, not production silently.
    """
    membership: dict[int, set[int]] = {}
    for p in profiles:
        pid = p["id"]
        for cid in (p.get("channels") or []):
            membership.setdefault(cid, set()).add(pid)
    return membership

# Upper bound on secondary streams fetched per event_sync rule — a fetch
# guard, not a decision knob (per-stream decisions are independent, so
# truncation only defers later streams to the next idempotent run; it is
# logged loudly).
EVENT_SYNC_MAX_SECONDARY_STREAMS = 5000
_EVENT_SYNC_FETCH_PAGE_SIZE = 500


# Keys carrying the verbose per-stream evaluation trace. Dropped from each
# retained entry on non-dry-run so peak RSS does not scale with
# streams×rules×conditions (bd-sjdsq). The Rule Analyzer re-evaluates rules
# itself and does NOT read the persisted execution_log; rollback uses
# ChannelPipelineSnapshot/created_entities, not the log — so dropping these is
# safe. The retained entry still carries stream_id / stream_name and the
# actions_executed list (which holds created channel entity_ids), so rollback
# and the per-channel audit trail are intact.
_VERBOSE_LOG_KEYS = ("rules_evaluated",)


class BoundedExecutionLog(list):
    """A list that bounds the auto-creation execution_log in memory (bd-sjdsq).

    THE SINGLE CHOKEPOINT for execution_log growth. Every
    ``results["execution_log"].append(...)`` site in the engine and the
    executor funnels through this ``append`` — a list subclass rather than a
    helper function so a missed call site is impossible by construction (any
    append on the object is governed, no matter who holds the reference).

    Two bounds, applied incrementally as entries arrive (NOT a final trim — the
    reporter's docker-stats showed steady growth, so a final trim is too late):

    1. Verbose-trace stripping (non-dry-run only): the per-stream
       ``rules_evaluated`` trace — the dominant memory term — is replaced with
       ``[]`` before the entry is retained. Dry-run keeps the full trace
       (operator wants it for debugging and a dry-run mutates nothing).
    2. Entry cap: at most ``cap`` entries are retained. Once the cap is hit,
       further entries are counted but NOT stored. ``finalize()`` appends a
       single aggregate summary entry ("…and N more") and sets a
       ``log_truncated`` marker so the truncation is never silent.

    ``cap <= 0`` disables the cap (entries still get verbose-stripped on
    non-dry-run). Pass ``verbose=True`` for dry-run.
    """

    def __init__(self, cap: int = 0, verbose: bool = False):
        super().__init__()
        self._cap = cap if cap and cap > 0 else 0
        self._verbose = verbose
        self.retained_count = 0
        self.truncated_count = 0
        self.truncated = False
        self._finalized = False

    def append(self, entry):  # noqa: D102 — see class docstring
        # Strip the verbose per-stream trace on non-dry-run runs. Mutating the
        # dict in place is fine: it is freshly built at each call site and not
        # referenced elsewhere after the append.
        if not self._verbose and isinstance(entry, dict):
            for key in _VERBOSE_LOG_KEYS:
                if entry.get(key):
                    entry[key] = []

        if self._cap and self.retained_count >= self._cap:
            # At cap — count it, drop it. The summary entry is emitted by
            # finalize() so we keep peak memory flat regardless of overflow.
            self.truncated_count += 1
            if not self.truncated:
                self.truncated = True
                logger.warning(
                    "[AUTO-CREATE] execution_log reached the retention cap (%s "
                    "entries); further entries are summarized, not stored "
                    "(bd-sjdsq / GH #473)",
                    self._cap,
                )
            return

        super().append(entry)
        self.retained_count += 1

    def finalize(self):
        """Append the aggregate truncation summary once, if truncated."""
        if self._finalized:
            return
        self._finalized = True
        if self.truncated and self.truncated_count > 0:
            super().append({
                "stream_id": None,
                "stream_name": "[AUTO-CREATE] execution log truncated",
                "m3u_account_id": None,
                "log_truncated": True,
                "rules_evaluated": [],
                "actions_executed": [{
                    "type": "log_truncated",
                    "description": (
                        f"Execution log capped at {self._cap} entries; "
                        f"{self.truncated_count} more matched-stream entries were "
                        f"omitted to bound memory. Raise "
                        f"max_auto_creation_log_entries in Settings to retain more."
                    ),
                    "success": True,
                    "entity_id": None,
                    "error": None,
                }],
            })



def describe_pending_merge_deferral(
    result: dict, *, prefix: str = "; ", max_rows: int = 10, predicted: bool = False,
) -> str:
    """One bounded phrase naming what the pending-merges queue deferred.

    GH #1015 / PR #1016 review item 4: units are kept distinct — the number
    of STREAMS whose channel was not created, the number of deferred create
    ACTIONS when it differs (one stream can carry two create actions), and
    the distinct blocking ROW ids (several streams can share a row). Empty
    string when nothing was deferred. Shared by the engine completion log,
    the M3U-refresh task summary and the task engine's warning payload so
    the three surfaces cannot disagree.

    GH #1018: ``predicted=True`` renders the dry-run preview of the same
    result in the same units, worded as a prediction ("PREDICTED: … would
    be deferred …; no channel would be created"), and adds the count of new
    rows a live run would queue — rows that have no id until it does.
    """
    if predicted:
        return _describe_predicted_pending_merge_deferral(
            result, prefix=prefix, max_rows=max_rows,
        )
    actions, streams, shown = _deferral_units(result, max_rows)
    if not actions:
        return ""
    text = (
        f"{prefix}{streams} stream{'s' if streams != 1 else ''} deferred by pending "
        f"merges (no channel created"
    )
    if actions != streams:
        text += f"; {actions} deferred create action{'s' if actions != 1 else ''}"
    text += ")"
    if shown:
        text += f" — rows: {shown}"
    return text


def _deferral_units(result: dict, max_rows: int) -> tuple[int, int, str]:
    actions = int(result.get("pending_merges_added") or 0)
    streams = result.get("pending_merge_stream_count")
    if streams is None:
        streams = len(set(result.get("pending_merge_stream_ids") or [])) or actions
    row_ids: list = []
    for row_id in result.get("pending_merge_ids") or []:
        if row_id not in row_ids:
            row_ids.append(row_id)
    shown = ", ".join(str(i) for i in row_ids[:max_rows])
    if len(row_ids) > max_rows:
        shown += f", … (+{len(row_ids) - max_rows} more)"
    return actions, streams, shown


def _describe_predicted_pending_merge_deferral(
    result: dict, *, prefix: str, max_rows: int,
) -> str:
    """GH #1018: the dry-run wording of :func:`describe_pending_merge_deferral`."""
    actions, streams, shown = _deferral_units(result, max_rows)
    if not actions:
        return ""
    text = (
        f"{prefix}PREDICTED: {streams} stream{'s' if streams != 1 else ''} would "
        f"be deferred by pending merges (no channel would be created"
    )
    if actions != streams:
        text += f"; {actions} deferred create action{'s' if actions != 1 else ''}"
    text += ")"
    if shown:
        text += f" — rows: {shown}"
    new_rows = int(result.get("pending_merge_new_row_count") or 0)
    if new_rows:
        text += (
            f"{';' if shown else ' —'} {new_rows} new pending-merge "
            f"row{'s' if new_rows != 1 else ''} would be queued"
        )
    return text


def _engine_error(
    exc: BaseException,
    failure: str,
    *,
    log_tag: str = "[AUTO-CREATE-ENGINE]",
    level: int = logging.ERROR,
    with_traceback: bool = False,
) -> str:
    """Operator-safe text for an engine-level failure (enhancedchannelmanager-xaydx).

    The executor's ``_action_error`` mapping, logged through this module's
    logger: a Dispatcharr status gives the ``upstream_error_detail`` text,
    anything else ``"<failure>; see the server log for details."``. The raw
    exception is only logged, scrubbed. Never store ``str(e)`` in an
    execution-log entry, a failed action, a run warning or a rollback or
    restore response: it is httpx text naming the internal Dispatcharr URL or
    a raw Dispatcharr body.
    """
    return _action_error(
        exc, failure, level=level, log=logger, log_tag=log_tag,
        with_traceback=with_traceback,
    )


# --- Operator-facing failure-reason hygiene (PR #1012 review item 7) ---------
_REASON_TRUNCATION_MARK = " …[truncated]"
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(authorization|auth[_-]?token|access[_-]?token|refresh[_-]?token|token|"
    r"api[_-]?key|apikey|x-api-key|password|passwd|pwd|secret|client[_-]?secret|"
    r"dispatcharr_api_key)\b(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic|token)\s+([A-Za-z0-9._~+/=\-]{8,})")
_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"<>]+")
_REDACTED = "[REDACTED]"


#: 4xx answers a later retry can still get past: bad or missing credentials
#: and missing permission (the operator can fix both, confirmation review
#: F-B), a timeout, a conflict, a too-early, and a rate limit. Every other
#: 4xx is permanent.
_RETRYABLE_CLIENT_STATUSES = frozenset({401, 403, 408, 409, 425, 429})


#: The Dispatcharr resource URL of each entity type a rollback deletes or
#: writes, relative to the base URL (``DispatcharrClient.delete_channel`` /
#: ``update_channel`` / ``get_channel`` and ``delete_channel_group``).
_DISPATCHARR_RESOURCE_PATHS = {
    "channel": "/api/channels/channels/{}/",
    "group": "/api/channels/groups/{}/",
    # ``get_epg_data_by_id``: the snapshot restore reads an EPG entry back
    # before it leaves it out of a refused write (bead hjtln.38).
    "epg_data": "/api/epg/epgdata/{}/",
}


def _is_entity_not_found(exc: BaseException, entity_type, entity_id) -> bool:
    """True when ``exc`` is a 404 for the entity's own Dispatcharr resource
    (see :data:`_DISPATCHARR_RESOURCE_PATHS`), beads hjtln.36 and hjtln.39.

    A 404 from anywhere else, such as the login (``/api/accounts/token/``),
    another resource or a sub-resource, says nothing about whether the
    entity exists, so it is not read as the entity being gone. A 404 without
    a request is not either, nor one for an entity type with no known URL.
    The match is on the path's end, so a base URL with a path prefix
    (``https://host/dispatcharr``) still matches; a wrong prefix matches too,
    which is why a rollback trusts the 404 only once the connection check
    passes (``ChannelPipelineEngine._revert_connection_confirmed``).
    """
    template = _DISPATCHARR_RESOURCE_PATHS.get(entity_type)
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if (
        template is None or status != 404
        or entity_id is None or isinstance(entity_id, bool)
    ):
        return False
    try:
        path = exc.request.url.path  # type: ignore[attr-defined]
    except (AttributeError, RuntimeError):
        return False
    return isinstance(path, str) and path.endswith(template.format(entity_id))


def _is_channel_not_found(exc: BaseException, channel_id) -> bool:
    """True when ``exc`` is a 404 for the channel's own Dispatcharr resource
    (``/api/channels/channels/{channel_id}/``), bead hjtln.36; see
    :func:`_is_entity_not_found`."""
    return _is_entity_not_found(exc, "channel", channel_id)


#: The ``refusal`` a rolled-back group carries when Dispatcharr 0.33+ would not
#: delete it because an M3U account links it (bead 3smia). A fixed code, so
#: no upstream text reaches the result.
M3U_ACCOUNT_LINKED_REFUSAL = "m3u_account_linked"


def _permanent_rollback_failure(
    exc: BaseException, channel_id=None,
) -> Optional[tuple[str, int]]:
    """``(reason, status)`` when a rollback write failed for good, else None.

    A retry cannot fix a Dispatcharr answer that rejects the request itself
    (DI-6 review F-2, bead hjtln.17): a 404 for the channel's own resource
    means the channel was deleted (``channel_deleted``; see
    :func:`_is_channel_not_found`), and any other 4xx outside
    :data:`_RETRYABLE_CLIENT_STATUSES` and 404 means the write was refused
    (``rejected``). Network errors, 5xx, the retryable 4xx, and a 404 that
    is not the channel's own resource (a login 404, say) return None.
    Trade-off: which 4xx count as permanent.
    """
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if not isinstance(status, int) or isinstance(status, bool):
        return None
    if status < 400 or status >= 500 or status in _RETRYABLE_CLIENT_STATUSES:
        return None
    if status == 404:
        return ("channel_deleted", status) if _is_channel_not_found(exc, channel_id) else None
    return ("rejected", status)


def _bounded(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    keep = max(0, limit - len(_REASON_TRUNCATION_MARK))
    return text[:keep] + _REASON_TRUNCATION_MARK


def _known_credential_values() -> frozenset:
    """Credential values the operator has registered with ECM, for literal
    scrubbing. Best-effort: settings may be unavailable in some test paths."""
    try:
        settings = get_settings()
    except Exception:  # noqa: BLE001 - hygiene must never sink a summary
        return frozenset()
    values = set()
    for name in ("password", "dispatcharr_api_key", "api_key", "username"):
        value = getattr(settings, name, None)
        if isinstance(value, str) and len(value) >= 4:
            values.add(value)
    return frozenset(values)


def _scrub_url(url: str) -> str:
    """Blank userinfo, XtreamCodes-shaped path credentials and credential
    query parameters in one URL, reusing the obfuscate module's layers."""
    from urllib.parse import urlsplit, urlunsplit
    try:
        parts = urlsplit(url)
    except ValueError:
        return _REDACTED
    netloc = parts.netloc
    if "@" in netloc:
        netloc = _REDACTED + "@" + netloc.rsplit("@", 1)[1]
    try:
        from obfuscate import _redact_query_credentials, _redact_xc_path_shape
        path = _redact_xc_path_shape(parts.path)
        query = _redact_query_credentials(parts.query, frozenset(), frozenset())
    except Exception:  # noqa: BLE001 - fall back to dropping the query wholesale
        path, query = parts.path, (_REDACTED if parts.query else "")
    return urlunsplit((parts.scheme, netloc, path, query, ""))


def _scrub_operator_reason(text: str) -> str:
    """Redact credential-bearing content from an error reason destined for
    the execution row / executions API.

    Layers: registered credential values (literal, any encoding the
    obfuscate module knows), ``key=value`` and ``key: value`` secret
    assignments, ``Bearer <token>`` style headers, and URL userinfo / XC
    path / credential query parameters. Unknown-token heuristics are
    deliberately conservative so ordinary reasons stay readable.
    """
    if not text:
        return text
    known = _known_credential_values()
    if known:
        try:
            from obfuscate import scrub_credential_values
            text = scrub_credential_values(text, secrets=known)
        except Exception:  # noqa: BLE001
            for value in sorted(known, key=len, reverse=True):
                text = text.replace(value, _REDACTED)
    text = _URL_RE.sub(lambda m: _scrub_url(m.group(0)), text)
    # Header-style tokens first: "Authorization: Bearer <token>" must lose the
    # token, not just the word "Bearer" that the assignment rule would take
    # as the value.
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} {_REDACTED}", text)
    text = _SECRET_ASSIGNMENT_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", text)
    return text

#: Executions with a rollback or snapshot restore under way (bead hjtln.20).
#: Each attempt reads the run's modified entities when it starts and saves
#: its number_restored marks when it ends, so two overlapping attempts on one
#: run would overwrite each other's marks and interleave their Dispatcharr
#: writes. An execution id is claimed before any read and removed when the
#: attempt ends, however it ends, so the set holds only attempts in flight.
#: In-process state. It holds because exactly one process serves these
#: routes: the main uvicorn process runs with --workers 1
#: (backend/entrypoint.sh), and with TLS on, the HTTPS subprocess (also
#: --workers 1) forwards /executions/{id}/rollback and /restore-snapshot to
#: main (tls/subprocess_proxy.py _FORWARD_ALLOWLIST).
_REVERTS_IN_PROGRESS: set[int] = set()

#: Pipeline runs in flight, claim id -> a label for the logs (bead hjtln.26).
#: The other half of the pipeline-wide revert/run mutex: a revert is refused
#: while this holds anything, and a run is not started while
#: ``_REVERTS_IN_PROGRESS`` holds anything. Runs do not exclude each other.
#: A run claims at the point it decides to start (the route handler before it
#: creates the execution row, the scheduled task before its first await) and
#: releases when it ends, however it ends. Same single-process premise as
#: ``_REVERTS_IN_PROGRESS``: every route that starts a run is served by main
#: (tls/subprocess_proxy.py _FORWARD_ALLOWLIST), as is the scheduler.
_RUNS_IN_FLIGHT: dict[int, str] = {}
_RUN_CLAIM_IDS = itertools.count(1)

#: The refusal a run gets while a revert is in flight: the routes' 409 detail,
#: and the scheduled tasks' skip message. The MCP tools match "a rollback is
#: in progress"; it must never contain the hjtln.20 or hjtln.22 phrases
#: ("already in progress", "is still running").
ROLLBACK_BLOCKS_RUN_DETAIL = (
    "Refused: a rollback is in progress, so this Channel Pipeline run was not "
    "started and nothing was changed. Try again after it finishes."
)


def claim_pipeline_run(label: str) -> int | None:
    """Register a pipeline run as in flight; None while a revert is in flight.

    Synchronous, and the check and the add have no ``await`` between them,
    so on the one event loop no revert can claim in between (and
    :func:`_claim_revert` does the same in the other direction). Pass the
    returned id to :func:`release_pipeline_run` when the run ends.
    """
    if _REVERTS_IN_PROGRESS:
        return None
    claim = next(_RUN_CLAIM_IDS)
    _RUNS_IN_FLIGHT[claim] = label
    return claim


def release_pipeline_run(claim: int | None) -> None:
    """End a run's claim from :func:`claim_pipeline_run`; safe to repeat."""
    if claim is not None:
        _RUNS_IN_FLIGHT.pop(claim, None)


def _compensation_in_flight() -> bool:
    """True while a planned run's replay compensation is still writing.

    A cancelled ``/run/commit`` releases its run claim while its shielded
    compensation (bead hjtln.25) may still be writing Dispatcharr.
    """
    from services.pipeline_write_plan import _COMPENSATION_TASKS

    return any(not task.done() for task in _COMPENSATION_TASKS)


def _pipeline_run_in_flight_result() -> dict:
    """The refusal a revert gets while any pipeline run is in flight."""
    return {
        "success": False,
        "pipeline_run_in_progress": True,
        "error": (
            "Refused: a pipeline run is in progress, so this rollback changed "
            "nothing. Try the rollback after the run finishes."
        ),
    }


def _compensation_in_flight_result() -> dict:
    """The refusal a revert gets while a replay compensation is writing."""
    return {
        "success": False,
        "compensation_in_progress": True,
        "error": (
            "Refused: a planned run's replay compensation is still writing to "
            "Dispatcharr, so this rollback changed nothing. Try the rollback "
            "after it finishes."
        ),
    }


def _other_revert_in_progress_result(other_execution_id: int) -> dict:
    """The refusal a revert gets while a revert of another execution is in
    flight (bead hjtln.26). Distinct from the same-execution refusal: the MCP
    tools match "already in progress" for that one, so this never says it."""
    return {
        "success": False,
        "other_revert_in_progress": True,
        "revert_execution_id": other_execution_id,
        "error": (
            f"Refused: another rollback (execution {other_execution_id}) is in "
            f"progress, so this rollback changed nothing. Try again after it "
            f"finishes."
        ),
    }


def _claim_revert(execution_id: int) -> dict | None:
    """Claim ``execution_id`` for one revert; the refusal dict if it cannot.

    Refused while a revert of the same execution is in flight (bead
    hjtln.20, wording unchanged), while a revert of any other execution is
    in flight, while any pipeline run is in flight, or while a replay
    compensation is writing (bead hjtln.26): at most one revert runs at a
    time. The checks and the add run with no ``await`` between them, so on
    the one event loop no other revert or run can claim in between.
    """
    if execution_id in _REVERTS_IN_PROGRESS:
        return _revert_in_progress_result(execution_id)
    if _REVERTS_IN_PROGRESS:
        return _other_revert_in_progress_result(min(_REVERTS_IN_PROGRESS))
    if _RUNS_IN_FLIGHT:
        return _pipeline_run_in_flight_result()
    if _compensation_in_flight():
        return _compensation_in_flight_result()
    _REVERTS_IN_PROGRESS.add(execution_id)
    return None


def _revert_in_progress_result(execution_id: int) -> dict:
    """The refusal a second, overlapping revert of one execution gets."""
    return {
        "success": False,
        "rollback_in_progress": True,
        "error": (
            f"A rollback of execution {execution_id} is already in progress. "
            f"Nothing was changed; wait for it to finish, then check the "
            f"execution's status before retrying."
        ),
    }


#: ChannelPipelineExecution statuses of a run that has not finished
#: (models.py lists them as transient; every other status is terminal). A
#: revert of such a run would overlap it: read its entities while the run is
#: still working and write Dispatcharr alongside it (bead hjtln.22). A run
#: that died without finalizing does not stay here: a graceful shutdown moves
#: it to the terminal 'interrupted' (GH #1206), and task_engine's startup
#: reconciliation (_reconcile_orphaned_auto_creation_executions) moves any row
#: still left 'pending' or 'running' to 'interrupted' or 'abandoned'.
_UNFINISHED_RUN_STATUSES = frozenset({"pending", "running"})

#: Why an Event Sync cleanup rollback could not resolve a change the run
#: left uncertain (bead dhjgy), keyed by ``uncertainReason``
#: (``services.event_sync_cleanup.UNCERTAIN_REASONS``).
_UNCERTAIN_REASON_TEXT = {
    "fresh_read_failed": "the channel or stream could not be read from Dispatcharr",
    "verification_mismatch": (
        "reading the channel back after the write did not show its pre-run streams"
    ),
    "write_failed": "the write to Dispatcharr or to the journal failed",
    "identity_changed": (
        "it is no longer the channel the run changed, or the stream is gone "
        "or on another account"
    ),
    "native_protected": (
        "taking the stream off would detach a stream Dispatcharr's auto-sync put there"
    ),
    "change_pending": "another Event Sync change on that channel is still unconfirmed",
    "unresolvable": "its journal record does not describe a change the rollback can undo",
}


def _run_still_running_result(execution_id: int) -> dict:
    """The refusal a revert gets while the run it would revert is running."""
    return {
        "success": False,
        "run_in_progress": True,
        "error": (
            f"Execution {execution_id} is still running. Nothing was changed; "
            f"wait for the run to finish, then retry. A run cut off by a "
            f"shutdown or restart is marked interrupted or abandoned, and can "
            f"then be rolled back."
        ),
    }


class ChannelPipelineEngine:
    """
    Main orchestrator for the auto-creation pipeline.

    Usage:
        engine = ChannelPipelineEngine(dispatcharr_client)

        # Dry run to preview changes
        result = await engine.run_pipeline(dry_run=True)

        # Execute for real
        result = await engine.run_pipeline()

        # Run specific rule
        result = await engine.run_rule(rule_id, dry_run=True)

        # Rollback an execution
        await engine.rollback_execution(execution_id)
    """

    def __init__(self, client):
        """
        Initialize the engine.

        Args:
            client: Dispatcharr API client instance
        """
        self.client = client
        # False once this rollback, restore or preview failed its Dispatcharr
        # connection check; None otherwise. A passed check is never kept
        # (bead hjtln.39).
        self._revert_connection_ok: Optional[bool] = None
        self._existing_channels = None
        self._existing_groups = None
        self._stream_stats_cache = {}
        self._smart_sort_stats_cache = {}
        self._struck_stream_ids = set()
        self._required_provider_names: dict[int, str] = {}
        self._required_provider_unavailable_ids: set[int] = set()
        self._required_provider_cohort_keys: dict[tuple[int, int], tuple[int, str]] = {}
        self._stream_fetch_facts = {
            "rule_fetch_successes": {}, "rule_fetch_failures": {},
        }
        # bead g73sm: per event_sync rule, the M3U group ids its master
        # channels' auto-sync streams carry (raw master group plus any
        # Channel Group Override sources), recorded by the attach phase and
        # read by Pass 3.5's master-stream pin.
        self._event_sync_master_stream_group_ids: dict[int, set[int]] = {}
        # bead g73sm: stream id -> (m3u_account, channel_group) from
        # Dispatcharr's /streams/by-ids/, cached for the run.
        self._stream_identity: dict[int, tuple | None] = {}

    async def run_pipeline(
        self,
        dry_run: bool = False,
        triggered_by: str = TRIGGERED_BY_UNSPECIFIED,
        m3u_account_ids: list[int] = None,
        rule_ids: list[int] = None,
        execution_id: int | None = None,
        record_execution: bool = True,
        plan_only: bool = False,
        skip_prerefresh: bool = False,
        require_all_rule_ids: bool = False,
        execution_origin: dict | None = None,
    ) -> dict:
        """
        Run the full auto-creation pipeline.

        Args:
            dry_run: If True, only simulate changes without applying
            triggered_by: How the pipeline was triggered (manual, api,
                scheduled_selected, scheduled_all, m3u_refresh). Defaults to the DENIED sentinel
                ``TRIGGERED_BY_UNSPECIFIED`` (PR #616 review): an
                unidentified trigger runs standard rules normally but can
                never execute event_sync rules — callers must identify
                themselves to reach the manual-run-only attach phase.
            m3u_account_ids: Optional list of M3U account IDs to process (None = all)
            rule_ids: Optional list of rule IDs to run (None = all enabled)
            require_all_rule_ids: Fail before processing when any requested ID
                is no longer enabled or active. Used by atomically validated
                selected runs to close the validation-to-worker race.
            execution_origin: Optional non-rule origin metadata persisted in the
                existing execution log (for example scheduled task/schedule IDs).
            execution_id: Optional pre-created execution record id. When the
                router enqueues a background task (bd-enfsy 202+poll pattern)
                it creates an ChannelPipelineExecution(status="running") up front
                so it can return the id to the caller immediately. Passing the
                id here lets the engine reuse that record instead of creating a
                second one — the row stays in "running" while work proceeds and
                is finalized to "completed" / "failed" by this method.

        Returns:
            Dict with execution summary and results

        A row this method creates itself (no ``execution_id`` given, or the
        given one was deleted) is marked ``failed`` if the run then raises or
        is cancelled, and the exception re-raised (bead hjtln.25). Callers
        such as the scheduled and post-refresh tasks never learn that row's
        id, and a row left ``running`` cannot be rolled back (bead hjtln.22).
        A row the caller supplied stays the caller's to finalize: the router
        supervisor and the selected schedule do, and the selected schedule
        needs it still ``running`` to record its per-rule outcomes.
        """
        own_row: list[int] = []
        try:
            return await self._run_pipeline(
                own_row,
                dry_run=dry_run,
                triggered_by=triggered_by,
                m3u_account_ids=m3u_account_ids,
                rule_ids=rule_ids,
                execution_id=execution_id,
                record_execution=record_execution,
                plan_only=plan_only,
                skip_prerefresh=skip_prerefresh,
                require_all_rule_ids=require_all_rule_ids,
                execution_origin=execution_origin,
            )
        except BaseException as error:
            if own_row:
                self._fail_own_execution(own_row[0], error)
            raise

    def _fail_own_execution(self, execution_id: int, error: BaseException) -> None:
        """Mark a row :meth:`run_pipeline` created ``failed``; never raises.

        Synchronous, so a cancellation cannot interrupt it. Leaves a row that
        already reached a terminal status alone. A failure to write is logged
        at WARNING; the run's own exception is the one the caller sees.
        """
        try:
            session = get_session()
            try:
                execution = session.query(ChannelPipelineExecution).filter(
                    ChannelPipelineExecution.id == execution_id
                ).first()
                if execution is None:
                    return
                # The guard is a conditional UPDATE (bead hjtln.25 DI25-1): a
                # run whose finalization committed (say 'completed') and THEN
                # raised, e.g. _update_rule_stats hitting "database is locked",
                # keeps its status. It takes the write lock first, so no
                # finalization can commit between the check and this commit.
                claimed = session.query(ChannelPipelineExecution).filter(
                    ChannelPipelineExecution.id == execution_id,
                    ChannelPipelineExecution.status.in_(_UNFINISHED_RUN_STATUSES),
                ).update({"status": "failed"}, synchronize_session=False)
                if not claimed:
                    session.rollback()
                    return
                now = datetime.utcnow()
                execution.completed_at = now
                execution.duration_seconds = (
                    (now - execution.started_at).total_seconds()
                    if execution.started_at else 0.0
                )
                execution.status = "failed"
                execution.error_message = (
                    "Run was cancelled before it finished (CancelledError)"
                    if isinstance(error, asyncio.CancelledError)
                    else stored_exception_text(error)
                )
                session.commit()
            finally:
                session.close()
            logger.warning(
                "[AUTO-CREATE-ENGINE] Execution %s raised before it finalized "
                "and was marked failed: %s", execution_id, redact_exception(error),
            )
        except Exception as mark_error:  # noqa: BLE001 - must not mask the run's error
            logger.warning(
                "[AUTO-CREATE-ENGINE] Could not mark execution %s failed (%s); it "
                "stays 'running', and cannot be rolled back, until the next "
                "restart abandons it", execution_id, redact_exception(mark_error),
            )

    async def _run_pipeline(
        self,
        own_row: list[int],
        *,
        dry_run: bool,
        triggered_by: str,
        m3u_account_ids: list[int] | None,
        rule_ids: list[int] | None,
        execution_id: int | None,
        record_execution: bool,
        plan_only: bool,
        skip_prerefresh: bool,
        require_all_rule_ids: bool,
        execution_origin: dict | None,
    ) -> dict:
        """The body of :meth:`run_pipeline`. Appends the id of an execution
        row it creates itself to ``own_row``."""
        started_at = datetime.utcnow()
        self._stream_fetch_facts = {
            "rule_fetch_successes": {}, "rule_fetch_failures": {},
        }
        # bead g73sm: master-stream pin inputs are per run, never reused.
        self._event_sync_master_stream_group_ids = {}
        self._stream_identity = {}
        logger.info("[AUTO-CREATE-ENGINE] Starting auto-creation pipeline (dry_run=%s, triggered_by=%s, execution_id=%s)", dry_run, triggered_by, execution_id)

        selected_rules = None
        if require_all_rule_ids:
            selected_rules = await self._load_selected_rule_snapshots(rule_ids or [])
            rules = selected_rules
            if execution_id is not None:
                await self._persist_selected_worker_snapshot(
                    execution_id, selected_rules
                )
        else:
            rules = None

        # The selected definition boundary is above. External reads and later
        # edits cannot alter the detached worker snapshot for this run.
        await self._load_existing_data()

        if rules is None:
            rules = await self._load_rules(rule_ids)

        # ---------------------------------------------------------------------
        # event_sync routing (bead ti939.1.3 exclusion + ti939.2.1 attach path).
        #
        # event_sync rules are a different KIND: they match secondary-provider
        # streams onto Dispatcharr-owned master channels via the isolated
        # matcher service (services/event_sync_matcher.py), not via per-stream
        # condition/action evaluation. They are ALWAYS excluded from Pass
        # 1/Pass 2 evaluation; Pass 4 orphan reconciliation is ALSO
        # hard-bypassed for them (see _reconcile_orphans) — belt and braces,
        # since the filter here already keeps them out of the rules list Pass
        # 4 receives.
        #
        # Phase 1B (ti939.2.1): event_sync rules EXECUTE via the dedicated
        # attach phase (_run_event_sync_rules → executor.execute_event_sync_
        # rule) on manually-triggered runs (EVENT_SYNC_ALLOWED_TRIGGERS).
        # Phase 2 (ti939.3.1): the refresh-watermark trigger is ALSO allowed,
        # per rule, when the rule's config carries the explicit auto_run=true
        # opt-in (event_sync_trigger_allowed). Every other unattended path —
        # anything unrecognized — stays denied even for opted-in rules. Exact,
        # prevalidated user schedules use the distinct ``scheduled_selected``
        # trigger and may run Event Sync rules without the watermark opt-in.
        # The task layer's watermark query selects only opted-in
        # event_sync rules (belt); this per-rule gate is the braces; the
        # phase itself re-checks per rule AND gates the unattended path on
        # the circuit breaker + a pre-flight (suspenders).
        #
        # VERIFIED NON-WORK (do not "fix" these — they were checked):
        # * No bypass of the auto_creation_exclude_auto_sync_groups global
        #   filter is needed for event_sync. Secondary event groups have
        #   auto_channel_sync OFF, so they already pass the filter built in
        #   _apply_global_filters (the auto_sync_group_ids set below, ~L1017-
        #   1063 collects only auto-sync-ON groups). The MASTER group's
        #   streams never need to enter the pipeline at all — Dispatcharr has
        #   already attached them to the master channels it owns.
        # * Known edge, documented rather than coded around: Dispatcharr
        #   groups are GLOBAL BY NAME (bd-dgs64, config.py ~L104-117). A
        #   secondary provider publishing the SAME group name as the master
        #   would share the group ID and be excluded by that filter. Real
        #   event groups are provider-distinct-named; the pre-flight check
        #   (services/event_sync_preflight.py) surfaces the misconfiguration.
        # ---------------------------------------------------------------------
        event_sync_rules = [r for r in rules if r.is_event_sync()]
        event_sync_to_run: list = []
        if event_sync_rules:
            rules = [r for r in rules if not r.is_event_sync()]
            event_sync_to_run = [
                r for r in event_sync_rules
                if event_sync_trigger_allowed(
                    triggered_by, r.get_event_sync_config())
            ]
            excluded = [
                r for r in event_sync_rules if r not in event_sync_to_run
            ]
            if event_sync_to_run:
                logger.info(
                    "[AUTO-CREATE-ENGINE] %s event_sync rule(s) excluded from "
                    "Pass 1/2 evaluation; will run via the event_sync attach "
                    "phase (triggered_by=%s): %s",
                    len(event_sync_to_run), triggered_by,
                    [r.id for r in event_sync_to_run],
                )
            if excluded:
                logger.info(
                    "[AUTO-CREATE-ENGINE] Excluded %s event_sync rule(s) from "
                    "this run entirely — event_sync requires a manual/API or "
                    "exact selected-schedule trigger, unless its config opts "
                    "into the refresh-watermark trigger (triggered_by=%s): %s",
                    len(excluded), triggered_by,
                    [r.id for r in excluded],
                )

        if selected_rules and execution_id is not None and rules:
            await self._persist_selected_rule_checkpoints(
                execution_id,
                [{"rule_id": rule.id, "status": "running"} for rule in rules],
            )

        if not rules and not event_sync_to_run:
            if event_sync_rules:
                message = (
                    "Only event_sync rules are in scope and none is allowed "
                    "for this trigger — event_sync is manual-run-only by default; "
                    "use a manual/API run, an exact selected schedule, or "
                    "event_sync_config.auto_run with the refresh watermark trigger"
                )
            else:
                message = "No active enabled rules to process"
            logger.info("[AUTO-CREATE-ENGINE] %s", message)
            # If a pre-created execution exists, mark it completed so it does
            # not stay in "running" forever (otherwise the frontend poll would
            # spin indefinitely on a no-op run).
            if execution_id is not None:
                await self._finalize_no_op_execution(execution_id)
            return {
                "success": True,
                "message": message,
                "streams_evaluated": 0,
                "streams_matched": 0
            }

        # Detect rules referencing DISABLED/missing normalization groups
        # (enhancedchannelmanager-e8p1h). Additive: logs a WARNING and carries
        # the warnings into the run summary so the operator sees that
        # normalization silently applied nothing. Does NOT change behavior.
        normalization_warnings = (
            await self._detect_disabled_normalization_group_warnings(rules)
        )

        # Fetch streams from M3U accounts. Skipped when ONLY event_sync rules
        # run (ti939.2.1): the event_sync attach phase fetches its OWN
        # secondary-group streams, and _fetch_streams with an empty rules
        # list would pull every account's full catalog for nothing.
        if rules:
            streams = await self._fetch_streams(m3u_account_ids, rules)
        else:
            streams = []
        logger.info("[AUTO-CREATE-ENGINE] Fetched %s streams to evaluate against %s rules", len(streams), len(rules))

        # Enrich streams with channel_id from existing channels
        # (Dispatcharr stream API doesn't return channel association)
        stream_to_channel = {}
        for ch in (self._existing_channels or []):
            ch_id = ch.get("id")
            for s in ch.get("streams", []):
                sid = s["id"] if isinstance(s, dict) else s
                stream_to_channel[sid] = (ch_id, ch.get("name"))
        enriched = 0
        for ctx in streams:
            if not ctx.channel_id and ctx.stream_id in stream_to_channel:
                ctx.channel_id, ctx.channel_name = stream_to_channel[ctx.stream_id]
                enriched += 1
        if enriched:
            logger.info("[AUTO-CREATE-ENGINE] Enriched %s streams with channel associations", enriched)

        # Apply global exclusion filters
        streams, exclusion_log = await self._apply_global_filters(streams)

        # Reuse pre-created execution record (bd-enfsy 202+poll path) when
        # the router has supplied an id; otherwise create one ourselves
        # (synchronous /tasks/scheduled path remains unchanged).
        if not record_execution:
            if not dry_run and not plan_only:
                raise ValueError("record_execution=False is permitted only for dry runs")
            from models import ChannelPipelineExecution
            execution = ChannelPipelineExecution(
                mode="dry_run", triggered_by=triggered_by,
                started_at=started_at, status="running",
            )
        elif execution_id is not None:
            execution = await self._load_execution(execution_id)
            if execution is None:
                # The pre-created row was deleted between enqueue and run —
                # fall back to creating a fresh one so the run still records
                # something sensible.
                logger.warning(
                    "[AUTO-CREATE-ENGINE] execution_id=%s not found at run time; "
                    "creating a new execution record",
                    execution_id,
                )
                execution = await self._create_execution(
                    mode="dry_run" if dry_run else "execute",
                    triggered_by=triggered_by,
                )
                own_row.append(execution.id)
        else:
            execution = await self._create_execution(
                mode="dry_run" if dry_run else "execute",
                triggered_by=triggered_by
            )
            own_row.append(execution.id)

        # ADR-010 §D2: capture a pre-run snapshot of the manual
        # (non-Dispatcharr-auto-created) channel<->stream state BEFORE any
        # mutation, so a full whole-run revert is possible. Gated on
        # ``not dry_run`` (mode=="execute") — a dry run mutates nothing, so
        # there is nothing to revert and a snapshot would only consume
        # storage. This runs AFTER _load_existing_data (the in-memory channel
        # list is already populated — no N+1) and BEFORE _process_streams
        # (the single call that performs all mutation).
        #
        # ti939.2.1: when event_sync rules will run, their MASTER groups'
        # channels are INCLUDED in the snapshot even though they are
        # Dispatcharr-auto-created (normally §D3-excluded) — the attach phase
        # mutates their stream lists, so rollback/restore needs their pre-run
        # state to undo attaches.
        if not dry_run and not plan_only:
            event_sync_master_group_ids: set[int] = set()
            for r in event_sync_to_run:
                cfg = r.get_event_sync_config()
                if cfg and cfg.get("master_group_id") is not None:
                    event_sync_master_group_ids.add(cfg["master_group_id"])
            await self._capture_snapshot(
                execution.id,
                include_auto_created_group_ids=event_sync_master_group_ids,
            )

        # Process streams through rules (+ the event_sync attach phase,
        # ti939.2.1 — runs inside _process_streams so its merges share the
        # same executor, journal buffer/flush and results plumbing).
        process_options = {
            "triggered_by": triggered_by,
            "event_sync_rules": event_sync_to_run,
        }
        if selected_rules is not None:
            process_options["selected_rules"] = selected_rules
        # Preserve the long-standing internal call contract for ordinary API
        # runs and test/custom subclasses. Planning-only controls are supplied
        # only by the new prepare path that needs them.
        if plan_only:
            process_options["plan_only"] = True
        if skip_prerefresh:
            process_options["skip_prerefresh"] = True
        results = await self._process_streams(
            streams, rules, execution, dry_run, **process_options,
        )
        for key, value in self._stream_fetch_facts.items():
            results[key] = value

        # Prepend exclusion log entries and set streams_excluded count
        if execution_origin:
            results["execution_log"].insert(0, {
                "type": "scheduled_task_origin",
                **execution_origin,
            })
        results["execution_log"] = exclusion_log + results["execution_log"]
        results["streams_excluded"] = len(exclusion_log)

        # Finalize execution record
        completed_at = datetime.utcnow()
        execution.completed_at = completed_at
        execution.duration_seconds = (completed_at - started_at).total_seconds()
        # bd-h2xnl: a capped run is a distinct terminal status so the execution
        # record (and the UI/alerts that read it) surface "capped at N of M"
        # rather than masquerading as a clean completion. error_message carries
        # the would-have-been M so the operator sees the full picture.
        # y3m6o.1 (0152): a run in which any executed action FAILED must not
        # finalize as green ``completed``. ``completed_with_errors`` is a
        # distinct terminal outcome — deliberately NOT a blanket ``failed``,
        # because other channels/actions in the same run may have succeeded.
        # ``capped`` takes precedence (it is already a non-green terminal state
        # and carries its own operator guidance).
        failed_actions = results.get("failed_actions", [])
        selected_outcomes = (
            self._selected_rule_outcomes(selected_rules, results)
            if selected_rules else None
        )
        selected_capped = any(
            outcome["status"] == "capped"
            for outcome in selected_outcomes or []
        )
        selected_has_errors = any(
            outcome["status"] in {
                "completed_with_errors", "failed", "interrupted",
            }
            or (
                outcome["status"] == "skipped"
                and outcome.get("error_count", 0) > 0
            )
            for outcome in selected_outcomes or []
        )
        if results.get("capped") or selected_capped:
            execution.status = "capped"
            would = results.get("channels_created", 0) + results.get("cap_would_create", 0)
            execution.error_message = (
                f"Created-channel cap reached: created "
                f"{results.get('channels_created', 0)} of ~{would} matched; "
                f"{results.get('cap_would_create', 0)} stream(s) not processed. "
                f"Auto-creation is idempotent — run it again to continue from "
                f"where it stopped (the already-created channels persist), or "
                f"raise the cap in Settings > Auto Creation."
            )
            # y3m6o.1 review (Finding 2): capped is the terminal STATUS (it
            # carries its own operator guidance and takes precedence over
            # completed_with_errors), but a compound capped+failed run must NOT
            # lose the failed-action detail — persist BOTH conditions in the row
            # so the operator sees the failures alongside the cap info. The
            # top-level result still reports success=False + failed_action_count
            # (below), so a capped run with failures is never read as green.
            if failed_actions:
                execution.error_message += (
                    "\n\n" + self._summarize_failed_actions(failed_actions)
                )
        elif failed_actions or selected_has_errors:
            execution.status = "completed_with_errors"
            if failed_actions:
                execution.error_message = self._summarize_failed_actions(
                    failed_actions
                )
        else:
            execution.status = "completed"
        execution.streams_evaluated = results["streams_evaluated"]
        execution.streams_matched = results["streams_matched"]
        execution.channels_created = results["channels_created"]
        execution.channels_updated = results["channels_updated"]
        execution.groups_created = results["groups_created"]
        execution.streams_merged = results["streams_merged"]
        # bd-0emgo.4: persist distinct-channels-merged so the polled execution
        # record (what the MCP/API surface read) reports it. Without a column it
        # was computed in-memory but dropped on save, so a dry-run reported
        # streams_merged=26 but channels_touched=0.
        execution.channels_touched = results.get("channels_touched", 0)
        execution.streams_skipped = results["streams_skipped"]
        execution.streams_excluded = results.get("streams_excluded", 0)
        execution.set_created_entities(results["created_entities"])
        execution.set_modified_entities(results["modified_entities"])
        execution.set_execution_log(results["execution_log"])
        # Persist disabled-normalization-group warnings so the polled record and
        # the executions UI can surface them (enhancedchannelmanager-e8p1h).
        # ti939.2.1: event_sync run warnings (attach-cap overage, skipped
        # invalid configs) ride the same surface — popped from results so the
        # transient list is not duplicated on the API response (the persisted
        # record and the structured results["event_sync"] summaries carry it).
        run_warnings = list(normalization_warnings) + list(
            results.get("event_sync_warnings", [])
        )
        # y3m6o.1 review (Finding 3): if this run mutated channel-profile
        # membership non-reversibly (assign_channel_profile carries no reversible
        # previous_state — Finding 6), persist a structured warning so the
        # executions UI can DISCLOSE that rollback/undo will NOT restore that
        # membership. Persisted in the existing ``warnings`` JSON column (no
        # schema change); to_dict derives has_non_reversible_profile_changes from
        # it. The set is popped so it never rides the JSON-serialized result.
        non_reversible_ids = sorted(
            results.pop("non_reversible_channel_ids", set())
        )
        if non_reversible_ids:
            run_warnings.append({
                "type": "non_reversible_profile_changes",
                "count": len(non_reversible_ids),
                "channel_ids": non_reversible_ids,
                "message": (
                    f"This run changed channel-profile membership on "
                    f"{len(non_reversible_ids)} channel(s). Channel-profile "
                    f"membership has no reversible previous state, so Rollback "
                    f"and Undo will NOT restore it — they reverse only the "
                    f"stream/field changes this run made."
                ),
            })
        run_warnings.extend(non_reversible_radio_warnings(
            results.pop("non_reversible_radio_channel_ids", set())
        ))
        # GH #720 Part B (4b): channels whose profiles applied but the pipeline-
        # ownership marker write failed — precedence not established. A run-level
        # WARNING (the assignment succeeded, so the run stays completed, NOT
        # completed_with_errors) so the Execution Details UI shows it honestly.
        ownership_unestablished_ids = sorted(
            results.pop("profile_ownership_unestablished_channel_ids", set())
        )
        if ownership_unestablished_ids:
            run_warnings.append({
                "type": "profile_ownership_not_established",
                "count": len(ownership_unestablished_ids),
                "channel_ids": ownership_unestablished_ids,
                "message": (
                    f"Channel profiles were applied on "
                    f"{len(ownership_unestablished_ids)} channel(s), but the "
                    f"pipeline-ownership marker could not be written, so "
                    f"precedence is not established — a group Auto-Sync selection "
                    f"may move these channels until the next pipeline run "
                    f"re-stamps them."
                ),
            })
        # GH #1018: a dry run that predicts pending-merge deferrals says so on
        # the persisted record, in the live report's units and in PREDICTED
        # wording, so the executions UI and API callers can show it without
        # reading it as work that was done. Nothing was queued.
        if dry_run and results.get("pending_merges_added"):
            run_warnings.append({
                "type": "pending_merge_deferral_predicted",
                "predicted": True,
                "stream_count": results.get("pending_merge_stream_count", 0),
                "action_count": results.get("pending_merges_added", 0),
                "pending_merge_ids": list(results.get("pending_merge_ids") or []),
                "new_row_count": results.get("pending_merge_new_row_count", 0),
                "message": describe_pending_merge_deferral(
                    results, prefix="", predicted=True,
                ) + ". Nothing was queued; a live M3U-refresh run with the "
                    "same rules, streams, channels and queue would defer "
                    "these streams until the rows are resolved in Pending "
                    "Merges.",
            })
        execution.set_warnings(run_warnings)

        # enhancedchannelmanager-7wuhd: persist the structured event_sync
        # per-rule summaries + the pure-event_sync kind flag so the executions
        # UI renders an event_sync-aware summary (secondary streams evaluated /
        # attached / already-attached / ambiguous / unmatched / parse failures)
        # instead of the standard evaluated/matched/created counters, which are
        # structurally 0 for event_sync runs. The heavy ``review_candidates``
        # payloads are stripped — they are already enqueued to the review table
        # on live runs and the UI needs only the counters. A run is PURE
        # event_sync when event_sync rule(s) ran and NO standard rules were in
        # scope; a mixed run keeps ``is_event_sync`` False so the UI stacks both
        # summary blocks.
        event_sync_summaries = [
            {k: v for k, v in summary.items() if k != "review_candidates"}
            for summary in results.get("event_sync", [])
        ]
        execution.set_event_sync_summary(event_sync_summaries)
        execution.is_event_sync = bool(event_sync_to_run) and not bool(rules)
        if selected_outcomes is not None:
            execution.set_selected_rule_outcomes(selected_outcomes)
        results.pop("event_sync_warnings", None)

        if dry_run:
            execution.set_dry_run_results(results["dry_run_results"])

        if record_execution:
            await self._save_execution(execution)

        # Update rule stats. event_sync rules that ran get last_run_at /
        # match_count too (ti939.2.1) — _run_event_sync_rules recorded their
        # attach counts in results["rule_match_counts"].
        if not dry_run and not plan_only:
            await self._update_rule_stats(rules + event_sync_to_run, results)

        removed = results.get('channels_removed', 0)
        moved = results.get('channels_moved', 0)
        orphan_info = ""
        if removed:
            orphan_info = f", {removed} orphans removed"
        if moved:
            orphan_info += f", {moved} orphans moved"
        # GH #1015: a deferred stream is the one thing that makes "0 channels
        # created" a lie by omission — the run DID have work to do and the
        # queue stopped it. Name the count (and the rows) in the completion
        # line so a postmortem can tell the two cases apart without a DB
        # query.
        deferred_info = describe_pending_merge_deferral(
            results, prefix=", ", predicted=dry_run,
        )
        logger.info(
            "[AUTO-CREATE-ENGINE] Pipeline completed: %s/%s streams matched, "
            "%s channels created, %s updated%s%s",
            results['streams_matched'], results['streams_evaluated'],
            results['channels_created'], results['channels_updated'],
            orphan_info, deferred_info
        )

        selected_error_count = sum(
            outcome.get("error_count", 0)
            for outcome in selected_outcomes or []
        )
        return {
            # y3m6o.1 (0152): the top-level API result reflects action-level
            # failures — a run with any failed action is NOT a success, so
            # callers (MCP tools, tasks) and the executions UI cannot read it
            # as green. ``failed_action_count`` gives a cheap severity signal
            # without walking the (bounded) execution log.
            "success": not failed_actions and not selected_has_errors,
            "status": execution.status,
            "failed_action_count": max(len(failed_actions), selected_error_count),
            "execution_id": execution.id if record_execution else None,
            "mode": execution.mode,
            "duration_seconds": execution.duration_seconds,
            "normalization_warnings": normalization_warnings,
            **results
        }

    async def run_rule(
        self,
        rule_id: int,
        dry_run: bool = False,
        triggered_by: str = TRIGGERED_BY_UNSPECIFIED,
        execution_id: int | None = None,
    ) -> dict:
        """
        Run a specific rule.

        Args:
            rule_id: ID of the rule to run
            dry_run: If True, only simulate changes
            triggered_by: How the rule was triggered. Defaults to the DENIED
                sentinel ``TRIGGERED_BY_UNSPECIFIED`` — see
                :meth:`run_pipeline`.
            execution_id: Optional pre-created execution record id, threaded
                through to ``run_pipeline`` (see its docstring for the
                bd-enfsy 202+poll background-task pattern).

        Returns:
            Dict with execution summary
        """
        return await self.run_pipeline(
            dry_run=dry_run,
            triggered_by=triggered_by,
            rule_ids=[rule_id],
            execution_id=execution_id,
        )

    async def rollback_execution(
        self,
        execution_id: int,
        rolled_back_by: str = "manual",
        confirm: bool = False,
    ) -> dict:
        """Rollback changes from a specific execution; see
        :meth:`_rollback_execution_claimed` for what a rollback does.

        Only one rollback or snapshot restore of an execution runs at a time
        (bead hjtln.20). While one is in flight, another attempt on the same
        execution is refused before it reads or writes anything:
        ``success`` False, ``rollback_in_progress`` True and an ``error``
        (the routes answer HTTP 409). A revert of a different execution in
        flight refuses it too (bead hjtln.26): ``other_revert_in_progress``
        True, ``revert_execution_id`` naming the one in flight, HTTP 409.

        A run that has not finished (status ``running`` or ``pending``) is
        not reverted either (bead hjtln.22): ``success`` False,
        ``run_in_progress`` True, also HTTP 409, before any Dispatcharr call.

        Pipeline-wide (bead hjtln.26): while any pipeline run is in flight
        the rollback is refused with ``pipeline_run_in_progress`` True, and
        while a planned run's replay compensation is still writing, with
        ``compensation_in_progress`` True. Both HTTP 409, nothing read or
        written. While this rollback is in flight no run starts.
        """
        refusal = _claim_revert(execution_id)
        if refusal is not None:
            logger.warning(
                "[AUTO-CREATE-ENGINE] Refusing rollback of execution %s: %s",
                execution_id, refusal["error"],
            )
            return refusal
        # A failed connection check of an earlier run does not carry over
        # (bead hjtln.39).
        self._revert_connection_ok = None
        try:
            return await self._rollback_execution_claimed(
                execution_id, rolled_back_by=rolled_back_by, confirm=confirm,
            )
        finally:
            _REVERTS_IN_PROGRESS.discard(execution_id)

    async def _rollback_execution_claimed(
        self,
        execution_id: int,
        rolled_back_by: str = "manual",
        confirm: bool = False,
    ) -> dict:
        """
        Rollback changes from a specific execution (ADR-010 §D8, uc51o.5).
        The caller holds the execution's revert claim (bead hjtln.20).

        UNIFIED REVERT. This is the single revert entry point and chooses its
        behaviour from whether the execution has a pre-run snapshot:

        * **Snapshot present** — requires ``confirm=True`` (the same
          acknowledgement the ``/restore-snapshot`` endpoint demands); without
          it, the call is refused with ``requires_confirm=True`` and
          ``has_snapshot=True`` so the router can surface the overwrite
          warning (HTTP 409). Once confirmed, the revert mechanism is chosen
          by journal coverage (bead sfysz):

          - When the journal PROVES every mutation the run made was an
            event_sync stream attach (category=event_sync merge_stream
            entries with batch_id=execution id fully covering the run's
            modified entities — see :meth:`_event_sync_journal_covers_run`),
            the SURGICAL :meth:`_journal_driven_unmerge` runs instead:
            it removes ONLY the stream ids the run added from each master's
            CURRENT stream list, preserving Dispatcharr's own master-stream
            churn between run and rollback. Dispatcharr never resets stream
            lists, so a stale id written by a full-replace would NOT
            self-heal — the full restore is strictly worse whenever the
            surgical revert suffices. Returns the legacy
            ``entities_removed``/``entities_restored`` shape plus
            ``surgical_unmerge: True``.
          - Otherwise (standard-rule runs, mixed runs, legacy runs,
            missing/partial journal), delegates to :meth:`restore_snapshot`
            for the FULL whole-run revert (re-adds streams the run removed,
            removes streams it added, restores drifted metadata) — an
            OPTIMISTIC OVERWRITE (ADR-010 §D5) that can clobber edits made
            AFTER the run, which is exactly why the confirm gate above is
            required either way.

        * **No snapshot** — the legacy path: deletes run-created entities,
          prefers the surgical journal-driven un-merge, else writes back the
          stream lists recorded on ``modified``; then restores every other
          recorded field, channel number included, reporting later changes it
          overwrites and restored numbers another channel uses (beads
          hjtln.30, 96wbv and rmjpm). It does NOT require ``confirm`` (true backward compat for
          legacy / dry-run-then-claimed / capture-failure runs that have no
          snapshot to overwrite from).

        Args:
            execution_id: ID of the execution to rollback
            rolled_back_by: Who/what initiated the rollback
            confirm: Acknowledgement of the optimistic-overwrite warning. Only
                consulted when a snapshot is present; ignored on the legacy
                no-snapshot path.

        Returns:
            Dict with rollback results. The snapshot path returns the
            :meth:`restore_snapshot` shape (``removed_channels`` /
            ``restored_channels`` / ``failed_channels``); the legacy path
            returns the unchanged ``entities_removed`` / ``entities_restored``
            shape. When a revert step fails in a way a retry can fix (a
            Dispatcharr write, delete or lookup that raised), the run is NOT
            marked rolled back: the result has ``success`` False,
            ``retryable`` True and an ``error``, with the counts and every
            change not reverted still listed (bead hjtln.17).
        """
        session = get_session()
        try:
            execution = session.query(ChannelPipelineExecution).filter(
                ChannelPipelineExecution.id == execution_id
            ).first()

            if not execution:
                return {"success": False, "error": "Execution not found"}

            if execution.status in _UNFINISHED_RUN_STATUSES:
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Refusing rollback of execution %s: "
                    "the run is still %s", execution_id, execution.status,
                )
                return _run_still_running_result(execution_id)

            if execution.status == "rolled_back":
                return {"success": False, "error": "Execution already rolled back"}

            if execution.mode == "dry_run":
                return {"success": False, "error": "Cannot rollback a dry-run execution"}

            if any("cleanup" in summary for summary in execution.get_event_sync_summary()):
                from services.event_sync_cleanup import rollback_batch
                modified = execution.get_modified_entities()
                if execution.get_created_entities() or any(
                    entity.get("type") != "channel" or set((entity.get("previous") or {}).keys()) != {"streams"}
                    for entity in modified
                ):
                    return {"success": False, "error": "Cleanup rollback cannot safely restore mixed non-stream mutations"}
                expected = len(modified)
                rebuilt = not modified
                if rebuilt:
                    # Bead zj4jf: auto_creation_blob_days nulled the saved
                    # changes; the run record stands in for them, or says
                    # what it cannot prove.
                    expected, missing = self._cleanup_changes_from_record(execution)
                    if missing:
                        return self._cleanup_not_rebuilt(execution_id, missing)
                # End the reader transaction before private intent writes or HTTP.
                session.close()
                result = await rollback_batch(
                    self.client, str(execution_id), expected_count=expected,
                    resolve_uncertain=True,
                )
                if rebuilt and result.get("error") == "cleanup_history_incomplete_or_expired":
                    return self._cleanup_not_rebuilt(
                        execution_id,
                        f"the run summary records {expected} Event Sync change(s), "
                        f"but the journal holds {result.get('journal_count', 0)} the "
                        f"rollback can undo; journal_days retention, or a cleared "
                        f"journal, removed the rest",
                    )
                if result["success"]:
                    execution = session.get(ChannelPipelineExecution, execution_id)
                    execution.status = "rolled_back"
                    execution.rolled_back_at = datetime.utcnow()
                    execution.rolled_back_by = rolled_back_by
                    execution.clear_rollback_incomplete()
                    session.commit()
                elif result.get("streams_not_restored"):
                    return self._record_cleanup_rollback_left(
                        session, execution_id, result,
                    )
                return {**result, "execution_id": execution_id}

            # --- uc51o.5: unify on the snapshot when one exists ---------------
            # If this execution has a pre-run snapshot, the FULL restore is the
            # right revert (the legacy path cannot re-add streams the run
            # removed — ADR-010 Context). Because restore is an optimistic
            # overwrite that can clobber post-run edits (§D5), it requires the
            # SAME confirm acknowledgement as /restore-snapshot. Refuse without
            # it rather than silently widening the blast radius; the no-snapshot
            # path below is untouched and keeps its no-confirm semantics.
            has_snapshot = session.query(ChannelPipelineSnapshot.id).filter(
                ChannelPipelineSnapshot.execution_id == execution_id
            ).first() is not None

            if has_snapshot:
                if not confirm:
                    logger.info(
                        "[AUTO-CREATE-ENGINE] Rollback of execution %s has a "
                        "snapshot; refusing without confirm (would overwrite "
                        "post-run edits)",
                        execution_id,
                    )
                    return {
                        "success": False,
                        "has_snapshot": True,
                        "requires_confirm": True,
                        "error": (
                            f"Execution {execution_id} has a pre-run snapshot, "
                            f"so rollback performs a FULL restore that "
                            f"overwrites the current stream assignments of "
                            f"every snapshot channel with the pre-run state — "
                            f"any changes made after the run will be lost. "
                            f"Re-send with confirm=true (or use "
                            f"/restore-snapshot) to acknowledge."
                        ),
                    }
                # Confirmed. Prefer the SURGICAL journal-driven unmerge when
                # the journal fully covers the run's attaches (bead sfysz):
                # it removes ONLY the run-added stream ids and preserves
                # Dispatcharr's own master-stream churn between run and
                # rollback, which the snapshot full-replace would clobber
                # with stale ids Dispatcharr never self-heals.
                if self._event_sync_journal_covers_run(execution):
                    streams_not_restored: list[dict] = []
                    handled, touched = await self._journal_driven_unmerge(
                        execution_id, report=streams_not_restored,
                    )
                    if handled:
                        incomplete = self._rollback_incomplete(streams_not_restored)
                        if not incomplete:
                            execution.status = "rolled_back"
                            execution.rolled_back_at = datetime.utcnow()
                            execution.rolled_back_by = rolled_back_by
                        # Bead hjtln.19: keep (or clear) the record of what
                        # a retry still has to revert.
                        self._record_rollback_outcome(
                            execution, incomplete,
                            streams_not_restored=streams_not_restored,
                        )
                        session.commit()
                        logger.info(
                            "[AUTO-CREATE-ENGINE] Rollback of execution %s "
                            "%s via surgical journal-driven unmerge "
                            "(%s channel(s) touched; snapshot restore "
                            "skipped)",
                            execution_id,
                            "left incomplete" if incomplete else "completed",
                            touched,
                        )
                        result = {
                            "success": not incomplete,
                            "execution_id": execution_id,
                            "rule_name": (execution.rule_name
                                          or f"Execution {execution_id}"),
                            "entities_removed": 0,
                            "entities_restored": touched,
                            "surgical_unmerge": True,
                            "streams_not_restored": streams_not_restored,
                            "entities_not_reverted": [],
                        }
                        if incomplete:
                            result.update(self._incomplete_rollback_fields(execution_id))
                        return result
                    # Coverage said yes but the entries vanished between the
                    # check and the unmerge read — fall through to the full
                    # restore rather than declaring a rollback that did
                    # nothing.
                    logger.warning(
                        "[AUTO-CREATE-ENGINE] Surgical unmerge of execution "
                        "%s found no journal entries after a positive "
                        "coverage check — falling back to snapshot restore",
                        execution_id,
                    )
                # Delegate to the full snapshot-restore. Close this session
                # first — restore_snapshot opens its own.
                logger.info(
                    "[AUTO-CREATE-ENGINE] Rollback of execution %s delegating "
                    "to snapshot-restore (snapshot present, confirmed)",
                    execution_id,
                )
                session.close()
                # The claim this rollback holds covers the restore.
                return await self._restore_snapshot_claimed(
                    execution_id, restored_by=rolled_back_by
                )

            logger.info("[AUTO-CREATE-ENGINE] Rolling back execution %s", execution_id)

            created = execution.get_created_entities()
            modified = execution.get_modified_entities()

            # Refuse (rather than silently no-op) when there is nothing to undo.
            # An execution with ZERO created AND ZERO modified entities has no
            # recorded restore data — either it predates entity tracking (a
            # legacy run) or it genuinely changed nothing. Marking such a run
            # "rolled_back" with entities_removed=0/entities_restored=0 LOOKS
            # like a clean rollback but guarantees nothing. Leave status
            # untouched and tell the caller why. Runs that created OR modified
            # anything fall through and roll back normally (only the both-empty
            # case refuses); the already-rolled-back and dry-run guards above
            # still take precedence.
            if not created and not modified:
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Refusing rollback of execution %s: "
                    "no recorded created or modified entities",
                    execution_id,
                )
                return {
                    "success": False,
                    "error": (
                        f"No recorded created or modified entities for execution "
                        f"{execution_id}; cannot guarantee a rollback (the run "
                        f"predates entity tracking or made no changes). Refusing "
                        f"to mark it rolled_back."
                    ),
                }

            # Read the run's stream journal ONCE, before any write (bead
            # hjtln.9 review F2). The journal is the only record of the streams
            # a planned run removed. If it cannot be read in full, refuse:
            # nothing has been written, the run stays re-runnable, and no
            # removal is silently left out of a "rolled_back" run.
            # Trade-off: refuse rather than roll back and
            # report the removals as unknown.
            journal_changes = self._journal_stream_changes(execution_id)
            if journal_changes is None:
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Refusing rollback of execution %s: "
                    "its stream journal could not be read in full",
                    execution_id,
                )
                return {
                    "success": False,
                    "error": (
                        f"The stream journal for execution {execution_id} could "
                        f"not be read in full, so the streams the run removed "
                        f"are unknown. Nothing was changed; retry the rollback."
                    ),
                }

            # A retry of an incomplete rollback whose journal is gone (bead
            # hjtln.19, review F5). The journal is the only record of the
            # streams a merged run added; once the cleanup task has deleted
            # it, the retry would fall back to the recorded stream lists,
            # report nothing left and clear the record of what was. Refuse
            # before any write and keep the record.
            if not journal_changes["channels"] and self._stored_stream_leftovers_retryable(execution):
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Refusing retry of execution %s: the "
                    "journal its incomplete rollback needs has been deleted",
                    execution_id,
                )
                return {
                    "success": False,
                    "execution_id": execution_id,
                    "journal_purged": True,
                    "rollback_incomplete": True,
                    "error": (
                        f"The journal entries execution {execution_id} needs to "
                        f"retry its incomplete rollback have been deleted by the "
                        f"cleanup task, so the streams it lists as not reverted "
                        f"cannot be reverted automatically. Nothing was changed; "
                        f"revert those streams by hand."
                    ),
                }

            # Rollback created entities (in reverse order). Every revert that
            # did not land is listed, and holds the run open for a retry
            # (bead hjtln.17).
            entities_not_reverted: list[dict] = []
            entities_removed = 0
            # Channels this rollback actually deleted (or found gone): only
            # these drop out of the collision check (review L2a, round 1).
            removed_channel_ids: set = set()
            for entity in reversed(created):
                failure = await self._rollback_created_entity(entity)
                if failure is None:
                    entities_removed += 1
                    if entity.get("type") == "channel":
                        removed_channel_ids.add(entity.get("id"))
                else:
                    entities_not_reverted.append(self._entity_not_reverted(entity, failure))

            # jnzst Q4: prefer the SURGICAL journal-driven un-merge for stream
            # merges — it removes ONLY the stream IDs this run added and
            # preserves streams a concurrent edit added afterward. It is
            # attempted first; if the run has merge_stream journal entries it
            # handles all the stream-list changes and the snapshot restore below
            # is SKIPPED (running it too would clobber the concurrent edits the
            # surgical pass just preserved); only the records' channel numbers
            # are restored after it (bead hjtln.8). When the journal has no
            # merge entries for the batch (legacy runs), handled is False and
            # we fall back to the snapshot restore.
            # Streams the run removed that could not be put back (bead hjtln.9).
            # Channels this rollback just deleted (review S3): their numbers
            # are neither checked nor reported, and their stream lists are not
            # touched (hjtln.9 review F6).
            deleted_channel_ids = {
                entity.get("id") for entity in created
                if entity.get("type") == "channel"
            }
            streams_not_restored: list[dict] = []
            handled, _surgical_touched = await self._journal_driven_unmerge(
                execution_id, report=streams_not_restored,
                changes=journal_changes, skip_channel_ids=deleted_channel_ids,
            )

            # entities_restored counts only restore writes that landed
            # (review W2 and S2).
            # Channel reads, shared by the stream-list and field restores so
            # each channel is read once (review M1, round 1).
            channel_reads: dict = {}
            if handled:
                # The unmerge above put the stream lists back. It removes only
                # the streams the run added, so nothing added later is lost
                # and no stream-list change is reported.
                restored_count = _surgical_touched
                stream_list_changes: list[dict] = []
            else:
                # A run that merged nothing: the stream lists recorded on its
                # records go back as they always have (bead rmjpm), and the
                # streams that undoes are reported (review M1, round 1).
                restored_count, stream_list_changes = await self._restore_stream_records(
                    modified, deleted_channel_ids, entities_not_reverted,
                    cache=channel_reads,
                )
            # Either way, the channel number (bead hjtln.8), logo, tvg_id, EPG
            # and stream profile values the run wrote go back to their pre-run
            # values, even over a later change, which is reported (beads
            # hjtln.30, 96wbv and rmjpm; policy decision of 2026-12-05: a rollback
            # rolls back). Each write sends only those fields, never a stream
            # list, which on the merged path would clobber the streams the
            # unmerge preserved.
            restored_numbers: dict = {}
            (
                fields_restored, skipped_field_restores,
                overwritten_field_changes, numbers_marked,
            ) = await self._restore_record_fields(
                modified, deleted_channel_ids, entities_not_reverted,
                restored_values=restored_numbers, cache=channel_reads,
            )
            restored_count += fields_restored
            # Bead 96wbv: a restored number another channel now uses. A
            # created channel whose delete failed still holds its number.
            number_collisions_checked, number_collisions = (
                await self._number_collisions(restored_numbers, removed_channel_ids)
            )
            if not handled:
                # A stream removal is recorded on the stream, with no channel
                # to write, so the restores above cannot put it back; the
                # journal's remove_stream rows can (bead hjtln.9).
                restored_count += await self._journal_driven_readd(
                    execution_id, report=streams_not_restored,
                    changes=journal_changes, skip_channel_ids=deleted_channel_ids,
                )
            # Kept in the response for older callers. Since beads 96wbv and
            # rmjpm no channel number is left as found, so it is always empty.
            skipped_number_restores: list[dict] = []

            # Mark the run rolled back only when every revert landed. A write
            # that failed leaves the run as it was, so the rollback can be
            # retried; each step above is safe to repeat (bead hjtln.17).
            # Trade-off: keep the run's status rather than add
            # a partially-rolled-back status, as restore_snapshot already does.
            incomplete = self._rollback_incomplete(
                streams_not_restored, entities_not_reverted,
            )
            if numbers_marked:
                # Save the number_restored and restored_fields marks so a
                # retry resumes the chain.
                execution.set_modified_entities(modified)
            if not incomplete:
                execution.status = "rolled_back"
                execution.rolled_back_at = datetime.utcnow()
                execution.rolled_back_by = rolled_back_by
            # Bead hjtln.19: record what a retry still has to revert, so it
            # outlives the response; a finished rollback clears the record.
            self._record_rollback_outcome(
                execution, incomplete,
                streams_not_restored=streams_not_restored,
                entities_not_reverted=entities_not_reverted,
            )
            session.commit()

            logger.info(
                "[AUTO-CREATE-ENGINE] Rollback %s: %s created entities removed, "
                "%s entities restored, %s entities and %s streams not reverted",
                "left incomplete" if incomplete else "complete",
                entities_removed, restored_count, len(entities_not_reverted),
                len(streams_not_restored),
            )

            result = {
                "success": not incomplete,
                "execution_id": execution_id,
                "rule_name": execution.rule_name or f"Execution {execution_id}",
                "entities_removed": entities_removed,
                "entities_restored": restored_count,
                "skipped_number_restores": skipped_number_restores,
                "skipped_field_restores": skipped_field_restores,
                "overwritten_field_changes": overwritten_field_changes,
                "stream_list_changes": stream_list_changes,
                "number_collisions": number_collisions,
                "number_collisions_checked": number_collisions_checked,
                "streams_not_restored": streams_not_restored,
                "entities_not_reverted": entities_not_reverted,
            }
            if incomplete:
                result.update(self._incomplete_rollback_fields(execution_id))
            return result

        except Exception as e:
            session.rollback()
            # The router returns this error as a 400 detail.
            return {"success": False, "error": _engine_error(e, "Rollback failed")}
        finally:
            session.close()

    async def preview_rollback(self, execution_id: int) -> dict:
        """What a rollback of the execution would do to channel fields, without
        doing it (beads hjtln.30 and 96wbv). Writes nothing, takes no claim.

        A no-snapshot rollback restores the channel number, logo, tvg_id, EPG
        and stream profile values the run wrote, whether or not it merged
        streams (bead rmjpm), so such a run is checked
        (``field_restores_checked`` True). The preview
        reads each channel concerned once and lists, with the rollback's own
        logic:

        * ``overwritten_field_changes``: fields whose current value is not the
          one the run left, which the rollback would replace with the
          pre-run value (``replacedValue`` is the current value,
          ``restoredValue`` the pre-run one); a channel number is the field
          ``channel_number``;
        * ``skipped_field_restores``: fields the rollback cannot restore
          (``channel_deleted``, ``no_previous_value``);
        * ``number_collisions``: restored channel numbers another channel
          would then share (bead 96wbv). Dispatcharr allows that, so the
          rollback restores them anyway. ``number_collisions_checked`` is
          False when the channel list could not be read.

        Anything else (snapshot runs, runs the rollback would refuse) returns
        empty lists and ``field_restores_checked`` False. The state can change before the
        rollback runs, so the rollback result lists all three again.
        """
        result = {
            "success": True,
            "execution_id": execution_id,
            "field_restores_checked": False,
            "overwritten_field_changes": [],
            "skipped_field_restores": [],
            "stream_list_changes": [],
            "number_collisions": [],
            "number_collisions_checked": False,
        }
        # The preview reads channels too; a failed connection check of an
        # earlier run does not carry over (bead hjtln.39).
        self._revert_connection_ok = None
        session = get_session()
        try:
            execution = session.query(ChannelPipelineExecution).filter(
                ChannelPipelineExecution.id == execution_id
            ).first()
            if not execution:
                return {"success": False, "error": "Execution not found"}
            if (
                execution.status in _UNFINISHED_RUN_STATUSES
                or execution.status == "rolled_back"
                or execution.mode == "dry_run"
                or any("cleanup" in summary for summary in execution.get_event_sync_summary())
            ):
                return result
            has_snapshot = session.query(ChannelPipelineSnapshot.id).filter(
                ChannelPipelineSnapshot.execution_id == execution_id
            ).first() is not None
            if has_snapshot:
                return result
            created = execution.get_created_entities()
            modified = copy.deepcopy(execution.get_modified_entities())
        finally:
            session.close()

        # The rollback refuses a run with nothing recorded, and one whose
        # journal cannot be read in full; there is nothing to preview then.
        if not created and not modified:
            return result
        changes = self._journal_stream_changes(execution_id)
        if changes is None:
            return result
        deleted_channel_ids = {
            entity.get("id") for entity in created if entity.get("type") == "channel"
        }
        channel_reads: dict = {}
        stream_list_changes: list[dict] = []
        if not changes["has_merge_rows"]:
            # A run that merged nothing writes its recorded stream lists back
            # whole (review M1, round 1).
            _, stream_list_changes = await self._restore_stream_records(
                modified, deleted_channel_ids, [], cache=channel_reads, apply=False,
            )
        restored_numbers: dict = {}
        _, skipped, overwritten, _ = await self._restore_record_fields(
            modified, deleted_channel_ids, [], apply=False,
            restored_values=restored_numbers, cache=channel_reads,
        )
        collisions_checked, collisions = await self._number_collisions(
            restored_numbers, deleted_channel_ids,
        )
        result.update({
            "field_restores_checked": True,
            "overwritten_field_changes": overwritten,
            "skipped_field_restores": skipped,
            "stream_list_changes": stream_list_changes,
            "number_collisions": collisions,
            "number_collisions_checked": collisions_checked,
        })
        return result

    async def _dispatcharr_channels_readable(self) -> bool:
        """True when a one-row read of Dispatcharr's channel list returns a
        channel-list page: an object with a ``results`` list (bead hjtln.39).

        A rollback or restore asks this before each 404 it would otherwise
        read as a deleted channel or group (beads hjtln.36 and hjtln.39; see
        :meth:`_revert_connection_confirmed`). A misconfigured
        URL or a failing login 404s every request, which must not be read as
        everything having been deleted. A read that raises, or that answers
        200 with anything other than a channel-list page (a proxy's or another
        service's JSON at a wrong URL), does not confirm the connection.
        """
        try:
            page = await self.client.get_channels(page=1, page_size=1)
        except Exception as exc:  # noqa: BLE001 - any failure means "not confirmed"
            logger.warning(
                "[AUTO-CREATE-ENGINE] Could not read the Dispatcharr channel "
                "list to confirm a missing entity; treating 404s in this "
                "rollback as failures: %s",
                redact_exception(exc),
            )
            return False
        if not isinstance(page, dict) or not isinstance(page.get("results"), list):
            logger.warning(
                "[AUTO-CREATE-ENGINE] The Dispatcharr channel list read did not "
                "return a channel list; treating 404s in this rollback as "
                "failures",
            )
            return False
        return True

    async def _revert_connection_confirmed(self) -> bool:
        """Whether this rollback or restore may trust a 404 (bead hjtln.39).

        Asks :meth:`_dispatcharr_channels_readable` each time a 404 is about
        to be trusted: a connection can break partway through a revert (a
        proxy that starts answering 404 for every path once its upstream
        route disappears), so a check that passed earlier says nothing about
        a later 404. A failed check is kept until the next rollback, restore
        or preview starts, since treating a 404 as a failure is the safe
        side; each of them clears it on entry.
        """
        if self._revert_connection_ok is False:
            return False
        if not await self._dispatcharr_channels_readable():
            self._revert_connection_ok = False
            return False
        return True

    async def _is_entity_gone(self, exc: BaseException, entity_type, entity_id) -> bool:
        """True when ``exc`` shows the entity no longer exists: a 404 on its
        own resource URL (:func:`_is_entity_not_found`) while the connection
        check passes (bead hjtln.39). Every rollback path asks this before it
        counts a 404 as "already gone" or "deleted"."""
        return (
            _is_entity_not_found(exc, entity_type, entity_id)
            and await self._revert_connection_confirmed()
        )

    #: The snapshot payload keys that name another Dispatcharr object, with
    #: the reason a vanished one is reported under (bead hjtln.38).
    _SNAPSHOT_REFERENCE_REASONS = {
        "streams": "stream_deleted",
        "channel_group_id": "group_deleted",
        "epg_data_id": "epg_deleted",
    }

    #: What the restore writes in place of each kind of vanished reference,
    #: reported as the entry's ``result`` (bead hjtln.38): the stream leaves
    #: the list (``removed``); the group is left out of the write, so the
    #: channel keeps its current one, because Dispatcharr refuses a null
    #: group (``kept_current``); the EPG entry is written as null, the state
    #: the channel would have had without the run (``set_to_none``).
    _SNAPSHOT_REFERENCE_RESULTS = {
        "streams": "removed",
        "channel_group_id": "kept_current",
        "epg_data_id": "set_to_none",
    }

    async def _write_snapshot_channel(self, channel_id, channel_name, payload: dict) -> list[dict]:
        """Write one snapshot channel; the references it had to leave out.

        Dispatcharr refuses a whole channel PATCH with 400 when a stream,
        group or EPG entry it names no longer exists (bead hjtln.38). On a
        400, :meth:`_vanished_snapshot_references` reads them back; when a
        read confirms some are gone, the write is sent once more without
        them, and they are returned as ``dropped_references`` entries. Raises
        the 400 when nothing is confirmed gone (it is about something else,
        or a read could not tell), and the retry's error when the second
        write fails, so the channel stays a failure either way.
        """
        try:
            await self.client.update_channel(channel_id, payload)
            return []
        except Exception as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) != 400:
                raise
            reduced, dropped = await self._vanished_snapshot_references(
                channel_id, channel_name, payload,
            )
            if not dropped:
                raise
        logger.warning(
            "[AUTO-CREATE-ENGINE] Restoring channel %s without %d reference(s) "
            "Dispatcharr no longer has: %s",
            channel_id, len(dropped),
            ", ".join(f"{d['field']} {d['referenceId']}" for d in dropped),
        )
        await self.client.update_channel(channel_id, reduced)
        return dropped

    async def _vanished_snapshot_references(
        self, channel_id, channel_name, payload: dict,
    ) -> tuple[dict, list[dict]]:
        """``(payload without vanished references, dropped entries)``.

        A reference counts as vanished only when the connection check passes
        (:meth:`_revert_connection_confirmed`) and a read positively shows it
        is absent (bead hjtln.38):

        * a stream: ``get_streams_by_ids`` returns a list of stream objects,
          each with an id, and the stream is not among them;
        * the channel group: ``get_channel_groups`` returns a list of group
          objects, each with an id, and the group is not among them;
        * the EPG entry: ``get_epg_data_by_id`` answers 404 on the entry's
          own URL (``/api/epg/epgdata/{id}/``).

        A read that raises, answers in any other shape, or 404s elsewhere
        confirms nothing, so that reference stays in the payload. A vanished
        stream is taken out of ``streams``; a vanished group is left out of
        the payload, so the channel keeps its current one (Dispatcharr
        refuses a null group); a vanished EPG entry is written as null. Each
        entry is ``{"id", "name", "field", "referenceId", "reason",
        "result"}``, ``result`` from :data:`_SNAPSHOT_REFERENCE_RESULTS`.
        """
        reduced = dict(payload)
        dropped: list[dict] = []

        def drop(field, reference_id):
            dropped.append({
                "id": channel_id, "name": channel_name, "field": field,
                "referenceId": reference_id,
                "reason": self._SNAPSHOT_REFERENCE_REASONS[field],
                "result": self._SNAPSHOT_REFERENCE_RESULTS[field],
            })

        stream_ids = list(payload.get("streams") or [])
        if stream_ids:
            existing = await self._read_reference_ids(
                lambda: self.client.get_streams_by_ids(stream_ids), channel_id, "streams",
            )
            if existing is not None:
                vanished = [sid for sid in stream_ids if str(sid) not in existing]
                for sid in vanished:
                    drop("streams", sid)
                if vanished:
                    reduced["streams"] = [sid for sid in stream_ids if sid not in vanished]

        group_id = payload.get("channel_group_id")
        if group_id is not None:
            existing = await self._read_reference_ids(
                self.client.get_channel_groups, channel_id, "channel_group_id",
            )
            if existing is not None and str(group_id) not in existing:
                drop("channel_group_id", group_id)
                reduced.pop("channel_group_id")

        epg_id = payload.get("epg_data_id")
        if epg_id is not None:
            try:
                await self.client.get_epg_data_by_id(epg_id)
            except Exception as exc:  # noqa: BLE001 - only an own-URL 404 confirms
                if _is_entity_not_found(exc, "epg_data", epg_id):
                    drop("epg_data_id", epg_id)
                    # The entry is gone: the channel ends up with none.
                    reduced["epg_data_id"] = None
                else:
                    logger.warning(
                        "[AUTO-CREATE-ENGINE] Could not read EPG entry %s of "
                        "channel %s to check it still exists: %s",
                        epg_id, channel_id, redact_exception(exc),
                    )
        # Checked after the reads, right before their answer is trusted
        # (bead hjtln.39): a connection that broke meanwhile drops nothing.
        if dropped and not await self._revert_connection_confirmed():
            return payload, []
        return reduced, dropped

    @staticmethod
    async def _read_reference_ids(read, channel_id, field) -> Optional[set]:
        """The ids a list read (``read()``) returned, as strings so an id
        held as ``"5"`` matches ``5``, or None when it does not confirm
        anything: it raised, or it was not a list of objects each with an id
        (bead hjtln.38)."""
        try:
            rows = await read()
        except Exception as exc:  # noqa: BLE001 - a failed read confirms nothing
            logger.warning(
                "[AUTO-CREATE-ENGINE] Could not read %s of channel %s to check "
                "they still exist: %s", field, channel_id, redact_exception(exc),
            )
            return None
        if not isinstance(rows, list) or not all(
            isinstance(row, dict) and row.get("id") is not None for row in rows
        ):
            logger.warning(
                "[AUTO-CREATE-ENGINE] The %s read for channel %s did not return "
                "a list of objects; keeping every reference", field, channel_id,
            )
            return None
        return {str(row["id"]) for row in rows}

    async def restore_snapshot(self, execution_id: int, restored_by: str = "manual") -> dict:
        """Whole-run revert from the pre-run snapshot; see
        :meth:`_restore_snapshot_claimed` for what a restore does.

        Shares the per-execution claim with :meth:`rollback_execution` (bead
        hjtln.20): while a rollback or restore of the execution is in flight,
        this is refused with ``rollback_in_progress`` True before it reads or
        writes anything. A run that has not finished is refused with
        ``run_in_progress`` True (bead hjtln.22). It shares the pipeline-wide
        run mutex too (bead hjtln.26; see :meth:`rollback_execution`).
        """
        refusal = _claim_revert(execution_id)
        if refusal is not None:
            logger.warning(
                "[AUTO-CREATE-ENGINE] Refusing snapshot restore of execution %s: %s",
                execution_id, refusal["error"],
            )
            return refusal
        # A failed connection check of an earlier run does not carry over
        # (bead hjtln.39).
        self._revert_connection_ok = None
        try:
            return await self._restore_snapshot_claimed(execution_id, restored_by=restored_by)
        finally:
            _REVERTS_IN_PROGRESS.discard(execution_id)

    async def _restore_snapshot_claimed(self, execution_id: int, restored_by: str = "manual") -> dict:
        """Whole-run revert via the pre-run ChannelPipelineSnapshot (ADR-010 §D8).
        The caller holds the execution's revert claim (bead hjtln.20).

        SAFETY-CRITICAL: this mutates live Dispatcharr channels. It performs an
        OPTIMISTIC OVERWRITE (ADR-010 §D5) — it unconditionally writes the
        snapshot's stream-set + key metadata back to each channel, clobbering
        ANY changes made (manual edits, Dispatcharr drift) AFTER the run but
        BEFORE this revert. The caller MUST surface the §D5 pre-revert warning;
        the endpoint requires an explicit ``confirm=true`` so a raw API call
        cannot skip the acknowledgement.

        Algorithm (ADR-010 §D8):
          1. Load the snapshot for ``execution_id`` (404-equivalent — returns
             ``{"success": False, "error": ...}`` with a ``no_snapshot`` flag so
             the router can map to 404 and tell the caller to use /rollback).
             Refuse a dry-run execution or one already in a terminal revert
             state, mirroring the rollback guards.
          2. Delete run-CREATED channels/groups first (via the existing
             ``_rollback_created_entity`` path) so channels that did not exist
             at snapshot time do not survive as orphans.
          3. For each snapshot channel, full-REPLACE its stream set
             (``update_channel(streams=[ids])`` — the §D1 IDs-only primitive)
             and restore key metadata (name, channel_group_id, epg_data_id,
             tvg_id) in one PATCH. Channels flagged ``event_sync_master`` at
             capture time get a STREAMS-ONLY payload instead (bead
             ti939.2.3): Dispatcharr owns their metadata, and the attach run
             only ever changed their stream list.
          4. Idempotent: re-running re-issues the same PATCHes / deletes →
             same end state. A retry after a partial failure finds the
             created channels an earlier attempt deleted already gone (a
             delete 404 on the entity's own URL counts as done in
             ``_rollback_created_entity`` once the connection check passes,
             bead hjtln.39) and re-writes the same stream-sets.
          5. Partial failures are COLLECTED and SURFACED, never silent and
             never fatal mid-run: a metadata/stream write that fails is
             recorded in ``failed_channels`` and the loop CONTINUES. The result
             reports ``restored_channels`` / ``removed_channels`` counts plus
             the per-item ``failed_channels`` list. ``success`` is True only
             when nothing failed; a run that failed on some items returns
             ``success=False`` (success-with-warnings) carrying the failures —
             NEVER a blanket success that hides them, and the run stays open
             for a retry.
          6. A snapshot channel Dispatcharr reports as not found (a 404 on its
             own resource, deleted since the run; the ``channel_deleted`` rule
             of :func:`_permanent_rollback_failure`) has nothing left to
             restore, once a one-row channel-list read made for that 404
             shows the connection works (a wrong URL prefix 404s every
             channel; once the read fails, every later 404 in this restore
             is a failure).
             It is listed in ``skipped_channels`` (``reason``
             ``channel_deleted``, ``statusCode`` 404) and does not count as a
             failure, so it neither holds the run open nor keeps it flagged
             ``rollback_incomplete`` (bead hjtln.36). A timeout, a conflict,
             a rate limit, a 5xx, a network error or a refused write is still
             a failure.
          7. A channel write Dispatcharr refuses with 400 is checked for
             references that no longer exist (a stream, the channel group or
             the EPG entry; bead hjtln.38): once the connection check passes
             and a read confirms one is gone, the write is sent again without
             it (a vanished EPG entry is written as null; a vanished group is
             left out, keeping the current one) and the reference is listed
             in ``dropped_references`` with its ``result``. A
             reference no read could confirm is kept, and a 400 with nothing
             confirmed gone, or a second write that fails, is still a
             failure (:meth:`_write_snapshot_channel`).
          8. A channel or group the run created whose delete Dispatcharr
             refused for good (a permanent 4xx, classified as on the
             no-snapshot rollback: ``rejected`` is not in
             :attr:`_RETRYABLE_ENTITY_REASONS`) is left in place: no retry
             can change that, so it is listed in ``entities_not_reverted`` in
             the rollback's shape (``reason`` ``rejected``, ``statusCode``,
             and ``refusal`` ``m3u_account_linked`` for a group an M3U
             account links) and does not hold the run open (beads ew4p6 and
             9bnrd). A 404 on its own URL, with the connection confirmed, is
             already gone and counts as removed. Any other failed delete (a
             5xx, 401, 403, 408, 409, 425, 429 or network error) is a
             ``failed_channels`` entry.

        Args:
            execution_id: ID of the execution whose pre-run state to restore.
            restored_by: Who/what initiated the restore (recorded on the row).

        Returns:
            On no-snapshot / guard failure: ``{"success": False, "error": ...,
            "no_snapshot": bool}``. On a restore attempt: ``{"success": bool,
            "execution_id", "rule_name", "removed_channels", "restored_channels",
            "skipped_channels": [{"id", "name", "reason", "statusCode"}],
            "dropped_references": [{"id", "name", "field", "referenceId",
            "reason", "result"}], "failed_channels": [{"id", "name",
            "error"}], "entities_not_reverted": [{"entityType", "entityId",
            "entityName", "reason", "statusCode", "refusal"}]}``.
        """
        session = get_session()
        try:
            execution = session.query(ChannelPipelineExecution).filter(
                ChannelPipelineExecution.id == execution_id
            ).first()

            if not execution:
                return {"success": False, "error": "Execution not found"}

            if execution.status in _UNFINISHED_RUN_STATUSES:
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Refusing snapshot restore of "
                    "execution %s: the run is still %s",
                    execution_id, execution.status,
                )
                return _run_still_running_result(execution_id)

            if execution.mode == "dry_run":
                # A dry run mutates nothing and has no snapshot anyway.
                return {
                    "success": False,
                    "error": "Cannot restore a dry-run execution",
                }

            if execution.status == "rolled_back":
                return {
                    "success": False,
                    "error": "Execution already reverted",
                }

            if any("cleanup" in summary for summary in execution.get_event_sync_summary()):
                session.close()
                # The claim this restore holds covers the rollback.
                return await self._rollback_execution_claimed(
                    execution_id, rolled_back_by=restored_by, confirm=True,
                )

            snapshot = session.query(ChannelPipelineSnapshot).filter(
                ChannelPipelineSnapshot.execution_id == execution_id
            ).first()

            if not snapshot:
                # No snapshot to restore from — the caller should use the legacy
                # /rollback path (delete-created-only) instead. Flagged so the
                # router can map to 404 with that guidance.
                return {
                    "success": False,
                    "no_snapshot": True,
                    "error": (
                        f"No snapshot for execution {execution_id}; use "
                        f"/rollback instead (this run predates snapshotting, "
                        f"was a dry-run, or its capture failed)."
                    ),
                }

            logger.info(
                "[AUTO-CREATE-ENGINE] Restoring snapshot for execution %s "
                "(OPTIMISTIC OVERWRITE — post-run edits will be lost)",
                execution_id,
            )

            # --- Step 2: delete run-created channels/groups first -------------
            # Reuse the rollback's created-entity teardown verbatim so a
            # channel that did NOT exist at snapshot time (and therefore is not
            # in the snapshot) is removed rather than left as an orphan. Deletes
            # in reverse order, mirroring rollback. _rollback_created_entity
            # counts a 404 on the entity's own URL (already deleted) as done
            # once the connection check passes, so a retry is safe. A
            # delete that fails is listed in failed_channels and holds the run
            # open for that retry (bead hjtln.17). A delete Dispatcharr
            # refused for good (``rejected``: a permanent 4xx, such as a group
            # an M3U account links) is final, exactly as on the no-snapshot
            # rollback, whose _RETRYABLE_ENTITY_REASONS decides it here too:
            # the entity is left in place, listed in entities_not_reverted,
            # and does not hold the run open (beads ew4p6 and 9bnrd).
            created = execution.get_created_entities()
            removed_channels = 0
            failed_channels: list[dict] = []
            entities_not_reverted: list[dict] = []
            for entity in reversed(created):
                failure = await self._rollback_created_entity(entity)
                if failure is not None:
                    if failure.get("reason") not in self._RETRYABLE_ENTITY_REASONS:
                        entities_not_reverted.append(
                            self._entity_not_reverted(entity, failure)
                        )
                        continue
                    failed_channels.append({
                        "id": entity.get("id"),
                        "name": entity.get("name"),
                        "error": (
                            f"Failed to delete the {entity.get('type')} "
                            f"{entity.get('id')} this run created"
                        ),
                    })
                elif entity.get("type") == "channel":
                    removed_channels += 1

            # --- Step 3-5: full-replace each snapshot channel -----------------
            channels = snapshot.get_channels_data().get("channels", [])
            restored_channels = 0
            skipped_channels: list[dict] = []
            # References left out of a write because Dispatcharr no longer
            # has them (bead hjtln.38).
            dropped_references: list[dict] = []
            for ch in channels:
                channel_id = ch.get("id")
                channel_name = ch.get("name")
                try:
                    # Full-REPLACE primitive (§D1 IDs-only) + key metadata in
                    # one PATCH. Including ``streams`` makes update_channel
                    # overwrite the entire stream set to the snapshot order;
                    # the metadata keys restore drift on name / group / epg /
                    # tvg.
                    #
                    # EXCEPT event_sync master channels (flagged at capture
                    # time — PR #616 review / bead ti939.2.3): Dispatcharr
                    # owns their metadata and updates it in place across
                    # refreshes (slot renames, EPG re-links). The attach run
                    # only ever changed their STREAM list, so the restore
                    # writes back ONLY the stream list — restoring the
                    # captured metadata would revert Dispatcharr-owned state
                    # to stale pre-run values, and Dispatcharr is not
                    # guaranteed to self-heal until the source stream next
                    # changes. Unflagged channels (every standard-rule
                    # snapshot, all pre-flag legacy snapshots) keep the
                    # full-payload behavior byte-identical.
                    if ch.get("event_sync_master"):
                        payload = {
                            "streams": list(ch.get("stream_ids") or []),
                        }
                    else:
                        payload = {
                            "streams": list(ch.get("stream_ids") or []),
                            "name": channel_name,
                            "channel_group_id": ch.get("channel_group_id"),
                            "epg_data_id": ch.get("epg_data_id"),
                            "tvg_id": ch.get("tvg_id"),
                        }
                        # Bead svpj0: put the radio flag back when the
                        # snapshot captured it (manual channels only; an
                        # auto-created channel's override is never written
                        # here, and effective_is_radio is never sent).
                        if "is_radio" in ch:
                            payload["is_radio"] = bool(ch["is_radio"])
                        # Dispatcharr's channel serializer refuses a null
                        # group (no allow_null), so a snapshot channel that
                        # had none, its group already deleted before the
                        # run, keeps its current group instead of failing
                        # on every retry (bead hjtln.38).
                        if payload["channel_group_id"] is None:
                            del payload["channel_group_id"]
                    dropped_references.extend(
                        await self._write_snapshot_channel(channel_id, channel_name, payload)
                    )
                    restored_channels += 1
                except Exception as e:
                    # A channel Dispatcharr reports as not found (HTTP 404 on
                    # its own resource, the same ``channel_deleted`` rule the
                    # no-snapshot rollback uses) has nothing left to restore,
                    # and no retry can bring it back: report it as skipped,
                    # so it does not hold the run open (bead hjtln.36). Each
                    # such 404 is trusted only once a channel-list read shows
                    # the connection works; a wrong URL prefix 404s every
                    # channel too. A failed read holds for the rest of this
                    # restore (bead hjtln.39).
                    permanent = _permanent_rollback_failure(e, channel_id)
                    if (
                        permanent is not None
                        and permanent[0] == "channel_deleted"
                        and await self._revert_connection_confirmed()
                    ):
                        skipped_channels.append({
                            "id": channel_id,
                            "name": channel_name,
                            "reason": "channel_deleted",
                            "statusCode": permanent[1],
                        })
                        logger.info(
                            "[AUTO-CREATE-ENGINE] Skipped restoring channel %s: "
                            "Dispatcharr reports it as not found",
                            channel_id,
                        )
                        continue
                    # Collect-and-continue: a vanished referenced stream id
                    # (IDs-only can't recreate a deleted stream — ADR-010
                    # negative consequence #2), a timeout, a 5xx or any other
                    # write error is recorded and the loop proceeds. NEVER
                    # abort on the first failure; NEVER report blanket success.
                    failed_channels.append({
                        "id": channel_id,
                        "name": channel_name,
                        "error": _engine_error(
                            e, f"Failed to restore channel {channel_id}",
                            level=logging.WARNING,
                        ),
                    })

            # --- Step 7: mark terminal state + return -------------------------
            # Share the ``rolled_back`` terminal state with the legacy rollback
            # (ADR-010 §D8 step 7 leaves the exact name to this bead; reusing
            # the existing state keeps the idempotency guard — already-reverted
            # → refuse — consistent across both revert surfaces). Only mark
            # terminal when NOTHING failed, so a partial restore stays
            # re-runnable (idempotent retry after a partial failure, §D5).
            if not failed_channels:
                execution.status = "rolled_back"
                execution.rolled_back_at = datetime.utcnow()
                execution.rolled_back_by = restored_by
            # Bead hjtln.19: every failed_channels entry holds this path open,
            # so any of them leaves the run flagged until a restore finishes.
            # A channel deleted since the run is in skipped_channels instead
            # and never holds it open (bead hjtln.36), nor does a group left
            # in place in entities_not_reverted (bead ew4p6); the record of
            # an incomplete restore still lists that group.
            self._record_rollback_outcome(
                execution, bool(failed_channels), failed_channels=failed_channels,
                entities_not_reverted=entities_not_reverted,
            )
            session.commit()

            logger.info(
                "[AUTO-CREATE-ENGINE] Restore complete for execution %s: "
                "%s created channel(s) removed, %s channel(s) restored, "
                "%s skipped (not found in Dispatcharr), %s reference(s) "
                "dropped (no longer in Dispatcharr), %s created item(s) left "
                "in place (Dispatcharr refused the delete), %s failed",
                execution_id, removed_channels, restored_channels,
                len(skipped_channels), len(dropped_references),
                len(entities_not_reverted), len(failed_channels),
            )

            return {
                # success-with-warnings: False when any item failed so the
                # caller never mistakes a partial restore for a clean one.
                "success": not failed_channels,
                "execution_id": execution_id,
                "rule_name": execution.rule_name or f"Execution {execution_id}",
                "removed_channels": removed_channels,
                "restored_channels": restored_channels,
                "skipped_channels": skipped_channels,
                "dropped_references": dropped_references,
                "failed_channels": failed_channels,
                "entities_not_reverted": entities_not_reverted,
            }

        except Exception as e:
            session.rollback()
            # The router returns this error as a 400 detail.
            return {"success": False, "error": _engine_error(e, "Restore failed")}
        finally:
            session.close()

    # =========================================================================
    # Data Loading
    # =========================================================================

    async def _load_existing_data(self):
        """Load existing channels and groups from Dispatcharr."""
        try:
            # get_channels() returns paginated dict {"count": N, "results": [...]}
            # Fetch all pages
            all_channels = []
            page = 1
            while True:
                result = await self.client.get_channels(page=page, page_size=100)
                channels = result.get("results", [])
                all_channels.extend(channels)
                if len(all_channels) >= result.get("count", 0) or not channels:
                    break
                page += 1
            self._existing_channels = all_channels

            # get_channel_groups() returns a flat list
            self._existing_groups = await self.client.get_channel_groups() or []
            logger.debug("[AUTO-CREATE-ENGINE] Loaded %s channels, %s groups", len(self._existing_channels), len(self._existing_groups))
            if self._existing_channels:
                channel_names = [c.get("name", "<no name>") for c in self._existing_channels]
                logger.debug("[AUTO-CREATE-ENGINE] Existing channel names: %s", channel_names)
        except Exception as e:
            logger.error("[AUTO-CREATE-ENGINE] Failed to load existing data: %s", redact_exception(e))
            self._existing_channels = []
            self._existing_groups = []

    async def _load_rules(self, rule_ids: list[int] = None) -> list[ChannelPipelineRule]:
        """Load enabled rules active on the operator's local calendar date."""
        session = get_session()
        try:
            today = operator_today()
            query = session.query(ChannelPipelineRule).filter(
                ChannelPipelineRule.enabled == True,
                or_(
                    ChannelPipelineRule.active_from.is_(None),
                    ChannelPipelineRule.active_from <= today,
                ),
                or_(
                    ChannelPipelineRule.active_until.is_(None),
                    ChannelPipelineRule.active_until >= today,
                ),
            )

            if rule_ids:
                query = query.filter(ChannelPipelineRule.id.in_(rule_ids))

            rules = query.order_by(
                ChannelPipelineRule.priority, ChannelPipelineRule.id
            ).all()
            for r in rules:
                logger.debug(
                    "[AUTO-CREATE-ENGINE] Rule id=%s name=%r priority=%s "
                    "m3u_account_id=%s sort_field=%s "
                    "stop_on_first_match=%s",
                    r.id, r.name, r.priority,
                    r.m3u_account_id, r.sort_field,
                    r.stop_on_first_match
                )
            return rules

        finally:
            session.close()

    async def _load_selected_rule_snapshots(
        self, rule_ids: list[int]
    ) -> list[ChannelPipelineRule]:
        from selected_pipeline_rules import (
            SelectedRuleValidationError,
            load_selected_rule_snapshots,
        )

        try:
            return load_selected_rule_snapshots(rule_ids)
        except SelectedRuleValidationError as error:
            raise RuntimeError(
                f"Selected rule worker-start validation failed: {error.message}"
            ) from error

    @staticmethod
    def _selected_rule_outcomes(rules: list, results: dict) -> list[dict]:
        """Build truthful terminal outcomes from minimal per-rule facts."""
        match_counts = results.get("rule_match_counts", {})
        failed_actions = results.get("failed_actions", [])
        fetch_failures = results.get("rule_fetch_failures", {})
        fetch_successes = results.get("rule_fetch_successes", {})
        cap_ids = results.get("rule_cap_ids", set())
        event_summaries = {
            summary.get("rule_id"): summary
            for summary in results.get("event_sync", [])
        }
        event_warnings = results.get("event_sync_warnings", [])
        outcomes = []
        for rule in rules:
            action_errors = sum(
                1 for failure in failed_actions
                if failure.get("rule_id") == rule.id
            )
            if rule.is_event_sync():
                summary = event_summaries.get(rule.id)
                warnings = [
                    warning for warning in event_warnings
                    if warning.get("rule_id") in (None, rule.id)
                    and warning.get("type") in {
                        "event_sync_invalid_config", "event_sync_fetch_failed",
                        "event_sync_preflight_failed",
                        "event_sync_auto_run_suppressed",
                        "event_sync_review_enqueue_failed",
                    }
                ]
                attach_count = summary.get("attached", 0) if summary else 0
                # Attach failures are already expanded one-for-one into
                # failed_actions by _record_failed_phase. That list is the
                # authoritative source; adding summary.attach_errors again
                # double-counts the same failed writes.
                error_count = action_errors + len(warnings)
                capped = bool(summary) and (
                    summary.get("capped", False)
                    or (summary.get("promotion") or {}).get("capped", False)
                )
                if warnings and summary is None:
                    status = "skipped"
                elif capped:
                    status = "capped"
                elif error_count:
                    status = "completed_with_errors"
                else:
                    status = "completed"
                outcome = {
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "rule_kind": "event_sync",
                    "status": status,
                    "attach_count": attach_count,
                    "error_count": error_count,
                }
                if status == "skipped":
                    outcome["skip_reason"] = warnings[0].get(
                        "message", "Event Sync rule was skipped"
                    )[:ChannelPipelineExecution._SELECTED_RULE_REASON_MAX_CHARS]
                if status == "capped":
                    outcome["cap_reason"] = "Event Sync per-run cap reached"
                outcomes.append(outcome)
                continue

            source_errors = len(fetch_failures.get(rule.id, []))
            error_count = action_errors + source_errors
            if rule.id in cap_ids:
                status = "capped"
            elif source_errors and fetch_successes.get(rule.id, 0) == 0:
                status = "failed"
            elif error_count:
                status = "completed_with_errors"
            else:
                status = "completed"
            outcome = {
                "rule_id": rule.id,
                "rule_name": rule.name,
                "rule_kind": "standard",
                "status": status,
                "match_count": match_counts.get(rule.id, 0),
                "error_count": error_count,
            }
            if status == "capped":
                outcome["cap_reason"] = "Created-channel cap reached"
            outcomes.append(outcome)
        return outcomes

    async def _detect_disabled_normalization_group_warnings(
        self, rules: list[ChannelPipelineRule]
    ) -> list[dict]:
        """Detect rules whose ``normalization_group_ids`` reference DISABLED or
        missing normalization groups (enhancedchannelmanager-e8p1h).

        When a rule selects normalization groups that are globally disabled (or
        no longer exist), every ``[NORMALIZE]`` decision applies nothing — the
        rule's prefixes/suffixes are never stripped and ``merge_streams
        target:auto`` matches almost nothing — yet the run otherwise looks
        clean. This surfaces the problem so the operator knows to enable the
        groups. It is ADDITIVE detection only: it does NOT change what gets
        normalized or merged.

        Returns a list of warning dicts, one per affected rule::

            {"type": "disabled_normalization_group",
             "rule_id": int, "rule_name": str,
             "disabled_groups": [{"id": int, "name": str|None,
                                  "missing": bool}]}

        The ``type`` discriminant (y3m6o.1 review) lets the frontend tell this
        warning apart from the ``non_reversible_profile_changes`` warning that
        shares the same persisted ``warnings`` JSON column — the two shapes are
        structurally different (this one carries ``disabled_groups``/``rule_name``,
        the other carries ``channel_ids``/``message``). Rows persisted before this
        discriminant existed have no ``type``; the frontend treats a missing
        ``type`` as this variant for backward compatibility.
        """
        # Only rules that actually reference a normalization group can be
        # affected — short-circuit otherwise so healthy configs do no DB work.
        referenced_ids = set()
        for r in rules:
            referenced_ids.update(r.get_normalization_group_ids() or [])
        if not referenced_ids:
            return []

        from models import NormalizationRuleGroup
        session = get_session()
        try:
            groups = session.query(NormalizationRuleGroup).filter(
                NormalizationRuleGroup.id.in_(referenced_ids)
            ).all()
            # id -> (name, enabled); ids absent from this map no longer exist.
            group_state = {g.id: (g.name, bool(g.enabled)) for g in groups}
        finally:
            session.close()

        warnings: list[dict] = []
        for r in rules:
            ids = r.get_normalization_group_ids() or []
            problem_groups = []
            for gid in ids:
                if gid not in group_state:
                    problem_groups.append({"id": gid, "name": None, "missing": True})
                elif not group_state[gid][1]:  # exists but disabled
                    problem_groups.append({
                        "id": gid,
                        "name": group_state[gid][0],
                        "missing": False,
                    })
            if problem_groups:
                names = ", ".join(
                    g["name"] or f"#{g['id']}" for g in problem_groups
                )
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Rule id=%s name=%r references "
                    "disabled/missing normalization group(s): %s — "
                    "normalization will apply NO changes for this rule. "
                    "Enable the group(s) in Settings > Normalization.",
                    r.id, r.name, names,
                )
                warnings.append({
                    "type": "disabled_normalization_group",
                    "rule_id": r.id,
                    "rule_name": r.name,
                    "disabled_groups": problem_groups,
                })
        return warnings

    async def _fetch_streams(
        self,
        m3u_account_ids: list[int] = None,
        rules: list[ChannelPipelineRule] = None
    ) -> list[StreamContext]:
        """
        Fetch streams from M3U accounts.

        Args:
            m3u_account_ids: Specific accounts to fetch from (None = derive from rules)
            rules: Rules to check for account filtering

        Returns:
            List of StreamContext objects
        """
        # Determine which M3U accounts to fetch
        accounts_to_fetch = set()

        if m3u_account_ids:
            accounts_to_fetch = set(m3u_account_ids)
        elif rules:
            # Check if any rule targets specific accounts
            for rule in rules:
                if rule.m3u_account_id:
                    accounts_to_fetch.add(rule.m3u_account_id)
                accounts_to_fetch.update(_required_provider_ids(rule))

            # Required-provider coverage is additive; it must not turn an
            # otherwise unscoped ruleset into a provider-scoped run.
            if any(not rule.m3u_account_id for rule in rules):
                m3u_accounts = await self.client.get_m3u_accounts() or []
                accounts_to_fetch.update(a["id"] for a in m3u_accounts)
        else:
            m3u_accounts = await self.client.get_m3u_accounts() or []
            accounts_to_fetch = {a["id"] for a in m3u_accounts}

        # Fetch streams from each account
        all_streams = []
        m3u_accounts = await self.client.get_m3u_accounts() or []
        account_map = {a["id"]: a for a in m3u_accounts}
        self._required_provider_names = {
            # Operator-facing: names, never ID numbers (ly1ns).
            account_id: display_name(account, UNNAMED_M3U_ACCOUNT)
            for account_id, account in account_map.items()
        }
        self._required_provider_unavailable_ids = set()
        scoped_accounts = {
            rule.id: (
                set(_required_provider_ids(rule))
                or ({rule.m3u_account_id} if rule.m3u_account_id else set(accounts_to_fetch))
            )
            for rule in (rules or [])
        }
        self._stream_fetch_facts = {
            "rule_fetch_successes": {rule.id: 0 for rule in (rules or [])},
            "rule_fetch_failures": {rule.id: [] for rule in (rules or [])},
        }
        logger.debug("[AUTO-CREATE-ENGINE] Accounts to fetch: %s", accounts_to_fetch)

        # Load stream stats for quality info
        await self._load_stream_stats()

        # Build group name map for enriching stream data
        # (Dispatcharr API returns channel_group as ID, not name)
        group_name_map = {}
        if self._existing_groups:
            group_name_map = {g["id"]: g["name"] for g in self._existing_groups}

        for account_id in sorted(accounts_to_fetch):
            account = account_map.get(account_id)
            if not account:
                self._required_provider_unavailable_ids.add(account_id)
                for rule_id, account_ids in scoped_accounts.items():
                    if account_id in account_ids:
                        self._stream_fetch_facts["rule_fetch_failures"][rule_id].append(
                            "A required M3U account is not in Dispatcharr"
                        )
                continue

            try:
                # get_streams() returns paginated dict {"count": N, "results": [...]}
                page = 1
                fetched_for_account = 0
                while True:
                    # page_size=1000 (was 100): auto-creation runs a full
                    # per-account stream sweep right after every M3U refresh, so
                    # the smaller page meant ~10x the requests against Dispatcharr
                    # for no benefit. Matches STREAM_PULL_PAGE_SIZE in the refresh
                    # task (bd-iwfr7).
                    result = await self.client.get_streams(
                        page=page, page_size=1000, m3u_account=account_id
                    )
                    streams = result.get("results", [])
                    for stream in streams:
                        # Enrich with group name (API only returns numeric channel_group ID)
                        group_id = stream.get("channel_group")
                        if group_id and "channel_group_name" not in stream:
                            stream["channel_group_name"] = group_name_map.get(group_id)
                        stats = self._stream_stats_cache.get(stream.get("id"))
                        ctx = StreamContext.from_dispatcharr_stream(
                            stream,
                            m3u_account_id=account_id,
                            m3u_account_name=account.get("name"),
                            stream_stats=stats
                        )
                        all_streams.append(ctx)
                    fetched_for_account += len(streams)
                    total = result.get("count", 0)
                    if fetched_for_account >= total or not streams:
                        break
                    page += 1
                for rule_id, account_ids in scoped_accounts.items():
                    if account_id in account_ids:
                        self._stream_fetch_facts["rule_fetch_successes"][rule_id] += 1
            except Exception as e:
                self._required_provider_unavailable_ids.add(account_id)
                fetch_error = _engine_error(
                    e, f"Failed to fetch streams from {name_phrase(account, 'M3U account')}"
                )
                for rule_id, account_ids in scoped_accounts.items():
                    if account_id in account_ids:
                        self._stream_fetch_facts["rule_fetch_failures"][rule_id].append(
                            fetch_error
                        )

        return all_streams

    def _apply_required_provider_coverage(
        self, matched_entries: list, normalization_engine, results: dict, dry_run: bool,
        normalization_initialization_error: str | None = None,
    ) -> list:
        """Remove incomplete normalized-name cohorts before any action executes.

        A stream is available for this gate when it matched the rule and survives
        the rule's existing struck-stream policy. No probe is introduced here.
        """
        self._required_provider_cohort_keys = {}
        passthrough = []
        cohorts = defaultdict(list)
        coverage_entries = defaultdict(list)
        normalization_failures = []
        invalid_rules = defaultdict(list)
        for entry in matched_entries:
            stream, rule = entry[0], entry[1]
            required = _required_provider_ids(rule)
            has_create = any(
                (action.get("type") if isinstance(action, dict) else getattr(action, "type", None))
                == "create_channel"
                for action in rule.get_actions()
            )
            if not has_create:
                passthrough.append(entry)
                continue
            configuration_error = _required_provider_ids_error(rule)
            if isinstance(configuration_error, str):
                invalid_rules[rule.id].append((entry, configuration_error))
                continue
            if not required:
                passthrough.append(entry)
                continue
            coverage_entries[rule.id].append(entry)

            cohort_name = stream.stream_name
            group_ids = rule.get_normalization_group_ids()
            if group_ids and normalization_initialization_error:
                normalization_failures.append(
                    (entry, normalization_initialization_error)
                )
                continue
            if group_ids and normalization_engine:
                try:
                    cohort_name = normalization_engine.normalize(
                        stream.stream_name, group_ids=group_ids
                    ).normalized
                except Exception as exc:
                    # Local text, scrubbed on write: it is stored in
                    # required_provider_blocks (enhancedchannelmanager-f88y3.2).
                    normalization_error = redact_log_diagnostic(str(exc))
                    logger.warning(
                        "[AUTO-CREATE-ENGINE] Required-provider cohort normalization "
                        "failed for rule %s stream %s: %s",
                        rule.id, stream.stream_id, normalization_error,
                    )
                    normalization_failures.append((entry, normalization_error))
                    continue
            cohort_key = (rule.id, cohort_name)
            cohorts[cohort_key].append(entry)
            self._required_provider_cohort_keys[
                (rule.id, stream.stream_id)
            ] = cohort_key

        accepted = list(passthrough)
        rule_presence = {}
        for rule_id, entries in coverage_entries.items():
            rule = entries[0][1]
            present = {entry[0].m3u_account_id for entry in entries}
            available = {
                entry[0].m3u_account_id
                for entry in entries
                if not rule.skip_struck_streams
                or entry[0].stream_id not in self._struck_stream_ids
            }
            rule_presence[rule_id] = (present, available)

        def record_block(block, entries, description):
            results["required_provider_blocks"].append(block)
            skipped_rule_ids = results.setdefault(
                "orphan_reconciliation_skipped_rule_ids", []
            )
            if block["rule_id"] not in skipped_rule_ids:
                skipped_rule_ids.append(block["rule_id"])
            results["execution_log"].append({
                "stream_id": block.get("stream_id"),
                "stream_name": block["cohort"],
                "m3u_account_id": None,
                "rules_evaluated": [],
                "actions_executed": [{
                    "type": "required_provider_coverage",
                    "description": description,
                    "success": True,
                    "entity_id": None,
                    "error": None,
                    "details": block,
                }],
            })
            if dry_run:
                results["dry_run_results"].append({
                    "stream_id": block.get("stream_id"),
                    "stream_name": block["cohort"],
                    "rule_id": block["rule_id"],
                    "rule_name": block["rule_name"],
                    "action": description,
                    "would_create": False,
                    "would_modify": False,
                })
            results["streams_skipped"] += len(entries)

        for entries_with_errors in invalid_rules.values():
            entries = [item[0] for item in entries_with_errors]
            rule = entries[0][1]
            configuration_error = entries_with_errors[0][1]
            block = {
                "rule_id": rule.id,
                "rule_name": rule.name,
                "cohort": "[invalid required-provider configuration]",
                "missing_provider_ids": [],
                "missing_providers": [],
                "unavailable_provider_ids": [],
                "unavailable_providers": [],
                "reason": "invalid_configuration",
                "configuration_error": configuration_error,
            }
            record_block(
                block, entries,
                f"Skipped required-provider channel creation because {configuration_error}",
            )

        for entry, normalization_error in normalization_failures:
            stream, rule = entry[0], entry[1]
            required = set(_required_provider_ids(rule))
            present, available = rule_presence[rule.id]
            unavailable = sorted(
                (required & self._required_provider_unavailable_ids)
                | ((required & present) - available)
            )
            missing = sorted(required - present - set(unavailable))
            provider_name = lambda provider_id: self._required_provider_names.get(
                provider_id, MISSING_M3U_ACCOUNT
            )
            block = {
                "rule_id": rule.id,
                "rule_name": rule.name,
                "cohort": "[normalization unavailable]",
                "missing_provider_ids": missing,
                "missing_providers": [provider_name(item) for item in missing],
                "unavailable_provider_ids": unavailable,
                "unavailable_providers": [provider_name(item) for item in unavailable],
                "reason": "normalization_failed",
                "normalization_error": normalization_error,
                "stream_id": stream.stream_id,
                "stream_name": stream.stream_name,
            }
            record_block(
                block, [entry],
                f"Skipped stream '{stream.stream_name}' because required-provider "
                f"cohort normalization failed: {normalization_error}",
            )

        for (_rule_id, cohort_name), entries in cohorts.items():
            rule = entries[0][1]
            required = set(_required_provider_ids(rule))
            present = {entry[0].m3u_account_id for entry in entries}
            available = {
                entry[0].m3u_account_id
                for entry in entries
                if not rule.skip_struck_streams
                or entry[0].stream_id not in self._struck_stream_ids
            }
            unavailable = sorted(
                (required & self._required_provider_unavailable_ids)
                | ((required & present) - available)
            )
            missing = sorted(required - present - set(unavailable))
            if not missing and not unavailable:
                accepted.extend(entries)
                continue

            provider_name = lambda provider_id: self._required_provider_names.get(
                provider_id, MISSING_M3U_ACCOUNT
            )
            block = {
                "rule_id": rule.id,
                "rule_name": rule.name,
                "cohort": cohort_name or "[normalization unavailable]",
                "missing_provider_ids": missing,
                "missing_providers": [provider_name(item) for item in missing],
                "unavailable_provider_ids": unavailable,
                "unavailable_providers": [provider_name(item) for item in unavailable],
            }
            reasons = []
            if block["missing_providers"]:
                reasons.append("missing " + ", ".join(block["missing_providers"]))
            if block["unavailable_providers"]:
                reasons.append("unavailable " + ", ".join(block["unavailable_providers"]))
            description = (
                f"Skipped channel cohort '{block['cohort']}' because required "
                f"provider coverage was incomplete: {'; '.join(reasons)}"
            )
            record_block(block, entries, description)

        return accepted

    async def _apply_global_filters(self, streams: list) -> tuple:
        """
        Apply global exclusion filters to streams before rule evaluation.

        Returns:
            (filtered_streams, exclusion_log_entries)
        """
        settings = get_settings()
        excluded_terms = settings.auto_creation_excluded_terms or []
        excluded_groups = settings.auto_creation_excluded_groups or []
        exclude_auto_sync = settings.auto_creation_exclude_auto_sync_groups

        if not excluded_terms and not excluded_groups and not exclude_auto_sync:
            return streams, []
        work_budget = _PipelineWorkBudget()

        # Build auto-sync group ID set if needed
        auto_sync_group_ids = set()
        if exclude_auto_sync:
            try:
                all_group_settings = await self.client.get_all_m3u_group_settings()
                for group_id, gs in all_group_settings.items():
                    if gs.get("auto_channel_sync"):
                        auto_sync_group_ids.add(group_id)
                logger.debug("[AUTO-CREATE-ENGINE] Found %s auto-sync group IDs", len(auto_sync_group_ids))
            except Exception as e:
                logger.warning("[AUTO-CREATE-ENGINE] Failed to fetch auto-sync groups: %s", redact_log_diagnostic(str(e)))

        # Build word-boundary patterns for case-insensitive matching
        terms_lower = [t.lower() for t in excluded_terms if t]
        terms_with_patterns = [
            (t, re.compile(r'\b' + re.escape(t) + r'\b'))
            for t in terms_lower
        ]
        groups_lower = [g.lower() for g in excluded_groups if g]

        filtered = []
        exclusion_log = []

        for stream in streams:
            await work_budget.checkpoint()
            reason = None

            # Check excluded terms (case-insensitive word-boundary match
            # against both stream name and group name)
            if terms_lower:
                name_lower = (stream.stream_name or "").lower()
                group_lower = (stream.group_name or "").lower()
                for term, pattern in terms_with_patterns:
                    await work_budget.checkpoint()
                    if pattern.search(name_lower) or pattern.search(group_lower):
                        reason = f"Excluded: matched term '{term}'"
                        break

            # Check excluded groups (case-insensitive exact match)
            if reason is None and groups_lower:
                group_lower = (stream.group_name or "").lower()
                for grp in groups_lower:
                    await work_budget.checkpoint()
                    if group_lower == grp:
                        reason = f"Excluded: group '{stream.group_name}'"
                        break

            # Check auto-sync groups
            if reason is None and auto_sync_group_ids and stream.channel_group_id:
                if stream.channel_group_id in auto_sync_group_ids:
                    reason = "Excluded: auto-sync group"

            if reason:
                logger.debug("[AUTO-CREATE-ENGINE] %s - stream=%r id=%s", reason, stream.stream_name, stream.stream_id)
                exclusion_log.append({
                    "stream_id": stream.stream_id,
                    "stream_name": stream.stream_name,
                    "m3u_account_id": stream.m3u_account_id,
                    "rules_evaluated": [],
                    "actions_executed": [{
                        "action": "excluded",
                        "success": True,
                        "description": reason
                    }]
                })
            else:
                filtered.append(stream)

        excluded_count = len(streams) - len(filtered)
        if excluded_count > 0:
            logger.info(
                "[AUTO-CREATE-ENGINE] Excluded %s streams "
                "(%s total -> %s remaining)",
                excluded_count, len(streams), len(filtered)
            )
            if terms_lower:
                logger.info("[AUTO-CREATE-ENGINE]   Terms: %s", excluded_terms)
            if groups_lower:
                logger.info("[AUTO-CREATE-ENGINE]   Groups: %s", excluded_groups)
            if auto_sync_group_ids:
                logger.info("[AUTO-CREATE-ENGINE]   Auto-sync groups: %s groups", len(auto_sync_group_ids))

        return filtered, exclusion_log

    async def _load_stream_stats(self):
        """Load stream stats from database for quality info."""
        session = get_session()
        try:
            stats = session.query(StreamStats).all()

            self._stream_stats_cache = {
                s.stream_id: s.to_dict()
                for s in stats
                if s.probe_status == "success"
            }
            self._smart_sort_stats_cache = {
                s.stream_id: s.to_dict() for s in stats
            }

            # Load struck stream IDs (consecutive_failures >= strike_threshold)
            threshold = get_settings().strike_threshold
            if threshold > 0:
                struck = session.query(StreamStats.stream_id).filter(
                    StreamStats.consecutive_failures >= threshold
                ).all()
                self._struck_stream_ids = {s[0] for s in struck}
                if self._struck_stream_ids:
                    logger.info("[AUTO-CREATE-ENGINE] Loaded %s struck stream IDs (threshold=%s)",
                                len(self._struck_stream_ids), threshold)
            else:
                self._struck_stream_ids = set()
        finally:
            session.close()

    async def _probe_unprobed_streams(
        self,
        matched_entries: list,
        rules: list[ChannelPipelineRule],
        results: dict,
        dry_run: bool
    ):
        """
        Probe streams that haven't been probed yet, for rules that have
        probe_on_sort=True and sort_field='quality'.

        This runs after Pass 1 (match collection) and before sorting,
        so that quality data is available for the sort.
        """
        from stream_prober import PROBE_DEFERRED_REASON, get_prober

        # Collect streams that need probing
        rule_map = {r.id: r for r in rules}
        streams_to_probe = {}  # stream_id -> (url, name, stream_ctx)

        for stream, winning_rule, _losing, _log in matched_entries:
            rule = rule_map.get(winning_rule.id)
            if not rule:
                continue
            needs_quality = rule.sort_field == "quality" or getattr(rule, 'stream_sort_field', None) == "quality"
            if not needs_quality or not getattr(rule, 'probe_on_sort', False):
                continue
            # Only probe streams without existing stats
            if stream.stream_id in self._stream_stats_cache:
                continue
            if not stream.stream_url:
                continue
            streams_to_probe[stream.stream_id] = (
                stream.stream_url, stream.stream_name, stream
            )

        if not streams_to_probe:
            return

        prober = get_prober()
        if not prober:
            logger.warning("[AUTO-CREATE-ENGINE] Prober not available, skipping probe step")
            return

        count = len(streams_to_probe)
        logger.info("[AUTO-CREATE-ENGINE] Probing %s unprobed stream(s) for quality sorting", count)

        if dry_run:
            results["dry_run_results"].append({
                "stream_id": None,
                "stream_name": "[AUTO-CREATE-ENGINE]",
                "rule_id": None,
                "rule_name": None,
                "action": f"Would probe {count} unprobed stream(s) for quality data",
                "would_create": False,
                "would_modify": False
            })
            return

        # Shared prober admission bounds media, not capacity waiters.
        probed = skipped = 0

        async def probe_one(stream_id, url, name):
            nonlocal probed, skipped
            try:
                result = await prober.probe_stream(stream_id, url, name)
                if result.get("probe_status") == "skipped":
                    skipped += 1
                else:
                    probed += 1
            except Exception as e:
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Failed to probe stream %s (%s): %s",
                    stream_id, name, redact_log_diagnostic(str(e)),
                )

        tasks = [
            probe_one(sid, url, name)
            for sid, (url, name, _ctx) in streams_to_probe.items()
        ]
        await asyncio.gather(*tasks)

        # Reload stats cache
        await self._load_stream_stats()

        # Update resolution_height on matched stream contexts
        for stream, _rule, _losing, _log in matched_entries:
            stats = self._stream_stats_cache.get(stream.stream_id)
            if stats and stats.get("resolution"):
                try:
                    parts = stats["resolution"].split("x")
                    if len(parts) == 2:
                        stream.resolution_height = int(parts[1])
                except (ValueError, IndexError) as e:
                    logger.debug(
                        "[AUTO-CREATE-ENGINE] Suppressed resolution parse error: %s",
                        redact_log_diagnostic(str(e)),
                    )

        results["execution_log"].append({
            "stream_id": None,
            "stream_name": f"[AUTO-CREATE-ENGINE]",
            "m3u_account_id": None,
            "rules_evaluated": [],
            "actions_executed": [{
                "type": "probe_streams",
                "description": f"Probed {probed}/{count} unprobed stream(s) for quality sorting; {skipped} skipped" + (f"; {PROBE_DEFERRED_REASON}" if skipped else ""),
                "success": True,
                "entity_id": None,
                "error": None
            }]
        })

    def _master_stream_pin_groups(self, rule) -> set[int] | None:
        """M3U group ids for ``rule``'s master-stream pin, or None if no pin.

        Only an event_sync rule whose effective ``pin_master_stream_first``
        is on pins (bead g73sm). The group set is what the attach phase
        recorded this run (raw master group plus Channel Group Override
        sources); without it, the raw configured master group.
        """
        from channel_pipeline_schema import effective_pin_master_stream_first

        is_event_sync = getattr(rule, "is_event_sync", None)
        if not callable(is_event_sync) or not is_event_sync():
            return None
        config = rule.get_event_sync_config()
        if not effective_pin_master_stream_first(config):
            return None
        recorded = self._event_sync_master_stream_group_ids.get(rule.id)
        if recorded:
            return set(recorded)
        raw = config.get("master_group_id")
        if raw is None:
            raw = (config.get("master") or {}).get("group_id")
        return {raw} if isinstance(raw, int) and not isinstance(raw, bool) else set()

    async def _ensure_stream_identity(self, stream_ids: list) -> None:
        """Cache ``(m3u_account, channel_group)`` for streams not yet known.

        One bulk ``get_streams_by_ids`` read. Ids the read does not return,
        or a failed read, cache as ``None`` (unknown) so the run never
        re-reads them per channel; the master-stream pin treats unknown
        identity as "not identifiable" and skips the channel. A stream that
        WAS read but has no M3U account (a custom stream) caches as
        ``(None, group)``: known, and never the auto-sync stream.
        """
        missing = list(dict.fromkeys(
            sid for sid in stream_ids
            if sid is not None and sid not in self._stream_identity
        ))
        if not missing:
            return
        try:
            from stream_prober import extract_m3u_account_id
            fetched = await self.client.get_streams_by_ids(missing)
            for stream in fetched or []:
                sid = stream.get("id")
                if sid is None:
                    continue
                group = stream.get("channel_group")
                if isinstance(group, dict):
                    group = group.get("id")
                self._stream_identity[int(sid)] = (
                    extract_m3u_account_id(stream.get("m3u_account")),
                    group if isinstance(group, int)
                    and not isinstance(group, bool) else None,
                )
        except Exception as e:
            logger.warning(
                "[AUTO-CREATE-ENGINE] Failed to read M3U account/group for %s "
                "stream(s) to identify auto-sync master streams (%s) — those "
                "channels keep their current stream order this run",
                len(missing), redact_log_diagnostic(str(e)),
            )
        for sid in missing:
            self._stream_identity.setdefault(sid, None)

    async def _reorder_channel_streams(
        self,
        rules: list[ChannelPipelineRule],
        rule_channel_order: dict,
        results: dict,
        dry_run: bool,
        settings=None,
        stream_m3u_map: dict = None,
        custom_stream_ids: set[int] | None = None,
        catchup_stream_ids: set[int] | None = None,
        stream_metadata_known_ids: set[int] | None = None,
    ):
        """
        Pass 3.5: Reorder streams within channels using smart sort.

        Uses the user's stream_sort_priority, stream_sort_enabled, and
        m3u_account_priorities settings (same logic as stream_prober smart sort).
        Falls back to resolution-only if settings not available.
        """
        if stream_m3u_map is None:
            stream_m3u_map = {}
        if custom_stream_ids is None:
            custom_stream_ids = set()
        if catchup_stream_ids is None:
            catchup_stream_ids = set()
        if stream_metadata_known_ids is None:
            stream_metadata_known_ids = set()

        for rule in rules:
            if not rule.stream_sort_field:
                continue

            # Deduplicate — rule_channel_order may list the same channel multiple times
            channel_ids = list(dict.fromkeys(rule_channel_order.get(rule.id, [])))
            if not channel_ids:
                continue

            # bead g73sm: an event_sync rule can keep each master channel's
            # Dispatcharr auto-sync stream at position 1 and sort only the
            # attached secondaries. None = no pin (standard rules, or the
            # option is off for this rule).
            master_stream_group_ids = self._master_stream_pin_groups(rule)
            if master_stream_group_ids is not None:
                # One bulk identity read for every channel already cached;
                # channels fetched fresh below top up per channel.
                await self._ensure_stream_identity([
                    s["id"] if isinstance(s, dict) else s
                    for ch in (self._existing_channels or [])
                    if ch.get("id") in channel_ids
                    for s in (ch.get("streams") or [])
                ])

            for channel_id in channel_ids:
                # Find channel in existing channels cache
                channel = None
                for ch in (self._existing_channels or []):
                    if ch.get("id") == channel_id:
                        channel = ch
                        break
                if not channel:
                    # Channel may have been created during this run — fetch fresh
                    try:
                        channel = await self.client.get_channel(channel_id)
                        if channel and "streams" not in channel:
                            channel["streams"] = await self.client.get_channel_streams(channel_id)
                    except Exception as e:
                        logger.warning(
                            "[AUTO-CREATE-ENGINE] Failed to fetch channel %s for reorder: %s",
                            channel_id, redact_log_diagnostic(str(e)),
                        )
                if not channel:
                    continue

                # Get current stream IDs in the channel
                stream_items = channel.get("streams", []) or []
                current_streams = [
                    s["id"] if isinstance(s, dict) else s
                    for s in stream_items
                ]
                if len(current_streams) < 2:
                    continue

                channel_name = display_name(channel, "(no name)")
                field = (getattr(rule, "stream_sort_field", None) or "").strip()

                # bead g73sm: pin the auto-sync master stream first. When it
                # cannot be identified as exactly ONE attached stream the
                # channel is left untouched (fail safe) — sorting everything
                # would move the master, the very thing the pin prevents.
                pinned: list[int] = []
                sortable = current_streams
                if master_stream_group_ids is not None:
                    await self._ensure_stream_identity(current_streams)
                    master_sid, skip_reason = _identify_event_sync_master_stream(
                        channel, current_streams, master_stream_group_ids,
                        self._stream_identity, stream_m3u_map,
                    )
                    if master_sid is None:
                        skip_desc = (
                            f"Stream reorder skipped in '{channel_name}': "
                            f"auto-sync master stream not identifiable "
                            f"({skip_reason}); order left unchanged"
                        )
                        logger.info("[AUTO-CREATE-ENGINE] %s", skip_desc)
                        results["execution_log"].append({
                            "stream_id": None,
                            "stream_name": f"[AUTO-CREATE-ENGINE] {channel_name}",
                            "m3u_account_id": None,
                            "rules_evaluated": [],
                            "actions_executed": [{
                                "type": "reorder_streams",
                                "description": skip_desc,
                                "success": True,
                                "entity_id": channel_id,
                                "error": None,
                            }],
                        })
                        if dry_run:
                            results["dry_run_results"].append({
                                "stream_id": None,
                                "stream_name": f"[AUTO-CREATE-ENGINE] {channel_name}",
                                "rule_id": rule.id,
                                "rule_name": rule.name,
                                "action": (
                                    f"Would leave order unchanged in "
                                    f"'{channel_name}': auto-sync master "
                                    f"stream not identifiable ({skip_reason})"
                                ),
                                "would_create": False,
                                "would_modify": False,
                            })
                        continue
                    pinned = [master_sid]
                    sortable = [s for s in current_streams if s != master_sid]
                pin_note = (
                    " (auto-sync master stream kept first)" if pinned else ""
                )

                if field == "smart_sort" and settings is not None:
                    metadata_criteria = _configured_stream_metadata_criteria(
                        settings
                    )
                    missing_metadata = [
                        stream_id
                        for stream_id in current_streams
                        if stream_id not in stream_metadata_known_ids
                    ]
                    if metadata_criteria and missing_metadata:
                        try:
                            fetched = await self.client.get_streams_by_ids(
                                missing_metadata
                            )
                            from stream_prober import extract_m3u_account_id
                            for stream in fetched or []:
                                stream_id = stream.get("id", stream.get("stream_id"))
                                if stream_id is None:
                                    continue
                                stream_id = int(stream_id)
                                stream_metadata_known_ids.add(stream_id)
                                if "m3u_priority" in metadata_criteria:
                                    stream_m3u_map[stream_id] = extract_m3u_account_id(
                                        stream.get("m3u_account")
                                    )
                                if (
                                    "custom_streams" in metadata_criteria
                                    and stream.get("is_custom")
                                ):
                                    custom_stream_ids.add(stream_id)
                                if (
                                    "catchup" in metadata_criteria
                                    and stream.get("is_catchup")
                                ):
                                    catchup_stream_ids.add(stream_id)
                        except Exception as e:
                            logger.warning(
                                "[AUTO-CREATE-ENGINE] Channel '%s': failed to "
                                "fetch Smart Sort metadata for %s stream(s): %s",
                                channel_name, len(missing_metadata), redact_log_diagnostic(str(e)),
                            )

                # Some sort modes (e.g. stream_name) only need names, not probe stats.
                # When a stream has no stats row yet, _stream_name_for_sort falls back
                # to "Stream <id>", which can make sorting appear to do nothing.
                # If the channel payload includes stream dicts with names, seed those
                # into the per-call stats cache so name-based sorts can still reorder.
                if field == "smart_sort":
                    stats_cache = (
                        self._smart_sort_stats_cache or self._stream_stats_cache
                    )
                else:
                    stats_cache = self._stream_stats_cache
                if any(isinstance(s, dict) and s.get("name") for s in stream_items):
                    stats_cache = dict(stats_cache)
                    for s in stream_items:
                        if not isinstance(s, dict):
                            continue
                        sid = s.get("id")
                        sname = s.get("name")
                        if not sid or not sname:
                            continue
                        existing = stats_cache.get(sid)
                        if isinstance(existing, dict):
                            if not existing.get("stream_name"):
                                stats_cache[sid] = {**existing, "stream_name": sname}
                        else:
                            stats_cache[sid] = {"stream_name": sname}

                # Respect rule.stream_sort_field (Provider Order, Quality, etc.).
                # Previously this always used global smart-sort settings, so "Provider Order (M3U)"
                # only changed the log label and did not reorder by M3U account priority.
                sorted_streams = pinned + _reorder_streams_for_rule(
                    sortable,
                    rule,
                    stats_cache,
                    stream_m3u_map,
                    channel_name,
                    settings,
                    custom_stream_ids=custom_stream_ids,
                    catchup_stream_ids=catchup_stream_ids,
                    stream_metadata_known_ids=stream_metadata_known_ids,
                )

                # Skip if order didn't change
                if sorted_streams == current_streams:
                    mode_label = _stream_sort_rule_label(rule.stream_sort_field)
                    logger.info(
                        "[AUTO-CREATE-ENGINE] Channel '%s': already sorted by %s, skipping",
                        channel_name,
                        mode_label,
                    )
                    # Still record that we evaluated sorting for UI visibility.
                    results["execution_log"].append({
                        "stream_id": None,
                        "stream_name": f"[AUTO-CREATE-ENGINE] {channel_name}",
                        "m3u_account_id": None,
                        "rules_evaluated": [],
                        "actions_executed": [{
                            "type": "reorder_streams",
                            "description": f"Stream order already sorted in '{channel_name}' by {mode_label} (no changes)",
                            "success": True,
                            "entity_id": channel_id,
                            "error": None
                        }]
                    })
                    continue

                if dry_run:
                    results["dry_run_results"].append({
                        "stream_id": None,
                        "stream_name": f"[AUTO-CREATE-ENGINE] {channel_name}",
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "action": f"Would reorder {len(sorted_streams)} streams in '{channel_name}' "
                                  f"by {_stream_sort_rule_label(rule.stream_sort_field)}{pin_note}",
                        "would_create": False,
                        "would_modify": True
                    })
                else:
                    try:
                        await self.client.update_channel(channel_id, {"streams": sorted_streams})
                        # Update cache
                        channel["streams"] = sorted_streams

                        deprioritized = []
                        if field == "smart_sort" and settings is not None:
                            strategy = settings.stream_sort_strategy
                            evaluator_metadata_known_ids = (
                                stream_metadata_known_ids
                                if strategy == "points"
                                else None
                            )
                            # The pinned master is never deprioritized.
                            for sid in sorted_streams[len(pinned):]:
                                stats = stats_cache.get(sid)
                                facts = _pipeline_stream_facts(
                                    sid,
                                    stats,
                                    stream_m3u_map,
                                    settings.m3u_account_priorities,
                                    custom_stream_ids,
                                    catchup_stream_ids,
                                    evaluator_metadata_known_ids,
                                )
                                category = health_deprioritization_category(
                                    facts,
                                    strategy=strategy,
                                    deprioritize_failed=settings.deprioritize_failed_streams,
                                    deprioritize_black_screen=settings.deprioritize_black_screen,
                                    deprioritize_low_fps=settings.deprioritize_low_fps,
                                    deprioritize_low_bitrate=settings.deprioritize_low_bitrate,
                                    deprioritize_unstable=settings.deprioritize_unstable,
                                    deprioritize_stalled=settings.deprioritize_stalled,
                                )
                                reason = health_deprioritization_reason(
                                    facts,
                                    category,
                                    stats.get("probe_status") if stats else None,
                                )
                                if reason is None:
                                    continue
                                deprioritized.append({
                                    "id": sid,
                                    "name": (
                                        stats.get("stream_name", f"Stream {sid}")
                                        if stats
                                        else f"Stream {sid}"
                                    ),
                                    "reason": reason,
                                })

                        mode_label = _stream_sort_rule_label(rule.stream_sort_field)
                        desc_parts = [f"Reordered {len(sorted_streams)} streams in '{channel_name}' by {mode_label}{pin_note}"]
                        if deprioritized:
                            reasons = {}
                            for d in deprioritized:
                                reasons.setdefault(d["reason"], []).append(d["name"])
                            reason_strs = []
                            for reason, names in reasons.items():
                                label = health_deprioritization_label(reason)
                                reason_strs.append(f"{len(names)} {label}")
                            desc_parts.append(f"({', '.join(reason_strs)} deprioritized)")

                        reorder_desc = " ".join(desc_parts)

                        results["execution_log"].append({
                            "stream_id": None,
                            "stream_name": f"[AUTO-CREATE-ENGINE] {channel_name}",
                            "m3u_account_id": None,
                            "rules_evaluated": [],
                            "actions_executed": [{
                                "type": "reorder_streams",
                                "description": reorder_desc,
                                "success": True,
                                "entity_id": channel_id,
                                "error": None
                            }]
                        })
                        logger.info(
                            "[AUTO-CREATE-ENGINE] %s", reorder_desc
                        )
                    except Exception as e:
                        logger.error(
                            "[AUTO-CREATE-ENGINE] Failed to reorder streams in '%s': %s",
                            channel_name, redact_log_diagnostic(str(e)),
                        )

    async def _sort_channel_groups(
        self,
        sort_group_requests: dict,
        executor: ActionExecutor,
        results: dict,
        dry_run: bool,
        settings=None,
    ):
        """
        Pass 3.6: Alphabetically sort + renumber channels within a group.

        Queued by the ``sort_group`` action
        (``channel_pipeline_executor.ActionExecutor._execute_sort_group``)
        — one entry per distinct group touched this run, already
        deduplicated by the engine's per-stream aggregation
        (``results["sort_group_requests"]``, a dict keyed by group_id) so a
        group with N matched streams is sorted exactly ONCE regardless of N.

        Sort semantics are a backend port of the manual Sort & Renumber
        modal's comparator (``frontend/src/utils/channelSort.ts``,
        ``frontend/src/components/ChannelsPane.tsx``) — see
        ``channel_pipeline_sort.py``. Keep both sides in lock-step; a
        behavior change on one side without the other means automated and
        manual sorting silently diverge.

        Reads channels from ``executor._channel_by_id`` (not
        ``self._existing_channels``) because that cache is kept live for
        every channel touched THIS run, including ones created by an
        earlier action in the same stream's pipeline pass — the engine's
        own ``self._existing_channels`` is a pre-run snapshot that never
        gets appended to (see engine/executor cache split, bd-vy4fl
        investigation). Reading the executor's cache directly mirrors the
        existing precedent elsewhere in this module (e.g.
        ``executor._channel_by_id`` in the EPG-retry and reconcile passes).

        Runs AFTER Pass 3 (rule-level ``sort_field`` renumber) so an
        explicit ``sort_group`` action — a more specific, per-action
        request — wins if a rule configures both mechanisms for the same
        channels.
        """
        if not sort_group_requests:
            return

        for group_id, params in sort_group_requests.items():
            channels = [
                ch for ch in executor._channel_by_id.values()
                if ch.get("channel_group_id") == group_id
            ]
            if len(channels) < 2:
                continue

            group_name = display_name(executor._group_by_id.get(group_id), "(no name)")
            order = params.get("order", "asc")
            strip_numbers = params.get("strip_numbers", True)
            ignore_country = params.get("ignore_country", False)
            requested_starting_number = params.get("starting_number")

            sorted_channels = sort_channels_by_name(
                channels,
                name_key=lambda ch: ch.get("name", ""),
                strip_numbers=strip_numbers,
                ignore_country=ignore_country,
                order=order,
            )
            channel_ids = [ch["id"] for ch in sorted_channels]

            # Default starting number: the group's current lowest channel
            # number, or 1 if no channel in the group has one assigned yet
            # — mirrors the manual modal's default
            # (ChannelsPane.tsx handleOpenSortRenumber).
            if requested_starting_number is not None:
                starting_number = requested_starting_number
            else:
                existing_numbers = [
                    ch.get("channel_number") for ch in channels
                    if ch.get("channel_number") is not None
                ]
                starting_number = min(existing_numbers) if existing_numbers else 1

            mode_label = f"alphabetical ({order})"

            if dry_run:
                results["dry_run_results"].append({
                    "stream_id": None,
                    "stream_name": f"[AUTO-CREATE-ENGINE] {group_name}",
                    "rule_id": None,
                    "rule_name": None,
                    "action": f"Would sort {len(channel_ids)} channels in '{group_name}' "
                              f"{mode_label} starting at #{starting_number}",
                    "would_create": False,
                    "would_modify": True
                })
                continue

            try:
                # Exempt from the jjjnh/dtv8p numbering-baseline rule (bead
                # hjtln.6): ECM-owned same-run automation that plans and writes
                # these numbers within one run. Rollback is not exempt (wbqlf).
                await self.client.assign_channel_numbers(channel_ids, starting_number)
                self._record_renumber_written(results, channel_ids, starting_number)
                rename_count = await _auto_rename_after_renumber(
                    self.client, channel_ids, starting_number, settings
                )
                rename_note = f", renamed {rename_count} channel names" if rename_count else ""
                desc = (
                    f"Sorted {len(channel_ids)} channels in '{group_name}' "
                    f"{mode_label}, renumbered starting at #{starting_number}{rename_note}"
                )
                results["execution_log"].append({
                    "stream_id": None,
                    "stream_name": f"[AUTO-CREATE-ENGINE] {group_name}",
                    "m3u_account_id": None,
                    "rules_evaluated": [],
                    "actions_executed": [{
                        "type": "sort_group",
                        "description": desc,
                        "success": True,
                        "entity_id": group_id,
                        "error": None
                    }]
                })
                logger.info("[AUTO-CREATE-ENGINE] %s", desc)
            except Exception as e:
                sort_error = _engine_error(e, f"Failed to sort group '{group_name}'")
                results["execution_log"].append({
                    "stream_id": None,
                    "stream_name": f"[AUTO-CREATE-ENGINE] {group_name}",
                    "m3u_account_id": None,
                    "rules_evaluated": [],
                    "actions_executed": [{
                        "type": "sort_group",
                        "description": sort_error,
                        "success": False,
                        "entity_id": group_id,
                        "error": sort_error,
                    }]
                })
                # y3m6o.1 review: the operator-visible execution_log entry above
                # is NOT enough on its own — finalization keys terminal status off
                # results["failed_actions"], so a sort/renumber failure that only
                # logs success=False still finalizes green. Funnel it through the
                # SAME run-level aggregation chokepoint the other phase failures
                # use so the run finalizes ``completed_with_errors`` with an honest
                # failed_action_count. sort_group is a group-level phase action
                # (no per-stream ActionResult), so _record_failed_phase is the
                # matching recorder.
                self._record_failed_phase(
                    results, phase="sort_group",
                    entity_id=group_id,
                    error=sort_error,
                )

    # =========================================================================
    # Stream Processing
    # =========================================================================

    @staticmethod
    def _record_failed_action(
        results: dict, rule_id, rule_name, stream_id, stream_name,
        action_result,
    ) -> None:
        """Record one failed action into ``results["failed_actions"]`` (y3m6o.1
        / 0152).

        A compact, serializable record — enough to identify WHICH rule, stream
        and action failed and WHY — so run finalization can set
        ``completed_with_errors`` with a short summary and the executions UI /
        API can surface the failure count. Called from both the standard Pass 2
        loop and the event_sync profile step so every action-failure path funnels
        through one shape.
        """
        results.setdefault("failed_actions", []).append({
            "rule_id": rule_id,
            "rule_name": rule_name,
            "stream_id": stream_id,
            "stream_name": stream_name,
            "action_type": action_result.action_type,
            "entity_id": action_result.entity_id,
            "error": action_result.error or action_result.description,
        })

    @staticmethod
    def _record_failed_phase(
        results: dict, *, phase: str, error: str,
        rule_id=None, rule_name=None, stream_id=None, stream_name=None,
        entity_id=None, count: int = 1,
    ) -> None:
        """Record ``count`` failures from a NON-Pass-2 phase into the SAME
        run-level aggregation list (``results["failed_actions"]``) that
        finalization reads (y3m6o.1 review — full failure aggregation).

        Pass 2 per-stream action failures funnel through
        :meth:`_record_failed_action` (which carries an ``ActionResult``). The
        other executed-action/phase failures — event_sync attach failures,
        event_sync dummy-EPG assignment failures, deferred-EPG (Pass 5) retry
        failures, and default-profile assignment failures — do not have an
        ``ActionResult`` at the aggregation point (only a count and a rule/phase
        label), so they funnel through here instead. Both recorders append to
        the ONE list finalization keys on, so ANY real failure yields
        ``completed_with_errors`` + a non-success top-level result. One entry
        per failure keeps ``failed_action_count`` honest.
        """
        entries = results.setdefault("failed_actions", [])
        for _ in range(max(1, count)):
            entries.append({
                "rule_id": rule_id,
                "rule_name": rule_name,
                "stream_id": stream_id,
                "stream_name": stream_name,
                "action_type": phase,
                "entity_id": entity_id,
                "error": error,
            })

    def _record_default_profile_failures(
        self, results: dict, exec_ctx, stream_id=None, stream_name=None,
    ) -> None:
        """Drain an exec_ctx's default-profile assignment failures into the
        run-level aggregation (y3m6o.1 review — Finding 1 reversal).

        Default-profile assignment stays best-effort for CHANNEL CREATION (a
        failed profile PATCH never aborts the create), but the policy decision
        REVERSES the prior log-only behavior: a partial/total default-profile
        write failure must now escalate through aggregation like every other
        executed-action failure, so a run that could not enforce a new channel's
        configured default-profile membership finalizes ``completed_with_errors``
        rather than green. Idempotent: the exec_ctx list is cleared after
        draining so a re-used context cannot double-count.
        """
        for dpf in exec_ctx.default_profile_failures:
            self._record_failed_phase(
                results, phase="assign_default_profile",
                stream_id=stream_id, stream_name=stream_name,
                entity_id=dpf.get("channel_id"),
                error=(
                    f"default-profile assignment incomplete for channel "
                    f"{dpf.get('channel_id')}: failed to update profile(s) "
                    f"{dpf.get('failed_profile_ids')}"
                ),
            )
        exec_ctx.default_profile_failures.clear()

    # Bounds for the operator-facing failure summary (PR #1012 review item 7).
    # The summary is persisted on the execution row and returned by the
    # executions API, so it must be small and free of upstream secrets
    # regardless of what an upstream error body contained.
    _FAILURE_REASON_MAX_CHARS = 160
    _FAILURE_SUMMARY_SAMPLE = 5
    _FAILURE_SUMMARY_MAX_CHARS = 1200

    @classmethod
    def _summarize_failed_actions(cls, failed_actions: list[dict]) -> str:
        """Build a short operator-facing summary of failed actions for the
        execution record's ``error_message`` (y3m6o.1 / 0152).

        States the failure count and names a bounded sample (rule + action
        type + reason) so the operator can identify the failures without
        opening the full execution log, plus the retry guidance the individual
        action errors carry (rerunning the pipeline is safe — every action path
        is idempotent).

        Each reason is redacted (:func:`_scrub_operator_reason`) and truncated
        to :attr:`_FAILURE_REASON_MAX_CHARS`, the sample is bounded to
        :attr:`_FAILURE_SUMMARY_SAMPLE` distinct labels and the whole summary to
        :attr:`_FAILURE_SUMMARY_MAX_CHARS`, with truncation marked. A raw
        upstream error body is never copied through.
        """
        count = len(failed_actions)
        # Group by (rule_name, action_type, error) for a compact, deterministic
        # sample. GitHub #1011: the error rides along — a bare rule + action
        # type cannot tell "dummy source has no entry for this channel yet"
        # from a genuine mismatch, and the per-action reason otherwise lives
        # only in the execution log.
        seen: list[str] = []
        seen_set: set[str] = set()
        distinct = 0
        for fa in failed_actions:
            label = f"{fa.get('rule_name')!r} {fa.get('action_type')}"
            error = fa.get("error")
            if error:
                label += f": {_bounded(_scrub_operator_reason(str(error)), cls._FAILURE_REASON_MAX_CHARS)}"
            if label in seen_set:
                continue
            seen_set.add(label)
            distinct += 1
            if len(seen) < cls._FAILURE_SUMMARY_SAMPLE:
                seen.append(label)
        sample = "; ".join(seen)
        if distinct > cls._FAILURE_SUMMARY_SAMPLE:
            sample += f"; +{distinct - cls._FAILURE_SUMMARY_SAMPLE} more"
        sample = _bounded(sample, cls._FAILURE_SUMMARY_MAX_CHARS)
        return (
            f"{count} action(s) failed during this run ({sample}). Some "
            f"channels may have been left in an inconsistent state (e.g. "
            f"exclusive channel-profile membership not fully enforced). It is "
            f"safe to retry manually by rerunning the pipeline — every action "
            f"path is idempotent."
        )

    async def _process_streams(
        self,
        streams: list[StreamContext],
        rules: list[ChannelPipelineRule],
        execution: ChannelPipelineExecution,
        dry_run: bool,
        triggered_by: str = TRIGGERED_BY_UNSPECIFIED,
        event_sync_rules: list[ChannelPipelineRule] = None,
        selected_rules: list[ChannelPipelineRule] = None,
        plan_only: bool = False,
        skip_prerefresh: bool = False,
    ) -> dict:
        """
        Process streams through the rules pipeline.

        Args:
            streams: List of stream contexts to process
            rules: List of rules sorted by priority
            execution: Execution record for tracking
            dry_run: Whether to simulate only
            triggered_by: Engine-side triggered_by string (e.g.
                "m3u_refresh", "scheduled", "manual"). Threaded
                through to ``ActionExecutor`` so the BD-F bulk-M3U
                dedup hook in ``_execute_create_channel`` only fires
                for the M3U-refresh path per ADR-008 §D1.
            event_sync_rules: event_sync-kind rules cleared to run by
                ``run_pipeline``'s manual-run-only gate (ti939.2.1).
                Executed by the dedicated attach phase after Pass 2 —
                NEVER through Pass 1/2 condition/action evaluation.

        Returns:
            Dict with processing results
        """
        from services.pipeline_write_plan import PlanningContext
        planning = PlanningContext(enabled=plan_only)
        # Load user settings once for the entire pipeline run
        settings = get_settings()
        work_budget = _PipelineWorkBudget()
        if not rules and any(
            getattr(rule, "stream_sort_field", None) == "smart_sort"
            for rule in (event_sync_rules or [])
        ):
            await self._load_stream_stats()
        logger.debug(
            "[AUTO-CREATE-ENGINE] include_channel_number_in_name=%s, "
            "separator=%r, default_profiles=%s, "
            "timezone=%s, auto_rename=%s, "
            "sort_priority=%s, sort_enabled=%s, "
            "deprioritize_failed=%s",
            getattr(settings, 'include_channel_number_in_name', False),
            getattr(settings, 'channel_number_separator', '-'),
            getattr(settings, 'default_channel_profile_ids', []),
            getattr(settings, 'timezone_preference', 'both'),
            getattr(settings, 'auto_rename_channel_number', False),
            getattr(settings, 'stream_sort_priority', []),
            getattr(settings, 'stream_sort_enabled', {}),
            getattr(settings, 'deprioritize_failed_streams', True)
        )

        # Create normalization engine if any rule uses normalization_group_ids
        # or if any condition needs it (normalized_name_in_group).
        # Also create it if any NormalizationRuleGroup is enabled in the DB so
        # the executor's normalized-name/core-name indices are available for
        # _find_channel_by_name lookups — this prevents auto-creation from
        # creating duplicate channels when an existing channel's name would
        # collapse to the same normalized form (GH-104 / bd-u9odj).
        norm_engine = None
        norm_initialization_error = None
        needs_norm = any(r.get_normalization_group_ids() for r in rules)
        if not needs_norm:
            # Check if any condition uses normalized_name_in_group
            for r in rules:
                for c in r.get_conditions():
                    ctype = c.get("type") if isinstance(c, dict) else getattr(c, "type", "")
                    if ctype in ("normalized_name_in_group", "normalized_name_not_in_group",
                                  "normalized_name_exists", "normalized_name_not_exists"):
                        needs_norm = True
                        break
                if needs_norm:
                    break
        if not needs_norm:
            # Fall back to DB: any enabled group means lookups should consult
            # the normalized indices even if no rule explicitly opts in.
            try:
                from models import NormalizationRuleGroup, ChannelNameMapping
                session = get_session()
                try:
                    has_enabled_group = session.query(
                        NormalizationRuleGroup
                    ).filter(
                        NormalizationRuleGroup.enabled == True  # noqa: E712 — SQLA needs ==
                    ).first() is not None
                    has_name_mapping = session.query(ChannelNameMapping.id).first() is not None
                finally:
                    session.close()
                if has_enabled_group or has_name_mapping:
                    needs_norm = True
            except Exception as e:
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Failed to probe enabled normalization groups: %s",
                    redact_log_diagnostic(str(e)),
                )
        if needs_norm:
            try:
                from normalization_engine import get_normalization_engine
                session = get_session()
                norm_engine = get_normalization_engine(session)
            except Exception as e:
                # Local text, but scrubbed on write: it is stored in
                # required_provider_blocks and the execution log
                # (enhancedchannelmanager-f88y3.2).
                norm_initialization_error = redact_log_diagnostic(str(e))
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Failed to initialize normalization engine: %s",
                    norm_initialization_error,
                )

        # Initialize evaluator (with normalization engine for normalized_name_in_group conditions)
        evaluator = ConditionEvaluator(self._existing_channels, self._existing_groups,
                                       normalization_engine=norm_engine)

        # Fetch all profile IDs if default profiles are configured OR any rule
        # uses a channel-profile assignment action, or a standard rule uses a
        # removal action. Honoring a per-rule
        # assignment selection is subtractive (enable selected, disable the rest — GH #720
        # / y3m6o), so the disable loop needs the full profile universe even
        # when no GLOBAL default is set. Event-sync rules are in scope and are
        # ChannelPipelineRule instances too, so their actions are checked the
        # same way. Mirrors the needs_epg detection idiom below (dict vs object
        # action shapes).
        needs_profiles = bool(settings.default_channel_profile_ids) or any(
            (a.get("type") if isinstance(a, dict) else getattr(a, "type", ""))
            == "assign_channel_profile"
            for r in list(rules) + list(event_sync_rules or [])
            for a in r.get_actions()
        ) or any(
            (a.get("type") if isinstance(a, dict) else getattr(a, "type", ""))
            == "unassign_channel_profile"
            for r in rules
            for a in r.get_actions()
        )
        # all_profile_ids carries a THREE-way availability signal consumed by
        # the executor (see ActionExecutor.__init__ / _execute_assign_channel_
        # profile):
        #   * a list (incl. []) => the KNOWN profile universe; [] = genuinely
        #     zero profiles configured, or profiles simply not needed.
        #   * None               => the universe is UNAVAILABLE (fetch raised).
        # assign_channel_profile enforces exclusive membership subtractively and
        # MUST NOT report success when the universe is unavailable (it cannot
        # know what to DISABLE), so a fetch failure yields None — NOT [] — to
        # keep "unavailable" distinct from "genuinely empty" and avoid silently
        # recreating GH #720 during a transient read failure (y3m6o.1 Bug 2).
        all_profile_ids: list[int] | None = []
        # y3m6o.1 review follow-up: build the current per-channel membership map
        # from the SAME fetch (the profile payload's ``channels`` list is the
        # enabled member set), so assign_channel_profile can PATCH only the
        # profiles whose enabled-state actually flips (no channels_updated
        # inflation on an idempotent reconcile). Zero extra API reads.
        channel_profile_membership: dict[int, set[int]] = {}
        if needs_profiles:
            try:
                profiles = await self.client.get_channel_profiles()
                all_profile_ids = [p["id"] for p in profiles]
                channel_profile_membership = build_channel_profile_membership(
                    profiles
                )
            except Exception as e:
                logger.warning("[AUTO-CREATE-ENGINE] Failed to fetch channel profiles: %s", redact_log_diagnostic(str(e)))
                all_profile_ids = None
                channel_profile_membership = {}

        # Pre-fetch EPG data and sources if any rule uses assign_epg —
        # including event_sync rules whose config opts into dummy EPG
        # auto-assignment (ti939.3.3: their assignment path resolves the
        # profile's Dispatcharr source from epg_sources and its entries from
        # epg_data, exactly like a standard assign_epg action).
        epg_data = []
        epg_sources = []
        needs_epg = any(
            a.get("type") == "assign_epg" if isinstance(a, dict) else getattr(a, "type", "") == "assign_epg"
            for r in rules for a in r.get_actions()
        ) or any(
            (r.get_event_sync_config() or {}).get("dummy_epg_profile_id")
            for r in (event_sync_rules or [])
        )
        if needs_epg:
            try:
                epg_data = await self.client.get_epg_data()
                logger.debug("[AUTO-CREATE-ENGINE] Fetched %s EPG data entries for assign_epg resolution", len(epg_data))
            except Exception as e:
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Failed to fetch EPG data for assign_epg: %s",
                    redact_log_diagnostic(str(e)),
                )
            try:
                epg_sources = await self.client.get_epg_sources()
                logger.debug("[AUTO-CREATE-ENGINE] Fetched %s EPG sources", len(epg_sources))
            except Exception as e:
                logger.warning("[AUTO-CREATE-ENGINE] Failed to fetch EPG sources: %s", redact_log_diagnostic(str(e)))

        # Build stream_id -> m3u_account_id map for smart sort M3U priority lookups,
        # and a set of operator-added custom stream IDs (Dispatcharr is_custom) for
        # the "custom_streams" Smart Sort criterion (bead ap1ud / GH #244).
        stream_m3u_map = {}
        custom_stream_ids: set[int] = set()
        catchup_stream_ids: set[int] = set()
        stream_metadata_known_ids: set[int] = set()
        for s in streams:
            stream_m3u_map[s.stream_id] = s.m3u_account_id
            stream_metadata_known_ids.add(s.stream_id)
            if getattr(s, "is_custom", False):
                custom_stream_ids.add(s.stream_id)
            if getattr(s, "is_catchup", False):
                catchup_stream_ids.add(s.stream_id)

        # GH #801 / bead 0ippw: durable ECM provenance for the executor's
        # manual-channel gate. Dispatcharr never persists the in-run
        # ``auto_created`` marker, so every ECM-created channel reloads without
        # it and a rule reads its OWN channels as hand-built on the next run.
        # The managed_channel_ids ledgers already survive runs and already hold
        # exactly the channels the pipeline created or manages, so their union
        # is the provenance source. Union rather than per-rule because "was
        # this hand-built?" is a property of the channel, not of the asker;
        # see ActionExecutor._is_manual_channel.
        pipeline_managed_channel_ids: set[int] = set()
        for _ledger_rule in list(rules) + list(event_sync_rules or []):
            pipeline_managed_channel_ids.update(
                _ledger_rule.get_managed_channel_ids() or []
            )

        executor = ActionExecutor(
            self.client, self._existing_channels, self._existing_groups,
            normalization_engine=norm_engine,
            settings=settings,
            all_profile_ids=all_profile_ids,
            epg_data=epg_data,
            epg_sources=epg_sources,
            # BD-F (bd-a5lb2): thread triggered_by into the executor so
            # the bulk-M3U dedup hook in _execute_create_channel only
            # fires for the M3U-refresh path per ADR-008 §D1.
            triggered_by=triggered_by,
            # bd-0emgo.5: thread the execution_id so each LIVE merge writes
            # a journal entry tagged batch_id=str(execution_id), giving an
            # operator a queryable (channel_id, stream_id) audit trail to
            # recover from a bad run via get_journal(batch_id=...).
            execution_id=execution.id,
            # y3m6o.1 review follow-up: run-start channel-profile membership so
            # assign_channel_profile writes only actual flips (no channels_updated
            # inflation on idempotent reconciles).
            channel_profile_membership=channel_profile_membership,
            managed_channel_ids=pipeline_managed_channel_ids,
            plan_only=plan_only,
        )

        # Results tracking
        results = {
            "streams_evaluated": 0,
            "streams_matched": 0,
            "channels_created": 0,
            "channels_updated": 0,
            "groups_created": 0,
            "streams_merged": 0,
            # Count of distinct channels that received at least one merge this
            # run. Set after Pass 2 from len(channels_touched_ids), unioned from
            # the add_result chokepoint (exec_ctx.merged_channel_ids).
            "channels_touched": 0,
            "streams_skipped": 0,
            "streams_removed": 0,
            "channels_removed": 0,
            "channels_moved": 0,
            # BD-F (bd-a5lb2): aggregate count of rows enqueued to the
            # pending_merges queue by the bulk-M3U dedup hook (ADR-008
            # §D1). Surfaces on the pipeline result so the M3U-refresh
            # task can hand the count to BD-J's toast handler.
            "pending_merges_added": 0,
            # GH #1015: the row ids behind ``pending_merges_added``. The
            # summary names these so a run that created nothing because
            # every slot was deferred says WHICH rows to resolve, instead
            # of looking identical to "the provider had nothing today".
            "pending_merge_ids": [],
            # PR #1016 review item 4: distinct streams behind the deferred
            # create actions above (a set while aggregating; folded into
            # ``pending_merge_stream_count`` before the result is returned,
            # same treatment as probe_stream_ids).
            "pending_merge_stream_ids": set(),
            # GH #1018: dry-run only — the distinct (stream_name, candidate)
            # pairs a live run would insert a NEW pending row for. Folded into
            # ``pending_merge_new_row_count`` before the result is returned.
            "predicted_new_pending_merge_keys": set(),
            "created_entities": [],
            "modified_entities": [],
            "dry_run_results": [],
            "conflicts": [],
            # bd-sjdsq: bounded in-memory execution_log. Verbose per-stream
            # trace is stripped on non-dry-run; dry-run keeps the full trace.
            # cap <= 0 (operator override) disables the entry cap. Every
            # append site in the engine + executor funnels through this
            # object's overridden .append — the single chokepoint.
            "execution_log": BoundedExecutionLog(
                cap=(0 if dry_run else max(0, getattr(
                    settings, "max_auto_creation_log_entries",
                    DEFAULT_MAX_AUTO_CREATION_LOG_ENTRIES,
                ))),
                verbose=dry_run,
            ),
            "rule_match_counts": {},
            "required_provider_blocks": [],
            "orphan_reconciliation_skipped_rule_ids": [],
            "probe_stream_ids": set(),
            "streams_probed": 0,
            # enhancedchannelmanager-vy4fl: group_id -> sort_group params,
            # aggregated from every matched stream's exec_ctx this run (see
            # the aggregation site below). A dict keyed by group_id so N
            # streams landing in the same group still produce ONE entry —
            # consumed once by Pass 3.6 (_sort_channel_groups) then deleted
            # before the results dict is returned (transient control-flow
            # data, same treatment as probe_stream_ids).
            "sort_group_requests": {},
            # bd-h2xnl / bd-exo4j created-channel cap state. Resolved here so
            # the Pass 2 soft-abort and the run summary share one value.
            "channel_cap": max(0, getattr(
                settings, "max_auto_created_channels_per_run",
                DEFAULT_MAX_AUTO_CREATED_CHANNELS_PER_RUN,
            )),
            "capped": False,
            "cap_would_create": 0,
            # y3m6o.1 (0152): run-level aggregation of FAILED actions. Any
            # executed action returning success=False is recorded here (rule +
            # stream + action + error). A non-empty list finalizes the run as
            # ``completed_with_errors`` (distinct from green ``completed``) so
            # an operator-visible failure can never masquerade as success —
            # e.g. an ``assign_channel_profile`` that could not enforce
            # exclusive membership (GH #720). Standard Pass 2 actions AND the
            # event_sync profile step both funnel through _record_failed_action.
            "failed_actions": [],
            # y3m6o.1 review (Finding 3): channel ids whose profile membership
            # was mutated NON-reversibly this run (assign_channel_profile has no
            # reversible previous_state — Finding 6). Populated at the add_result
            # chokepoint and folded per-stream / per-event_sync-rule. A non-empty
            # set at finalization persists a run warning so the executions UI can
            # DISCLOSE that rollback/undo will not restore channel-profile
            # membership. A set (transient) — converted + popped before return.
            "non_reversible_channel_ids": set(),
            # Bead svpj0: auto-created channels whose radio override this run
            # set; disclosed as not undone by rollback.
            "non_reversible_radio_channel_ids": set(),
            # GH #720 Part B (4b): channels whose profile applied but the
            # ownership marker write failed — surfaced as a run-level warning.
            "profile_ownership_unestablished_channel_ids": set(),
        }

        # Track which streams have been processed by which rules
        stream_rule_matches = {}  # stream_id -> list of (rule_id, priority)

        for rule in rules:
            required_provider_ids = _required_provider_ids(rule)
            configuration_error = _required_provider_ids_error(rule)
            fetch_failures = self._stream_fetch_facts.get(
                "rule_fetch_failures", {}
            ).get(rule.id, [])
            fetch_successes = self._stream_fetch_facts.get(
                "rule_fetch_successes", {}
            ).get(rule.id, 0)
            provider_observation_incomplete = (
                required_provider_ids
                and fetch_successes < len(set(required_provider_ids))
            )
            if (
                configuration_error
                or (
                    required_provider_ids
                    and (fetch_failures or provider_observation_incomplete)
                )
            ):
                results["orphan_reconciliation_skipped_rule_ids"].append(rule.id)

        # =====================================================================
        # Pass 1: Evaluate all streams against all rules, collect matches
        # =====================================================================
        logger.info("[AUTO-CREATE-ENGINE] Evaluating %s streams against %s rules", len(streams), len(rules))
        matched_entries = []  # list of (stream, winning_rule, losing_rules, stream_rules_log)

        for stream in streams:
            await work_budget.checkpoint()
            results["streams_evaluated"] += 1
            logger.debug(
                "[AUTO-CREATE-ENGINE] Evaluating stream id=%s name=%r "
                "m3u=%s group=%r",
                stream.stream_id, stream.stream_name,
                stream.m3u_account_id, stream.group_name
            )

            # Track rules that match this stream
            matching_rules = []

            # Build per-stream log of rule evaluations
            stream_rules_log = []

            for rule in rules:
                # Before the provider skip, and inside the stream's rule loop:
                # unmatched/skipped workloads must also share the event loop.
                await work_budget.checkpoint()
                # Check if rule applies to this M3U account
                required_provider_ids = set(_required_provider_ids(rule))
                eligible_provider_ids = (
                    required_provider_ids
                    if rule.m3u_account_id and required_provider_ids
                    else ({rule.m3u_account_id} if rule.m3u_account_id else None)
                )
                if (
                    eligible_provider_ids is not None
                    and stream.m3u_account_id not in eligible_provider_ids
                ):
                    logger.debug(
                        "[AUTO-CREATE-ENGINE]   Rule '%s' skipped: m3u filter "
                        "(eligible=%s, stream=%s)",
                        rule.name, sorted(eligible_provider_ids), stream.m3u_account_id
                    )
                    continue

                # Evaluate conditions with connector logic (AND/OR)
                # Evaluate ALL conditions (no short-circuit) so the log is complete
                conditions = rule.get_conditions()
                conditions_log = []

                # Group conditions by OR breaks (AND binds tighter)
                or_groups = [[]]
                for cond in conditions:
                    connector = cond.get("connector", "and") if isinstance(cond, dict) else getattr(cond, 'connector', 'and')
                    if connector == "or" and or_groups[-1]:
                        or_groups.append([])
                    or_groups[-1].append(cond)

                # Evaluate ALL conditions for logging, track match per group
                matched = False
                for group in or_groups:
                    group_matched = True
                    for condition in group:
                        await work_budget.checkpoint()
                        result = evaluator.evaluate(condition, stream)
                        conditions_log.append({
                            "type": result.condition_type,
                            "value": condition.get("value") if isinstance(condition, dict) else str(getattr(condition, 'value', '')),
                            "matched": result.matched,
                            "details": result.details,
                            "connector": condition.get("connector", "and") if isinstance(condition, dict) else getattr(condition, 'connector', 'and')
                        })
                        if not result.matched:
                            group_matched = False
                    if group_matched:
                        matched = True

                rule_log = {
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "conditions": conditions_log,
                    "matched": matched,
                    "was_winner": False
                }
                stream_rules_log.append(rule_log)

                logger.debug(
                    "[AUTO-CREATE-ENGINE]   Rule '%s' (id=%s): matched=%s "
                    "(%s conditions in %s OR-group(s))",
                    rule.name, rule.id, matched,
                    len(conditions), len(or_groups)
                )

                if matched:
                    matching_rules.append(rule)

                    # Check for conflicts (multiple rules matching same stream)
                    if stream.stream_id not in stream_rule_matches:
                        stream_rule_matches[stream.stream_id] = []
                    stream_rule_matches[stream.stream_id].append((rule.id, rule.priority))

                    if rule.stop_on_first_match:
                        logger.debug("[AUTO-CREATE-ENGINE]   Rule '%s' has stop_on_first_match, skipping remaining rules", rule.name)
                        break

            if not matching_rules:
                logger.debug("[AUTO-CREATE-ENGINE] Stream %r: no rules matched", stream.stream_name)
                continue

            # Determine winning and losing rules
            winning_rule = matching_rules[0]
            losing_rules = matching_rules[1:] if len(matching_rules) > 1 else []

            logger.debug(
                "[AUTO-CREATE-ENGINE] Stream %r: winner='%s' (id=%s)%s",
                stream.stream_name, winning_rule.name, winning_rule.id,
                (", losers=%s" % [r.name for r in losing_rules]) if losing_rules else ""
            )

            matched_entries.append((stream, winning_rule, losing_rules, stream_rules_log))

        logger.info("[AUTO-CREATE-ENGINE] Complete: %s streams matched out of %s evaluated", len(matched_entries), len(streams))

        # =====================================================================
        # Pass 1.1: Timezone filter on matched entries
        # =====================================================================
        if settings.timezone_preference != "both":
            before_count = len(matched_entries)
            matched_entries = [
                entry for entry in matched_entries
                if _filter_by_timezone(entry[0].stream_name, settings.timezone_preference)
            ]
            filtered_count = before_count - len(matched_entries)
            if filtered_count > 0:
                logger.info(
                    "[AUTO-CREATE-ENGINE] Filtered %s streams "
                    "(preference=%s), %s remaining",
                    filtered_count, settings.timezone_preference,
                    len(matched_entries)
                )

        # =====================================================================
        # Pass 1.5: Probe unprobed streams (for rules with probe_on_sort)
        # =====================================================================
        await self._probe_unprobed_streams(
            matched_entries, rules, results,
            dry_run or not planning.allow_internal_side_effects,
        )

        matched_entries = self._apply_required_provider_coverage(
            matched_entries, norm_engine, results, dry_run,
            normalization_initialization_error=norm_initialization_error,
        )

        # =====================================================================
        # Between passes: Sort matched entries by rule's sort configuration
        # =====================================================================
        rule_map = {r.id: r for r in rules}
        rule_groups = defaultdict(list)
        for entry in matched_entries:
            rule_groups[entry[1].id].append(entry)

        sorted_entries = []
        for rule_id, entries in rule_groups.items():
            rule = rule_map.get(rule_id)
            if rule and rule.sort_field:
                logger.debug(
                    "[AUTO-CREATE-ENGINE] Sorting %s entries for rule '%s' "
                    "by %s %s",
                    len(entries), rule.name,
                    rule.sort_field, rule.sort_order or 'asc'
                )
                # bd-eio04.15: precompile sort_regex ONCE per rule, outside
                # the sort comparator. Python's Timsort invokes the key
                # function O(n) times (not N log N — keys are memoized), so
                # the per-call cost is O(n) safe_regex.search invocations.
                # Pre-compiling avoids paying the compile overhead on every
                # call and keeps the hot path close to stdlib re speed.
                # Oversize / invalid patterns raise here; we fall back to a
                # None sort_regex so _sort_key returns the unmatched
                # sentinel for every stream (stable arbitrary order).
                precompiled_sort_regex = None
                raw_sort_regex = getattr(rule, 'sort_regex', None)
                if raw_sort_regex and rule.sort_field == "stream_name_regex":
                    try:
                        precompiled_sort_regex = safe_regex.compile(raw_sort_regex)
                    except safe_regex.SafeRegexError as e:
                        logger.warning(
                            "[AUTO-CREATE-ENGINE] Rule '%s' sort_regex "
                            "failed to compile (%s); falling back to "
                            "unsorted order for stream_name_regex",
                            rule.name, redact_log_diagnostic(str(e)),
                        )
                # Extract potentially regex-heavy keys cooperatively; list.sort
                # itself cannot await. Keep its stable ordering for equal keys.
                keyed_entries = []
                for entry in entries:
                    await work_budget.checkpoint()
                    keyed_entries.append((
                        _sort_key(entry[0], rule.sort_field, precompiled_sort_regex),
                        entry,
                    ))
                keyed_entries.sort(
                    key=lambda item: item[0],
                    reverse=(rule.sort_order == "desc")
                )
                entries[:] = [entry for _key, entry in keyed_entries]
                del keyed_entries
            sorted_entries.extend(entries)

        logger.debug("[AUTO-CREATE-ENGINE] Total sorted entries: %s", len(sorted_entries))

        # Keep admitted provider cohorts contiguous so the live cap can finish
        # one cohort atomically without starting another after the cap is hit.
        if self._required_provider_cohort_keys:
            grouped_entries = defaultdict(list)
            group_order = []
            for index, entry in enumerate(sorted_entries):
                stream, rule = entry[0], entry[1]
                key = self._required_provider_cohort_keys.get(
                    (rule.id, stream.stream_id), ("entry", index)
                )
                if key not in grouped_entries:
                    group_order.append(key)
                grouped_entries[key].append(entry)
            sorted_entries = [
                entry for key in group_order for entry in grouped_entries[key]
            ]

        # Track channel IDs per rule in sorted order for:
        # - Pass 3 renumber: ONLY channels the rule owns (created this run OR pre-run managed)
        # - Pass 3.5 stream reorder: channels the rule owns OR channels it actually modified this run
        rule_channel_order = defaultdict(list)  # rule_id -> [channel_id, ...] in sorted order (renumber gating)
        rule_channel_order_streams = defaultdict(list)  # rule_id -> [channel_id, ...] in sorted order (reorder gating)

        # Snapshot each rule's pre-run managed channel set. Used to gate the
        # rule_channel_order append so Pass 3's renumber only touches channels
        # this rule actually owns: either created this run OR already managed
        # by this rule prior to the run. A channel matched into via the
        # normalized-name fallback (PR #107) that belongs to a DIFFERENT rule
        # must NOT be added, or Pass 3 will renumber foreign groups.
        # See bd-yj5yi / GH-104 regression.
        pre_run_managed_ids: dict[int, set[int]] = {
            rule.id: set(rule.get_managed_channel_ids() or [])
            for rule in rules
        }

        # =====================================================================
        # Pass 2: Execute actions on sorted matches
        # =====================================================================
        logger.debug("[AUTO-CREATE-ENGINE] Executing actions for %s matched streams", len(sorted_entries))
        # Distinct channels merged into across the whole run. Unioned from each
        # stream's exec_ctx.merged_channel_ids (populated at the add_result
        # chokepoint), so it stays consistent with streams_merged no matter which
        # path produced the merge (bd-0emgo.4).
        channels_touched_ids: set = set()
        # bd-h2xnl / bd-exo4j created-channel cap (shared safety valve). Checked
        # at the TOP of each iteration — i.e. between streams, after the prior
        # stream's actions fully completed and aggregated — so a cap trip can
        # never leave a half-applied batch. The cap counts channels CREATED this
        # run (results["channels_created"]); merges/updates do not count toward
        # it (they don't drive the PPV/event blast radius). Disabled when
        # channel_cap <= 0 or in dry-run (a dry run mutates nothing).
        _channel_cap = results.get("channel_cap", 0)
        _cap_active = bool(_channel_cap) and not dry_run
        _admitted_provider_cohorts = set()
        # Bead 2eqie (GH #1223): the Create Channel event date window. One
        # operator-timezone instant for the whole run, so every stream is
        # judged against the same clock; windows are read once per rule.
        _event_window_now = operator_now()
        _event_windows: dict = {}
        # Bead njvjm (GH #1224): a scheduled window's skip verdicts, per rule
        # and stream, so Pass 4 can say why an event channel leaves. Transient:
        # popped before the results are returned.
        results["event_window_departures"] = {}
        if dry_run or plan_only:
            self._record_event_schedule_warnings(
                results, rules, _event_windows, dry_run,
            )
        # Cover the first live action and every later checkpoint with the same
        # journal cleanup boundary as the later pipeline passes.
        processing_failed = False
        try:
            for _idx, (stream, winning_rule, losing_rules, stream_rules_log) in enumerate(sorted_entries):
                # Dry-run/no-op actions and struck streams may never await I/O.
                await work_budget.checkpoint()
                _provider_cohort = self._required_provider_cohort_keys.get(
                    (winning_rule.id, stream.stream_id)
                )
                if (
                    _cap_active
                    and results["channels_created"] >= _channel_cap
                    and _provider_cohort not in _admitted_provider_cohorts
                ):
                    # Soft-abort: stop creating further channels, leave what we have
                    # consistent, record N-of-M for a non-silent surface.
                    remaining = len(sorted_entries) - _idx
                    results["capped"] = True
                    results["cap_would_create"] = remaining
                    results.setdefault("rule_cap_ids", set()).update(
                        entry[1].id for entry in sorted_entries[_idx:]
                    )
                    logger.warning(
                        "[AUTO-CREATE] Created-channel cap reached: %s created, "
                        "stopping with %s matched stream(s) unprocessed (cap=%s). "
                        "Review the rule or raise max_auto_created_channels_per_run "
                        "(bd-h2xnl / GH #473).",
                        results["channels_created"], remaining, _channel_cap,
                    )
                    results["execution_log"].append({
                        "stream_id": None,
                        "stream_name": "[AUTO-CREATE] created-channel cap reached",
                        "m3u_account_id": None,
                        "rules_evaluated": [],
                        "actions_executed": [{
                            "type": "capped",
                            "description": (
                                f"Auto-creation capped at {results['channels_created']} "
                                f"channel(s); {remaining} more matched stream(s) were not "
                                f"processed. Auto-creation is idempotent — run it again "
                                f"to continue (created channels persist), or raise the "
                                f"cap in Settings > Auto Creation (currently {_channel_cap})."
                            ),
                            "success": True,
                            "entity_id": None,
                            "error": None,
                        }],
                    })
                    break
                if _provider_cohort is not None:
                    _admitted_provider_cohorts.add(_provider_cohort)

                # Skip struck-out streams if the winning rule has skip_struck_streams enabled
                if getattr(winning_rule, 'skip_struck_streams', False) and stream.stream_id in self._struck_stream_ids:
                    logger.info("[AUTO-CREATE-ENGINE] Skipping struck stream %r (id=%s) for rule '%s'",
                                stream.stream_name, stream.stream_id, winning_rule.name)
                    results["streams_skipped_struck"] = results.get("streams_skipped_struck", 0) + 1
                    continue

                if winning_rule.id not in _event_windows:
                    _event_windows[winning_rule.id] = event_date_window_for_actions(
                        winning_rule.get_actions()
                    )
                _event_window = _event_windows[winning_rule.id]
                # Bead njvjm: the verdict of a scheduled window for a dated
                # stream that is admitted (journaled on create, shown in the
                # dry run). None for an unscheduled (0008) window.
                _scheduled_verdict = None
                if _event_window is not None:
                    _verdict = evaluate_event_window(
                        stream.stream_name or "", now=_event_window_now,
                        window=_event_window,
                    )
                    if _verdict.skip:
                        self._record_event_window_skip(
                            results, stream, winning_rule, stream_rules_log,
                            _verdict, dry_run,
                        )
                        if _verdict.scheduled:
                            results["event_window_departures"].setdefault(
                                winning_rule.id, {}
                            )[stream.stream_id] = _verdict
                        continue
                    if _verdict.scheduled and _verdict.event_start is not None:
                        _scheduled_verdict = _verdict

                results["streams_matched"] += 1
                logger.debug(
                    "[AUTO-CREATE-ENGINE] Stream %r (id=%s): "
                    "executing rule '%s' actions",
                    stream.stream_name, stream.stream_id, winning_rule.name
                )

                # Track per-rule match counts
                results["rule_match_counts"][winning_rule.id] = results["rule_match_counts"].get(winning_rule.id, 0) + 1

                # Mark winner in log
                for rl in stream_rules_log:
                    if rl["rule_id"] == winning_rule.id and rl["matched"]:
                        rl["was_winner"] = True
                        break

                # Record conflict if multiple rules matched
                if losing_rules:
                    if plan_only:
                        results.setdefault("planned_conflicts", []).append({
                            "stream_id": stream.stream_id,
                            "stream_name": stream.stream_name,
                            "winning_rule_id": winning_rule.id,
                            "losing_rule_ids": [rule.id for rule in losing_rules],
                            "conflict_type": "duplicate_match",
                        })
                    else:
                        await self._record_conflict(
                            execution=execution,
                            stream=stream,
                            winning_rule=winning_rule,
                            losing_rules=losing_rules,
                            conflict_type="duplicate_match"
                        )
                    results["conflicts"].append({
                        "stream_id": stream.stream_id,
                        "stream_name": stream.stream_name,
                        "winning_rule_id": winning_rule.id,
                        "losing_rule_ids": [r.id for r in losing_rules]
                    })

                # Execute actions and capture results
                exec_ctx = ExecutionContext(dry_run=dry_run)
                # PR #1012 review item 5: deferred work (Pass 5) records terminal
                # failures against the originating rule, not rule_id=None.
                exec_ctx.rule_id = winning_rule.id
                exec_ctx.rule_name = winning_rule.name
                actions = winning_rule.get_actions()
                actions_log = []
                stop_processing = False

                for action_data in actions:
                    action = Action.from_dict(action_data)

                    action_result = await executor.execute(
                        action, stream, exec_ctx, winning_rule.target_group_id,
                        normalization_group_ids=winning_rule.get_normalization_group_ids(),
                        match_scope_target_group=bool(getattr(winning_rule, 'match_scope_target_group', False)),
                        rule_scope_group_id=getattr(winning_rule, 'match_scope_group_id', None),
                        allow_manual_channel_merge=bool(getattr(winning_rule, 'allow_manual_channel_merge', False)),
                        # GH #645 / bead 0vao3: opt-in whitespace/case fold on the
                        # create_channel if_exists merge lookup's comparison key.
                        fold_match_key=bool(getattr(winning_rule, 'fold_match_key', False)),
                        rule_id=winning_rule.id,
                    )

                    action_entry = {
                        "type": action_result.action_type,
                        "description": action_result.description,
                        "success": action_result.success,
                        "entity_id": action_result.entity_id,
                        "error": action_result.error
                    }
                    if action_result.details:
                        action_entry["details"] = action_result.details
                    # GH #1018: the create-versus-defer decision in structured
                    # form, written identically by live runs and dry runs so
                    # the two can be compared stream by stream.
                    if action_result.pending_merge_deferred:
                        action_entry["pending_merge_deferred"] = True
                        action_entry["pending_merge_id"] = action_result.pending_merge_id
                    actions_log.append(action_entry)

                    # y3m6o.1 (0152): aggregate any FAILED action at run level so
                    # finalization can surface a non-green outcome. Skipped actions
                    # report success=True, so this fires only on genuine failures
                    # (e.g. an assign_channel_profile that could not enforce
                    # exclusive membership — GH #720).
                    if not action_result.success:
                        self._record_failed_action(
                            results, winning_rule.id, winning_rule.name,
                            stream.stream_id, stream.stream_name, action_result,
                        )

                    # Check for stop_processing action.
                    # NOTE: by the time we reach Pass 2, Pass 1 has already
                    # resolved exactly one winning rule per stream — there are no
                    # "further rules" left to stop here (the rule-level
                    # short-circuit is `rule.stop_on_first_match`, handled in
                    # Pass 1). So at the Pass 2 / per-stream level STOP_PROCESSING
                    # is effectively a no-op: it must NOT abort the remaining
                    # streams (bd-iqm50 / GH #225 — `break` here used to kill the
                    # entire sorted_entries loop after the first such stream), and
                    # it does NOT abort the current rule's remaining actions
                    # either (the action's own description is "stop processing
                    # further *rules*", not further actions of this rule).
                    if action.type == ActionType.STOP_PROCESSING.value:
                        stop_processing = True

                    # Record dry-run result
                    if dry_run:
                        dry_entry = {
                            "stream_id": stream.stream_id,
                            "stream_name": stream.stream_name,
                            "rule_id": winning_rule.id,
                            "rule_name": winning_rule.name,
                            "action": action_result.description,
                            "would_create": action_result.created,
                            "would_modify": action_result.modified
                        }
                        # GH #1018: a predicted pending-merge deferral, with
                        # the existing row it would be blocked behind (None
                        # when a live run would insert a new row).
                        if action_result.pending_merge_deferred:
                            dry_entry["would_defer"] = True
                            dry_entry["pending_merge_id"] = action_result.pending_merge_id
                        # Bead njvjm: when the channel leaves (removes_at).
                        if _scheduled_verdict is not None and action_result.created:
                            dry_entry["event_window"] = _scheduled_verdict.as_dict()
                        results["dry_run_results"].append(dry_entry)

                # Add stream log entry (only for matched streams)
                results["execution_log"].append({
                    "stream_id": stream.stream_id,
                    "stream_name": stream.stream_name,
                    "m3u_account_id": stream.m3u_account_id,
                    "rules_evaluated": stream_rules_log,
                    "actions_executed": actions_log
                })

                # Bead njvjm: journal a window-driven create with its reason.
                if _scheduled_verdict is not None and not dry_run:
                    for _cid in sorted(exec_ctx.created_channel_ids):
                        self._journal_event_window_create(
                            executor, _cid, stream, winning_rule, _scheduled_verdict,
                        )

                # Aggregate results from execution context
                results["channels_created"] += exec_ctx.channels_created
                results["channels_updated"] += exec_ctx.channels_updated
                results["groups_created"] += exec_ctx.groups_created
                results["streams_merged"] += exec_ctx.streams_merged
                results["streams_skipped"] += exec_ctx.streams_skipped
                results["streams_removed"] += exec_ctx.streams_removed
                # Union this stream's merged-into channels into the run-wide set
                # (bd-0emgo.4); len() becomes channels_touched after the loop.
                channels_touched_ids.update(exec_ctx.merged_channel_ids)
                # BD-F (bd-a5lb2): aggregate per-stream pending-merge enqueues
                # so the pipeline result surfaces a total the M3U-refresh
                # response can pass to BD-J's toast handler. Includes both
                # fresh inserts and ADR-008 §D5 idempotent collisions —
                # operationally both are "would have created a channel, now
                # waiting on operator review".
                results["pending_merges_added"] += exec_ctx.pending_merges_added
                for merge_id in exec_ctx.pending_merge_ids:
                    if merge_id not in results["pending_merge_ids"]:
                        results["pending_merge_ids"].append(merge_id)
                results["pending_merge_stream_ids"].update(exec_ctx.pending_merge_stream_ids)
                results["predicted_new_pending_merge_keys"].update(
                    exec_ctx.predicted_new_pending_merge_keys
                )
                results["created_entities"].extend(exec_ctx.created_entities)
                results["modified_entities"].extend(exec_ctx.modified_entities)
                results["probe_stream_ids"].update(exec_ctx.probe_stream_ids)
                # enhancedchannelmanager-vy4fl: last-write-wins per group_id if
                # two DIFFERENT sort_group actions (different rules, or the
                # same rule fired with different params across streams) target
                # the same group — an edge case, since a rule's sort_group
                # action params are static for the whole run. Whichever stream
                # is processed LAST this run decides the group's sort params.
                results["sort_group_requests"].update(exec_ctx.sort_group_requests)
                # y3m6o.1 review (Finding 3): fold this stream's non-reversible
                # profile-membership mutations into the run-wide set (disclosed at
                # finalization). (Finding 1 reversal): escalate any default-profile
                # assignment failure into the run-level aggregation so a run that
                # could not enforce a new channel's default membership is not green.
                results["non_reversible_channel_ids"].update(
                    exec_ctx.non_reversible_channel_ids
                )
                results.setdefault("non_reversible_radio_channel_ids", set()).update(
                    exec_ctx.non_reversible_radio_channel_ids
                )
                results["profile_ownership_unestablished_channel_ids"].update(
                    exec_ctx.profile_ownership_unestablished_channel_ids
                )
                self._record_default_profile_failures(
                    results, exec_ctx,
                    stream_id=stream.stream_id, stream_name=stream.stream_name,
                )

                # Track channel ID for Pass 3 renumber.
                # Only include channels this rule actually OWNS — either just
                # created this run, or already in the rule's pre-run managed set.
                # This prevents Pass 3 from renumbering foreign-group channels
                # that were matched via the normalized-name fallback introduced
                # in PR #107 (bd-yj5yi / GH-104).
                if exec_ctx.current_channel_id:
                    cid = exec_ctx.current_channel_id
                    owned_by_this_rule = (
                        cid in exec_ctx.created_channel_ids
                        or cid in pre_run_managed_ids.get(winning_rule.id, set())
                    )
                    if owned_by_this_rule:
                        rule_channel_order[winning_rule.id].append(cid)
                    else:
                        logger.debug(
                            "[AUTO-CREATE-ENGINE] Rule '%s': skipping Pass 3 append for "
                            "channel_id=%s — matched via fallback into foreign/unmanaged "
                            "channel (not created this run, not pre-run managed)",
                            winning_rule.name, cid
                        )

                    # Track channel ID for Pass 3.5 stream reorder.
                    # For stream sorting we also want to include channels that the rule actually
                    # modified (e.g. merge added/removed streams) during this run; otherwise
                    # stream_sort can silently never run when Channels Created=0.
                    modified_this_run = any(
                        (a.get("entity_id") == cid and a.get("type") in ("merge_stream", "merge_streams_prune"))
                        for a in actions_log
                    )
                    if owned_by_this_rule or modified_this_run:
                        # Avoid duplicates when multiple matched streams touch the same channel.
                        # Preserve first-seen order (mirrors later dict.fromkeys de-dupe, but keeps
                        # the intermediate structure stable for tests and debug logging).
                        if cid not in rule_channel_order_streams[winning_rule.id]:
                            rule_channel_order_streams[winning_rule.id].append(cid)

                if stop_processing:
                    # bd-iqm50 / GH #225: continue (NOT break) — STOP_PROCESSING
                    # has no remaining rules to stop in Pass 2, so it must not
                    # terminate the loop over the other matched streams.
                    logger.debug(
                        "[AUTO-CREATE-ENGINE] Stream %r: STOP_PROCESSING action "
                        "(no-op at Pass 2 level — one winning rule per stream); "
                        "continuing to next stream",
                        stream.stream_name,
                    )
                    continue

            # =====================================================================
            # Event Sync attach phase (bead ti939.2.1 — Phase 1B).
            # Runs AFTER Pass 2 so its merges share the same executor (journal
            # buffer + flush-in-finally) and results plumbing, and BEFORE the
            # channels_touched derivation at Pass 2.75 so attach merges count.
            # Rides the existing per-stream merge internals — no new engine pass
            # semantics: each secondary stream independently resolves to at most
            # one master channel.
            # =====================================================================
            if event_sync_rules:
                if selected_rules is not None and rules:
                    await self._persist_selected_rule_checkpoints(
                        execution.id,
                        self._selected_rule_outcomes(rules, results),
                    )
                await self._run_event_sync_rules(
                    event_sync_rules, executor, results, dry_run,
                    triggered_by=triggered_by,
                    channels_touched_ids=channels_touched_ids,
                    # bead io0tv: the attach phase registers each rule's touched
                    # master channels for Pass 3.5 stream reorder, and extends
                    # stream_m3u_map with provider ids for the master + secondary
                    # streams so provider_order / quality-tie-break sorts score
                    # them correctly.
                    rule_channel_order_streams=rule_channel_order_streams,
                    stream_m3u_map=stream_m3u_map,
                    custom_stream_ids=custom_stream_ids,
                    catchup_stream_ids=catchup_stream_ids,
                    stream_metadata_known_ids=stream_metadata_known_ids,
                    settings=settings,
                    # bead ti939.4.1: promotion-enabled rules register their
                    # PROMOTED channel ids here — the managed set Pass 4
                    # reconciles. Attach-only rules never write it.
                    rule_channel_order=rule_channel_order,
                    plan_only=plan_only,
                    skip_prerefresh=skip_prerefresh,
                    execution_id=(execution.id if selected_rules is not None else None),
                )

            # =====================================================================
            # Pass 2.5: Verify EPG assignments on newly created channels
            # =====================================================================
            if not dry_run and planning.allow_internal_side_effects:
                verified_ok, re_patched, failed = await executor.verify_epg_assignments()
                if re_patched or failed:
                    logger.info(
                        "[AUTO-CREATE-ENGINE] EPG verification: %s ok, %s re-patched, %s failed",
                        verified_ok, re_patched, failed
                    )
                    results["channels_updated"] += re_patched
                    if re_patched:
                        results["execution_log"].append({
                            "stream_id": None,
                            "stream_name": "[AUTO-CREATE-ENGINE] EPG verification",
                            "m3u_account_id": None,
                            "rules_evaluated": [],
                            "actions_executed": [{
                                "type": "verify_epg",
                                "description": f"Re-patched EPG on {re_patched} newly created channel(s)",
                                "success": True,
                                "entity_id": None,
                                "error": None
                            }]
                        })

            # =====================================================================
            # Pass 2.75: Merge reconciliation — prune non-matching streams (optional)
            # =====================================================================
            await executor.prune_merge_streams(results, dry_run)

            # Distinct-channel count: how many channels had at least one stream
            # merged into them this run. Unioned across streams from the add_result
            # chokepoint (exec_ctx.merged_channel_ids), which fires for EVERY
            # merge_stream result — merge_streams action AND create_channel
            # if_exists=merge AND any future merge path — so it can never drift from
            # streams_merged (bd-0emgo.4: a live dry-run reported streams_merged=26
            # but channels_touched=0 when the count was derived from a scattered
            # call-site dict that the create_channel merge path missed). This is the
            # honest label for "Channels touched by merges" as opposed to
            # channels_updated, which counts only genuine property updates
            # (logo/tvg/epg/number/etc.).
            results["channels_touched"] = len(channels_touched_ids)

            # =====================================================================
            # Pass 3: Re-sort existing channels for rules with sort_field
            # =====================================================================
            logger.debug("[AUTO-CREATE-ENGINE] Starting channel renumbering pass")
            for rule in rules:
                if not rule.sort_field:
                    continue
                channel_ids = list(dict.fromkeys(rule_channel_order.get(rule.id, [])))
                if not channel_ids or len(channel_ids) < 2:
                    continue

                starting_number = _get_rule_starting_number(rule)
                if starting_number is None:
                    continue

                if dry_run:
                    results["dry_run_results"].append({
                        "stream_id": None,
                        "stream_name": "[AUTO-CREATE-ENGINE]",
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "action": f"Would renumber {len(channel_ids)} channels starting at #{starting_number} "
                                  f"(sorted by {rule.sort_field} {rule.sort_order or 'asc'})",
                        "would_create": False,
                        "would_modify": True
                    })
                else:
                    try:
                        # Exempt from the jjjnh/dtv8p numbering-baseline rule
                        # (bead hjtln.6): ECM-owned same-run automation that
                        # plans and writes these numbers within one run.
                        # Rollback is not exempt (wbqlf).
                        await self.client.assign_channel_numbers(channel_ids, starting_number)
                        self._record_renumber_written(results, channel_ids, starting_number)
                        # Auto-rename channel names after renumber
                        rename_count = await _auto_rename_after_renumber(
                            self.client, channel_ids, starting_number, settings
                        )
                        rename_note = f", renamed {rename_count} channel names" if rename_count else ""
                        results["execution_log"].append({
                            "stream_id": None,
                            "stream_name": f"[AUTO-CREATE-ENGINE] Rule '{rule.name}'",
                            "m3u_account_id": None,
                            "rules_evaluated": [],
                            "actions_executed": [{
                                "type": "renumber_channels",
                                "description": f"Renumbered {len(channel_ids)} channels starting at #{starting_number} "
                                               f"(sorted by {rule.sort_field} {rule.sort_order or 'asc'}){rename_note}",
                                "success": True,
                                "entity_id": None,
                                "error": None
                            }]
                        })
                        logger.info(
                            "[AUTO-CREATE-ENGINE] Rule '%s': renumbered %s channels "
                            "starting at #%s%s",
                            rule.name, len(channel_ids), starting_number, rename_note
                        )
                    except Exception as e:
                        renumber_error = _engine_error(
                            e, f"Failed to renumber channels for rule '{rule.name}'"
                        )
                        results["execution_log"].append({
                            "stream_id": None,
                            "stream_name": f"[AUTO-CREATE-ENGINE] Rule '{rule.name}'",
                            "m3u_account_id": None,
                            "rules_evaluated": [],
                            "actions_executed": [{
                                "type": "renumber_channels",
                                "description": renumber_error,
                                "success": False,
                                "entity_id": None,
                                "error": renumber_error,
                            }]
                        })
                        # y3m6o.1 review: as with sort_group, the execution_log entry
                        # alone does NOT flip the run's terminal status — finalization
                        # keys off results["failed_actions"]. Funnel this rule-level
                        # renumber failure through the same aggregation chokepoint so
                        # the run finalizes ``completed_with_errors``. This IS
                        # rule-scoped (unlike sort_group), so carry rule_id/rule_name.
                        self._record_failed_phase(
                            results, phase="renumber_channels",
                            rule_id=rule.id, rule_name=rule.name,
                            error=renumber_error,
                        )

            # =================================================================
            # Pass 3.5: Reorder streams within channels by smart sort
            # =================================================================
            logger.debug("[AUTO-CREATE-ENGINE] Starting stream reorder within channels")
            # bead io0tv: event_sync rules participate in Pass 3.5 too — their
            # stream_sort_field/stream_sort_order columns order streams within
            # the master channels the attach phase touched this run (registered
            # in rule_channel_order_streams by _run_event_sync_rules). Rules
            # without stream_sort_field are no-ops inside, so pre-feature
            # event_sync rules keep their append-only behavior unchanged.
            # Pass 3 (renumber) and Pass 4 (orphan reconcile) still receive
            # ONLY the standard rules.
            await self._reorder_channel_streams(
                rules + list(event_sync_rules or []),
                rule_channel_order_streams, results, dry_run,
                settings=settings, stream_m3u_map=stream_m3u_map,
                custom_stream_ids=custom_stream_ids,
                catchup_stream_ids=catchup_stream_ids,
                stream_metadata_known_ids=stream_metadata_known_ids,
            )

            # =================================================================
            # Pass 3.6: Sort + renumber channels within a group (sort_group
            # action, enhancedchannelmanager-vy4fl)
            # =================================================================
            logger.debug("[AUTO-CREATE-ENGINE] Starting sort_group post-run pass")
            await self._sort_channel_groups(
                results["sort_group_requests"], executor, results, dry_run,
                settings=settings,
            )
            del results["sort_group_requests"]

            # =================================================================
            # Pass 4: Reconcile — clean up orphaned channels
            # =================================================================
            logger.debug("[AUTO-CREATE-ENGINE] Starting orphan reconciliation")
            # bead ti939.4.1: promotion-enabled event_sync rules join Pass 4
            # — their managed set (promoted channels ONLY) reconciles like
            # any standard rule's. ONLY rules whose promotion pass ran to
            # completion THIS run are eligible (the attach phase records
            # them): a rule skipped for a fetch failure / invalid config
            # made no observation, and reconciling it would mass-delete
            # promoted channels on a transient error. Attach-only event_sync
            # rules never appear here — their hard bypass is unchanged.
            promotion_reconcile_ids = results.pop(
                "event_sync_promotion_reconcile_rule_ids", set()
            )
            pass4_rules = list(rules)
            if promotion_reconcile_ids:
                pass4_rules.extend(
                    r for r in (event_sync_rules or [])
                    if r.id in promotion_reconcile_ids
                )
            await self._reconcile_orphans(
                pass4_rules, rule_channel_order, executor, execution, results,
                dry_run, settings=settings, planning=planning,
            )

            # =================================================================
            # Pass 5: Dummy EPG refresh + retry deferred assign_epg
            # =================================================================
            if executor._deferred_epg_assignments:
                logger.info(
                    "[AUTO-CREATE-ENGINE] Pass 5: %s deferred EPG assignments to retry",
                    len(executor._deferred_epg_assignments)
                )
                await self._refresh_dummy_epg_and_retry(
                    executor, results, epg_sources,
                    dry_run or not planning.allow_internal_side_effects,
                )

            # =================================================================
            # Pass 6: Batch probe streams queued by probe_streams actions
            # =================================================================
            # PR #1016 review item 4: fold the distinct-stream set into a
            # JSON-safe count before the result leaves the engine.
            results["pending_merge_stream_count"] = len(results.pop("pending_merge_stream_ids", set()))
            # GH #1018: likewise for the rows a previewed run would insert.
            results["pending_merge_new_row_count"] = len(
                results.pop("predicted_new_pending_merge_keys", set())
            )

            if results["probe_stream_ids"]:
                await self._batch_probe_streams(
                    results["probe_stream_ids"], streams, results,
                    dry_run or not planning.allow_internal_side_effects,
                )

            # Clean up non-serializable set before returning
            del results["probe_stream_ids"]

            # bd-sjdsq: finalize the bounded execution_log — appends the single
            # aggregate "…and N more" summary entry if it truncated.
            exec_log = results.get("execution_log")
            if isinstance(exec_log, BoundedExecutionLog):
                exec_log.finalize()
                log_retained = exec_log.retained_count
                log_truncated = exec_log.truncated_count
                results["execution_log_truncated"] = exec_log.truncated
            else:  # pragma: no cover — defensive; pipeline always sets the bounded list
                log_retained = len(exec_log or [])
                log_truncated = 0

            # bd-sjdsq OBSERVABILITY (SRE hard requirement): a peak-RSS line and
            # a run-size summary at completion so operators can see whether a run
            # blew up before it OOM-kills again. INFO level, [AUTO-CREATE] prefix.
            try:
                # ru_maxrss is in KiB on Linux.
                peak_rss_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
                logger.info(
                    "[AUTO-CREATE] Run peak RSS: %.1f MiB", peak_rss_mib
                )
            except Exception as e:  # pragma: no cover — getrusage is best-effort
                logger.debug("[AUTO-CREATE] Could not read peak RSS: %s", redact_log_diagnostic(str(e)))
            logger.info(
                "[AUTO-CREATE] Run size summary: streams_evaluated=%s "
                "streams_matched=%s channels_created=%s "
                "execution_log_retained=%s execution_log_truncated=%s "
                "capped=%s cap_would_create=%s",
                results.get("streams_evaluated", 0),
                results.get("streams_matched", 0),
                results.get("channels_created", 0),
                log_retained, log_truncated,
                results.get("capped", False),
                results.get("cap_would_create", 0),
            )

            # Drop the transient cap budget (not part of the API surface).
            results.pop("channel_cap", None)
            results.pop("event_window_departures", None)

            return results
        except BaseException:
            processing_failed = True
            raise
        finally:
            # Keep the original failure/cancellation if cleanup itself raises.
            # False returns are already logged by the existing flush helper.
            try:
                executor._flush_journal_buffer()
            except BaseException as flush_err:  # Preserve the primary unwinding error, even cancellation.
                logger.error(
                    "[AUTO-CREATE-ENGINE] Failed to flush buffered merge journal during pipeline cleanup: %s",
                    redact_exception(flush_err),
                )
                if not processing_failed:
                    raise

    # =========================================================================
    # Event Sync attach phase (bead ti939.2.1 — Phase 1B)
    # =========================================================================

    async def _fetch_event_sync_secondary_streams(
        self, config: dict, account_names: dict
    ) -> list:
        """Fetch one event_sync rule's secondary-group streams (paginated).

        Returns ``services.event_sync_resolver.SecondaryStream`` objects —
        the exact input shape the shared resolver (and therefore the preview
        endpoint) consumes. Groups whose channel-group name cannot be
        resolved are skipped loudly (mirrors the preview endpoint). The fetch
        is bounded by ``EVENT_SYNC_MAX_SECONDARY_STREAMS`` as a guard; the
        run is idempotent, so a truncated run picks up the rest next run.
        """
        from fastapi.concurrency import run_in_threadpool

        from services import event_sync_staleness
        from services.event_sync_resolver import SecondaryStream
        from stream_prober import extract_m3u_account_id

        # bead jqwfq Stage 1: previous-day stream-name membership per account
        # (latest pre-midnight M3USnapshot) — the same staleness signal the
        # preview computes, so run/preview parity holds on the flag. Sync DB
        # read → threadpool. Best-effort: a failed lookup means freshness
        # unknown (None flags), never a failed run — fail-open by design.
        stale_lookup: dict = {}
        try:
            stale_lookup = await run_in_threadpool(
                event_sync_staleness.previous_day_names,
                [aid for aid in account_names if aid is not None],
                event_sync_staleness.local_midnight_utc(),
            )
        except Exception as e:
            logger.warning(
                "[EVENT-SYNC] staleness lookup failed (%s) — stream-name "
                "freshness unknown for this run", redact_log_diagnostic(str(e)),
            )

        secondary_streams: list = []
        truncated = False
        # bead jiscc: iterate the provider-scoped secondary scopes. When a
        # scope carries an m3u_account_id, the stream fetch is filtered to that
        # provider (get_streams m3u_account=) — the same channel group can then
        # supply DIFFERENT providers' streams to different rules. m3u_account_id
        # None = the whole group (pre-provider-scope behavior).
        secondary_scopes = config.get("secondary") or [
            {"group_id": g, "m3u_account_id": None}
            for g in config["secondary_group_ids"]
        ]
        for scope in secondary_scopes:
            gid = scope["group_id"]
            provider_filter = scope.get("m3u_account_id")
            gname = await self.client._channel_group_name_for_id(gid)
            if not gname:
                logger.warning(
                    "[EVENT-SYNC] Secondary group %s has no resolvable "
                    "channel-group name; skipping fetch", gid,
                )
                continue
            if truncated:
                break
            page = 1
            while True:
                resp = await self.client.get_streams(
                    page=page, page_size=_EVENT_SYNC_FETCH_PAGE_SIZE,
                    channel_group_name=gname,
                    m3u_account=provider_filter,
                )
                batch = (
                    resp.get("results", []) if isinstance(resp, dict)
                    else (resp or [])
                )
                for s in batch:
                    # id guard beside the name guard (PR #616 review): a
                    # stream with a name but NO id would resolve normally and
                    # then append None to a master channel's stream list at
                    # attach time — skip it here instead.
                    if not s.get("name") or s.get("id") is None:
                        continue
                    account_id = extract_m3u_account_id(s.get("m3u_account"))
                    secondary_streams.append(SecondaryStream(
                        name=s["name"],
                        group_id=gid,
                        stream_id=s.get("id"),
                        provider=account_names.get(account_id),
                        # ti939.3.2: the review-queue fingerprint component
                        # (account ids are refresh-stable; stream ids are not).
                        provider_id=account_id,
                        is_custom=bool(s.get("is_custom")),
                        is_catchup=bool(s.get("is_catchup")),
                        # bead jqwfq: tri-state staleness signal — snapshot
                        # groups are keyed by group NAME.
                        name_seen_before_today=(
                            event_sync_staleness.name_seen_before_today(
                                stale_lookup, account_id, gname, s["name"],
                            )
                        ),
                    ))
                if len(secondary_streams) >= EVENT_SYNC_MAX_SECONDARY_STREAMS:
                    secondary_streams = secondary_streams[
                        :EVENT_SYNC_MAX_SECONDARY_STREAMS]
                    truncated = True
                    logger.warning(
                        "[EVENT-SYNC] Secondary stream fetch truncated at "
                        "%s streams (guard) — remaining streams will be "
                        "picked up by the next idempotent run",
                        EVENT_SYNC_MAX_SECONDARY_STREAMS,
                    )
                    break
                if not isinstance(resp, dict) or not resp.get("next"):
                    break
                page += 1

        # bead 6xxmp: optionally also fetch the MASTER group's own streams as
        # a secondary source (group_id = master_group_id). The resolver drops
        # the ones already attached to a master channel, so only a second
        # provider's unsynced streams in the same-named group survive. Mirrors
        # the secondary fetch above so preview and run see the same universe.
        if config.get("include_master_group_streams") and not truncated:
            master_group_id = config["master_group_id"]
            mgname = await self.client._channel_group_name_for_id(
                master_group_id
            )
            if not mgname:
                logger.warning(
                    "[EVENT-SYNC] Master group %s has no resolvable "
                    "channel-group name; skipping self-attach fetch",
                    master_group_id,
                )
            else:
                page = 1
                while True:
                    resp = await self.client.get_streams(
                        page=page, page_size=_EVENT_SYNC_FETCH_PAGE_SIZE,
                        channel_group_name=mgname,
                    )
                    batch = (
                        resp.get("results", []) if isinstance(resp, dict)
                        else (resp or [])
                    )
                    for s in batch:
                        if not s.get("name") or s.get("id") is None:
                            continue
                        account_id = extract_m3u_account_id(s.get("m3u_account"))
                        secondary_streams.append(SecondaryStream(
                            name=s["name"],
                            group_id=master_group_id,
                            stream_id=s.get("id"),
                            provider=account_names.get(account_id),
                            provider_id=account_id,
                            is_custom=bool(s.get("is_custom")),
                            is_catchup=bool(s.get("is_catchup")),
                            # bead jqwfq: same staleness signal for the
                            # master-group self-attach source.
                            name_seen_before_today=(
                                event_sync_staleness.name_seen_before_today(
                                    stale_lookup, account_id, mgname,
                                    s["name"],
                                )
                            ),
                        ))
                    if len(secondary_streams) >= EVENT_SYNC_MAX_SECONDARY_STREAMS:
                        secondary_streams = secondary_streams[
                            :EVENT_SYNC_MAX_SECONDARY_STREAMS]
                        logger.warning(
                            "[EVENT-SYNC] Secondary stream fetch truncated at "
                            "%s streams (guard, incl. master-group self-attach)"
                            " — remaining streams picked up next run",
                            EVENT_SYNC_MAX_SECONDARY_STREAMS,
                        )
                        break
                    if not isinstance(resp, dict) or not resp.get("next"):
                        break
                    page += 1
        return secondary_streams

    async def _resolve_event_sync_refresh_accounts(
        self, config: dict, provider_cache: dict
    ) -> set[int]:
        """Resolve a rule's scopes to the M3U account ids to pre-refresh (y8yby).

        The rule's master + secondary scopes each identify a channel group and,
        optionally, the ONE provider account that scope draws from:

        * a provider-scoped scope (``m3u_account_id`` set) → that account id
          directly;
        * a whole-group scope (``m3u_account_id`` None) → EVERY provider
          account that carries that channel group, resolved via
          ``get_m3u_group_settings_by_provider()`` (keyed by
          ``(m3u_account_id, channel_group_id)``).

        The master group is always included (its provider(s) back the master
        channels, and with ``include_master_group_streams`` it is also a stream
        source). Account ids are deduped. The by-provider settings map is
        fetched at most once per phase via ``provider_cache``.
        """
        master = config.get("master") or {
            "group_id": config.get("master_group_id"), "m3u_account_id": None,
        }
        secondary = config.get("secondary") or [
            {"group_id": g, "m3u_account_id": None}
            for g in config.get("secondary_group_ids", [])
        ]

        account_ids: set[int] = set()
        whole_group_ids: set[int] = set()
        for scope in [master, *secondary]:
            pid = scope.get("m3u_account_id")
            gid = scope.get("group_id")
            if pid is not None:
                account_ids.add(pid)
            elif gid is not None:
                whole_group_ids.add(gid)

        if whole_group_ids:
            by_provider = provider_cache.get("by_provider")
            if by_provider is None:
                try:
                    by_provider = (
                        await self.client.get_m3u_group_settings_by_provider()
                    )
                except Exception as e:
                    logger.warning(
                        "[EVENT-SYNC] Pre-refresh: failed to resolve provider "
                        "accounts for whole-group scopes (%s) — those groups' "
                        "providers will not be pre-refreshed", redact_log_diagnostic(str(e)),
                    )
                    by_provider = {}
                provider_cache["by_provider"] = by_provider
            for key in by_provider:
                # key is (m3u_account_id, channel_group_id).
                acc_id, group_id = key
                if group_id in whole_group_ids and acc_id is not None:
                    account_ids.add(acc_id)

        return account_ids

    async def _prerefresh_event_sync_providers(
        self, rule, config: dict, results: dict, provider_cache: dict
    ) -> None:
        """Pre-refresh a rule's M3U providers before a manual run (bead y8yby).

        Resolves the rule's master + secondary scopes to their backing M3U
        account ids and refreshes exactly those via the existing
        ``M3URefreshTask`` (``account_ids=[...]``) — synchronous refresh-then-
        run. **Best-effort**: a single failed account (or a wholesale failure)
        WARNs and records a run warning but never aborts the run — the run
        proceeds against current data, mirroring the M3U refresh watermark's
        partial-success behavior. Progress + outcome ride the execution log.

        Manual-run-only: the caller gates this out of the unattended auto-run
        path (that path already runs after a refresh).
        """
        account_ids = await self._resolve_event_sync_refresh_accounts(
            config, provider_cache
        )
        if not account_ids:
            logger.warning(
                "[EVENT-SYNC] Rule '%s' (id=%s): refresh_providers_before_run "
                "is on but no M3U provider accounts could be resolved from its "
                "scopes — skipping pre-refresh, running against current data",
                rule.name, rule.id,
            )
            results["event_sync_warnings"].append({
                "type": "event_sync_prerefresh_no_accounts",
                "rule_id": rule.id,
                "rule_name": rule.name,
                "message": (
                    f"event_sync rule '{rule.name}': 'refresh providers "
                    f"before run' is on but no M3U provider accounts could be "
                    f"resolved from the rule's groups — the run proceeded "
                    f"without a pre-refresh, against current data."
                ),
            })
            return

        ids = sorted(account_ids)
        logger.info(
            "[EVENT-SYNC] Rule '%s' (id=%s): pre-refreshing %d M3U provider "
            "account(s) before run: %s",
            rule.name, rule.id, len(ids), ids,
        )
        results["execution_log"].append({
            "stream_id": None,
            "stream_name": (
                f"[EVENT-SYNC] {rule.name}: refreshing "
                f"{len(ids)} M3U provider(s) before run"
            ),
            "m3u_account_id": None,
            "rules_evaluated": [],
            "actions_executed": [{
                "type": "event_sync_prerefresh",
                "description": (
                    f"Refreshing {len(ids)} M3U provider account(s) "
                    f"{ids} before running rule '{rule.name}'"
                ),
            }],
        })

        from tasks.m3u_refresh import M3URefreshTask
        task = M3URefreshTask()
        task.update_config({"account_ids": ids, "skip_inactive": True})
        try:
            task_result = await task.execute()
        except Exception as e:
            refresh_error = _engine_error(
                e, "pre-run provider refresh failed",
                log_tag=f"[EVENT-SYNC] Rule '{rule.name}' (id={rule.id}):",
                level=logging.WARNING,
            )
            results["event_sync_warnings"].append({
                "type": "event_sync_prerefresh_failed",
                "rule_id": rule.id,
                "rule_name": rule.name,
                "message": (
                    f"event_sync rule '{rule.name}': {refresh_error} The run "
                    f"proceeded against current data (best-effort)."
                ),
            })
            return

        ok = getattr(task_result, "success_count", 0) or 0
        failed = getattr(task_result, "failed_count", 0) or 0
        details = getattr(task_result, "details", None) or {}
        errors = details.get("errors", []) if isinstance(details, dict) else []
        if failed:
            logger.warning(
                "[EVENT-SYNC] Rule '%s' (id=%s): pre-refresh partial success "
                "(%d ok, %d failed) — best-effort, running against current "
                "data. Errors: %s",
                rule.name, rule.id, ok, failed, errors,
            )
            results["event_sync_warnings"].append({
                "type": "event_sync_prerefresh_partial",
                "rule_id": rule.id,
                "rule_name": rule.name,
                "ok": ok,
                "failed": failed,
                "message": (
                    f"event_sync rule '{rule.name}': pre-run provider refresh "
                    f"partially failed ({ok} refreshed, {failed} failed) — "
                    f"the run proceeded against current data (best-effort). "
                    f"{'; '.join(str(x) for x in errors)}"
                ),
            })
        results["execution_log"].append({
            "stream_id": None,
            "stream_name": (
                f"[EVENT-SYNC] {rule.name}: provider pre-refresh complete"
            ),
            "m3u_account_id": None,
            "rules_evaluated": [],
            "actions_executed": [{
                "type": "event_sync_prerefresh_result",
                "description": (
                    f"Pre-run provider refresh complete: {ok} refreshed"
                    + (f", {failed} failed (best-effort)" if failed else "")
                ),
            }],
        })

    async def _run_event_sync_rules(
        self,
        event_sync_rules: list,
        executor: "ActionExecutor",
        results: dict,
        dry_run: bool,
        triggered_by: str,
        channels_touched_ids: set,
        rule_channel_order_streams: dict = None,
        stream_m3u_map: dict = None,
        rule_channel_order: dict = None,
        plan_only: bool = False,
        skip_prerefresh: bool = False,
        custom_stream_ids: set[int] = None,
        catchup_stream_ids: set[int] = None,
        stream_metadata_known_ids: set[int] = None,
        settings=None,
        execution_id: int | None = None,
    ) -> None:
        """Execute the event_sync attach phase (bead ti939.2.1 — Phase 1B).

        For each event_sync rule cleared by ``run_pipeline``'s manual-run
        gate: re-validate the stored config (a config predating a schema rail
        must not run under stale semantics), fetch the secondary groups'
        streams, and hand off to ``executor.execute_event_sync_rule`` — which
        resolves through ``services.event_sync_resolver.resolve_event_sync``,
        the SAME function the preview endpoint calls (dry-run parity by
        construction), and attaches via the existing merge internals.

        Per rule this phase writes: per-attach execution-log entries, the
        operator's one-line drift detector
        ("event_sync: X attached, Y ambiguous skipped, Z unmatched, W parse
        failures") into the execution log, a structured summary into
        ``results["event_sync"]``, and cap-overage / invalid-config warnings
        into ``results["event_sync_warnings"]`` (persisted onto the execution
        record by ``run_pipeline``).

        NEVER: creates/deletes channels, touches managed_channel_ids, or
        toggles Dispatcharr group settings — with ONE sanctioned, strictly
        opt-in exception (bead ti939.4.1): a rule whose config carries
        ``promote_unmatched: true`` CREATES ECM-managed channels for
        unmatched secondary-only events in its dedicated
        ``promote_target_group_id`` group, registers exactly those promoted
        channels in ``rule_channel_order`` (the managed set), and thereby
        opts into Pass 4 orphan reconciliation for them. Master-group
        channels stay Dispatcharr-owned and can never enter the managed set
        (the promotion lookup is scoped to the target group; this method
        re-asserts the invariant when registering).

        Pass 3.5 participation (bead io0tv): when the caller supplies
        ``rule_channel_order_streams``, each rule registers the master
        channels its attaches touched — INCLUDING idempotent already-attached
        no-ops — so a rule with ``stream_sort_field`` set (e.g.
        ``provider_order``) reorders its masters' streams on EVERY run, not
        only runs that performed a new attach (ordering heals after the
        operator changes M3U account priorities). ``stream_m3u_map`` is
        extended with provider ids from the secondary fetch (which still
        contains streams attached on PRIOR runs — they stay resident in
        their secondary groups) plus one bulk ``get_streams_by_ids`` read
        for the masters' own uncovered streams, so provider_order scoring
        sees every stream on the channel. Rules without a
        ``stream_sort_field`` register too but Pass 3.5 no-ops them —
        pre-feature rules keep append-only attach semantics unchanged.

        Unattended (watermark-triggered, ti939.3.1) calls add three gates on
        top of the manual path, each pinned by its own test:

        * **Per-rule trigger gate** — only rules whose config carries the
          explicit ``auto_run: true`` opt-in run; the rest are refused here
          even if a caller bypassed ``run_pipeline``'s routing.
        * **Circuit breaker (bead ixujz)** — a tripped run-on-refresh
          breaker (or the break-glass env var) refuses the WHOLE unattended
          phase before any fetch or write; manual runs are never gated (they
          are the recovery surface).
        * **Pre-flight (fail-closed)** — each opted-in rule's Dispatcharr
          group settings are checked (master auto-sync ON, secondaries OFF);
          on failure the rule is skipped with a persisted
          ``event_sync_preflight_failed`` warning that the watermark task
          turns into a notification. Manual runs never pre-flight here — the
          operator's preview carries the pre-flight surface.
        """
        from channel_pipeline_schema import validate_event_sync_config

        if custom_stream_ids is None:
            custom_stream_ids = set()
        if catchup_stream_ids is None:
            catchup_stream_ids = set()
        if stream_metadata_known_ids is None:
            stream_metadata_known_ids = set()

        # Defense in depth (the braces to run_pipeline's belt): re-apply the
        # per-rule trigger gate. A future caller that reaches this phase
        # directly can still only run manually-triggered rules or explicitly
        # opted-in rules on the watermark trigger — never anything else.
        allowed_rules = []
        for rule in event_sync_rules:
            if event_sync_trigger_allowed(
                    triggered_by, rule.get_event_sync_config()):
                allowed_rules.append(rule)
            else:
                logger.warning(
                    "[EVENT-SYNC] Attach phase invoked with triggered_by=%r "
                    "— refusing event_sync rule '%s' (id=%s): not an allowed "
                    "trigger for this rule (manual-run-only unless "
                    "event_sync_config.auto_run is true)",
                    triggered_by, rule.name, rule.id,
                )
        if not allowed_rules:
            return
        event_sync_rules = allowed_rules

        unattended = triggered_by not in EVENT_SYNC_ALLOWED_TRIGGERS
        if unattended:
            # bead ixujz: a tripped circuit breaker must gate the event_sync
            # auto-run chain too. The watermark task already checks this at
            # the top of its tick (belt); this check covers any direct
            # unattended caller (braces). Lazy import — ONE definition of
            # the breaker semantics lives in tasks/channel_pipeline.py
            # (persisted flag + ECM_DISABLE_RUN_ON_REFRESH break-glass),
            # read FRESH here for the same reason it is there: the breaker
            # scenario is a restart, so a cached value is wrong.
            from tasks.channel_pipeline import _run_on_refresh_suppressed
            suppressed, reason = _run_on_refresh_suppressed()
            if suppressed:
                logger.warning(
                    "[EVENT-SYNC] Unattended attach phase SUPPRESSED (%s) — "
                    "refusing %s opted-in event_sync rule(s). Manual runs "
                    "remain available; clear the circuit breaker via POST "
                    "/api/channel-pipeline/reset-circuit-breaker to restore "
                    "auto-runs.",
                    reason, len(event_sync_rules),
                )
                results.setdefault("event_sync_warnings", []).append({
                    "type": "event_sync_auto_run_suppressed",
                    "reason": reason,
                    "message": (
                        f"event_sync auto-run suppressed ({reason}): "
                        f"{len(event_sync_rules)} opted-in rule(s) did not "
                        f"run. Manual runs are unaffected; clear the "
                        f"circuit breaker to restore unattended runs."
                    ),
                })
                return

        results.setdefault("event_sync", [])
        results.setdefault("event_sync_warnings", [])

        # bead y8yby: per-phase cache for the (m3u_account, group) settings map
        # used to resolve whole-group scopes to their backing provider accounts
        # for the optional pre-refresh-on-run step. Filled lazily on first use.
        prerefresh_provider_cache: dict = {}

        # bead yjchp: cross-rule context for the unattended pre-flight —
        # when a failing secondary group is ANOTHER enabled event_sync
        # rule's MASTER, the failure message must not advise disabling
        # auto_channel_sync (masters require it ON). Loaded once per phase
        # from ALL enabled rules, not just this run's rules — the
        # conflicting rule may not be opted into auto_run and so may be
        # absent from ``event_sync_rules``. Best-effort: a load failure
        # falls back to the untailored (still-correct check id) messages.
        all_enabled_rules: list = []
        if unattended:
            try:
                all_enabled_rules = await self._load_rules()
            except Exception as e:
                logger.warning(
                    "[EVENT-SYNC] Failed to load rules for cross-rule "
                    "pre-flight context (%s) — pre-flight messages fall "
                    "back to the generic advice", redact_log_diagnostic(str(e)),
                )

        # Provider display names, fetched once for the whole phase.
        try:
            accounts = await self.client.get_m3u_accounts() or []
        except Exception as e:
            logger.warning(
                "[EVENT-SYNC] Failed to fetch M3U accounts for provider "
                "names (journal provenance will carry provider=None): %s",
                redact_log_diagnostic(str(e)),
            )
            accounts = []
        account_names = {a.get("id"): a.get("name") for a in accounts}

        # Channel Group Override resolution (bead override): master channels
        # for an auto-synced SOURCE group live in its override TARGET group.
        # Fetch settings ONCE for the whole phase so each rule's master fetch
        # follows the override instead of coming back empty.
        from services.event_sync_preflight import (
            resolve_effective_master_group_id,
            resolve_master_stream_group_ids,
        )
        try:
            all_group_settings = await self.client.get_all_m3u_group_settings()
        except Exception as e:
            logger.warning(
                "[EVENT-SYNC] Failed to fetch group settings for override "
                "resolution (%s) — master fetch uses the configured group id "
                "as-is", redact_log_diagnostic(str(e)),
            )
            all_group_settings = {}

        for rule in event_sync_rules:
            if execution_id is not None:
                await self._persist_selected_rule_checkpoints(
                    execution_id, [{"rule_id": rule.id, "status": "running"}],
                )
            config = rule.get_event_sync_config()
            errors = (
                ["event_sync_config is missing or corrupt"]
                if config is None else validate_event_sync_config(config)
            )
            if errors:
                # Loud skip: a stored config that no longer validates must
                # surface as a warning, never run under stale semantics and
                # never silently disappear from the run.
                logger.warning(
                    "[EVENT-SYNC] Rule '%s' (id=%s): config failed "
                    "re-validation; skipped: %s",
                    rule.name, rule.id, errors,
                )
                results["event_sync_warnings"].append({
                    "type": "event_sync_invalid_config",
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "message": (
                        f"event_sync rule '{rule.name}' skipped: stored "
                        f"config failed re-validation ({'; '.join(errors)})"
                    ),
                })
                if execution_id is not None:
                    await self._persist_selected_rule_checkpoints(
                        execution_id,
                        self._selected_rule_outcomes([rule], results),
                    )
                continue
            if not config.get("enabled", True):
                logger.info(
                    "[EVENT-SYNC] Rule '%s' (id=%s): event_sync_config."
                    "enabled is false — skipped", rule.name, rule.id,
                )
                if execution_id is not None:
                    await self._persist_selected_rule_checkpoints(
                        execution_id, [{
                            "rule_id": rule.id,
                            "status": "skipped",
                            "attach_count": 0,
                            "error_count": 0,
                            "skip_reason": "Event Sync rule is disabled",
                        }],
                    )
                continue

            if unattended:
                # ti939.3.1: unattended runs pre-flight the Dispatcharr
                # group settings and FAIL CLOSED — no operator is watching,
                # so a rule whose preconditions cannot be verified (master
                # auto-sync OFF, missing group, or the check itself failing)
                # is skipped with a persisted warning the task layer turns
                # into a notification. Manual runs never pre-flight here;
                # the preview is the operator's pre-flight surface.
                from services.event_sync_preflight import (
                    build_event_sync_master_rule_lookup,
                    check_event_sync_group_settings,
                )
                try:
                    preflight = await check_event_sync_group_settings(
                        self.client, config,
                        other_master_rules=build_event_sync_master_rule_lookup(
                            all_enabled_rules, exclude_rule_id=rule.id
                        ),
                        # Names for the operator-facing messages (ly1ns).
                        group_names={
                            g.get("id"): g.get("name")
                            for g in (self._existing_groups or [])
                            if isinstance(g, dict)
                        },
                    )
                except Exception as e:
                    preflight = {
                        "ok": False,
                        "failures": [],
                        "error": _engine_error(
                            e, "pre-flight check failed",
                            log_tag=f"[EVENT-SYNC] Rule '{rule.name}' (id={rule.id}):",
                            level=logging.WARNING,
                        ),
                    }
                if not preflight["ok"]:
                    failure_text = "; ".join(
                        f["message"] for f in preflight["failures"]
                    ) or preflight.get("error") or "pre-flight check failed."
                    logger.warning(
                        "[EVENT-SYNC] Rule '%s' (id=%s): unattended "
                        "pre-flight failed; rule skipped this run: %s",
                        rule.name, rule.id, failure_text,
                    )
                    results["event_sync_warnings"].append({
                        "type": "event_sync_preflight_failed",
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "failures": preflight["failures"],
                        "message": (
                            f"event_sync rule '{rule.name}' skipped on the "
                            f"unattended run: pre-flight failed — "
                            f"{failure_text} Fix the Dispatcharr group "
                            f"settings in M3U Manager or via the rule "
                            f"editor's confirmed Fix button (ECM never "
                            f"toggles auto_channel_sync unattended); the "
                            f"rule runs again on the next refresh."
                        ),
                    })
                    if execution_id is not None:
                        await self._persist_selected_rule_checkpoints(
                            execution_id,
                            self._selected_rule_outcomes([rule], results),
                        )
                    continue

            # bead y8yby: optional pre-refresh of the rule's M3U providers
            # before a MANUAL run (live Run AND dry-run Test), so the match
            # runs against fresh provider data — closing the refresh-ordering
            # staleness window. NEVER on the unattended auto-run path: that
            # path already fires right after an M3U refresh, so pre-refreshing
            # there would be circular. Best-effort: a failed provider refresh
            # warns but the run PROCEEDS against current data (mirrors the M3U
            # refresh watermark's partial-success posture). Runs before the
            # secondary fetch below so the fetch sees post-refresh streams.
            if (
                not unattended and config.get("refresh_providers_before_run")
                and not skip_prerefresh
            ):
                await self._prerefresh_event_sync_providers(
                    rule, config, results, prerefresh_provider_cache
                )

            try:
                secondary_streams = (
                    await self._fetch_event_sync_secondary_streams(
                        config, account_names
                    )
                )
            except Exception as e:
                fetch_error = _engine_error(
                    e, "secondary stream fetch failed",
                    log_tag=f"[EVENT-SYNC] Rule '{rule.name}' (id={rule.id}) skipped:",
                    level=logging.WARNING,
                )
                results["event_sync_warnings"].append({
                    "type": "event_sync_fetch_failed",
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "message": (
                        f"event_sync rule '{rule.name}' skipped: {fetch_error}"
                    ),
                })
                if execution_id is not None:
                    await self._persist_selected_rule_checkpoints(
                        execution_id,
                        self._selected_rule_outcomes([rule], results),
                    )
                continue

            # ti939.3.2: load the rule's prior review decisions
            # (fingerprint-keyed accepts/rejects) — an INPUT to the shared
            # resolver for BOTH live and dry runs, so dry-run classification
            # stays byte-identical to the live run it predicts.
            from services.event_sync_exclusion_store import (
                load_exclusion_keys,
            )
            from services.event_sync_review_store import (
                load_review_decisions,
            )
            decisions = None
            exclusions = None
            try:
                db = get_session()
                try:
                    decisions = load_review_decisions(db, rule.id)
                    # ti939.3.5: operator never-attach exclusions ride the
                    # same load so run and preview consult the same set.
                    exclusions = load_exclusion_keys(db, rule.id)
                finally:
                    db.close()
            except Exception as e:
                logger.warning(
                    "[EVENT-SYNC] Rule '%s' (id=%s): failed to load review "
                    "decisions/exclusions (%s) — running without them; "
                    "accepted pairings will not auto-attach and operator "
                    "exclusions will not suppress this run",
                    rule.name, rule.id, redact_log_diagnostic(str(e)),
                )

            effective_master_group_id = resolve_effective_master_group_id(
                all_group_settings, config["master_group_id"]
            )
            # bead g73sm: the groups the master channels' auto-sync streams
            # live in, for Pass 3.5's master-stream pin.
            self._event_sync_master_stream_group_ids[rule.id] = (
                resolve_master_stream_group_ids(
                    all_group_settings, config["master_group_id"]
                )
            )
            exec_ctx = ExecutionContext(dry_run=dry_run)
            summary = await executor.execute_event_sync_rule(
                rule.id, rule.name, config, secondary_streams, exec_ctx,
                decisions=decisions,
                effective_master_group_id=effective_master_group_id,
                exclusions=exclusions,
                rule_created_at=rule.created_at.isoformat() if isinstance(rule.created_at, datetime) else None,
            )

            # ti939.3.2: persist the run's ambiguous pairings as pending
            # review rows — live runs only (a dry run mutates nothing; it
            # reports the would-enqueue count instead). Dedup against
            # pending AND answered fingerprints is DB-enforced by the
            # unique fingerprint index + the store's status check.
            review_payloads = summary.pop("review_candidates", [])
            if plan_only and review_payloads:
                results.setdefault("planned_review_candidates", []).append({
                    "rule_id": rule.id,
                    "candidates": review_payloads,
                })
            summary["review_enqueued"] = 0
            summary["review_refreshed"] = 0
            summary["review_would_enqueue"] = (
                len(review_payloads) if dry_run else 0
            )
            if review_payloads and not dry_run and not plan_only:
                from services.event_sync_review import (
                    MAX_REVIEW_ENQUEUE_PER_RUN,
                )
                from services.event_sync_review_store import (
                    enqueue_review_candidates,
                )
                if len(review_payloads) > MAX_REVIEW_ENQUEUE_PER_RUN:
                    overflow = (
                        len(review_payloads) - MAX_REVIEW_ENQUEUE_PER_RUN
                    )
                    review_payloads = review_payloads[
                        :MAX_REVIEW_ENQUEUE_PER_RUN]
                    logger.warning(
                        "[EVENT-SYNC] Rule '%s' (id=%s): review enqueue "
                        "capped at %s this run (%s deferred) — runs are "
                        "idempotent, the remainder re-surfaces next run",
                        rule.name, rule.id, MAX_REVIEW_ENQUEUE_PER_RUN,
                        overflow,
                    )
                    results["event_sync_warnings"].append({
                        "type": "event_sync_review_enqueue_capped",
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "cap": MAX_REVIEW_ENQUEUE_PER_RUN,
                        "overage": overflow,
                        "message": (
                            f"event_sync rule '{rule.name}': review-queue "
                            f"enqueue capped at "
                            f"{MAX_REVIEW_ENQUEUE_PER_RUN} pairings this "
                            f"run ({overflow} deferred to the next run). "
                            f"A cap this size usually means a broken parse "
                            f"pattern — check the preview."
                        ),
                    })
                try:
                    db = get_session()
                    try:
                        counts = enqueue_review_candidates(
                            db, rule.id, review_payloads
                        )
                    finally:
                        db.close()
                    summary["review_enqueued"] = counts["enqueued"]
                    summary["review_refreshed"] = counts["refreshed"]
                except Exception as e:
                    enqueue_error = _engine_error(
                        e, "failed to enqueue ambiguous matches for review",
                        log_tag=f"[EVENT-SYNC] Rule '{rule.name}' (id={rule.id}):",
                        level=logging.WARNING,
                    )
                    results["event_sync_warnings"].append({
                        "type": "event_sync_review_enqueue_failed",
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "message": (
                            f"event_sync rule '{rule.name}': {enqueue_error} "
                            f"The ambiguous matches were skipped and not "
                            f"queued this run."
                        ),
                    })

            # Aggregate the executor context exactly like Pass 2 does so
            # streams_merged / channels_touched / modified_entities (legacy
            # rollback state) stay consistent across every merge path.
            results["streams_merged"] += exec_ctx.streams_merged
            results["streams_skipped"] += exec_ctx.streams_skipped
            results["modified_entities"].extend(exec_ctx.modified_entities)
            # bead ti939.4.1: promotion is the only event_sync path that
            # creates channels; for every other rule these are 0/empty, so
            # the aggregation is a no-op (AC-1 byte-identical). setdefault
            # tolerates direct callers (tests) that pass a minimal results
            # dict without the standard-run keys.
            results.setdefault("created_entities", []).extend(
                exec_ctx.created_entities
            )
            results["channels_created"] = (
                results.get("channels_created", 0) + exec_ctx.channels_created
            )
            channels_touched_ids.update(exec_ctx.merged_channel_ids)
            results["rule_match_counts"][rule.id] = summary["attached"]

            # Per-attach execution-log entries (bounded by the shared
            # BoundedExecutionLog chokepoint).
            attach_entries = summary.pop("attach_entries")
            for entry in attach_entries:
                match = entry.get("match") or {}
                results["execution_log"].append({
                    "stream_id": match.get("secondary_stream_id"),
                    "stream_name": match.get("secondary_stream_name"),
                    "m3u_account_id": None,
                    "rules_evaluated": [],
                    "actions_executed": [entry],
                })
                if dry_run:
                    results["dry_run_results"].append({
                        "stream_id": match.get("secondary_stream_id"),
                        "stream_name": match.get("secondary_stream_name"),
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "action": entry["description"],
                        "would_create": False,
                        "would_modify": not entry.get("skipped", False),
                    })

            # =============================================================
            # Unmatched-stream promotion (bead ti939.4.1) — present on the
            # summary ONLY when the rule's config opted in, so everything
            # in this block is unreachable for promotion-less rules.
            # =============================================================
            promotion = summary.get("promotion")
            if promotion is not None:
                # Execution-log + dry-run rows per promotion entry (the
                # bounded-log chokepoint applies, mirroring attach entries).
                for entry in promotion.pop("promote_entries"):
                    match = entry.get("match") or {}
                    results["execution_log"].append({
                        "stream_id": match.get("secondary_stream_id"),
                        "stream_name": match.get("secondary_stream_name"),
                        "m3u_account_id": None,
                        "rules_evaluated": [],
                        "actions_executed": [entry],
                    })
                    if dry_run:
                        results["dry_run_results"].append({
                            "stream_id": match.get("secondary_stream_id"),
                            "stream_name": match.get("secondary_stream_name"),
                            "rule_id": rule.id,
                            "rule_name": rule.name,
                            "action": entry["description"],
                            "would_create": entry["type"] == "event_sync_promote"
                                             and not entry.get("skipped", False),
                            "would_modify": not entry.get("skipped", False),
                        })

                # Register the promoted channels as THIS rule's managed set
                # (the "current" side of Pass 4 reconciliation). INVARIANT
                # (dedicated test): the managed set contains ONLY channels
                # in the promotion target group — a Dispatcharr-owned
                # master can never leak in. The executor's scoped lookup
                # already guarantees this; re-assert here so a future bug
                # upstream turns into a loud WARN + drop, never a Pass 4
                # delete of a channel ECM does not own.
                if rule_channel_order is not None:
                    target_gid = promotion.get("target_group_id")
                    order_list = rule_channel_order[rule.id]
                    for cid in promotion["channel_ids"]:
                        ch = executor._channel_by_id.get(cid) or {}
                        if ch.get("channel_group_id") != target_gid:
                            logger.warning(
                                "[EVENT-SYNC] Rule '%s' (id=%s): promoted "
                                "channel id=%s is NOT in the promotion "
                                "target group %s — REFUSING to register it "
                                "in the managed set (ownership invariant)",
                                rule.name, rule.id, cid, target_gid,
                            )
                            continue
                        if cid not in order_list:
                            order_list.append(cid)
                    # Mark this rule as reconcile-eligible THIS run: the
                    # promotion pass ran to completion, so an empty managed
                    # set means "no justifying stream observed" (delete is
                    # correct), not "the rule never got to look" (fetch
                    # failure / invalid config / disabled — those `continue`
                    # above and never reach here, so Pass 4 must not
                    # reconcile them; a transient fetch failure must never
                    # mass-delete promoted channels).
                    results.setdefault(
                        "event_sync_promotion_reconcile_rule_ids", set()
                    ).add(rule.id)

                # Cap-overage warning surface (mirrors event_sync_attach_
                # capped).
                if promotion["capped"]:
                    promote_cap_message = (
                        f"event_sync rule '{rule.name}': per-run promotion "
                        f"cap ({promotion['cap']}) reached — "
                        f"{promotion['cap_overage']} unmatched event(s) "
                        f"were NOT promoted this run. Promotion is "
                        f"idempotent: run again to continue, or raise "
                        f"max_promote_per_run on the rule."
                    )
                    results["event_sync_warnings"].append({
                        "type": "event_sync_promote_capped",
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "cap": promotion["cap"],
                        "overage": promotion["cap_overage"],
                        "message": promote_cap_message,
                    })
                    results["execution_log"].append({
                        "stream_id": None,
                        "stream_name": (
                            f"[EVENT-SYNC] {rule.name}: promotion cap reached"
                        ),
                        "m3u_account_id": None,
                        "rules_evaluated": [],
                        "actions_executed": [{
                            "type": "event_sync_promote_capped",
                            "description": promote_cap_message,
                            "success": True,
                            "entity_id": None,
                            "error": None,
                        }],
                    })

            # bead io0tv: register this rule's touched master channels for
            # Pass 3.5 stream reorder. Two sources, unioned:
            # * exec_ctx.merged_channel_ids — masters that received a REAL
            #   attach this run (the add_result chokepoint; live and dry-run);
            # * skipped attach_entries — masters whose stream was ALREADY
            #   attached (idempotent no-op). Registering these too means a
            #   stream_sort_field rule re-heals ordering on every run, not
            #   only on runs that performed a new attach (attach is
            #   idempotent, so steady-state runs are mostly no-ops).
            # Dedupe preserves first-seen order (same pattern as Pass 2's
            # rule_channel_order_streams append).
            if rule_channel_order_streams is not None:
                order_list = rule_channel_order_streams.setdefault(rule.id, [])
                reorder_cids = list(exec_ctx.merged_channel_ids)
                reorder_cids.extend(
                    entry["entity_id"] for entry in attach_entries
                    if entry.get("success") and entry.get("entity_id") is not None
                )
                for cid in reorder_cids:
                    if cid not in order_list:
                        order_list.append(cid)

                # Dispatcharr metadata coverage for direct provider-dependent
                # sorts and active Smart Sort metadata criteria. The secondary
                # fetch already carries this data for every secondary-group
                # stream, including streams attached on prior runs.
                if stream_m3u_map is not None:
                    for s in secondary_streams:
                        if s.stream_id is not None:
                            stream_metadata_known_ids.add(s.stream_id)
                            if s.is_custom:
                                custom_stream_ids.add(s.stream_id)
                            if s.is_catchup:
                                catchup_stream_ids.add(s.stream_id)
                        if s.stream_id is not None \
                                and s.stream_id not in stream_m3u_map:
                            stream_m3u_map[s.stream_id] = s.provider_id

                    field = (
                        getattr(rule, "stream_sort_field", None) or ""
                    ).strip()
                    quality_uses_provider = (
                        field == "quality"
                        and getattr(
                            rule, "quality_m3u_tie_break_enabled", True
                        ) is not False
                    )
                    smart_sort_uses_metadata = (
                        field == "smart_sort"
                        and bool(
                            _configured_stream_metadata_criteria(settings)
                        )
                    )
                    needs_master_metadata = (
                        field == "provider_order"
                        or quality_uses_provider
                        or smart_sort_uses_metadata
                    )

                    # Master-provider streams are absent from the secondary
                    # fetch unless include_master_group_streams is enabled.
                    # Resolve them in one bulk read only when the selected sort
                    # uses Dispatcharr-backed metadata.
                    if needs_master_metadata:
                        uncovered: list[int] = []
                        for cid in order_list:
                            ch = executor._channel_by_id.get(cid) or {}
                            for s in ch.get("streams", []) or []:
                                sid = s["id"] if isinstance(s, dict) else s
                                if sid is not None \
                                        and sid not in stream_m3u_map \
                                        and sid not in uncovered:
                                    uncovered.append(sid)
                        if uncovered:
                            try:
                                from stream_prober import extract_m3u_account_id
                                fetched = await self.client.get_streams_by_ids(
                                    uncovered
                                )
                                for s in fetched or []:
                                    sid = s.get("id", s.get("stream_id"))
                                    if sid is not None:
                                        sid = int(sid)
                                        stream_metadata_known_ids.add(sid)
                                        if s.get("is_custom"):
                                            custom_stream_ids.add(sid)
                                        if s.get("is_catchup"):
                                            catchup_stream_ids.add(sid)
                                    if sid is not None \
                                            and sid not in stream_m3u_map:
                                        stream_m3u_map[sid] = (
                                            extract_m3u_account_id(
                                                s.get("m3u_account")
                                            )
                                        )
                            except Exception as e:
                                logger.warning(
                                    "[EVENT-SYNC] Rule '%s' (id=%s): failed to "
                                    "resolve M3U accounts for %s master "
                                    "stream(s) (%s) — they score priority 0 "
                                    "in this run's stream reorder",
                                    rule.name, rule.id, len(uncovered),
                                    redact_log_diagnostic(str(e)),
                                )

            # Attach-cap overage: WARN surface on the execution record
            # (the executor already logger.warning'd when the cap tripped).
            if summary["capped"]:
                cap_message = (
                    f"event_sync rule '{rule.name}': per-run attach cap "
                    f"({summary['cap']}) reached — {summary['cap_overage']} "
                    f"would-attach stream(s) were NOT attached this run. "
                    f"event_sync is idempotent: run it again to continue, "
                    f"or raise max_attach_per_run on the rule."
                )
                results["event_sync_warnings"].append({
                    "type": "event_sync_attach_capped",
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "cap": summary["cap"],
                    "overage": summary["cap_overage"],
                    "message": cap_message,
                })
                results["execution_log"].append({
                    "stream_id": None,
                    "stream_name": f"[EVENT-SYNC] {rule.name}: attach cap reached",
                    "m3u_account_id": None,
                    "rules_evaluated": [],
                    "actions_executed": [{
                        "type": "event_sync_capped",
                        "description": cap_message,
                        "success": True,
                        "entity_id": None,
                        "error": None,
                    }],
                })

            # The operator's one-line drift detector — a silently broken
            # parse pattern must be visible in one line within a day.
            summary_line = (
                f"event_sync: {summary['attached']} attached, "
                f"{summary['ambiguous_skipped']} ambiguous skipped, "
                f"{summary['unmatched']} unmatched, "
                f"{summary['parse_failed']} parse failures"
            )
            extras = []
            if summary["already_attached"]:
                extras.append(f"{summary['already_attached']} already attached")
            # ti939.3.2 review-queue extras: queue-driven attaches and
            # newly queued questions must be visible in the one-line drift
            # detector too.
            if summary.get("queue_attached"):
                extras.append(
                    f"{summary['queue_attached']} via review queue"
                )
            if summary.get("review_enqueued"):
                extras.append(
                    f"{summary['review_enqueued']} queued for review"
                )
            if summary.get("review_would_enqueue"):
                extras.append(
                    f"{summary['review_would_enqueue']} would queue for review"
                )
            if summary.get("rejected_suppressed"):
                extras.append(
                    f"{summary['rejected_suppressed']} suppressed by "
                    f"rejected reviews"
                )
            # ti939.3.5: operator never-attach exclusions must be visible
            # in the one-line drift detector too.
            if summary.get("excluded_by_operator"):
                extras.append(
                    f"{summary['excluded_by_operator']} excluded by operator"
                )
            elif summary.get("excluded_suppressed"):
                extras.append(
                    f"{summary['excluded_suppressed']} pairing(s) "
                    f"suppressed by operator exclusions"
                )
            # bead ti939.4.1: promotion visibility in the one-line drift
            # detector — a run that created/deleted-by-reconcile channels
            # must be readable in one line. Key absent for promotion-less
            # rules, so their line is byte-identical.
            if summary.get("promotion") is not None:
                promo = summary["promotion"]
                extras.append(
                    f"{promo['promoted_created']} promoted, "
                    f"{promo['promoted_adopted']} promoted-adopted"
                )
                if promo["capped"]:
                    extras.append(
                        f"promotion capped at {promo['cap']}, "
                        f"{promo['cap_overage']} deferred"
                    )
            if summary["capped"]:
                extras.append(
                    f"capped at {summary['cap']}, "
                    f"{summary['cap_overage']} deferred"
                )
            if summary["attach_errors"]:
                extras.append(f"{summary['attach_errors']} attach errors")
            if extras:
                summary_line += f" ({'; '.join(extras)})"
            summary["summary_line"] = summary_line

            logger.info(
                "[EVENT-SYNC] Rule '%s' (id=%s): %s",
                rule.name, rule.id, summary_line,
            )
            results["execution_log"].append({
                "stream_id": None,
                "stream_name": f"[EVENT-SYNC] {rule.name}",
                "m3u_account_id": None,
                "rules_evaluated": [],
                "actions_executed": [{
                    "type": "event_sync_summary",
                    "description": summary_line,
                    "success": True,
                    "entity_id": None,
                    "error": None,
                }],
            })

            # ti939.3.3: dummy EPG auto-assignment for master channels —
            # every run (manual AND unattended), after the attach phase.
            # Deferred assignments ride the EXISTING Pass 5 refresh-and-
            # retry via executor._deferred_epg_assignments.
            if config.get("dummy_epg_profile_id"):
                epg_summary = await self._assign_event_sync_dummy_epg(
                    rule, config, executor, exec_ctx, results, dry_run
                )
                if epg_summary is not None:
                    summary["dummy_epg"] = epg_summary

            # GH #720 / y3m6o.1 Finding 4 (0152): a configured
            # assign_channel_profile action on an event_sync rule must take
            # effect. event_sync does NOT flow through Pass 1/2 action
            # evaluation, so this dedicated step applies exclusive profile
            # membership to the channels this rule touched this run — newly
            # attached master channels + promoted channels — mirroring the
            # dummy-EPG step's shape. No-op for rules without such an action.
            profile_summary = await self._apply_event_sync_profile_action(
                rule, executor, exec_ctx, results, dry_run, summary,
            )
            if profile_summary is not None:
                summary["assign_channel_profile"] = profile_summary

            # y3m6o.1 review (Finding 1): route this rule's event_sync attach
            # failures — master attaches AND promotion attaches — through the
            # run-level aggregation so a run with any failed attach finalizes
            # completed_with_errors instead of green. (The profile step and
            # dummy-EPG step register their own failures internally.)
            attach_failures = summary.get("attach_errors", 0)
            promo = summary.get("promotion")
            if promo is not None:
                attach_failures += promo.get("attach_errors", 0)
            if attach_failures:
                self._record_failed_phase(
                    results, phase="event_sync_attach",
                    rule_id=rule.id, rule_name=rule.name,
                    stream_name=f"[EVENT-SYNC] {rule.name}",
                    error=(
                        f"{attach_failures} event_sync attach(es) failed for "
                        f"rule '{rule.name}'"
                    ),
                    count=attach_failures,
                )

            # y3m6o.1 review (Finding 3 + Finding 1 reversal): fold this rule's
            # non-reversible profile mutations (from the profile step) and drain
            # any default-profile failures from promotion's channel creations.
            # setdefault: some tests drive this phase with a partial results dict.
            results.setdefault("non_reversible_channel_ids", set()).update(
                exec_ctx.non_reversible_channel_ids
            )
            results.setdefault("non_reversible_radio_channel_ids", set()).update(
                exec_ctx.non_reversible_radio_channel_ids
            )
            results.setdefault("profile_ownership_unestablished_channel_ids", set()).update(
                exec_ctx.profile_ownership_unestablished_channel_ids
            )
            self._record_default_profile_failures(
                results, exec_ctx, stream_name=f"[EVENT-SYNC] {rule.name}",
            )

            results["event_sync"].append(summary)
            if execution_id is not None:
                await self._persist_selected_rule_checkpoints(
                    execution_id,
                    self._selected_rule_outcomes([rule], results),
                )

    async def _assign_event_sync_dummy_epg(
        self,
        rule,
        config: dict,
        executor: "ActionExecutor",
        exec_ctx: "ExecutionContext",
        results: dict,
        dry_run: bool,
    ) -> Optional[dict]:
        """One event_sync rule's dummy EPG assignment step (ti939.3.3).

        Thin engine wrapper around
        ``executor.assign_event_sync_dummy_epg``: resolves the profile row
        (disabled profile → warning + skip, so a convenience toggle never
        kills the rule's attach path; the VALIDATOR already guaranteed
        existence), surfaces a missing Dispatcharr source as a run warning,
        writes per-channel and summary execution-log entries, and folds the
        step's channel updates into the run counters. Returns the step
        summary (stored on the rule's event_sync summary), or None when the
        step was skipped.

        NEVER: creates/deletes channels or writes Dispatcharr group
        settings — the step is epg_data_id metadata on existing master
        channels.
        """
        from models import DummyEPGProfile

        profile_id = config["dummy_epg_profile_id"]
        db = get_session()
        try:
            profile = db.get(DummyEPGProfile, profile_id)
        finally:
            db.close()
        if profile is None:
            # The validator refuses dangling ids, so this is a race
            # (profile deleted mid-run) — warn, never crash the run.
            results["event_sync_warnings"].append({
                "type": "event_sync_dummy_epg_profile_missing",
                "rule_id": rule.id,
                "rule_name": rule.name,
                "message": (
                    f"event_sync rule '{rule.name}': its dummy EPG profile "
                    f"no longer exists — dummy EPG assignment "
                    f"skipped this run. Remove dummy_epg_profile_id from "
                    f"the rule or recreate the profile."
                ),
            })
            return None
        if not profile.enabled:
            results["event_sync_warnings"].append({
                "type": "event_sync_dummy_epg_profile_disabled",
                "rule_id": rule.id,
                "rule_name": rule.name,
                "message": (
                    f"event_sync rule '{rule.name}': dummy EPG profile "
                    f"'{profile.name}' is disabled — "
                    f"dummy EPG assignment skipped this run (attaches are "
                    f"unaffected). Enable the profile to resume guide-data "
                    f"assignment."
                ),
            })
            return None

        # Delta-fold the step's counters: the attach phase already extended
        # results with this exec_ctx's totals, so only what THIS step adds
        # may be folded again.
        modified_before = len(exec_ctx.modified_entities)
        updated_before = exec_ctx.channels_updated

        epg_summary = await executor.assign_event_sync_dummy_epg(
            rule.id, rule.name, config, exec_ctx
        )
        epg_summary["profile_name"] = profile.name

        results["modified_entities"].extend(
            exec_ctx.modified_entities[modified_before:]
        )
        results["channels_updated"] += (
            exec_ctx.channels_updated - updated_before
        )

        if epg_summary["source_id"] is None:
            results["event_sync_warnings"].append({
                "type": "event_sync_dummy_epg_no_source",
                "rule_id": rule.id,
                "rule_name": rule.name,
                "profile_id": profile_id,
                "message": (
                    f"event_sync rule '{rule.name}': no Dispatcharr EPG "
                    f"source serves dummy EPG profile '{profile.name}' "
                    f"— add an XMLTV source pointing at "
                    f"ECM's /api/dummy-epg/xmltv/{profile_id} endpoint, "
                    f"then run again. No guide data was assigned."
                ),
            })

        # Per-channel entries (bounded by the shared BoundedExecutionLog
        # chokepoint), mirroring the attach entries' shape.
        for entry in epg_summary.pop("assign_entries"):
            results["execution_log"].append({
                "stream_id": None,
                "stream_name": f"[EVENT-SYNC EPG] {entry['entity_name']}",
                "m3u_account_id": None,
                "rules_evaluated": [],
                "actions_executed": [entry],
            })
            if dry_run:
                results["dry_run_results"].append({
                    "stream_id": None,
                    "stream_name": f"[EVENT-SYNC EPG] {entry['entity_name']}",
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "action": entry["description"],
                    "would_create": False,
                    "would_modify": entry["success"],
                })

        epg_line = (
            f"event_sync dummy EPG ('{profile.name}'): "
            f"{epg_summary['assigned']} assigned, "
            f"{epg_summary['deferred']} deferred to Pass 5, "
            f"{epg_summary['already_assigned']} already assigned"
        )
        extras = []
        if epg_summary["skipped_foreign_epg"]:
            extras.append(
                f"{epg_summary['skipped_foreign_epg']} kept foreign EPG"
            )
        if epg_summary["failed"]:
            extras.append(f"{epg_summary['failed']} failed")
            # y3m6o.1 review (Finding 1): a failed event_sync dummy-EPG
            # assignment must finalize the run completed_with_errors, not green.
            self._record_failed_phase(
                results, phase="event_sync_dummy_epg",
                rule_id=rule.id, rule_name=rule.name,
                stream_name=f"[EVENT-SYNC EPG] {rule.name}",
                error=(
                    f"{epg_summary['failed']} dummy-EPG assignment(s) failed "
                    f"for rule '{rule.name}'"
                ),
                count=epg_summary["failed"],
            )
        if extras:
            epg_line += f" ({'; '.join(extras)})"
        epg_summary["summary_line"] = epg_line

        logger.info(
            "[EVENT-SYNC] Rule '%s' (id=%s): %s",
            rule.name, rule.id, epg_line,
        )
        results["execution_log"].append({
            "stream_id": None,
            "stream_name": f"[EVENT-SYNC EPG] {rule.name}",
            "m3u_account_id": None,
            "rules_evaluated": [],
            "actions_executed": [{
                "type": "event_sync_dummy_epg_summary",
                "description": epg_line,
                "success": epg_summary["failed"] == 0,
                "entity_id": None,
                "error": None,
            }],
        })
        return epg_summary

    async def _apply_event_sync_profile_action(
        self,
        rule,
        executor: "ActionExecutor",
        exec_ctx: "ExecutionContext",
        results: dict,
        dry_run: bool,
        summary: dict,
    ) -> Optional[dict]:
        """Apply the rule's ``assign_channel_profile`` action to the channels an
        event_sync rule touched this run (GH #720 / y3m6o.1 Finding 4 — 0152).

        event_sync rules are excluded from Pass 1/2 action evaluation, so a
        configured ``assign_channel_profile`` action never fired on them before
        this. Root cause of #720: Dispatcharr auto-joins every new channel to
        ALL profiles, so honoring a profile selection is SUBTRACTIVE. This step
        reconciles exclusive membership on the channels this rule actually
        managed this run:

        * master channels that received a NEW attach (``merged_channel_ids`` —
          populated by the shared add_result chokepoint, live AND dry-run), and
        * promoted channels (the ONE event_sync channel-creation path — the
          exact "new channel joined to all profiles" case #720 describes).

        Idempotent no-op runs (nothing newly attached, no promotion) touch no
        channels, so steady-state runs perform NO profile writes — the action
        never churns Dispatcharr-owned masters it did not act on this run.

        Returns a step summary folded onto the rule's event_sync summary, or
        None when the rule carries no ``assign_channel_profile`` action (the
        common case — byte-identical to pre-feature behavior).
        """
        profile_actions = [
            a for a in rule.get_actions()
            if a.get("type") == "assign_channel_profile"
        ]
        if not profile_actions:
            return None

        # Channels this rule touched this run: newly-attached masters + promoted
        # channels. dict.fromkeys de-dupes while preserving order.
        touched: list[int] = [
            cid for cid in exec_ctx.merged_channel_ids if cid is not None
        ]
        promotion = summary.get("promotion")
        if promotion is not None:
            touched.extend(
                cid for cid in promotion.get("channel_ids", [])
                if cid is not None
            )
        touched_ids = list(dict.fromkeys(touched))

        step = {
            "rule_id": rule.id,
            "rule_name": rule.name,
            "channels_targeted": len(touched_ids),
            "succeeded": 0,
            "failed": 0,
            "channel_profile_ids": list(
                profile_actions[0].get("channel_profile_ids", [])
            ),
        }
        if not touched_ids:
            # Nothing to reconcile (idempotent no-op run). Still return the step
            # so the summary records that the action was configured but had no
            # in-scope channels this run.
            return step

        # Delta-fold counters: the attach phase already folded this exec_ctx's
        # totals into results, so only what THIS step adds may be folded again
        # (mirrors _assign_event_sync_dummy_epg).
        modified_before = len(exec_ctx.modified_entities)
        updated_before = exec_ctx.channels_updated

        # One action drives all touched channels; multiple assign_channel_profile
        # actions (rare) apply in order, last-wins per channel — same semantics
        # as a standard rule with repeated actions.
        step_results = []
        for action in profile_actions:
            step_results.extend(
                await executor.apply_channel_profile_to_channels(
                    action, touched_ids, exec_ctx, rule_id=rule.id,
                )
            )

        results["modified_entities"].extend(
            exec_ctx.modified_entities[modified_before:]
        )
        results["channels_updated"] += (
            exec_ctx.channels_updated - updated_before
        )

        for result in step_results:
            if result.success:
                step["succeeded"] += 1
            else:
                step["failed"] += 1
                # Surface at run level so a failed event_sync profile
                # assignment finalizes the run as completed_with_errors.
                self._record_failed_action(
                    results, rule.id, rule.name, None,
                    f"[EVENT-SYNC] {rule.name}", result,
                )
            results["execution_log"].append({
                "stream_id": None,
                "stream_name": (
                    f"[EVENT-SYNC PROFILE] {name_phrase(executor._channel_by_id.get(result.entity_id), "channel")}"
                ),
                "m3u_account_id": None,
                "rules_evaluated": [],
                "actions_executed": [{
                    "type": "assign_channel_profile",
                    "description": result.description,
                    "success": result.success,
                    "entity_id": result.entity_id,
                    "error": result.error,
                }],
            })
            if dry_run:
                results["dry_run_results"].append({
                    "stream_id": None,
                    "stream_name": (
                        f"[EVENT-SYNC PROFILE] {name_phrase(executor._channel_by_id.get(result.entity_id), "channel")}"
                    ),
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "action": result.description,
                    "would_create": False,
                    "would_modify": result.modified,
                })

        profile_line = (
            f"event_sync channel profiles: {step['succeeded']} reconciled, "
            f"{step['failed']} failed across {step['channels_targeted']} "
            f"channel(s)"
        )
        step["summary_line"] = profile_line
        logger.info(
            "[EVENT-SYNC] Rule '%s' (id=%s): %s",
            rule.name, rule.id, profile_line,
        )
        results["execution_log"].append({
            "stream_id": None,
            "stream_name": f"[EVENT-SYNC PROFILE] {rule.name}",
            "m3u_account_id": None,
            "rules_evaluated": [],
            "actions_executed": [{
                "type": "event_sync_assign_channel_profile_summary",
                "description": profile_line,
                "success": step["failed"] == 0,
                "entity_id": None,
                "error": None,
            }],
        })
        return step

    # =========================================================================
    # Pass 6: Batch probe streams queued by probe_streams actions
    # =========================================================================

    async def _batch_probe_streams(
        self,
        probe_stream_ids: set[int],
        streams: list,
        results: dict,
        dry_run: bool
    ):
        """Probe streams that were queued by probe_streams actions."""
        from stream_prober import PROBE_DEFERRED_REASON, get_prober

        # Build lookup from stream contexts
        stream_lookup = {}
        for stream in streams:
            if stream.stream_id in probe_stream_ids and stream.stream_url:
                stream_lookup[stream.stream_id] = (stream.stream_url, stream.stream_name)

        if not stream_lookup:
            logger.info("[AUTO-CREATE-ENGINE] Pass 6: no probeable streams found in queue of %s", len(probe_stream_ids))
            return

        count = len(stream_lookup)
        logger.info("[AUTO-CREATE-ENGINE] Pass 6: probing %s stream(s) queued by probe_streams actions", count)

        if dry_run:
            results["dry_run_results"].append({
                "stream_id": None,
                "stream_name": "[Pass 6] Probe Streams",
                "rule_id": None,
                "rule_name": None,
                "action": f"Would probe {count} stream(s)",
                "would_create": False,
                "would_modify": True
            })
            return

        prober = get_prober()
        if not prober:
            logger.warning("[AUTO-CREATE-ENGINE] Pass 6: prober not available, skipping")
            results["execution_log"].append({
                "stream_name": "[Pass 6] Probe Streams",
                "actions_executed": [{"type": "probe_streams", "description": "Prober not available, skipped"}]
            })
            return

        # Shared admission applies the configured global media ceiling.
        probed = 0
        skipped = 0

        async def probe_one(stream_id, url, name):
            nonlocal probed, skipped
            try:
                result = await prober.probe_stream(stream_id, url, name)
                if result.get("probe_status") == "skipped":
                    skipped += 1
                else:
                    probed += 1
            except Exception as e:
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Pass 6: failed to probe stream %s (%s): %s",
                    stream_id, name, redact_log_diagnostic(str(e)),
                )

        tasks = [
            probe_one(sid, url, name)
            for sid, (url, name) in stream_lookup.items()
        ]
        await asyncio.gather(*tasks)

        results["streams_probed"] = probed
        logger.info("[AUTO-CREATE-ENGINE] Pass 6: probed %s/%s stream(s)", probed, count)

        results["execution_log"].append({
            "stream_name": "[Pass 6] Probe Streams",
            "actions_executed": [{
                "type": "probe_streams",
                "description": f"Probed {probed}/{count} stream(s); {skipped} skipped" + (f"; {PROBE_DEFERRED_REASON}" if skipped else "")
            }]
        })

    # =========================================================================
    # Pass 5: Dummy EPG Refresh + Retry Deferred Assignments
    # =========================================================================

    async def _refresh_dummy_epg_and_retry(
        self, executor, results: dict, epg_sources: list, dry_run: bool
    ):
        """
        Refresh dummy EPG sources and retry deferred assign_epg actions.

        Steps reported (both dry-run and live):
        1. Auto-add target group IDs to dummy EPG profiles if missing
        2. Regenerate XMLTV cache
        3. Refresh each Dispatcharr EPG source + poll for completion
        4. Re-fetch EPG data
        5. Retry each deferred assign_epg action
        """
        from database import get_session
        from models import DummyEPGProfile

        # Collect unique dummy source IDs and target group IDs from deferred list.
        # Groups are ALSO kept per source (PR #1012 review item 3): each dummy
        # profile must gain only the groups whose deferred assignments target
        # ITS source, never a union across every participating profile.
        dummy_source_ids = set()
        target_group_ids = set()
        groups_by_source: dict = {}
        for channel_id, action, stream_ctx, exec_ctx in executor._deferred_epg_assignments:
            epg_source_id = action.params.get("epg_id")
            if epg_source_id is not None:
                dummy_source_ids.add(epg_source_id)
            channel = executor._channel_by_id.get(channel_id, {})
            # Dispatcharr API returns "channel_group", executor payload uses "channel_group_id"
            gid = channel.get("channel_group_id") or channel.get("channel_group")
            if gid:
                target_group_ids.add(gid)
                if epg_source_id is not None:
                    groups_by_source.setdefault(epg_source_id, set()).add(gid)

        logger.info(
            "[AUTO-CREATE-ENGINE] Pass 5: dummy sources=%s, target groups=%s",
            dummy_source_ids, target_group_ids
        )

        # Build source lookup
        source_by_id = {s["id"]: s for s in epg_sources}

        # Match dummy source IDs to profile IDs via URL pattern
        import re as _re
        profile_ids_to_update = set()
        groups_by_profile: dict = {}
        for src_id in dummy_source_ids:
            src = source_by_id.get(src_id)
            if not src:
                continue
            url = src.get("url", "")
            m = _re.search(r'/api/dummy-epg/xmltv/(\d+)', url)
            if m:
                profile_id = int(m.group(1))
                profile_ids_to_update.add(profile_id)
                groups_by_profile.setdefault(profile_id, set()).update(
                    groups_by_source.get(src_id, set())
                )
            else:
                # A source that is not one profile's feed (the combined feed):
                # it cannot be attributed, so every enabled profile is updated
                # with the union — the pre-existing combined-feed behaviour.
                profile_ids_to_update = None
                break

        # Resolve profile names for reporting
        profile_names = {}
        db = get_session()
        try:
            if profile_ids_to_update is None:
                profiles = db.query(DummyEPGProfile).filter(
                    DummyEPGProfile.enabled == True  # noqa: E712
                ).all()
            else:
                profiles = db.query(DummyEPGProfile).filter(
                    DummyEPGProfile.id.in_(profile_ids_to_update),
                    DummyEPGProfile.enabled == True  # noqa: E712
                ).all()

            for profile in profiles:
                profile_names[profile.id] = profile.name
                existing_groups = set(profile.get_channel_group_ids())
                # Per-profile scope (PR #1012 review item 3): only the groups
                # whose deferred assignments target THIS profile's source.
                wanted_groups = (
                    groups_by_profile.get(profile.id, set())
                    if profile_ids_to_update is not None else target_group_ids
                )
                missing = wanted_groups - existing_groups

                # Step 1: Auto-add target groups to profiles
                if missing and wanted_groups:
                    # Operator-facing: names, never ID numbers (ly1ns).
                    group_names = ", ".join(
                        name_phrase(executor._group_by_id.get(gid), "group") for gid in sorted(missing)
                    )
                    step1_desc = (
                        f"Add {group_names} to dummy EPG profile "
                        f"'{profile.name}'"
                    )
                    # One dry-run wording for both logs: "Would add ...",
                    # never "Would Add ..." (enhancedchannelmanager-dlcay).
                    step1_dry_desc = f"Would add{step1_desc[len('Add'):]}"
                    if dry_run:
                        results["dry_run_results"].append({
                            "stream_id": None,
                            "stream_name": "[Pass 5] Update Profile Groups",
                            "rule_id": None,
                            "rule_name": None,
                            "action": step1_dry_desc,
                            "would_create": False,
                            "would_modify": True
                        })
                    else:
                        updated = list(existing_groups | wanted_groups)
                        profile.set_channel_group_ids(updated)
                        db.merge(profile)
                        logger.info("[AUTO-CREATE-ENGINE] Pass 5: %s", step1_desc)

                    results["execution_log"].append({
                        "stream_id": None,
                        "stream_name": "[Pass 5] Update Profile Groups",
                        "m3u_account_id": None,
                        "rules_evaluated": [],
                        "actions_executed": [{
                            "type": "update_epg_profile",
                            "description": step1_dry_desc if dry_run else step1_desc,
                            "success": True,
                            "entity_id": profile.id,
                            "error": None
                        }]
                    })

            if not dry_run:
                db.commit()
        except Exception as e:
            db.rollback()
            profile_error = _engine_error(e, "Failed to update dummy EPG profile groups")
            # y3m6o.1 review (WARN #2): a failed profile-group update leaves the
            # dummy EPG profile without the run's target groups, so the deferred
            # guide-data assignments will not resolve — escalate so the run
            # finalizes completed_with_errors instead of silently green.
            self._record_failed_phase(
                results, phase="dummy_epg_refresh",
                stream_name="[Pass 5] Update Profile Groups",
                error=profile_error,
            )
        finally:
            db.close()

        # Step 2: Regenerate XMLTV cache
        profile_label = ", ".join(
            f"'{profile_names.get(pid, pid)}'" for pid in (profile_ids_to_update or profile_names.keys())
        ) or "all enabled profiles"
        step2_desc = f"Regenerate XMLTV cache for {profile_label}"

        if dry_run:
            results["dry_run_results"].append({
                "stream_id": None,
                "stream_name": "[Pass 5] Regenerate XMLTV",
                "rule_id": None,
                "rule_name": None,
                "action": f"Would regenerate XMLTV cache for {profile_label}",
                "would_create": False,
                "would_modify": True
            })
        else:
            try:
                from tasks.dummy_epg_refresh import DummyEPGRefreshTask
                task = DummyEPGRefreshTask()
                profile_count = await task._regenerate_xmltv()
                step2_desc = f"Regenerated XMLTV cache for {profile_count} profiles"
                logger.info("[AUTO-CREATE-ENGINE] Pass 5: %s", step2_desc)
            except Exception as e:
                regen_error = _engine_error(
                    e, "Failed to regenerate XMLTV", with_traceback=True,
                )
                results["execution_log"].append({
                    "stream_id": None,
                    "stream_name": "[Pass 5] Regenerate XMLTV",
                    "m3u_account_id": None,
                    "rules_evaluated": [],
                    "actions_executed": [{
                        "type": "regenerate_xmltv",
                        "description": regen_error,
                        "success": False,
                        "entity_id": None,
                        "error": regen_error,
                    }]
                })
                # y3m6o.1 review (Finding 1 audit): a regen failure ABORTS Pass 5
                # — the deferred EPG assignments are never retried, so the run
                # left guide data unassigned. Escalate so it is not a green run.
                self._record_failed_phase(
                    results, phase="dummy_epg_refresh",
                    stream_name="[Pass 5] Regenerate XMLTV",
                    error=f"{regen_error} Deferred EPG assignments were not retried.",
                )
                return

        results["execution_log"].append({
            "stream_id": None,
            "stream_name": "[Pass 5] Regenerate XMLTV",
            "m3u_account_id": None,
            "rules_evaluated": [],
            "actions_executed": [{
                "type": "regenerate_xmltv",
                "description": ("Would regenerate" if dry_run else "Regenerated")
                               + f" XMLTV cache for {profile_label}",
                "success": True,
                "entity_id": None,
                "error": None
            }]
        })

        # Step 3: Refresh each Dispatcharr EPG source
        for src_id in dummy_source_ids:
            src = source_by_id.get(src_id)
            # Operator-facing: names, never ID numbers (ly1ns).
            source_phrase = name_phrase(src, "EPG source")
            source_name = display_name(src, "(no name)")

            if dry_run:
                results["dry_run_results"].append({
                    "stream_id": None,
                    "stream_name": f"[Pass 5] Refresh EPG Source",
                    "rule_id": None,
                    "rule_name": None,
                    "action": f"Would refresh Dispatcharr {source_phrase}",
                    "would_create": False,
                    "would_modify": True
                })
            refresh_error: str | None = None
            if not dry_run:
                try:
                    from tasks.dummy_epg_refresh import wait_for_epg_source_refresh
                    await wait_for_epg_source_refresh(
                        self.client, src_id, source_name,
                        poll_interval=3, max_wait=120
                    )
                except Exception as e:
                    refresh_error = _engine_error(
                        e, f"Failed to refresh {source_phrase}"
                    )
                    # y3m6o.1 review (WARN #3): a failed source refresh means the
                    # dummy guide data may not be current when the deferred
                    # assignments retry — escalate so the run is not green.
                    self._record_failed_phase(
                        results, phase="refresh_epg_source", entity_id=src_id,
                        stream_name="[Pass 5] Refresh EPG Source",
                        error=refresh_error,
                    )

            # y3m6o.1 review (WARN #3): the execution-log entry must reflect the
            # ACTUAL outcome — it previously recorded success=True even when the
            # refresh raised.
            succeeded = dry_run or refresh_error is None
            verb = "Would refresh" if dry_run else (
                "Refreshed" if succeeded else "Failed to refresh"
            )
            results["execution_log"].append({
                "stream_id": None,
                "stream_name": f"[Pass 5] Refresh EPG Source",
                "m3u_account_id": None,
                "rules_evaluated": [],
                "actions_executed": [{
                    "type": "refresh_epg_source",
                    "description": f"{verb} {source_phrase}",
                    "success": succeeded,
                    "entity_id": src_id,
                    "error": refresh_error,
                }]
            })

        # Step 4: Re-fetch EPG data
        if dry_run:
            results["dry_run_results"].append({
                "stream_id": None,
                "stream_name": "[Pass 5] Reload EPG Data",
                "rule_id": None,
                "rule_name": None,
                "action": "Would re-fetch EPG data from Dispatcharr",
                "would_create": False,
                "would_modify": False
            })
            results["execution_log"].append({
                "stream_id": None,
                "stream_name": "[Pass 5] Reload EPG Data",
                "m3u_account_id": None,
                "rules_evaluated": [],
                "actions_executed": [{
                    "type": "reload_epg_data",
                    "description": "Would re-fetch EPG data from Dispatcharr",
                    "success": True,
                    "entity_id": None,
                    "error": None
                }]
            })
        else:
            try:
                new_epg_data = await self.client.get_epg_data()
                executor.reload_epg_data(new_epg_data)
                logger.info("[AUTO-CREATE-ENGINE] Pass 5: reloaded %s EPG data entries", len(new_epg_data))
                results["execution_log"].append({
                    "stream_id": None,
                    "stream_name": "[Pass 5] Reload EPG Data",
                    "m3u_account_id": None,
                    "rules_evaluated": [],
                    "actions_executed": [{
                        "type": "reload_epg_data",
                        "description": f"Reloaded {len(new_epg_data)} EPG data entries",
                        "success": True,
                        "entity_id": None,
                        "error": None
                    }]
                })
            except Exception as e:
                reload_error = _engine_error(e, "Failed to reload EPG data")
                # y3m6o.1 review (Finding 1 audit): a reload failure ABORTS Pass
                # 5 before the deferred retries — guide data left unassigned.
                self._record_failed_phase(
                    results, phase="dummy_epg_refresh",
                    stream_name="[Pass 5] Reload EPG Data",
                    error=f"{reload_error} Deferred EPG assignments were not retried.",
                )
                return

        # Step 5: Retry each deferred assign_epg
        # Snapshot and clear to prevent re-deferring into the same list during retry
        deferred_snapshot = list(executor._deferred_epg_assignments)
        executor._deferred_epg_assignments.clear()

        retry_success = 0
        retry_failed = 0
        from channel_pipeline_schema import Action
        for channel_id, action, stream_ctx, exec_ctx in deferred_snapshot:
            epg_source_id = action.params.get("epg_id")
            src = source_by_id.get(epg_source_id)
            # Operator-facing: names, never ID numbers (ly1ns).
            source_phrase = name_phrase(src, "EPG source")
            channel_phrase = name_phrase(executor._channel_by_id.get(channel_id), "channel")

            if dry_run:
                results["dry_run_results"].append({
                    "stream_id": stream_ctx.stream_id,
                    "stream_name": f"[Pass 5 Retry] {stream_ctx.stream_name}",
                    "rule_id": None,
                    "rule_name": None,
                    "action": f"Would retry assign_epg from {source_phrase} "
                              f"to {channel_phrase}",
                    "would_create": False,
                    "would_modify": True
                })
                results["execution_log"].append({
                    "stream_id": stream_ctx.stream_id,
                    "stream_name": f"[Pass 5 Retry] {stream_ctx.stream_name}",
                    "m3u_account_id": stream_ctx.m3u_account_id,
                    "rules_evaluated": [],
                    "actions_executed": [{
                        "type": "assign_epg",
                        "description": f"Would retry assign_epg from {source_phrase} "
                                       f"to {channel_phrase}",
                        "success": True,
                        "entity_id": channel_id,
                        "error": None
                    }]
                })
                retry_success += 1
            else:
                action_obj = Action.from_dict(
                    action.to_dict() if hasattr(action, 'to_dict')
                    else (action if isinstance(action, dict)
                          else {"type": action.type, **action.params})
                )
                # PR #1012 review item 6: this IS the retry after the refresh;
                # a remaining no-match is terminal, so deferral is disabled
                # and the executor returns an explicit failure instead of
                # re-queueing into a list nothing will drain.
                retry_result = await executor._execute_assign_epg(
                    action_obj, stream_ctx, exec_ctx, allow_defer=False,
                )
                if retry_result.success and not retry_result.deferred:
                    retry_success += 1
                else:
                    retry_failed += 1
                    logger.warning(
                        "[AUTO-CREATE-ENGINE] Pass 5: retry failed for channel %s: %s",
                        channel_id, retry_result.error or retry_result.description
                    )
                    # y3m6o.1 review (Finding 1): a deferred-EPG retry that still
                    # fails after the refresh must finalize the run
                    # completed_with_errors, not green.
                    # PR #1012 review item 5: attribute the failure to the rule
                    # whose action was deferred (carried on the pinned context)
                    # so the selected-rule outcome counts it.
                    ctx_rule_id = getattr(exec_ctx, "rule_id", None)
                    ctx_rule_name = getattr(exec_ctx, "rule_name", None)
                    if not isinstance(ctx_rule_id, int) or isinstance(ctx_rule_id, bool):
                        ctx_rule_id = None
                    if not isinstance(ctx_rule_name, str):
                        ctx_rule_name = None
                    self._record_failed_action(
                        results, ctx_rule_id, ctx_rule_name or "[Pass 5 EPG retry]",
                        stream_ctx.stream_id, stream_ctx.stream_name,
                        retry_result,
                    )

                results["execution_log"].append({
                    "stream_id": stream_ctx.stream_id,
                    "stream_name": f"[Pass 5 Retry] {stream_ctx.stream_name}",
                    "m3u_account_id": stream_ctx.m3u_account_id,
                    "rules_evaluated": [],
                    "actions_executed": [{
                        "type": retry_result.action_type,
                        "description": retry_result.description,
                        "success": retry_result.success,
                        "entity_id": retry_result.entity_id,
                        "error": retry_result.error
                    }]
                })

        # Summary
        total = retry_success + retry_failed
        if dry_run:
            summary_desc = f"Would refresh dummy EPG and retry {total} deferred EPG assignments"
        else:
            summary_desc = (
                f"Refreshed dummy EPG and retried {total} deferred assignments "
                f"({retry_success} succeeded, {retry_failed} failed)"
            )

        results["execution_log"].append({
            "stream_id": None,
            "stream_name": "[Pass 5] Summary",
            "m3u_account_id": None,
            "rules_evaluated": [],
            "actions_executed": [{
                "type": "dummy_epg_refresh",
                "description": summary_desc,
                "success": retry_failed == 0,
                "entity_id": None,
                "error": None
            }]
        })

        if dry_run:
            results["dry_run_results"].append({
                "stream_id": None,
                "stream_name": "[Pass 5] Summary",
                "rule_id": None,
                "rule_name": None,
                "action": summary_desc,
                "would_create": False,
                "would_modify": False
            })

        logger.info(
            "[AUTO-CREATE-ENGINE] Pass 5 complete: %s succeeded, %s failed",
            retry_success, retry_failed
        )

    # =========================================================================
    # Pass 4: Reconciliation
    # =========================================================================

    @staticmethod
    def _record_event_window_skip(
        results, stream, winning_rule, stream_rules_log, verdict, dry_run,
    ) -> None:
        """Log a stream the event date window kept from creating a channel.

        Bead 2eqie (GH #1223). The rule still won the stream (no lower rule
        picks it up), so the entry carries the rule evaluation plus one
        skipped action with the reason and the computed times. A dry run and
        a real run write the same entry.
        """
        logger.info(
            "[AUTO-CREATE-ENGINE] Rule '%s': skipping stream id=%s, event date "
            "outside the window (%s, event_start=%s)",
            winning_rule.name, stream.stream_id, verdict.status,
            verdict.event_start.isoformat() if verdict.event_start else None,
        )
        results["streams_skipped_event_date"] = (
            results.get("streams_skipped_event_date", 0) + 1
        )
        # The persisted run total (execution.streams_skipped) counts it too,
        # so the run summary is not silent about the skip.
        results["streams_skipped"] += 1
        for rl in stream_rules_log:
            if rl["rule_id"] == winning_rule.id and rl["matched"]:
                rl["was_winner"] = True
                break
        results["execution_log"].append({
            "stream_id": stream.stream_id,
            "stream_name": stream.stream_name,
            "m3u_account_id": stream.m3u_account_id,
            "rules_evaluated": stream_rules_log,
            "actions_executed": [{
                "type": EVENT_WINDOW_SKIP_ACTION_TYPE,
                "description": verdict.description,
                "success": True,
                "entity_id": None,
                "error": None,
                "event_window": verdict.as_dict(),
            }],
        })
        if dry_run:
            entry = {
                "stream_id": stream.stream_id,
                "stream_name": stream.stream_name,
                "rule_id": winning_rule.id,
                "rule_name": winning_rule.name,
                "action": verdict.description,
                "would_create": False,
                "would_modify": False,
            }
            # Bead njvjm: a scheduled window's row carries appears_at /
            # removes_at, so a preview can say when the channel will appear.
            if verdict.scheduled:
                entry["event_window"] = verdict.as_dict()
            results["dry_run_results"].append(entry)

    @staticmethod
    def _record_event_schedule_warnings(results, rules, windows, dry_run) -> None:
        """Preview warnings for rules with a scheduled event window.

        Written to the execution log of a dry run and of a prepared (plan)
        run, whose preview MCP shows; a dry run also lists them in
        ``dry_run_results``.

        Bead njvjm (GH #1224). Policy: ECM does not run rules at event
        times, and removal follows Orphan Cleanup. Each rule's
        window is read once into ``windows`` (the Pass 2 cache). Event Sync
        rules are out of scope (v1) and never warned.
        """
        for rule in rules:
            if getattr(rule, "is_event_sync", None) and rule.is_event_sync() is True:
                continue
            if rule.id not in windows:
                windows[rule.id] = event_date_window_for_actions(rule.get_actions())
            for warning in event_schedule_warnings(
                windows[rule.id], orphan_action=getattr(rule, "orphan_action", None),
            ):
                label = f"[Event schedule] Rule '{rule.name}'"
                if dry_run:
                    results["dry_run_results"].append({
                        "stream_id": None,
                        "stream_name": label,
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "action": f"Warning: {warning['message']}",
                        "would_create": False,
                        "would_modify": False,
                        "event_schedule_warning": True,
                        "warning_code": warning["code"],
                    })
                results["execution_log"].append({
                    "stream_id": None,
                    "stream_name": label,
                    "m3u_account_id": None,
                    "rules_evaluated": [],
                    "actions_executed": [{
                        "type": "event_schedule_warning",
                        "description": warning["message"],
                        "success": True,
                        "entity_id": None,
                        "error": None,
                        "warning_code": warning["code"],
                    }],
                })

    @staticmethod
    def _journal_event_window_create(executor, channel_id, stream, rule, verdict) -> None:
        """Journal a channel created because its event's window is open (njvjm)."""
        channel = executor._channel_by_id.get(channel_id) or {}
        executor.journal_event_window(
            action_type="event_window_create",
            channel_id=channel_id,
            channel_name=channel.get("name") or stream.stream_name,
            description=(
                f"Created {name_phrase(channel or {'name': stream.stream_name}, 'channel')} "
                f"for rule '{rule.name}': the event is inside the rule's event schedule. It starts "
                f"{verdict.event_start.strftime('%Y-%m-%d %H:%M %Z')}; the channel "
                f"leaves after {verdict.closes_at.strftime('%Y-%m-%d %H:%M %Z')} "
                "per the rule's Orphan Cleanup setting"
            ),
            before_value=None,
            after_value={
                "rule_id": rule.id,
                "stream_id": stream.stream_id,
                "stream_name": stream.stream_name,
                **{k: v for k, v in verdict.as_dict().items() if k != "now"},
            },
        )

    @staticmethod
    def _event_window_departure(channel: dict, departures: dict):
        """The skip verdict of a scheduled window for one of ``channel``'s streams."""
        if not departures or not channel:
            return None
        for item in channel.get("streams") or ():
            stream_id = item.get("id") if isinstance(item, dict) else item
            if stream_id in departures:
                return departures[stream_id]
        return None

    def _record_event_window_kept(
        self, rule, candidate_ids, executor, departures, results, dry_run,
    ) -> None:
        """Orphan Cleanup is None: say which ended event channels stay (njvjm)."""
        for channel_id in sorted(candidate_ids):
            channel = executor._channel_by_id.get(channel_id)
            verdict = self._event_window_departure(channel, departures)
            if verdict is None:
                continue
            channel_name = display_name(channel, "(no name)")
            description = (
                f"Kept {name_phrase(channel, 'channel')}: "
                f"{event_window_departure_text(verdict)}, but Orphan Cleanup is "
                f"None for rule '{rule.name}', so nothing is removed"
            )
            results["execution_log"].append({
                "stream_id": None,
                "stream_name": f"[Event schedule] {channel_name}",
                "m3u_account_id": None,
                "rules_evaluated": [],
                "actions_executed": [{
                    "type": "event_window_kept",
                    "description": description,
                    "success": True,
                    "entity_id": channel_id,
                    "error": None,
                    "event_window": verdict.as_dict(),
                }],
            })
            if dry_run:
                results["dry_run_results"].append({
                    "stream_id": None,
                    "stream_name": f"[Event schedule] {channel_name}",
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "action": description,
                    "would_create": False,
                    "would_modify": False,
                    "event_window": verdict.as_dict(),
                })

    async def _reconcile_orphans(
        self,
        rules: list[ChannelPipelineRule],
        rule_channel_order: dict,
        executor,
        execution: ChannelPipelineExecution,
        results: dict,
        dry_run: bool,
        settings=None,
        planning=None,
    ):
        """
        Reconcile orphaned channels after pipeline execution.

        For each rule that was executed, compare its previous managed_channel_ids
        with the current set of channel IDs. Orphans (previous - current) are
        cleaned up according to the rule's orphan_action setting.
        """
        from services.pipeline_write_plan import PlanningContext
        planning = planning or PlanningContext()
        persist = not dry_run and planning.allow_internal_side_effects
        session = get_session()
        try:
            for rule in rules:
                if rule.id in results.get(
                    "orphan_reconciliation_skipped_rule_ids", []
                ):
                    logger.warning(
                        "[AUTO-CREATE-ENGINE] Rule '%s': orphan reconciliation "
                        "skipped because required-provider coverage was not "
                        "fully observable this run",
                        rule.name,
                    )
                    continue
                # HARD BYPASS for event_sync rules (bead ti939.1.3; epic
                # ti939 policy decision 6). Dispatcharr owns the master channels'
                # lifecycle (creates/updates/deletes them from the master
                # auto-sync group, preserving UUIDs); ECM never owns any
                # channel under an event_sync rule. managed_channel_ids must
                # therefore NEVER be populated for this rule kind — a
                # half-populated set against Dispatcharr-owned channels would
                # make this pass "reconcile" (delete/move) channels ECM does
                # not own. Note this is stricter than orphan_action="none",
                # which still records managed_channel_ids below; event_sync
                # skips even that, forcing orphan-action semantics to none.
                # run_pipeline already filters event_sync rules out of the
                # list this method receives — this guard is belt-and-braces
                # for any direct caller.
                event_sync_promote_group_id = None
                if rule.is_event_sync():
                    cfg = rule.get_event_sync_config() or {}
                    if not cfg.get("promote_unmatched"):
                        logger.debug(
                            "[AUTO-CREATE-ENGINE] Rule '%s': event_sync kind — "
                            "orphan reconciliation hard-bypassed "
                            "(Dispatcharr owns master-channel lifecycle)",
                            rule.name,
                        )
                        continue
                    # bead ti939.4.1: promotion-enabled event_sync rules DO
                    # reconcile — their managed set contains ONLY the
                    # ECM-promoted channels in promote_target_group_id (the
                    # attach phase registers nothing else; the register site
                    # re-asserts it). Lifecycle is reconciliation-driven by
                    # Policy decision: a promoted channel is current iff its
                    # justifying unmatched stream was observed in the
                    # provider playlist THIS run — no wall-clock arithmetic,
                    # no timestamps, no run counters anywhere below. The
                    # target group id is kept as a LAST-RESORT ownership
                    # rail on the delete loop.
                    event_sync_promote_group_id = cfg.get(
                        "promote_target_group_id"
                    )
                    if event_sync_promote_group_id is None:
                        # Config drifted (promote on, target gone) — refuse
                        # to reconcile rather than guess ownership.
                        logger.warning(
                            "[AUTO-CREATE-ENGINE] Rule '%s': promote_unmatched "
                            "set but no promote_target_group_id — orphan "
                            "reconciliation skipped for safety", rule.name,
                        )
                        continue

                orphan_action = getattr(rule, 'orphan_action', 'delete') or 'delete'
                logger.debug(
                    "[AUTO-CREATE-ENGINE] Rule '%s': orphan_action=%s, "
                    "managed_channel_ids=%s",
                    rule.name, orphan_action, rule.managed_channel_ids is not None
                )

                # Bead njvjm: skip verdicts of this rule's scheduled event
                # window (empty for 0008 windows and Event Sync rules).
                event_departures = (
                    {} if event_sync_promote_group_id is not None
                    else results.get("event_window_departures", {}).get(rule.id, {})
                )

                # orphan_action "none" means skip reconciliation entirely for this rule
                if orphan_action == 'none':
                    current_ids = set(rule_channel_order.get(rule.id, []))
                    if event_departures and rule.managed_channel_ids is not None:
                        self._record_event_window_kept(
                            rule,
                            (set(rule.get_managed_channel_ids()) - current_ids)
                            & set(executor._channel_by_id),
                            executor, event_departures, results, dry_run,
                        )
                    if current_ids and not dry_run:
                        rule.set_managed_channel_ids(list(current_ids))
                        session.query(ChannelPipelineRule).filter(
                            ChannelPipelineRule.id == rule.id,
                            ChannelPipelineRule.created_at == rule.created_at,
                        ).update({"managed_channel_ids": rule.managed_channel_ids}, synchronize_session=False)
                    continue

                current_ids = set(rule_channel_order.get(rule.id, []))
                previous_ids = set(rule.get_managed_channel_ids())

                # First run after upgrade: managed_channel_ids is null
                # Just populate, don't delete anything
                if rule.managed_channel_ids is None:
                    if current_ids and not dry_run:
                        rule.set_managed_channel_ids(list(current_ids))
                        session.query(ChannelPipelineRule).filter(
                            ChannelPipelineRule.id == rule.id,
                            ChannelPipelineRule.created_at == rule.created_at,
                        ).update({"managed_channel_ids": rule.managed_channel_ids}, synchronize_session=False)
                    logger.info(
                        "[AUTO-CREATE-ENGINE] Rule '%s': first run, populated "
                        "%s managed channel IDs",
                        rule.name, len(current_ids)
                    )
                    continue

                orphan_ids = previous_ids - current_ids

                # Filter out stale orphans: IDs that no longer exist in
                # Dispatcharr (already deleted externally or via re-import).
                # Only keep orphans that actually still exist as channels —
                # there's no point trying to delete something that's already gone,
                # and it prevents delete/re-import cycles from triggering
                # mass orphan cleanup and renumbering.
                if orphan_ids:
                    existing_channel_ids = set(executor._channel_by_id.keys())
                    stale_ids = orphan_ids - existing_channel_ids
                    if stale_ids:
                        logger.info(
                            "[AUTO-CREATE-ENGINE] Rule '%s': %s orphan ID(s) no "
                            "longer exist in Dispatcharr (already deleted/re-imported), skipping",
                            rule.name, len(stale_ids)
                        )
                        orphan_ids -= stale_ids

                # bead ti939.4.1 ownership rail (last resort, belt over the
                # register-time invariant): a promotion-enabled event_sync
                # rule may only ever delete/move channels INSIDE its
                # promotion target group. Any orphan candidate outside it
                # means the managed set was polluted — WARN and refuse that
                # id rather than touch a channel ECM does not own.
                if event_sync_promote_group_id is not None and orphan_ids:
                    foreign_ids = {
                        cid for cid in orphan_ids
                        if (executor._channel_by_id.get(cid) or {}).get(
                            "channel_group_id"
                        ) != event_sync_promote_group_id
                    }
                    if foreign_ids:
                        logger.warning(
                            "[AUTO-CREATE-ENGINE] Rule '%s': %s managed "
                            "channel id(s) %s are OUTSIDE the promotion "
                            "target group %s — refusing to reconcile them "
                            "(ownership invariant; managed set was "
                            "polluted)",
                            rule.name, len(foreign_ids),
                            sorted(foreign_ids)[:10],
                            event_sync_promote_group_id,
                        )
                        orphan_ids -= foreign_ids

                logger.debug(
                    "[AUTO-CREATE-ENGINE] Rule '%s': previous=%s "
                    "current=%s orphans=%s orphan_ids=%s",
                    rule.name, len(previous_ids),
                    len(current_ids), len(orphan_ids),
                    list(orphan_ids)[:20]
                )

                if not orphan_ids:
                    # No orphans — just update managed set
                    if persist and current_ids != previous_ids:
                        rule.set_managed_channel_ids(list(current_ids))
                        session.query(ChannelPipelineRule).filter(
                            ChannelPipelineRule.id == rule.id,
                            ChannelPipelineRule.created_at == rule.created_at,
                        ).update({"managed_channel_ids": rule.managed_channel_ids}, synchronize_session=False)
                    continue

                logger.info(
                    "[AUTO-CREATE-ENGINE] Rule '%s': %s orphaned channels "
                    "(previous=%s, current=%s)",
                    rule.name, len(orphan_ids),
                    len(previous_ids), len(current_ids)
                )

                # Track groups that may become empty (for delete_and_cleanup_groups)
                affected_group_ids = set()

                for channel_id in orphan_ids:
                    channel = executor._channel_by_id.get(channel_id, {})
                    # Operator-facing: names, never ID numbers (ly1ns).
                    channel_name = display_name(channel, "(no name)")
                    channel_phrase = name_phrase(executor._channel_by_id.get(channel_id), "channel")
                    # Bead njvjm: the event-schedule reason, when that is why.
                    event_verdict = self._event_window_departure(channel, event_departures)
                    event_reason = (
                        f": {event_window_departure_text(event_verdict)}"
                        if event_verdict is not None else ""
                    )

                    if dry_run:
                        action_desc = {
                            "delete": f"Would delete orphaned {channel_phrase}",
                            "move_uncategorized": f"Would move orphaned {channel_phrase} to Uncategorized",
                            "delete_and_cleanup_groups": f"Would delete orphaned {channel_phrase} + cleanup empty groups",
                        }.get(orphan_action, f"Would delete orphaned {channel_phrase}")

                        dry_entry = {
                            "stream_id": None,
                            "stream_name": f"[Orphan] {channel_name}",
                            "rule_id": rule.id,
                            "rule_name": rule.name,
                            "action": action_desc + event_reason,
                            "would_create": False,
                            "would_modify": orphan_action == "move_uncategorized"
                        }
                        if event_verdict is not None:
                            dry_entry["event_window"] = event_verdict.as_dict()
                        results["dry_run_results"].append(dry_entry)
                        results["channels_removed"] += 1
                        continue

                    # Execute cleanup based on setting
                    if orphan_action == "move_uncategorized":
                        action_result = await executor.move_channel_to_uncategorized(channel_id)
                        if action_result.success:
                            results["channels_moved"] += 1
                    else:
                        # "delete" or "delete_and_cleanup_groups"
                        if channel.get("channel_group"):
                            affected_group_ids.add(channel["channel_group"])
                        action_result = await executor.remove_channel(channel_id)
                        if action_result.success:
                            results["channels_removed"] += 1

                    if event_verdict is not None and action_result.success:
                        executor.journal_event_window(
                            action_type="event_window_remove",
                            channel_id=channel_id,
                            channel_name=channel_name,
                            description=(
                                f"{action_result.description} for rule "
                                f"'{rule.name}'{event_reason}"
                            ),
                            before_value={
                                "rule_id": rule.id,
                                "orphan_action": orphan_action,
                                "channel_group_id": channel.get("channel_group_id"),
                                "channel_number": channel.get("channel_number"),
                            },
                            after_value={
                                k: v for k, v in event_verdict.as_dict().items()
                                if k != "now"
                            },
                        )

                    # Log the cleanup action
                    results["execution_log"].append({
                        "stream_id": None,
                        "stream_name": f"[Orphan] {channel_name}",
                        "m3u_account_id": None,
                        "rules_evaluated": [],
                        "actions_executed": [{
                            "type": action_result.action_type,
                            "description": action_result.description + event_reason,
                            "success": action_result.success,
                            "entity_id": channel_id,
                            "error": action_result.error,
                            **({"event_window": event_verdict.as_dict()}
                               if event_verdict is not None else {}),
                        }]
                    })

                # For delete_and_cleanup_groups: check if any groups are now empty
                if not dry_run and orphan_action == "delete_and_cleanup_groups" and affected_group_ids:
                    for group_id in affected_group_ids:
                        group_result = await executor.delete_group_if_empty(group_id)
                        if group_result.success and not group_result.skipped:
                            results["execution_log"].append({
                                "stream_id": None,
                                "stream_name": f"[Cleanup] Empty group {group_result.entity_name}",
                                "m3u_account_id": None,
                                "rules_evaluated": [],
                                "actions_executed": [{
                                    "type": group_result.action_type,
                                    "description": group_result.description,
                                    "success": group_result.success,
                                    "entity_id": group_id,
                                    "error": group_result.error
                                }]
                            })

                # Renumber remaining channels to close gaps
                remaining_channel_ids = list(dict.fromkeys(rule_channel_order.get(rule.id, [])))
                # Filter out orphans to keep only current channels in their sorted order
                remaining_channel_ids = [cid for cid in remaining_channel_ids if cid not in orphan_ids]
                starting_number = _get_rule_starting_number(rule)

                # GH #833: a fixed/range create number controls allocation of
                # genuinely new channels; it is not permission to rewrite the
                # manual numbers of surviving channels.  Post-cleanup gap
                # closing belongs to channel sorting and therefore requires the
                # same explicit sort_field opt-in as Pass 3.
                if remaining_channel_ids and starting_number is not None and rule.sort_field:
                    if dry_run:
                        results["dry_run_results"].append({
                            "stream_id": None,
                            "stream_name": "[Renumber after cleanup]",
                            "rule_id": rule.id,
                            "rule_name": rule.name,
                            "action": f"Would renumber {len(remaining_channel_ids)} channels starting at #{starting_number}",
                            "would_create": False,
                            "would_modify": True
                        })
                    else:
                        try:
                            # Exempt from the jjjnh/dtv8p numbering-baseline
                            # rule (bead hjtln.6): ECM-owned same-run
                            # automation that plans and writes these numbers
                            # within one run. Rollback is not exempt (wbqlf).
                            await self.client.assign_channel_numbers(remaining_channel_ids, starting_number)
                            self._record_renumber_written(
                                results, remaining_channel_ids, starting_number,
                            )
                            # Auto-rename channel names after orphan renumber
                            rename_count = await _auto_rename_after_renumber(
                                self.client, remaining_channel_ids, starting_number, settings
                            )
                            rename_note = f", renamed {rename_count} channel names" if rename_count else ""
                            results["execution_log"].append({
                                "stream_id": None,
                                "stream_name": f"[Renumber] Rule '{rule.name}' after orphan cleanup",
                                "m3u_account_id": None,
                                "rules_evaluated": [],
                                "actions_executed": [{
                                    "type": "renumber_channels",
                                    "description": f"Renumbered {len(remaining_channel_ids)} channels starting at #{starting_number} after removing {len(orphan_ids)} orphans{rename_note}",
                                    "success": True,
                                    "entity_id": None,
                                    "error": None
                                }]
                            })
                            logger.info(
                                "[AUTO-CREATE-ENGINE] Rule '%s': renumbered %s channels "
                                "starting at #%s after orphan cleanup%s",
                                rule.name, len(remaining_channel_ids),
                                starting_number, rename_note
                            )
                        except Exception as e:
                            orphan_renumber_error = _engine_error(
                                e,
                                f"Failed to renumber channels after orphan "
                                f"cleanup for rule '{rule.name}'",
                            )
                            # y3m6o.1 review: this site previously ONLY logged —
                            # a renumber-after-orphan-cleanup failure was
                            # completely silent and finalized green with zero
                            # operator trace. Add (a) a success=False
                            # execution_log entry for parity with the other two
                            # renumber sites, AND (b) run-level aggregation so the
                            # run finalizes ``completed_with_errors``.
                            results["execution_log"].append({
                                "stream_id": None,
                                "stream_name": f"[Renumber] Rule '{rule.name}' after orphan cleanup",
                                "m3u_account_id": None,
                                "rules_evaluated": [],
                                "actions_executed": [{
                                    "type": "renumber_channels",
                                    "description": orphan_renumber_error,
                                    "success": False,
                                    "entity_id": None,
                                    "error": orphan_renumber_error,
                                }]
                            })
                            self._record_failed_phase(
                                results, phase="renumber_channels",
                                rule_id=rule.id, rule_name=rule.name,
                                error=orphan_renumber_error,
                            )

                # Update managed_channel_ids (not during dry run).
                #
                # y3m6o.1 review judgment call: we ADVANCE the managed set even
                # when the renumber above raised. ``managed_channel_ids`` is a
                # MEMBERSHIP/ownership ledger (previous vs current drives orphan
                # detection next run) — it is orthogonal to channel NUMBERING.
                # ``current_ids`` reflects the correct post-cleanup membership
                # regardless of whether the cosmetic renumber succeeded, so
                # persisting it keeps orphan detection accurate. The renumber is
                # NOT gated by this ledger: both renumber passes (rule-level Pass
                # 3 and this post-cleanup one) re-run unconditionally and
                # idempotently every execution, so the failed renumber is retried
                # on the next run whether or not we advance here. NOT advancing
                # would instead leave the membership ledger stale for a run
                # (degrading orphan detection) without actually gating any retry.
                # The failure is no longer silent: it is now logged, recorded in
                # the execution_log, and aggregated into completed_with_errors.
                if persist:
                    rule.set_managed_channel_ids(list(current_ids))
                    session.query(ChannelPipelineRule).filter(
                        ChannelPipelineRule.id == rule.id,
                        ChannelPipelineRule.created_at == rule.created_at,
                    ).update({"managed_channel_ids": rule.managed_channel_ids}, synchronize_session=False)

            if persist:
                session.commit()
        except Exception as e:
            session.rollback()
            logger.error("[AUTO-CREATE-ENGINE] Failed to sync managed channel IDs: %s", redact_exception(e))
        finally:
            session.close()

    # =========================================================================
    # Execution Tracking
    # =========================================================================

    async def _create_execution(self, mode: str, triggered_by: str) -> ChannelPipelineExecution:
        """Create a new execution record."""
        session = get_session()
        try:
            execution = ChannelPipelineExecution(
                mode=mode,
                triggered_by=triggered_by,
                started_at=datetime.utcnow(),
                status="running"
            )
            session.add(execution)
            session.commit()
            session.refresh(execution)
            return execution
        finally:
            session.close()

    async def start_selected_execution(
        self, *, triggered_by: str, rule_ids: list[int], execution_origin: dict
    ) -> int:
        """Create selected-run history before validation or external reads."""
        session = get_session()
        try:
            execution = ChannelPipelineExecution(
                mode="execute",
                triggered_by=triggered_by,
                started_at=datetime.utcnow(),
                status="running",
            )
            execution.set_execution_log([
                {"type": "scheduled_task_origin", **execution_origin},
                {"type": "selected_rule_scope", "selected_rule_ids": list(rule_ids)},
            ])
            session.add(execution)
            session.commit()
            session.refresh(execution)
            return execution.id
        finally:
            session.close()

    async def fail_selected_execution(
        self,
        execution_id: int,
        *,
        error: str,
        selection_issues: list | None = None,
        missing_rule_ids: list | None = None,
    ) -> None:
        """Terminalize a selected run while retaining its invocation identity."""
        execution = await self._load_execution(execution_id)
        if execution is None or execution.status != "running":
            return
        now = datetime.utcnow()
        execution.completed_at = now
        execution.duration_seconds = (
            (now - execution.started_at).total_seconds()
            if execution.started_at else 0.0
        )
        execution.status = "failed"
        execution.error_message = error
        log = execution.get_execution_log()
        for entry in log:
            if entry.get("type") == "selected_rule_scope":
                if selection_issues:
                    entry["selection_issues"] = selection_issues
                if missing_rule_ids:
                    entry["missing_rule_ids"] = missing_rule_ids
        execution.set_execution_log(log)
        state = execution.get_selected_rule_outcome_state()
        if state["integrity"] == "valid":
            terminal = {
                "completed", "completed_with_errors", "skipped", "capped",
                "failed", "interrupted", "not_run", "abandoned",
            }
            execution.set_selected_rule_outcomes([
                outcome if outcome["status"] in terminal else {
                    **outcome,
                    "status": (
                        "interrupted"
                        if outcome["status"] == "running"
                        else "not_run"
                    ),
                }
                for outcome in state["outcomes"]
            ])
        await self._save_execution(execution)

    async def _load_execution(self, execution_id: int) -> ChannelPipelineExecution | None:
        """Load an existing execution record by id (bd-enfsy: reuses the row
        the router pre-created when enqueuing background work)."""
        session = get_session()
        try:
            execution = session.query(ChannelPipelineExecution).filter(
                ChannelPipelineExecution.id == execution_id
            ).first()
            if execution is not None:
                # Detach so it can be mutated outside this session and saved
                # via _save_execution(merge) like a freshly-created one.
                session.expunge(execution)
            return execution
        finally:
            session.close()

    async def _persist_selected_worker_snapshot(
        self, execution_id: int, rules: list[ChannelPipelineRule]
    ) -> None:
        """Replace request-time identity with the validated worker-start snapshot."""
        session = get_session()
        try:
            execution = session.query(ChannelPipelineExecution).filter(
                ChannelPipelineExecution.id == execution_id
            ).first()
            if execution is None:
                return
            execution.set_selected_rule_outcomes([{
                "rule_id": rule.id,
                "rule_name": rule.name,
                "rule_kind": "event_sync" if rule.is_event_sync() else "standard",
                "status": "pending",
            } for rule in rules])
            session.commit()
        finally:
            session.close()

    async def _persist_selected_rule_checkpoints(
        self, execution_id: int, updates: list[dict],
    ) -> None:
        """Persist bounded selected-run lifecycle transitions in canonical order."""
        if not updates:
            return
        session = get_session()
        try:
            execution = session.query(ChannelPipelineExecution).filter(
                ChannelPipelineExecution.id == execution_id
            ).first()
            if execution is None:
                return
            state = execution.get_selected_rule_outcome_state()
            if state["integrity"] != "valid":
                return
            by_id = {update["rule_id"]: update for update in updates}
            execution.set_selected_rule_outcomes([
                {**outcome, **by_id.get(outcome["rule_id"], {})}
                for outcome in state["outcomes"]
            ])
            session.commit()
        finally:
            session.close()

    async def _finalize_no_op_execution(self, execution_id: int) -> None:
        """Mark a pre-created execution as completed when there's no work to do
        (e.g. no enabled rules). Without this the row would remain in
        ``status="running"`` forever and the frontend poller would spin."""
        session = get_session()
        try:
            execution = session.query(ChannelPipelineExecution).filter(
                ChannelPipelineExecution.id == execution_id
            ).first()
            if execution is None:
                return
            now = datetime.utcnow()
            execution.completed_at = now
            execution.duration_seconds = (now - execution.started_at).total_seconds() if execution.started_at else 0.0
            execution.status = "completed"
            session.commit()
        finally:
            session.close()

    async def _save_execution(self, execution: ChannelPipelineExecution):
        """Save execution record."""
        session = get_session()
        try:
            session.merge(execution)
            session.commit()
        finally:
            session.close()

    async def _capture_snapshot(
        self,
        execution_id: int,
        include_auto_created_group_ids: set | None = None,
    ) -> None:
        """Persist a pre-run ChannelPipelineSnapshot for ``execution_id`` (ADR-010).

        Serializes the manual (non-Dispatcharr-auto-created) channel<->stream
        state from the already-loaded in-memory ``self._existing_channels`` —
        no per-channel API call, no N+1 (ADR-010 §D2). One row per execution,
        linked 1:1 via FK.

        Per-channel payload (STREAM IDS ONLY — never URLs, §D1):
        ``{id, name, channel_group_id, epg_data_id, tvg_id, stream_ids:[int]}``

        Channels where ``auto_created`` is truthy are EXCLUDED (§D3) — they are
        Dispatcharr-owned, regenerable state that Dispatcharr re-derives on
        every refresh; restoring them would fight Dispatcharr's own sync and
        bloat the snapshot. The filter mirrors ``channels.py:614``'s
        ``not ch.get("auto_created", False)``.

        ``include_auto_created_group_ids`` (ti939.2.1) is the narrow event_sync
        exception to §D3: auto-created channels in these groups — the event
        MASTER groups of the event_sync rules that will run — ARE captured,
        because the attach phase mutates their stream lists and a rollback /
        restore must be able to write back the pre-run stream-set. Dispatcharr
        preserves foreign streams across refreshes (verified in the ti939
        feasibility read), so restoring these stream-sets does not fight
        Dispatcharr's sync the way restoring its regenerable metadata would.

        Capture-failure policy (ADR-010 §D2, uc51o.2 v1 default):
        LOG-AND-PROCEED. A capture failure must NOT abort the mutating run —
        it logs a WARNING and the run continues with NO snapshot (the run is
        still revertible via the legacy entity-rollback). It does NOT raise.
        """
        include_group_ids = include_auto_created_group_ids or set()
        try:
            channels = []
            for ch in (self._existing_channels or []):
                # §D3: exclude Dispatcharr-auto-created-from-groups channels —
                # EXCEPT event_sync master-group channels (see docstring).
                if ch.get("auto_created", False) \
                        and ch.get("channel_group_id") not in include_group_ids:
                    continue
                # §D1: stream IDs only. Match the executor's own coercion
                # (executor.py:918) — Dispatcharr embeds streams as a list of
                # IDs (or, defensively, dicts carrying an "id").
                stream_ids = [
                    s["id"] if isinstance(s, dict) else s
                    for s in ch.get("streams", [])
                ]
                entry = {
                    "id": ch.get("id"),
                    "name": ch.get("name"),
                    "channel_group_id": ch.get("channel_group_id"),
                    "epg_data_id": ch.get("epg_data_id"),
                    "tvg_id": ch.get("tvg_id"),
                    "stream_ids": stream_ids,
                }
                # Bead svpj0: the radio flag, on a Dispatcharr that has it
                # (0.32+). Captured only when the read carried the field, so
                # a restore never sends it to a Dispatcharr that would drop it.
                if "is_radio" in ch:
                    entry["is_radio"] = bool(ch.get("is_radio"))
                if ch.get("auto_created", False):
                    # Only reachable via the include set: an event_sync
                    # MASTER-group channel. Flag it so restore_snapshot
                    # writes back ONLY the stream list (PR #616 review /
                    # bead ti939.2.3): ECM's attach phase mutates nothing
                    # but streams on these Dispatcharr-owned channels, and
                    # restoring their captured name/group/epg/tvg would
                    # revert Dispatcharr's own in-place updates (e.g. a
                    # "TBD vs TBD" -> real-matchup slot rename) to stale
                    # pre-run values ECM never touched.
                    entry["event_sync_master"] = True
                channels.append(entry)

            session = get_session()
            try:
                snapshot = ChannelPipelineSnapshot(
                    execution_id=execution_id,
                    snapshot_time=datetime.utcnow(),
                    channel_count=len(channels),
                )
                snapshot.set_channels_data({"channels": channels})
                session.add(snapshot)
                session.commit()
                logger.info(
                    "[AUTO-CREATE-ENGINE] Captured pre-run snapshot for "
                    "execution_id=%s (%s manual channels)",
                    execution_id, len(channels),
                )
            finally:
                session.close()
        except Exception as e:
            # Log-and-proceed: never abort the mutating run on a capture
            # failure. The run remains revertible via the legacy
            # entity-rollback; the execution simply has no snapshot.
            logger.warning(
                "[AUTO-CREATE-ENGINE] Failed to capture pre-run snapshot for "
                "execution_id=%s; run proceeds WITHOUT a snapshot (legacy "
                "rollback still available): %s",
                execution_id, redact_log_diagnostic(str(e)),
            )

    async def _record_conflict(
        self,
        execution: ChannelPipelineExecution,
        stream: StreamContext,
        winning_rule: ChannelPipelineRule,
        losing_rules: list[ChannelPipelineRule],
        conflict_type: str
    ):
        """Record a conflict in the database."""
        session = get_session()
        try:
            conflict = ChannelPipelineConflict(
                execution_id=execution.id,
                stream_id=stream.stream_id,
                stream_name=stream.stream_name,
                winning_rule_id=winning_rule.id,
                conflict_type=conflict_type,
                resolution="first_rule_wins",
                description=f"Multiple rules matched stream '{stream.stream_name}': "
                           f"rule '{winning_rule.name}' (priority {winning_rule.priority}) won"
            )
            conflict.set_losing_rule_ids([r.id for r in losing_rules])
            session.add(conflict)
            session.commit()
        finally:
            session.close()

    async def _update_rule_stats(self, rules: list[ChannelPipelineRule], results: dict):
        """Update rule statistics after execution."""
        rule_match_counts = results.get("rule_match_counts", {})
        session = get_session()
        try:
            for rule in rules:
                rule.last_run_at = datetime.utcnow()
                matches = rule_match_counts.get(rule.id, 0)
                rule.match_count = matches
                # A detached run snapshot is not current configuration. Update
                # runtime columns only, and never recreate a deleted identity.
                session.query(ChannelPipelineRule).filter(
                    ChannelPipelineRule.id == rule.id,
                    ChannelPipelineRule.created_at == rule.created_at,
                ).update({
                    "last_run_at": rule.last_run_at,
                    "match_count": rule.match_count,
                }, synchronize_session=False)
            session.commit()
        finally:
            session.close()

    # =========================================================================
    # Rollback
    # =========================================================================

    async def _rollback_created_entity(self, entity: dict) -> Optional[dict]:
        """Rollback a created entity by deleting it.

        Returns None when the entity is gone: deleted now, or already deleted,
        which is what a retried rollback finds for an entity an earlier
        attempt removed (bead hjtln.17). "Already deleted" is a 404 on the
        entity's own resource URL while the connection check passes
        (:meth:`_is_entity_gone`, bead hjtln.39); a 404 anywhere else (a
        login 404) or under a broken connection (a wrong URL prefix) is a
        failed delete. When the delete failed and the entity may still exist,
        returns ``{"reason": "delete_failed"}``, or ``{"reason": "rejected",
        "statusCode": n}`` when Dispatcharr refused it for good (see
        :meth:`_failure_reason`). A group delete Dispatcharr 0.33+ refused
        because an M3U account links the group also carries ``"refusal":
        "m3u_account_linked"`` (bead 3smia), the one upstream reason reported;
        any other refusal's body stays out of the result.
        """
        entity_type = entity.get("type")
        entity_id = entity.get("id")

        try:
            if entity_type == "channel":
                await self.client.delete_channel(entity_id)
                logger.info("[AUTO-CREATE-ENGINE] Deleted channel %s (%s)", entity_id, entity.get('name'))
            elif entity_type == "group":
                await self.client.delete_channel_group(entity_id)
                logger.info("[AUTO-CREATE-ENGINE] Deleted group %s (%s)", entity_id, entity.get('name'))
        except Exception as e:
            if await self._is_entity_gone(e, entity_type, entity_id):
                logger.info(
                    "[AUTO-CREATE-ENGINE] %s %s was already deleted",
                    entity_type, entity_id,
                )
                return None
            logger.error(
                "[AUTO-CREATE-ENGINE] Failed to rollback %s %s: %s",
                entity_type, entity_id, redact_log_diagnostic(str(e)),
            )
            failure = await self._trusted_failure_reason(
                e, "delete_failed",
                channel_id=entity_id if entity_type == "channel" else None,
            )
            if (
                entity_type == "group"
                and failure.get("reason") == "rejected"
                and is_m3u_association_refusal(e)
            ):
                failure["refusal"] = M3U_ACCOUNT_LINKED_REFUSAL
            return failure
        return None

    @staticmethod
    def _failure_reason(
        exc: BaseException, retryable_reason: str, channel_id=None,
    ) -> dict:
        """The reason a failed rollback write is reported under (bead hjtln.17).

        ``retryable_reason`` for a failure a retry may fix; otherwise the
        permanent reason from :func:`_permanent_rollback_failure` with the
        HTTP ``statusCode``. ``channel_id`` is the channel the write was for,
        so a 404 counts as ``channel_deleted`` only when it is that channel's
        own resource (bead hjtln.36).
        """
        permanent = _permanent_rollback_failure(exc, channel_id)
        if permanent is None:
            return {"reason": retryable_reason}
        reason, status = permanent
        return {"reason": reason, "statusCode": status}

    async def _trusted_failure_reason(
        self, exc: BaseException, retryable_reason: str, channel_id=None,
    ) -> dict:
        """:meth:`_failure_reason`, with ``channel_deleted`` only while the
        connection check passes (bead hjtln.39); otherwise the 404 is the
        retryable ``retryable_reason``, as a wrong URL prefix 404s every
        channel's own URL too."""
        failure = self._failure_reason(exc, retryable_reason, channel_id=channel_id)
        if (
            failure.get("reason") == "channel_deleted"
            and not await self._revert_connection_confirmed()
        ):
            return {"reason": retryable_reason}
        return failure

    async def _rollback_modified_entity(
        self, entity: dict,
    ) -> tuple[bool, Optional[dict]]:
        """Write a modified channel's ``previous`` state back.

        WARNING: this overwrites what ``previous`` holds. For a stream list
        that is the channel's FULL list, clobbering any streams a concurrent
        edit added after the merge; ``_journal_driven_unmerge`` (jnzst Q4) is
        the surgical alternative and is preferred when journal provenance is
        available. Since bead rmjpm the rollback passes only stream lists
        here; every other field goes through :meth:`_restore_record_fields`.

        Returns ``(landed, failure)``: ``landed`` is True only when a write
        was sent and landed (review W2 and S2). ``failure`` is None unless
        the write raised; then it is ``{"reason": ...}`` (plus
        ``statusCode``), from :meth:`_failure_reason` (bead hjtln.17).
        """
        entity_type = entity.get("type")
        entity_id = entity.get("id")
        previous = entity.get("previous", {})
        landed = False
        failure: Optional[dict] = None
        try:
            if entity_type == "channel" and previous:
                await self.client.update_channel(entity_id, previous)
                landed = True
                logger.info("[AUTO-CREATE-ENGINE] Restored channel %s to previous state", entity_id)
        except Exception as e:
            failure = await self._trusted_failure_reason(
                e, "restore_failed",
                channel_id=entity_id if entity_type == "channel" else None,
            )
            logger.error(
                "[AUTO-CREATE-ENGINE] Failed to restore %s %s: %s",
                entity_type, entity_id, redact_log_diagnostic(str(e)),
            )
        return landed, failure

    async def _read_channel_once(self, cache: dict, channel_id):
        """The channel's state for the rollback, read at most once per
        rollback: a dict, ``"deleted"`` (Dispatcharr answered 404 on the
        channel's own URL while the connection check passes, bead hjtln.39)
        or None (the read failed). ``cache`` holds the answer for the next
        caller."""
        if channel_id not in cache:
            try:
                fresh = await self.client.get_channel(channel_id)
                cache[channel_id] = dict(fresh) if isinstance(fresh, dict) else None
            except Exception as exc:  # noqa: BLE001 - a failed read is reported, not fatal
                # Only a 404 for the channel's own resource means it is
                # gone; a login 404 is a failed read (bead hjtln.36), and so
                # is any 404 under a broken connection (bead hjtln.39).
                deleted = await self._is_entity_gone(exc, "channel", channel_id)
                cache[channel_id] = "deleted" if deleted else None
                if not deleted:
                    logger.warning(
                        "[AUTO-CREATE-ENGINE] Could not read channel %s before "
                        "restoring it: %s",
                        channel_id, redact_exception(exc),
                    )
        return cache[channel_id]

    @staticmethod
    def _stream_list_change(channel_id, name, state, final: list) -> Optional[dict]:
        """What writing ``final`` over the channel's current stream list
        changes (review M1, round 1), or None when nothing changes.

        ``removedStreams`` are on the channel now and not in ``final`` (the
        rollback takes them off), ``restoredStreams`` the reverse (it puts
        them back); each is ``{"id": n}``, with ``name`` when the read gave
        one. Same streams in another order is ``orderOnly`` True: the order
        is restored. An unread channel is ``unread`` True: the list is
        replaced without checking.
        """
        entry = {"channelId": channel_id, "channelName": name}
        if not isinstance(state, dict):
            return {**entry, "unread": True}
        names: dict = {}
        current: list = []
        for item in state.get("streams") or []:
            if isinstance(item, dict):
                stream_id = item.get("id")
                if item.get("name") is not None:
                    names[stream_id] = item.get("name")
            else:
                stream_id = item
            current.append(stream_id)

        def described(stream_id):
            return {"id": stream_id, **({"name": names[stream_id]} if stream_id in names else {})}

        final_set, current_set = set(final), set(current)
        removed = [described(s) for s in current if s not in final_set]
        restored = [described(s) for s in final if s not in current_set]
        order_only = not removed and not restored and current != list(final)
        if not removed and not restored and not order_only:
            return None
        return {
            **entry, "removedStreams": removed, "restoredStreams": restored,
            "orderOnly": order_only,
        }

    async def _restore_stream_records(
        self,
        modified: list[dict],
        deleted_channel_ids: set,
        entities_not_reverted: list[dict],
        cache: Optional[dict] = None,
        apply: bool = True,
    ) -> tuple[int, list[dict]]:
        """Write back the stream lists recorded on a no-snapshot run that
        merged nothing, newest first. Returns ``(restored_count,
        stream_list_changes)``; ``apply=False`` is the preview, which reads
        but writes nothing.

        Only ``streams`` is written from each record (bead rmjpm): the
        channel number and the other fields go through
        :meth:`_restore_record_fields`, which reports later changes it
        overwrites. A write that raised is listed in
        ``entities_not_reverted``.

        A recorded list is the channel's whole list, so writing it undoes any
        stream added or removed since (review M1, round 1). Each channel is
        read once, before its first write, into ``cache`` (shared with the
        field restore) and compared with the list the rollback ends on, the
        oldest record's; :meth:`_stream_list_change` describes the
        difference. The result compares the read with the list the last
        landed write left, and omits a channel only when none of its writes
        landed (confirmation round L1); a deleted channel is not listed (its
        write is reported instead).

        REVERSE order (bd-a7okb): a run that merged several streams into the
        SAME channel records cumulative lists ([A] before B, [A,B] before C,
        ...). Restore is last-write-wins, so writing newest first lets the
        earliest list, the original, win, as created-entity teardown is
        reversed. A channel the run created is deleted by the rollback, so
        its lists are not written back (bead hjtln.17; review F6). Each
        write is the same recorded value, so a retry repeats it safely.
        """
        cache = {} if cache is None else cache
        records: list[dict] = []
        final_lists: dict = {}
        for record in modified:
            previous = record.get("previous")
            if (
                record.get("type") != "channel"
                or record.get("id") in deleted_channel_ids
                or not isinstance(previous, dict)
                or "streams" not in previous
            ):
                continue
            records.append(record)
            final_lists.setdefault(record.get("id"), (record.get("name"), list(previous["streams"] or [])))

        # Each channel is read once, before its first write.
        states: dict = {}
        for channel_id in final_lists:
            states[channel_id] = await self._read_channel_once(cache, channel_id)

        # The list each channel ends on: in the preview, the oldest record's;
        # after the writes, the list of the last write that LANDED (writes
        # go newest first, so the oldest landed one). A channel none of
        # whose writes landed is not reported; one whose newer write failed
        # but an older one landed is, against the list that landed
        # (confirmation round L1). Each failed write is in
        # entities_not_reverted either way.
        ends_on: dict = {}
        restored_count = 0
        if apply:
            for record in reversed(records):
                previous = record["previous"]
                entity = {**record, "previous": {"streams": previous["streams"]}}
                landed, failure = await self._rollback_modified_entity(entity)
                if landed:
                    restored_count += 1
                    ends_on[record.get("id")] = list(previous["streams"] or [])
                if failure is not None:
                    entities_not_reverted.append(self._entity_not_reverted(entity, failure))
        else:
            ends_on = {channel_id: final for channel_id, (_, final) in final_lists.items()}

        reported: list[dict] = []
        for channel_id in sorted(ends_on, key=lambda cid: self._field_key_order((cid, ""))):
            state = states[channel_id]
            if state == "deleted":
                continue
            change = self._stream_list_change(
                channel_id, final_lists[channel_id][0], state, ends_on[channel_id],
            )
            if change is not None:
                reported.append(change)
        return restored_count, reported

    #: Keys of a channel record that :meth:`_restore_record_fields` does not
    #: write: the unmerge owns the stream lists (bead hjtln.30). Since bead
    #: 96wbv ``channel_number`` is restored here like any other field.
    #: ``logo_url`` is not a Dispatcharr channel field at all (its channel
    #: serializer has none): a read never carries it and a write ignores it,
    #: so it is neither restored nor reported, even from a record that
    #: recorded it (hjtln.30 review M2).
    _NOT_RECORD_FIELDS = frozenset({"streams", "logo_url"})

    @classmethod
    def _record_field_plan(cls, record: dict) -> tuple[dict, list[str]]:
        """``(restore, missing)`` for a channel record's logo, tvg_id, EPG and
        stream-profile fields (bead hjtln.30).

        ``restore`` maps each field the run wrote to its pre-run value. A
        record with ``written`` names the fields it wrote, so a field it only
        recorded (assign_logo's ``logo_url``) is left alone. A record saved
        before ``written`` was recorded for these fields restores every field
        in ``previous``, as the unmerged path always has. ``missing`` lists
        fields the run wrote with no pre-run value recorded. Fields marked
        ``restored_fields`` by an earlier attempt are left out of both, and
        so is ``channel_number`` on a record an attempt before bead 96wbv
        marked ``number_restored``.
        """
        previous = record.get("previous")
        if not isinstance(previous, dict):
            previous = {}
        written = record.get("written")
        if isinstance(written, dict):
            fields = [key for key in written if key not in cls._NOT_RECORD_FIELDS]
        else:
            fields = [key for key in previous if key not in cls._NOT_RECORD_FIELDS]
        done = set(record.get("restored_fields") or [])
        if record.get("number_restored"):
            done.add("channel_number")
        restore = {key: previous[key] for key in fields if key in previous and key not in done}
        missing = [key for key in fields if key not in previous and key not in done]
        return restore, missing

    @staticmethod
    def _field_key_order(key: tuple) -> tuple:
        """Sort ``(channel_id, field)`` report keys by channel id, then field."""
        channel_id, field_name = key
        is_number = isinstance(channel_id, int) and not isinstance(channel_id, bool)
        return (0 if is_number else 1, channel_id if is_number else 0, str(channel_id), field_name)

    @staticmethod
    def _field_values_match(a, b, field_name=None) -> bool:
        """True when two channel field values are the same value.

        Dispatcharr answers ids as ints; a rule may hold one as a string. A
        channel number is compared as every numbering baseline check compares
        it, so 120 and 120.0 are one number (bead 96wbv).
        """
        if field_name == "channel_number":
            return numbers_match_baseline(a, b)
        if a == b:
            return True
        if a is None or b is None or isinstance(a, bool) or isinstance(b, bool):
            return False
        if isinstance(a, (int, str)) and isinstance(b, (int, str)):
            return str(a) == str(b)
        return False

    @classmethod
    def _field_restore_targets(cls, modified: list[dict], deleted_channel_ids) -> dict:
        """``{(channel_id, field): pre-run value}``: the ``previous`` of the
        oldest record of each restorable field, the value the chain ends on
        (bead hjtln.30 review N2)."""
        targets: dict = {}
        for record in modified:
            if record.get("type") != "channel" or record.get("id") in deleted_channel_ids:
                continue
            previous = record.get("previous")
            if not isinstance(previous, dict):
                continue
            written = record.get("written")
            fields = written if isinstance(written, dict) else previous
            for field_name in fields:
                if field_name in cls._NOT_RECORD_FIELDS or field_name not in previous:
                    continue
                targets.setdefault((record.get("id"), field_name), previous[field_name])
        return targets

    def _overwrite_warning(
        self, channel_id, name, field_name, state, written, target,
    ) -> Optional[dict]:
        """The overwrite warning for a field, decided at its first read, or
        None (bead hjtln.30 review N2). ``written`` is the newest record
        still to undo, so its value is the one the run finally left."""
        entry = {"channelId": channel_id, "channelName": name, "field": field_name}
        if written is not None and field_name in written:
            entry["runValue"] = written[field_name]
        if not isinstance(state, dict) or field_name not in state:
            return {**entry, "reason": "unread"}
        current = state[field_name]
        if self._field_values_match(current, target, field_name):
            return None
        if written is not None:
            if self._field_values_match(current, written.get(field_name), field_name):
                return None
            return {**entry, "replacedValue": current, "reason": "changed_since_run"}
        return {**entry, "replacedValue": current, "reason": "no_baseline"}

    async def _write_record_fields(self, channel_id, restore: dict) -> dict:
        """Write ``restore`` to the channel; ``{field: None | failure}``.

        One PATCH for the record. When it fails and carries several fields,
        each field is written on its own, so a value Dispatcharr refuses
        (an EPG entry that no longer exists, say) does not cost the other
        fields of the same write (hjtln.30 review). A failure is
        ``{"reason": ...}`` from :meth:`_failure_reason`.
        """
        try:
            await self.client.update_channel(channel_id, dict(restore))
            return {field_name: None for field_name in restore}
        except Exception as exc:  # noqa: BLE001 - every failed write is reported
            failure = await self._trusted_failure_reason(
                exc, "restore_failed", channel_id=channel_id,
            )
            logger.error(
                "[AUTO-CREATE-ENGINE] Failed to restore fields %s of channel %s: %s",
                sorted(restore), channel_id, redact_log_diagnostic(str(exc)),
            )
        if len(restore) == 1 or failure.get("reason") == "channel_deleted":
            return {field_name: failure for field_name in restore}
        outcomes: dict = {}
        for field_name, value in restore.items():
            try:
                await self.client.update_channel(channel_id, {field_name: value})
                outcomes[field_name] = None
            except Exception as exc:  # noqa: BLE001 - every failed write is reported
                outcomes[field_name] = await self._trusted_failure_reason(
                    exc, "restore_failed", channel_id=channel_id,
                )
                logger.error(
                    "[AUTO-CREATE-ENGINE] Failed to restore field %s of channel %s: %s",
                    field_name, channel_id, redact_log_diagnostic(str(exc)),
                )
        return outcomes

    async def _restore_record_fields(
        self,
        modified: list[dict],
        deleted_channel_ids: set,
        entities_not_reverted: list[dict],
        apply: bool = True,
        restored_values: Optional[dict] = None,
        cache: Optional[dict] = None,
    ) -> tuple[int, list[dict], list[dict], bool]:
        """Put back the channel number, logo, tvg_id, EPG and stream-profile
        values a no-snapshot run wrote, whether or not it merged streams
        (beads hjtln.30, 96wbv and rmjpm; policy decision of 2026-12-05).

        Returns ``(restored_count, skipped_field_restores,
        overwritten_field_changes, marked)``. ``apply=False`` is the preview:
        it reads but writes nothing and marks nothing, and reports what the
        rollback would do. ``restored_values``, when given, is filled with
        ``{channel_id: (channel_name, number)}`` for each channel whose
        number the rollback put back (or, in the preview, would), the last
        value written, for :meth:`_number_collisions`.

        A channel number is one more field here (bead 96wbv): it replaces
        hjtln.8's baseline-checked chain, which left a number somebody had
        changed as found. A landed number also marks its record
        ``number_restored``, the mark that chain saved.

        Rollback rolls back: each field goes back to its recorded pre-run
        value even if somebody changed it after the run. Records are undone
        newest first, so a field the run wrote twice (a -> b -> c) goes back
        through b to a. Each channel is read once, before its first write;
        ``cache`` carries reads the stream-list restore already made.

        Whether a later change is overwritten is decided once per field,
        from that first read (hjtln.30 review N2): the run's own value is the
        value it finally left, the ``written`` value of the newest record
        still to undo, not any value it passed through, so an operator who
        later picked one of the run's intermediate values is still reported.
        A read that is neither that value nor the field's pre-run target
        (the oldest record's ``previous``) is listed in
        ``overwritten_field_changes`` once, with the value it replaced and
        the value finally restored (``reason`` ``changed_since_run``;
        ``no_baseline`` for a record that did not save what the run wrote,
        so the replaced value may be the run's own; ``unread`` when the read
        failed, so the write went ahead unchecked), as soon as any step for
        the field lands. The preview applies the same rule, so preview and
        result agree whenever no write is refused.

        A field is skipped, and listed in ``skipped_field_restores``, only
        when restoring it is impossible: the channel no longer exists
        (``channel_deleted``), no pre-run value was recorded
        (``no_previous_value``), or the write failed (``restore_failed``,
        retryable) or was refused (``rejected`` with ``statusCode``;
        ``previousValue`` is the value refused). A write carrying several
        fields that fails is retried one field at a time, so one refused
        field does not leave the others. ``entities_not_reverted`` gets one
        line per record whose failure is still in the final report (review
        N1): a refusal an earlier step made good is in neither list.

        A retryable failure (``restore_failed``) or a deleted channel stops
        the field's earlier records, so a retry resumes the chain from where
        it stopped: each landed write marks its record ``restored_fields``
        and ``marked`` is True so the caller saves it. A refused value does
        not stop them (hjtln.30 review M1): an intermediate value the run
        wrote may no longer exist (an EPG entry, say), and the earlier record
        can still put the pre-run value back; the refusal is then dropped
        from the report, and the refused record is marked as well (review
        I1), so a retry does not write that intermediate value over the
        restored one once Dispatcharr would accept it.
        """
        restored_count = 0
        marked = False
        # Channel reads, shared with the stream-list restore when it ran
        # first, so each channel is read once (review M1, round 1).
        cache = {} if cache is None else cache
        skips: dict = {}
        blocked: set = set()
        landed: dict = {}
        # Per field: the overwrite warning decided at its first read (None
        # when there is none), and the records whose value was refused.
        warnings: dict = {}
        refused_records: dict = {}
        record_failures: list = []
        targets = self._field_restore_targets(modified, deleted_channel_ids)
        for record in reversed(modified):
            if record.get("type") != "channel":
                continue
            channel_id = record.get("id")
            if channel_id in deleted_channel_ids:
                continue
            restore, missing = self._record_field_plan(record)
            name = record.get("name")
            for field_name in missing:
                skips.setdefault((channel_id, field_name), {
                    "channelId": channel_id, "channelName": name,
                    "field": field_name, "reason": "no_previous_value",
                })
            for field_name in list(restore):
                key = (channel_id, field_name)
                if key in blocked:
                    # An earlier record of a field whose later write did not
                    # land: its pre-run value is the one the report names.
                    skips[key]["previousValue"] = restore.pop(field_name)
            if not restore:
                continue

            state = await self._read_channel_once(cache, channel_id)
            if state == "deleted":
                for field_name, value in restore.items():
                    key = (channel_id, field_name)
                    skips[key] = {
                        "channelId": channel_id, "channelName": name,
                        "field": field_name, "previousValue": value,
                        "reason": "channel_deleted",
                    }
                    blocked.add(key)
                continue

            written = record.get("written") if isinstance(record.get("written"), dict) else None
            for field_name in restore:
                key = (channel_id, field_name)
                if key not in warnings:
                    warnings[key] = self._overwrite_warning(
                        channel_id, name, field_name, state, written, targets.get(key),
                    )

            if apply:
                outcomes = await self._write_record_fields(channel_id, restore)
            else:
                outcomes = {field_name: None for field_name in restore}

            landed_now = [field_name for field_name, outcome in outcomes.items() if outcome is None]
            if apply and landed_now:
                restored_count += 1
                record["restored_fields"] = sorted(
                    set(record.get("restored_fields") or []) | set(landed_now)
                )
                if "channel_number" in landed_now:
                    record["number_restored"] = True
                marked = True
                logger.info(
                    "[AUTO-CREATE-ENGINE] Restored fields %s of channel %s",
                    sorted(landed_now), channel_id,
                )
            failed_here: dict = {}
            for field_name, outcome in outcomes.items():
                key = (channel_id, field_name)
                value = restore[field_name]
                if outcome is None:
                    landed[key] = value
                    if field_name == "channel_number" and restored_values is not None:
                        restored_values[channel_id] = (name, value)
                    if skips.get(key, {}).get("reason") == "rejected":
                        # An intermediate value was refused, but this
                        # earlier step put the field back after all.
                        del skips[key]
                    for refused in refused_records.pop(key, []):
                        if apply:
                            refused["restored_fields"] = sorted(
                                set(refused.get("restored_fields") or []) | {field_name}
                            )
                            if field_name == "channel_number":
                                refused["number_restored"] = True
                            marked = True
                    continue
                entry = {
                    "channelId": channel_id, "channelName": name,
                    "field": field_name, "previousValue": value, **outcome,
                }
                skips[key] = entry
                failed_here[key] = entry
                if outcome.get("reason") == "channel_deleted":
                    cache[channel_id] = "deleted"
                if outcome.get("reason") == "rejected":
                    refused_records.setdefault(key, []).append(record)
                else:
                    blocked.add(key)
            if failed_here:
                record_failures.append((record, failed_here))

        # One entities_not_reverted line per record whose own failure is
        # still the reported one (review N1).
        for record, failed_here in record_failures:
            live = [entry for key, entry in failed_here.items() if skips.get(key) is entry]
            if not live:
                continue
            worst = next(
                (e for e in live if e.get("reason") in self._RETRYABLE_ENTITY_REASONS),
                live[0],
            )
            failure = {"reason": worst["reason"]}
            if "statusCode" in worst:
                failure["statusCode"] = worst["statusCode"]
            entities_not_reverted.append(self._entity_not_reverted(record, failure))

        overwritten = [
            {**warnings[key], "restoredValue": landed[key]}
            for key in sorted(warnings, key=self._field_key_order)
            if warnings[key] is not None and key in landed
        ]
        skipped = [
            entry for _, entry in sorted(skips.items(), key=lambda item: self._field_key_order(item[0]))
        ]
        return restored_count, skipped, overwritten, marked

    async def _list_all_channels(self) -> list[dict]:
        """Every Dispatcharr channel, read page by page. Raises on a failed
        or malformed read, including a page without a whole-number
        ``count``: without it the first page cannot be known to be the last
        (review L2b, round 1)."""
        channels: list[dict] = []
        page = 1
        while True:
            result = await self.client.get_channels(page=page, page_size=100)
            if not isinstance(result, dict):
                raise ValueError("channel listing was not an object")
            count = result.get("count")
            if not isinstance(count, int) or isinstance(count, bool):
                raise ValueError("channel listing carried no count")
            rows = result.get("results") or []
            channels.extend(row for row in rows if isinstance(row, dict))
            if not rows or len(channels) >= count:
                return channels
            page += 1

    async def _number_collisions(
        self, restored_numbers: dict, deleted_channel_ids,
    ) -> tuple[bool, list[dict]]:
        """``(checked, collisions)``: restored channel numbers another channel
        uses once the rollback is done (bead 96wbv).

        ``restored_numbers`` is ``{channel_id: (name, number)}`` from
        :meth:`_restore_record_fields`. The channel list is read once, and
        each channel this rollback renumbers counts on its restored number,
        so a swap the rollback undoes is no collision. Channels in
        ``deleted_channel_ids`` are not counted: the rollback passes the
        channels it actually deleted, so a created channel whose delete
        failed still counts (review L2a, round 1); the preview passes the
        ones it would delete. "No number" collides with nothing. The lineup
        is indexed by slot once, so the check is linear (review M2).

        A retried rollback lists only the numbers restored in that attempt:
        a number an earlier attempt already put back is not checked again.

        Dispatcharr allows two channels on one number (``channel_number`` is
        a non-unique float; ``channel_number.py``), so a collision does not
        stop the restore; it is listed: one entry per other channel, with
        ``number``, ``otherChannelId`` and ``otherChannelName``. ``checked``
        is False when the list could not be read; nothing is listed then.
        """
        if not any(number is not None for _, number in restored_numbers.values()):
            return True, []
        try:
            channels = await self._list_all_channels()
        except Exception as exc:  # noqa: BLE001 - an unread list is reported, not fatal
            logger.warning(
                "[AUTO-CREATE-ENGINE] Could not read the channel list to check "
                "restored channel numbers: %s", redact_exception(exc),
            )
            return False, []
        final: dict = {}
        names: dict = {}
        for channel in channels:
            channel_id = channel.get("id")
            if channel_id in deleted_channel_ids:
                continue
            final[channel_id] = channel.get("channel_number")
            names[channel_id] = channel.get("name")
        for channel_id, (_, number) in restored_numbers.items():
            final[channel_id] = number
        # One pass to index the final lineup by slot, then one lookup per
        # restored number (review M2, round 1): the same answer as comparing
        # each restored number with every channel (``same_channel_number``),
        # in linear time. A value with no slot ("no number") collides with
        # nothing and is not indexed.
        by_slot: dict = {}
        for other, other_number in final.items():
            slot = _slot_key(other_number)
            if slot is not None:
                by_slot.setdefault(slot, []).append(other)
        collisions: list[dict] = []
        for channel_id in sorted(restored_numbers, key=lambda cid: self._field_key_order((cid, ""))):
            name, number = restored_numbers[channel_id]
            slot = _slot_key(number)
            others = [
                other for other in (by_slot.get(slot, ()) if slot is not None else ())
                if other != channel_id
            ]
            for other in sorted(others, key=lambda cid: self._field_key_order((cid, ""))):
                collisions.append({
                    "channelId": channel_id, "channelName": name, "number": number,
                    "otherChannelId": other, "otherChannelName": names.get(other),
                })
        return True, collisions

    #: ``streams_not_restored`` reasons a retry can still fix. A stream
    #: Dispatcharr deleted (``stream_deleted``), a deleted channel
    #: (``channel_deleted``) or a refused write (``rejected``,
    #: ``remove_rejected``) cannot be fixed by a retry, so it is reported but
    #: does not hold the run open (bead hjtln.17, DI-6 review F-2).
    _RETRYABLE_STREAM_REASONS = frozenset({
        "restore_failed", "remove_failed", "stream_lookup_failed",
    })

    #: ``entities_not_reverted`` reasons a retry can still fix. A deleted
    #: channel (``channel_deleted``) or a refused write (``rejected``) is
    #: reported but does not hold the run open (DI-6 review F-2).
    _RETRYABLE_ENTITY_REASONS = frozenset({"delete_failed", "restore_failed"})

    @classmethod
    def _rollback_incomplete(
        cls, streams_not_restored: list[dict],
        entities_not_reverted: list[dict] | tuple = (),
    ) -> bool:
        """True when a revert step failed in a way a retry can still fix."""
        return any(
            item.get("reason") in cls._RETRYABLE_ENTITY_REASONS
            for item in entities_not_reverted
        ) or any(
            item.get("reason") in cls._RETRYABLE_STREAM_REASONS
            for item in streams_not_restored
        )

    @classmethod
    def _stored_stream_leftovers_retryable(cls, execution) -> bool:
        """True when the run's recorded incomplete rollback lists a stream a
        retry could still revert (bead hjtln.19, review F5)."""
        left = execution.get_rollback_not_reverted()
        return bool(left) and any(
            item.get("reason") in cls._RETRYABLE_STREAM_REASONS
            for item in left["streams_not_restored"]
            if isinstance(item, dict)
        )

    @staticmethod
    def _record_rollback_outcome(
        execution, incomplete: bool, *,
        streams_not_restored: list | tuple = (),
        entities_not_reverted: list | tuple = (),
        failed_channels: list | tuple = (),
    ) -> None:
        """Persist whether a rollback attempt left the run open (bead hjtln.19).

        ``incomplete`` is the attempt's own verdict: the run was not marked
        rolled back because a change a retry can still revert did not land.
        Then the execution keeps the lists the response reports, replacing
        whatever an earlier attempt recorded, so a partial retry leaves only
        what is still left. Otherwise the run was rolled back and the record
        is cleared. A leftover no retry can fix never makes an attempt
        incomplete, so it never sets or keeps the flag. The caller commits.
        """
        if incomplete:
            execution.mark_rollback_incomplete(
                streams_not_restored=list(streams_not_restored),
                entities_not_reverted=list(entities_not_reverted),
                failed_channels=list(failed_channels),
            )
        else:
            execution.clear_rollback_incomplete()

    def _record_cleanup_rollback_left(
        self, session, execution_id: int, result: dict,
    ) -> dict:
        """Flag a run whose Event Sync cleanup rollback left changes (bead
        hjtln.34) and return the attempt's result.

        That rollback stops at the first change it cannot invert and never
        marks a run rolled back with changes left, so every change it lists
        holds the run open, and the flag keeps what the retry reads (the
        saved entities it counts the journal against, and the journal rows)
        past retention (beads hjtln.19 and hjtln.35).

        A change the run itself left uncertain is resolved by the rollback's
        inverse (bead dhjgy). When that could not be confirmed the change
        stays uncertain and is listed with ``uncertainReason``. If a retry
        can still resolve it (the read or write failed, or the read-back did
        not match) the result is retryable; otherwise, and for a change
        whose journal describes no inverse, it is not, so the route answers
        400 with the error below, which names the change and why.
        ``cleanup_error`` keeps the rollback's own error code.
        """
        from services.event_sync_cleanup import RETRYABLE_UNCERTAIN_REASONS

        left = result["streams_not_restored"]
        execution = session.get(ChannelPipelineExecution, execution_id)
        self._record_rollback_outcome(execution, True, streams_not_restored=left)
        session.commit()
        logger.warning(
            "[AUTO-CREATE-ENGINE] Event Sync cleanup rollback of execution %s "
            "left %s change(s): %s", execution_id, len(left), result["error"],
        )
        error = result["error"]
        reason = result.get("uncertain_reason")
        stop = left[0]
        change = (
            f"stream {stop.get('streamId')} on "
            f"{stop.get('channelName') or stop.get('channelId')}"
        )
        why = _UNCERTAIN_REASON_TEXT.get(reason)
        if error == "uncertain_cleanup_outcome" or (
            error == "uncertain_cleanup_unresolved" and reason not in RETRYABLE_UNCERTAIN_REASONS
        ):
            fields = {
                "retryable": False,
                "error": (
                    f"Rollback of execution {execution_id} stopped at an Event "
                    f"Sync change whose outcome the run could not confirm "
                    f"({change})"
                    + (f": {why}" if why else "")
                    + f". Newer changes were reverted; that change and the "
                    f"{len(left) - 1} older one(s) listed on the execution were "
                    f"not. The run was not marked rolled back and is kept, so "
                    f"the record is not lost to retention; retrying stops at "
                    f"the same change."
                ),
            }
        elif error == "uncertain_cleanup_unresolved":
            fields = {
                "retryable": True,
                "error": (
                    f"Rollback of execution {execution_id} is incomplete: the "
                    f"Event Sync change whose outcome the run could not confirm "
                    f"({change}) is still unconfirmed, because {why}. It still "
                    f"blocks later Event Sync cleanup on that channel. The run "
                    f"was not marked rolled back; retry the rollback."
                ),
            }
        else:
            fields = self._incomplete_rollback_fields(execution_id)
        return {
            **result, **fields, "cleanup_error": result["error"],
            "rollback_incomplete": True, "execution_id": execution_id,
        }

    @staticmethod
    def _cleanup_changes_from_record(execution) -> tuple[int, str | None]:
        """How many changes an Event Sync cleanup run confirmed, from its run
        record, once auto_creation_blob_days nulled its saved changes (bead
        zj4jf); or what the record cannot prove.

        Returns ``(count, None)`` or ``(0, missing)``. The rollback undoes
        only the run's ``event_sync`` journal rows, and each row holds all it
        needs (the channel, its uuid, the stream, its account, the action);
        the saved changes were only the cross-check that the journal is
        complete and that the run changed nothing else. These columns are
        never purged and give the same proof: a pure Event Sync run
        (``is_event_sync``) that created and updated nothing else, whose
        summary counts every confirmed attach (``attached``, which the
        executor counts with ``streams_merged``) and detach (a ``detached``
        cleanup decision).
        """
        if not execution.is_event_sync:
            return 0, (
                "the run also ran standard rules, whose changes only that list recorded"
            )
        if execution.channels_created or execution.groups_created:
            return 0, (
                f"the run created {execution.channels_created} channel(s) and "
                f"{execution.groups_created} group(s), which only that list recorded"
            )
        if execution.channels_updated:
            return 0, (
                f"the run changed {execution.channels_updated} channel setting(s) "
                f"other than streams, which only that list recorded"
            )
        summaries = [s for s in execution.get_event_sync_summary() if isinstance(s, dict)]
        attached = sum(s.get("attached") or 0 for s in summaries)
        detached = sum(
            1 for s in summaries
            for decision in ((s.get("cleanup") or {}).get("decisions") or [])
            if isinstance(decision, dict) and decision.get("decision") == "detached"
        )
        if attached != execution.streams_merged:
            return 0, (
                f"the run summary's {attached} attach(es) do not match the run's "
                f"{execution.streams_merged} stream merge(s), so the summary "
                f"cannot stand in for that list"
            )
        return attached + detached, None

    @staticmethod
    def _cleanup_not_rebuilt(execution_id: int, missing: str) -> dict:
        """The refusal of an Event Sync cleanup rollback whose saved changes
        are gone and whose run record cannot replace them (bead zj4jf)."""
        return {
            "success": False,
            "cleanup_error": "cleanup_history_incomplete_or_expired",
            "execution_id": execution_id,
            "error": (
                f"Rollback of execution {execution_id} cannot be rebuilt from "
                f"its journal: the run's saved list of changes is empty, as "
                f"auto_creation_blob_days retention leaves it, and {missing}. "
                f"Nothing was changed."
            ),
        }

    @staticmethod
    def _incomplete_rollback_fields(execution_id: int) -> dict:
        """The fields an incomplete rollback adds to its result (bead hjtln.17)."""
        return {
            "retryable": True,
            "error": (
                f"Rollback of execution {execution_id} is incomplete: some "
                f"changes could not be reverted (listed in the response). "
                f"The run was not marked rolled back; retry the rollback."
            ),
        }

    @staticmethod
    def _entity_not_reverted(entity: dict, failure: dict) -> dict:
        """One ``entities_not_reverted`` line (bead hjtln.17)."""
        return {
            "entityType": entity.get("type"),
            "entityId": entity.get("id"),
            "entityName": entity.get("name"),
            **failure,
        }

    @staticmethod
    def _record_renumber_written(
        results: dict, channel_ids: list, starting_number,
    ) -> None:
        """Move the rollback baseline of channels a renumber pass just placed.

        Review S1 on bead wbqlf. Rollback compares the channel's current number
        with the number the run left it on: since beads 96wbv and rmjpm a
        different number is still restored but reported as a later change. A
        set-number action records the number it wrote as ``written``; a later
        renumber pass in the same run (sort_group, rule sort_field,
        post-cleanup) then moves the channel to ``starting_number +
        position``, the numbers ``assign_channel_numbers`` assigns. Without
        this the run's own pass would read as somebody else's change and
        rollback would wrongly report it as one.

        Only the LAST entity carrying a ``written`` number for each channel is
        moved: earlier ones are matched by the reverse-order restores that
        run before them. Called only after the pass's write succeeded.
        """
        entities = results.get("modified_entities")
        if not entities:
            return
        assigned = {
            channel_id: starting_number + position
            for position, channel_id in enumerate(channel_ids)
        }
        last: dict = {}
        for entity in entities:
            written = entity.get("written")
            if (
                entity.get("type") == "channel"
                and entity.get("id") in assigned
                and isinstance(written, dict)
                and "channel_number" in written
            ):
                last[entity["id"]] = entity
        for channel_id, entity in last.items():
            entity["written"] = {**entity["written"], "channel_number": assigned[channel_id]}

    @staticmethod
    def _added_stream_ids(before_value: dict | None, after_value: dict | None) -> list[int]:
        """The stream IDs a single journaled merge ADDED (after - before).

        Reads two shapes:

        * ``{"stream_ids": [...]}`` lists, which ``_journal_merge`` writes for
          direct runs and event_sync attaches;
        * ``{"stream_id": n}``, one row per attached stream, which a
          prepare/commit run writes
          (``services.pipeline_write_plan.journal_entries_for_plan``). Before
          this was read, the unmerge of a planned run removed nothing and
          still marked the run rolled back (bead wbqlf confirmation review).

        Order-preserving set difference so a re-add of an already-present id is
        not double-counted. Returns [] when either side is missing/malformed.
        """
        try:
            before = set(before_value.get("stream_ids", []) if before_value else [])
            if isinstance(after_value, dict) and "stream_ids" not in after_value:
                single = after_value.get("stream_id")
                if isinstance(single, int) and not isinstance(single, bool):
                    return [] if single in before else [single]
                return []
            after = list(after_value.get("stream_ids", []) if after_value else [])
        except (AttributeError, TypeError):
            return []
        return [sid for sid in after if sid not in before]

    def _event_sync_journal_covers_run(self, execution) -> bool:
        """True when the journal PROVES the run's only mutations were
        event_sync stream attaches (bead sfysz).

        The surgical :meth:`_journal_driven_unmerge` is a SAFE full revert
        only when nothing the run did falls outside what the journal's
        merge entries describe. Coverage therefore requires ALL of:

        * no created entities — event_sync never creates channels/groups;
        * every modified entity is a channel whose recorded ``previous``
          state is EXACTLY a stream list (the only mutation the attach path
          performs — a metadata change would need the snapshot restore);
        * the batch's ``merge_stream`` journal entries (batch_id =
          execution id) ALL carry the ``event_sync`` category — a mixed run
          with standard-rule merges (category ``auto_creation``) is not
          covered, keeping the standard-rule rollback byte-identical;
        * entry count and per-channel multiset match the modified entities
          1:1 — a journal write that failed to flush leaves the run only
          partially described, so the full restore must run instead.

        Any journal read failure (or an over-page-size batch that cannot be
        verified in one read) counts as NOT covered: the fallback is the
        snapshot restore, never a partial surgical revert.
        """
        if execution.get_created_entities():
            return False
        modified = execution.get_modified_entities()
        if not modified:
            return False
        expected_channel_ids: list = []
        for entity in modified:
            if entity.get("type") != "channel":
                return False
            previous = entity.get("previous") or {}
            if set(previous.keys()) != {"streams"}:
                return False
            expected_channel_ids.append(entity.get("id"))

        try:
            page = journal.get_entries(
                page=1, page_size=1000,
                action_type="merge_stream",
                batch_id=str(execution.id),
            )
        except Exception as e:
            logger.warning(
                "[AUTO-CREATE-ENGINE] Journal read failed for surgical-"
                "coverage check of execution %s: %s", execution.id, redact_log_diagnostic(str(e)),
            )
            return False

        if not isinstance(page, dict):
            return False
        entries = page.get("results", [])
        if page.get("count", len(entries)) != len(entries):
            # More entries than one page — cannot verify coverage in full.
            return False
        if len(entries) != len(expected_channel_ids):
            return False
        if any(e.get("category") != "event_sync" for e in entries):
            return False
        return (Counter(e.get("entity_id") for e in entries)
                == Counter(expected_channel_ids))

    @staticmethod
    def _removed_stream_id(before_value) -> Optional[int]:
        """The stream id a ``remove_stream`` row detached, or None."""
        single = before_value.get("stream_id") if isinstance(before_value, dict) else None
        if isinstance(single, int) and not isinstance(single, bool):
            return single
        return None

    @staticmethod
    def _reinsert_in_original_order(
        current: list, readd: list, order_hints: dict,
    ) -> list:
        """Put each stream in ``readd`` back into ``current`` where it was.

        ``order_hints[sid]`` is the ordered list the stream was removed from
        (bead hjtln.9). The stream goes right after its nearest earlier
        neighbour that is still on the channel, else right before its nearest
        later one, else at the end. Streams are placed in the order given, so
        one put back earlier anchors the next. A stream with no hint (a row
        journaled before the order was recorded) goes at the end.
        """
        result = list(current)
        tail = []
        for sid in readd:
            original = order_hints.get(sid)
            if not isinstance(original, list) or sid not in original:
                tail.append(sid)
                continue
            index = original.index(sid)
            position = next(
                (result.index(prev) + 1 for prev in reversed(original[:index]) if prev in result),
                None,
            )
            if position is None:
                position = next(
                    (result.index(nxt) for nxt in original[index + 1:] if nxt in result),
                    len(result),
                )
            result.insert(position, sid)
        return result + [sid for sid in tail if sid not in result]

    #: Rows per journal page when reading a run's stream journal.
    _JOURNAL_PAGE_SIZE = 1000

    #: The journal action types :meth:`_journal_stream_changes` replays. The
    #: retention purges hold a superset (``models.ROLLBACK_JOURNAL_ACTION_TYPES``)
    #: while the run's rollback is incomplete or in flight (bead hjtln.35).
    _JOURNAL_REPLAY_ACTION_TYPES = ("merge_stream", "remove_stream")

    def _read_journal_batch(self, execution_id: int, action_type: str) -> Optional[list]:
        """Every ``action_type`` journal row of the run, or None (review F1).

        ``journal.get_entries`` pages newest first, so reading only page 1
        drops a large run's OLDEST rows. Pages are read until ``count`` rows
        are in hand. A read that raises, a page that comes back empty or
        malformed before ``count`` is reached, or a total that does not
        match ``count`` means the set is not known in full: None, which the
        callers treat as unreadable, as the coverage check does.
        """
        collected: list = []
        seen_ids: set = set()
        page_number = 1
        while True:
            try:
                page = journal.get_entries(
                    page=page_number, page_size=self._JOURNAL_PAGE_SIZE,
                    action_type=action_type,
                    batch_id=str(execution_id),
                )
            except Exception as e:
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Journal read failed for surgical unmerge "
                    "of execution %s: %s", execution_id, redact_log_diagnostic(str(e)),
                )
                return None
            if not isinstance(page, dict):
                return None
            results = page.get("results") or []
            before_page = len(collected)
            for entry in results:
                entry_id = entry.get("id")
                if entry_id is not None:
                    if entry_id in seen_ids:
                        continue
                    seen_ids.add(entry_id)
                collected.append(entry)
            if "count" not in page:
                # A reader without a total (test doubles): one page is all.
                return collected
            total = page.get("count")
            if not isinstance(total, int) or len(collected) > total:
                return None
            if len(collected) == total:
                return collected
            if len(collected) == before_page:
                # An empty page, or one repeating rows already read, before
                # the total is reached: the set cannot be completed.
                logger.warning(
                    "[AUTO-CREATE-ENGINE] Journal for execution %s ended at %d of "
                    "%d %s rows; treating it as unreadable",
                    execution_id, len(collected), total, action_type,
                )
                return None
            page_number += 1

    def _journal_stream_changes(self, execution_id: int) -> Optional[dict]:
        """A run's NET stream changes per channel, from its journal.

        Reads the batch's ``merge_stream`` and ``remove_stream`` rows and
        replays them in the order they were written, so a stream the run
        added and later removed (or removed and later added back) nets to no
        change (bead hjtln.9). Every page is read (review F1). Returns None
        when either set cannot be read in full, else
        ``{"has_merge_rows": bool, "channels": {channel_id: {"name",
        "added": set, "removed": [ids in removal order], "order": {sid:
        ordered list it was removed from}}}}``.
        """
        rows: list = []
        for action_type in self._JOURNAL_REPLAY_ACTION_TYPES:
            entries = self._read_journal_batch(execution_id, action_type)
            if entries is None:
                return None
            for entry in entries:
                # The row's own type wins over the query that returned it.
                if entry.get("action_type", action_type) == action_type:
                    rows.append((action_type, entry))

        # get_entries pages newest first; ids are assigned in write order.
        rows.sort(key=lambda row: (row[1].get("id") is None, row[1].get("id") or 0))

        has_merge_rows = False
        channels: dict = {}
        for action_type, entry in rows:
            cid = entry.get("entity_id")
            if cid is None:
                continue
            before = entry.get("before_value")
            after = entry.get("after_value")
            # journal.get_entries returns to_dict() form where before/after are
            # already-parsed dicts; tolerate raw JSON strings defensively too.
            if isinstance(before, str):
                before = json.loads(before) if before else None
            if isinstance(after, str):
                after = json.loads(after) if after else None
            change = channels.setdefault(cid, {
                "name": entry.get("entity_name"), "added": set(), "removed": [], "order": {},
            })
            if action_type == "merge_stream":
                has_merge_rows = True
                for sid in self._added_stream_ids(before, after):
                    if sid in change["removed"]:
                        change["removed"].remove(sid)
                    else:
                        change["added"].add(sid)
                continue
            sid = self._removed_stream_id(before)
            if sid is None:
                continue
            if sid in change["added"]:
                change["added"].discard(sid)
            elif sid not in change["removed"]:
                change["removed"].append(sid)
                change["order"][sid] = before.get("stream_ids")
        return {"has_merge_rows": has_merge_rows, "channels": channels}

    async def _apply_journal_stream_changes(
        self, changes: dict, report: Optional[list],
        skip_channel_ids: frozenset | set = frozenset(),
    ) -> int:
        """Undo a run's net stream changes on each channel's LIVE list.

        Removes the streams the run added and puts back, in their original
        place, the streams it removed (bead hjtln.9); streams anybody else
        added since are kept. A stream that no longer exists in Dispatcharr
        cannot be put back (the whole write would be rejected): it is left
        out and appended to ``report`` with reason ``stream_deleted``. Other
        streams not put back are reported as ``stream_lookup_failed`` or
        ``restore_failed``. When the channel read or write fails, every
        stream the run added that is still on the channel (all of them, if
        the channel could not be read) is reported as ``remove_failed``
        (bead hjtln.17). When Dispatcharr answered with a permanent 4xx
        (DI-6 review F-2), a 404 on the channel's own URL, while the
        connection check passes (bead hjtln.39), reports the removed streams
        as ``channel_deleted`` (the added ones went with the channel) and any
        other reports ``rejected`` / ``remove_rejected``, each with its
        ``statusCode``; none of these hold the run open. Channels in ``skip_channel_ids`` were created by
        the run and deleted by this rollback: they are not touched or
        reported (review F6). Returns the number of channels written.
        """
        channels_touched = 0
        for channel_id, change in changes["channels"].items():
            if channel_id in skip_channel_ids:
                continue
            added = change["added"]
            removed = change["removed"]
            if not added and not removed:
                continue
            # Streams this channel still has to get back; None until known.
            pending: Optional[list] = None
            # The channel's live stream list; None until it has been read.
            current: Optional[list] = None
            # True once a stream write got a 400 (confirmation review F-A).
            write_refused = False

            def not_restored(stream_ids, reason, name=change["name"], cid=channel_id, status=None):
                if report is None:
                    return
                for sid in stream_ids:
                    line = {
                        "channelId": cid, "channelName": name,
                        "streamId": sid, "reason": reason,
                    }
                    if status is not None:
                        line["statusCode"] = status
                    report.append(line)

            try:
                # Fetch the CURRENT live stream list (not the snapshot) so a
                # concurrently-added stream survives.
                channel = await self.client.get_channel(channel_id)
                if change["name"] is None:
                    change["name"] = channel.get("name")
                current = [
                    s["id"] if isinstance(s, dict) else s
                    for s in (channel.get("streams") or [])
                ]
                remaining = [sid for sid in current if sid not in added]
                readd = [sid for sid in removed if sid not in remaining]
                pending = []
                if readd:
                    try:
                        found = await self.client.get_streams_by_ids(readd)
                        existing = {
                            s.get("id") for s in (found or []) if isinstance(s, dict)
                        }
                    except Exception as e:
                        logger.warning(
                            "[AUTO-CREATE-ENGINE] Not putting back %d stream(s) on "
                            "channel %s: stream lookup failed: %s",
                            len(readd), channel_id, redact_log_diagnostic(str(e)),
                        )
                        not_restored(readd, "stream_lookup_failed")
                        readd = []
                    else:
                        gone = [sid for sid in readd if sid not in existing]
                        if gone:
                            logger.warning(
                                "[AUTO-CREATE-ENGINE] Not putting back stream(s) %s on "
                                "channel %s: deleted from Dispatcharr since the run",
                                gone, channel_id,
                            )
                            not_restored(gone, "stream_deleted")
                        readd = [sid for sid in readd if sid in existing]
                    remaining = self._reinsert_in_original_order(
                        remaining, readd, change["order"],
                    )
                    pending = readd
                if remaining != current:
                    wrote = True
                    try:
                        await self.client.update_channel(channel_id, {"streams": remaining})
                    except Exception as write_error:
                        status = getattr(getattr(write_error, "response", None), "status_code", None)
                        if status != 400:
                            raise
                        # Confirmation review F-A: Dispatcharr refuses the
                        # whole stream-list PATCH with 400 when one stream in
                        # it no longer exists, and a refresh can delete one
                        # after the lookup above. Whatever happens next, this
                        # failure is not treated as permanent.
                        write_refused = True
                        remaining, pending = await self._drop_vanished_streams(
                            channel_id, remaining, pending, not_restored, write_error,
                        )
                        wrote = remaining != current
                        if wrote:
                            await self.client.update_channel(channel_id, {"streams": remaining})
                    if wrote:
                        channels_touched += 1
                    logger.info(
                        "[AUTO-CREATE-ENGINE] Surgical unmerge: channel %s now has %d "
                        "stream(s), %d put back (concurrent edits preserved)",
                        channel_id, len(remaining), len(pending or []),
                    )
            except Exception as e:
                logger.error(
                    "[AUTO-CREATE-ENGINE] Surgical unmerge failed for channel %s: %s",
                    channel_id, redact_log_diagnostic(str(e)),
                )
                unrestored = removed if pending is None else pending
                still_added = (
                    sorted(added) if current is None
                    else [sid for sid in current if sid in added]
                )
                permanent = None if write_refused else _permanent_rollback_failure(e, channel_id)
                if (
                    permanent is not None
                    and permanent[0] == "channel_deleted"
                    and not await self._revert_connection_confirmed()
                ):
                    # A 404 under a broken connection is no deletion
                    # (bead hjtln.39).
                    permanent = None
                if permanent is None:
                    not_restored(unrestored, "restore_failed")
                    not_restored(still_added, "remove_failed")
                elif permanent[0] == "channel_deleted":
                    # The channel is gone, and the streams the run added went
                    # with it; only the removed ones are left unreverted.
                    not_restored(unrestored, "channel_deleted", status=permanent[1])
                else:
                    not_restored(unrestored, "rejected", status=permanent[1])
                    not_restored(still_added, "remove_rejected", status=permanent[1])

        return channels_touched

    async def _drop_vanished_streams(
        self, channel_id, streams: list, pending: list, not_restored, write_error,
    ) -> tuple[list, list]:
        """Look the stream list up again after a 400 and drop what is gone.

        Confirmation review F-A (bead hjtln.17). A stream the rollback was
        putting back that no longer exists is reported as ``stream_deleted``;
        any other vanished stream is simply dropped (Dispatcharr has already
        taken it off). Returns the new ``(streams, pending)``. Re-raises
        ``write_error`` when nothing vanished, since the 400 is then about
        something else; the caller still treats it as retryable.
        """
        found = await self.client.get_streams_by_ids(list(streams))
        existing = {s.get("id") for s in (found or []) if isinstance(s, dict)}
        vanished = [sid for sid in streams if sid not in existing]
        if not vanished:
            raise write_error
        gone = [sid for sid in pending if sid in vanished]
        if gone:
            logger.warning(
                "[AUTO-CREATE-ENGINE] Not putting back stream(s) %s on channel %s: "
                "deleted from Dispatcharr during the rollback",
                gone, channel_id,
            )
            not_restored(gone, "stream_deleted")
        return (
            [sid for sid in streams if sid not in vanished],
            [sid for sid in pending if sid not in vanished],
        )

    async def _journal_driven_unmerge(
        self, execution_id: int, report: Optional[list] = None,
        changes: Optional[dict] = None,
        skip_channel_ids: frozenset | set = frozenset(),
    ) -> tuple[bool, int]:
        """Surgically un-merge a run's fuzzy stream merges (jnzst Q4).

        Reads every ``merge_stream`` and ``remove_stream`` journal entry
        tagged ``batch_id=str(execution_id)`` (or uses ``changes``, the
        caller's own read of them) and, on each channel's CURRENT live stream
        list, removes ONLY the streams the run added and puts back the
        streams it removed in their original place (bead hjtln.9),
        preserving streams a concurrent edit added after the run. This is the
        un-clobbering alternative to the snapshot restore in
        ``_rollback_modified_entity``. Streams that could not be put back
        are appended to ``report``; channels in ``skip_channel_ids`` are left
        alone.

        Returns ``(handled, channels_touched)``. ``handled`` is False when no
        merge journal entries exist for the batch, or the journal cannot be
        read in full (the caller falls back to the snapshot restore).
        """
        if changes is None:
            changes = self._journal_stream_changes(execution_id)
        if changes is None or not changes["has_merge_rows"]:
            return False, 0
        return True, await self._apply_journal_stream_changes(
            changes, report, skip_channel_ids,
        )

    async def _journal_driven_readd(
        self, execution_id: int, report: Optional[list] = None,
        changes: Optional[dict] = None,
        skip_channel_ids: frozenset | set = frozenset(),
    ) -> int:
        """Put back the streams a run removed, when it merged none (bead hjtln.9).

        The rollback's fallback branch restores ``modified`` entities, but a
        stream removal is recorded on the STREAM (no channel id), which that
        restore cannot write; the journal's ``remove_stream`` rows name the
        channel. Re-adds are idempotent: a stream already back is skipped.
        Returns the number of channels written. The legacy rollback reads the
        journal before any write and refuses when it cannot (review F2), so
        it always passes ``changes``; a standalone call whose read fails
        writes nothing and returns 0.
        """
        if changes is None:
            changes = self._journal_stream_changes(execution_id)
        if changes is None:
            return 0
        return await self._apply_journal_stream_changes(
            changes, report, skip_channel_ids,
        )


# =============================================================================
# Sort Helpers
# =============================================================================

def _normalized_smart_sort_number(value, *, parse_string: bool = False) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, Real):
        return value if math.isfinite(value) else None
    if parse_string and isinstance(value, str):
        try:
            parsed = float(value)
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def _configured_stream_metadata_criteria(settings) -> frozenset[str]:
    """Return active Smart Sort criteria that require Dispatcharr metadata."""
    if settings is None:
        return frozenset()
    active_priority = [
        criterion
        for criterion in settings.stream_sort_priority
        if settings.stream_sort_enabled.get(criterion, False)
    ]
    return stream_metadata_criteria(
        settings.stream_sort_strategy,
        priority_criteria=active_priority,
        point_rules=stream_sort_point_rules_for_evaluator(settings),
    )


def _pipeline_resolution_height(stats: dict | None) -> int | None:
    resolution = stats.get("resolution") if stats else None
    if not isinstance(resolution, str):
        return None
    try:
        parts = resolution.split("x")
        return int(parts[1]) if len(parts) == 2 else None
    except (ValueError, IndexError) as exc:
        logger.debug("[AUTO-CREATE-ENGINE] Suppressed resolution parse error: %s", redact_log_diagnostic(str(exc)))
        return None


def _pipeline_stream_facts(
    stream_id: int,
    stats: dict | None,
    stream_m3u_map: dict,
    m3u_priorities: dict,
    custom_stream_ids: set[int],
    catchup_stream_ids: set[int],
    stream_metadata_known_ids: set[int] | None = None,
    *,
    force_probe_facts: bool = False,
) -> StreamFacts:
    stats_available = stats is not None
    status = stats.get("probe_status") if stats else None
    black_screen = stats.get("is_black_screen") if stats else None
    low_fps = stats.get("is_low_fps") if stats else None
    low_bitrate = stats.get("is_low_bitrate") if stats else None
    unstable = stats.get("is_unstable") if stats else None
    stalled = stats.get("is_stalled") if stats else None
    m3u_account_id = stream_m3u_map.get(stream_id)
    metadata_known = (
        stream_metadata_known_ids is None
        or stream_id in stream_metadata_known_ids
    )
    m3u_known = stream_id in stream_m3u_map or metadata_known
    priority_key = str(m3u_account_id) if m3u_account_id is not None else "custom"
    return StreamFacts(
        stream_id=stream_id,
        probe_succeeded=force_probe_facts or status == "success",
        probe_stats_available=stats_available,
        resolution_height=_pipeline_resolution_height(stats),
        video_bitrate=_normalized_smart_sort_number(
            stats.get("video_bitrate") if stats else None
        ),
        bitrate=_normalized_smart_sort_number(stats.get("bitrate") if stats else None),
        bitrate_measured=bool(stats) and stats.get("bitrate_media_seconds") is not None,
        framerate=_normalized_smart_sort_number(
            stats.get("fps") if stats else None,
            parse_string=True,
        ),
        video_codec=stats.get("video_codec") if stats else None,
        m3u_priority=(
            _normalized_smart_sort_number(m3u_priorities.get(priority_key, 0))
            if m3u_known
            else None
        ),
        audio_channels=_normalized_smart_sort_number(
            stats.get("audio_channels") if stats else None
        ),
        is_custom=(
            True
            if stream_id in custom_stream_ids
            else False if metadata_known else None
        ),
        is_catchup=(
            True
            if stream_id in catchup_stream_ids
            else False if metadata_known else None
        ),
        failed=(
            status in ("failed", "timeout", "pending")
            if isinstance(status, str)
            else None
        ),
        black_screen=black_screen if type(black_screen) is bool else None,
        low_fps=low_fps if type(low_fps) is bool else None,
        low_bitrate=low_bitrate if type(low_bitrate) is bool else None,
        unstable=unstable if type(unstable) is bool else None,
        stalled=stalled if type(stalled) is bool else None,
    )


def _smart_sort_streams(
    stream_ids: list[int],
    stats_cache: dict,
    stream_m3u_map: dict,
    channel_name: str = "unknown",
    settings=None,
    custom_stream_ids: set[int] | None = None,
    catchup_stream_ids: set[int] | None = None,
    stream_metadata_known_ids: set[int] | None = None,
) -> list[int]:
    """
    Sort stream IDs using smart sort logic (mirrors stream_prober._smart_sort_streams).

    Uses configurable sort priority and enabled criteria from settings.
    Falls back to resolution-only if settings are unavailable.

    Args:
        stream_ids: The channel's stream IDs in their current order. Streams
            that tie on every chosen criterion keep this order (GH #1065)
            unless ``settings.stream_sort_tie_order`` is ``"stream_id"``,
            which orders them by ascending stream ID (bead ghevq).
        stats_cache: stream_id -> stats dict (from StreamStats.to_dict())
        stream_m3u_map: stream_id -> m3u_account_id
        channel_name: For logging
        settings: DispatcharrSettings instance
        custom_stream_ids: Set of operator-added custom stream IDs (Dispatcharr
            is_custom). Drives the ``custom_streams`` criterion. When None/omitted
            the criterion is inert (scores 0 everywhere) so callers degrade gracefully.
    """
    custom_stream_ids = custom_stream_ids or set()
    catchup_stream_ids = catchup_stream_ids or set()
    if settings is None:
        facts = [
            _pipeline_stream_facts(
                stream_id,
                stats_cache.get(stream_id),
                stream_m3u_map,
                {},
                custom_stream_ids,
                catchup_stream_ids,
                stream_metadata_known_ids,
                force_probe_facts=True,
            )
            for stream_id in stream_ids
        ]
        return sort_streams_by_priority(
            facts,
            ["resolution"],
            deprioritize_failed=False,
        )

    # Get active sort criteria (enabled and in priority order)
    sort_priority = getattr(settings, 'stream_sort_priority',
                            ["resolution", "bitrate", "framerate", "video_codec", "m3u_priority", "audio_channels"])
    sort_enabled = getattr(settings, 'stream_sort_enabled',
                           {"resolution": True, "bitrate": True, "framerate": True})
    deprioritize_failed = getattr(settings, 'deprioritize_failed_streams', True)
    deprioritize_black_screen = getattr(settings, 'deprioritize_black_screen', True)
    deprioritize_low_fps = getattr(settings, 'deprioritize_low_fps', True)
    m3u_priorities = getattr(settings, 'm3u_account_priorities', {})
    fail_order = getattr(settings, 'failed_stream_sort_order', ["failed", "black_screen", "low_fps"])
    strategy = settings.stream_sort_strategy
    point_rules = stream_sort_point_rules_for_evaluator(settings)

    active_criteria = [c for c in sort_priority if sort_enabled.get(c, False)]
    evaluator_metadata_known_ids = (
        stream_metadata_known_ids if strategy == "points" else None
    )

    logger.info(
        "[AUTO-CREATE-ENGINE] Channel '%s': smart sort with "
        "active_criteria=%s, deprioritize_failed=%s, failed_order=%s, tie_order=%s",
        channel_name, active_criteria, deprioritize_failed, fail_order,
        settings.stream_sort_tie_order,
    )

    facts = [
        _pipeline_stream_facts(
            stream_id,
            stats_cache.get(stream_id),
            stream_m3u_map,
            m3u_priorities,
            custom_stream_ids,
            catchup_stream_ids,
            evaluator_metadata_known_ids,
        )
        for stream_id in stream_ids
    ]
    sorted_ids = sort_streams(
        facts,
        strategy=strategy,
        priority_criteria=active_criteria,
        point_rules=point_rules,
        deprioritize_failed=deprioritize_failed,
        deprioritize_black_screen=deprioritize_black_screen,
        deprioritize_low_fps=deprioritize_low_fps,
        deprioritize_low_bitrate=getattr(settings, "deprioritize_low_bitrate", False),
        deprioritize_unstable=getattr(settings, "deprioritize_unstable", False),
        deprioritize_stalled=getattr(settings, "deprioritize_stalled", False),
        failed_stream_sort_order=fail_order,
        tie_order=settings.stream_sort_tie_order,
    )

    logger.info("[AUTO-CREATE-ENGINE] Channel '%s' sorted order:", channel_name)
    for idx, sid in enumerate(sorted_ids):
        stats = stats_cache.get(sid)
        sname = stats.get("stream_name", f"Stream {sid}") if stats else f"Stream {sid}"
        res = stats.get("resolution", "?") if stats else "?"
        logger.info("[AUTO-CREATE-ENGINE]   #%s: %s (id=%s, res=%s)", idx+1, sname, sid, res)

    return sorted_ids


def _stream_sort_rule_label(stream_sort_field: str | None) -> str:
    """Human-readable label for execution logs."""
    f = (stream_sort_field or "").strip()
    return {
        "smart_sort": "smart sort (from Settings)",
        "provider_order": "provider order (M3U account priority)",
        "quality": "quality (resolution)",
        "stream_name": "stream name",
        "stream_name_natural": "stream name (natural)",
    }.get(f, f"stream sort ({f})" if f else "stream sort")


def _m3u_account_priority_value(
    sid: int,
    stream_m3u_map: dict | None,
    settings,
) -> int:
    """Numeric ECM M3U priority for *sid* (0 when unknown).

    Streams with no M3U account (m3u_account_id is None) fall back to the
    ``m3u_account_priorities["custom"]`` key — a vestigial defensive fallback
    for account-less streams. Operator-added custom streams belong to the real
    Dispatcharr "custom" M3U account and are ranked by the dedicated
    "custom_streams" Smart Sort criterion (bead ap1ud / GH #244), not by this
    helper. Smart Sort normalizes the same key into its shared evaluator facts,
    keeping provider-order and quality-tie-break behavior consistent.
    """
    pri_map = getattr(settings, "m3u_account_priorities", None) or {} if settings is not None else {}
    aid = (stream_m3u_map or {}).get(sid)
    if aid is None:
        return pri_map.get("custom", 0)
    return pri_map.get(str(aid), 0)


def _sort_streams_by_m3u_account_priority(
    stream_ids: list[int],
    stream_m3u_map: dict,
    settings,
    order: str,
    channel_name: str,
) -> list[int]:
    """Order streams by ECM Settings → M3U account priority values (higher = preferred).

    Does not require probe stats. *order*: "desc" = highest priority first (recommended),
    "asc" = lowest priority first.
    """
    def sort_key(sid: int):
        pri = _m3u_account_priority_value(sid, stream_m3u_map, settings)
        if order == "desc":
            return (-pri, sid)
        return (pri, sid)

    sorted_ids = sorted(stream_ids, key=sort_key)
    logger.info(
        "[AUTO-CREATE-ENGINE] Channel '%s': provider order (%s) by M3U priority -> %s",
        channel_name, order, sorted_ids,
    )
    return sorted_ids


def _resolution_height_from_stats(stats: dict | None) -> int:
    if not stats or not stats.get("resolution"):
        return 0
    try:
        parts = stats["resolution"].split("x")
        if len(parts) == 2:
            return int(parts[1])
    except (ValueError, IndexError) as e:
        logger.debug("[AUTO-CREATE-ENGINE] Suppressed resolution parse error: %s", redact_log_diagnostic(str(e)))
    return 0


def _sort_streams_by_resolution_height(
    stream_ids: list[int],
    stats_cache: dict,
    settings,
    order: str,
    channel_name: str,
    stream_m3u_map: dict | None = None,
    quality_tie_break_order: str = "desc",
    quality_m3u_tie_break_enabled: bool = True,
) -> list[int]:
    """Sort by probed resolution height; missing stats count as 0.

    When Settings enable deprioritization, push failed/black-screen/low-FPS
    streams to the bottom (same categories as smart sort).

    When *quality_m3u_tie_break_enabled* is True, equal resolutions are ordered by ECM M3U
    account priority (*quality_tie_break_order*: same semantics as Provider Order —
    ``desc`` = higher priority value first). When False, ties use stream id only (stable).
    """

    tb = (quality_tie_break_order or "desc").lower()
    if tb not in ("asc", "desc"):
        tb = "desc"

    deprioritize_failed = getattr(settings, "deprioritize_failed_streams", True) if settings is not None else True
    fail_order = getattr(settings, "failed_stream_sort_order", None) if settings is not None else None
    if not fail_order:
        fail_order = ["failed", "black_screen", "low_fps"]
    failed_rank = {name: idx for idx, name in enumerate(fail_order)}

    def sort_key(sid: int):
        stats = stats_cache.get(sid)
        h = _resolution_height_from_stats(stats)

        # rank: 0 = good stream, 1 = deprioritized bucket (ordered by fail_order)
        health, rank = 0, 0
        if deprioritize_failed:
            status = (stats or {}).get("probe_status") if isinstance(stats, dict) else None
            bucket = None
            if status in ("failed", "timeout"):
                bucket = "failed"
            elif isinstance(stats, dict) and stats.get("is_black_screen"):
                bucket = "black_screen"
            elif isinstance(stats, dict) and stats.get("is_low_fps"):
                bucket = "low_fps"
            if bucket is not None:
                health = 1
                rank = failed_rank.get(bucket, len(failed_rank))

        hk = -h if order == "desc" else h
        if quality_m3u_tie_break_enabled:
            pri = _m3u_account_priority_value(sid, stream_m3u_map, settings)
            tb_key = -pri if tb == "desc" else pri
            return (health, rank, hk, tb_key, sid)
        return (health, rank, hk, sid)

    sorted_ids = sorted(stream_ids, key=sort_key)
    if quality_m3u_tie_break_enabled:
        logger.info(
            "[AUTO-CREATE-ENGINE] Channel '%s': quality sort (%s), equal-quality M3U tie-break (%s) -> %s",
            channel_name, order, tb, sorted_ids,
        )
    else:
        logger.info(
            "[AUTO-CREATE-ENGINE] Channel '%s': quality sort (%s), M3U tie-break off -> %s",
            channel_name, order, sorted_ids,
        )
    return sorted_ids


def _stream_name_for_sort(sid: int, stats_cache: dict) -> str:
    st = stats_cache.get(sid)
    if st and st.get("stream_name"):
        return st["stream_name"]
    return f"Stream {sid}"


def _sort_streams_by_stream_name(
    stream_ids: list[int],
    stats_cache: dict,
    order: str,
    channel_name: str,
    natural: bool,
) -> list[int]:
    if natural:
        temp = sorted(
            stream_ids,
            key=lambda sid: (_natural_sort_key(_stream_name_for_sort(sid, stats_cache)), sid),
        )
    else:
        temp = sorted(
            stream_ids,
            key=lambda sid: (_stream_name_for_sort(sid, stats_cache).lower(), sid),
        )
    if order == "desc":
        temp = list(reversed(temp))
    logger.info(
        "[AUTO-CREATE-ENGINE] Channel '%s': stream name sort (%s, natural=%s) -> %s",
        channel_name, order, natural, temp,
    )
    return temp


# Outcome codes of _classify_event_sync_master_stream (bead q0iva): the
# probe auto-reorder sorts a channel normally on NOT_AUTO_CREATED / NONE
# (clearly not an Event Sync master), and skips it on the others.
MASTER_FOUND = "found"
MASTER_NOT_AUTO_CREATED = "not_auto_created"
MASTER_NO_OWNER = "no_owner"
MASTER_NONE = "none"
MASTER_AMBIGUOUS = "ambiguous"
MASTER_UNKNOWN = "unknown"


def _classify_event_sync_master_stream(
    channel: dict,
    current_streams: list[int],
    master_stream_group_ids: set[int],
    stream_identity: dict,
    stream_m3u_map: dict,
) -> tuple[int | None, str, str]:
    """Return ``(master_stream_id | None, outcome_code, reason)``.

    See :func:`_identify_event_sync_master_stream` for the rule; the
    outcome code lets callers tell "clearly not a master channel"
    (``MASTER_NOT_AUTO_CREATED``, ``MASTER_NONE``) from "cannot tell"
    (``MASTER_NO_OWNER``, ``MASTER_AMBIGUOUS``, ``MASTER_UNKNOWN``).
    """
    not_auto_synced = (
        "channel is not a Dispatcharr auto-synced channel "
        "(no auto_created_by account)"
    )
    if channel.get("auto_created") is not True:
        return None, MASTER_NOT_AUTO_CREATED, not_auto_synced
    owner = channel.get("auto_created_by")
    if not isinstance(owner, int) or isinstance(owner, bool):
        return None, MASTER_NO_OWNER, not_auto_synced
    candidates: list[int] = []
    unknown = 0
    for sid in current_streams:
        identity = stream_identity.get(sid)
        if identity is None:
            # Not read: an account already known this run can still rule
            # the stream out; its group stays unknown.
            account, group = stream_m3u_map.get(sid), None
            if account is None:
                unknown += 1
                continue
        else:
            # Read: no account means a custom stream, never the auto-sync one.
            account, group = identity
        if account != owner:
            continue
        if group is None:
            unknown += 1
        elif group in master_stream_group_ids:
            candidates.append(sid)
    if len(candidates) > 1:
        return None, MASTER_AMBIGUOUS, (
            f"{len(candidates)} attached streams are from the channel's "
            f"auto-sync account in the master group (ambiguous)"
        )
    if unknown:
        return None, MASTER_UNKNOWN, (
            f"M3U account/group unknown for {unknown} stream(s)"
        )
    if not candidates:
        return None, MASTER_NONE, (
            "no attached stream is from the channel's auto-sync account in "
            "the master group"
        )
    return candidates[0], MASTER_FOUND, ""


def _identify_event_sync_master_stream(
    channel: dict,
    current_streams: list[int],
    master_stream_group_ids: set[int],
    stream_identity: dict,
    stream_m3u_map: dict,
) -> tuple[int | None, str]:
    """Return ``(master_stream_id, "")`` or ``(None, reason)`` (bead g73sm).

    The master stream is the ONE attached stream that Dispatcharr's own
    auto-sync owns on this channel: its M3U account is the channel's
    ``auto_created_by`` and its group is the rule's master group (or an
    override source of it). This matches how Dispatcharr's auto-sync finds
    its existing channel streams (v0.28.2 ``apps/m3u/tasks.py``
    ``sync_auto_channels``; evidence recorded on bead g73sm).

    ``source_stream`` is deliberately NOT used: in v0.28.2
    ``ChannelSerializer.get_source_stream`` returns the channel's
    lowest-order stream, so after an unpinned sort it names the secondary
    that was moved to the top.

    Any doubt returns None: no owner account, a stream whose account or
    group cannot be read, zero matches, or more than one.
    """
    master_sid, _code, reason = _classify_event_sync_master_stream(
        channel, current_streams, master_stream_group_ids,
        stream_identity, stream_m3u_map,
    )
    return master_sid, reason


def _event_sync_pin_master_group_ids() -> list[int]:
    """Raw master group ids of enabled, in-window event_sync rules whose
    effective ``pin_master_stream_first`` is on (bead q0iva)."""
    from channel_pipeline_schema import effective_pin_master_stream_first

    session = get_session()
    try:
        today = operator_today()
        rules = session.query(ChannelPipelineRule).filter(
            ChannelPipelineRule.enabled == True,  # noqa: E712
            ChannelPipelineRule.event_sync_config.isnot(None),
            or_(
                ChannelPipelineRule.active_from.is_(None),
                ChannelPipelineRule.active_from <= today,
            ),
            or_(
                ChannelPipelineRule.active_until.is_(None),
                ChannelPipelineRule.active_until >= today,
            ),
        ).all()
        raws: list[int] = []
        for rule in rules:
            config = rule.get_event_sync_config()
            # Pass 3.5 needs no such check: it only sees rules the attach
            # phase ran, and that phase already skips enabled=False configs.
            if not isinstance(config, dict) or config.get("enabled") is False:
                continue
            if not effective_pin_master_stream_first(config):
                continue
            raw = config.get("master_group_id")
            if raw is None:
                raw = (config.get("master") or {}).get("group_id")
            if isinstance(raw, int) and not isinstance(raw, bool):
                raws.append(raw)
        return raws
    finally:
        session.close()


async def load_event_sync_master_pins(client) -> dict[int, set[int]] | None:
    """Channel group id -> master stream group ids for pinned Event Sync rules.

    The key is the channel group the rule's master channels live in (the
    Channel Group Override target when there is one); the value is the set
    of M3U groups their auto-sync streams carry. Used by the stream prober's
    post-probe auto-reorder (bead q0iva) so it honours the same pin as Pass
    3.5. One DB read, plus one ``get_all_m3u_group_settings`` read only when
    a pinned rule exists. The pin applies whether or not the rule has a
    stream order: it protects the master stream from the probe reorder too.

    A failed rule read logs a warning and returns no pins (the reorder then
    behaves as before). A failed settings read returns None and the caller
    must skip the reorder this cycle (fail closed): without the override map
    a master configured as an override SOURCE would be keyed on the wrong
    channel group, and its master channels would be sorted unpinned.
    """
    from services.event_sync_preflight import (
        resolve_effective_master_group_id,
        resolve_master_stream_group_ids,
    )

    try:
        raws = _event_sync_pin_master_group_ids()
    except Exception as e:
        logger.warning(
            "[EVENT-SYNC] Could not read Event Sync rules for the master "
            "stream pin (%s); this reorder treats no channel as a pinned "
            "Event Sync master", redact_log_diagnostic(str(e)),
        )
        return {}
    if not raws:
        return {}
    try:
        settings = await client.get_all_m3u_group_settings() or {}
    except Exception as e:
        logger.warning(
            "[EVENT-SYNC] Failed to fetch group settings for the master "
            "stream pin (%s); %s pinned Event Sync rule(s) exist, so the "
            "stream reorder is skipped this cycle",
            redact_log_diagnostic(str(e)), len(raws),
        )
        return None
    pins: dict[int, set[int]] = {}
    for raw in raws:
        channel_group = resolve_effective_master_group_id(settings, raw)
        pins.setdefault(channel_group, set()).update(
            resolve_master_stream_group_ids(settings, raw)
        )
    return pins


def _reorder_streams_for_rule(
    stream_ids: list[int],
    rule,
    stats_cache: dict,
    stream_m3u_map: dict,
    channel_name: str,
    settings,
    custom_stream_ids: set[int] | None = None,
    catchup_stream_ids: set[int] | None = None,
    stream_metadata_known_ids: set[int] | None = None,
) -> list[int]:
    """Dispatch stream reordering based on rule.stream_sort_field."""
    field = (getattr(rule, "stream_sort_field", None) or "").strip()
    order = (getattr(rule, "stream_sort_order", None) or "asc").lower()
    if order not in ("asc", "desc"):
        order = "asc"

    _tb_raw = getattr(rule, "quality_tie_break_order", None)
    if isinstance(_tb_raw, str):
        quality_tie_break_order = _tb_raw.lower().strip()
    else:
        quality_tie_break_order = "desc"
    if quality_tie_break_order not in ("asc", "desc"):
        quality_tie_break_order = "desc"

    _tie_en_raw = getattr(rule, "quality_m3u_tie_break_enabled", None)
    if isinstance(_tie_en_raw, bool):
        quality_m3u_tie_break_enabled = _tie_en_raw
    else:
        quality_m3u_tie_break_enabled = True

    if not field or field == "smart_sort":
        return _smart_sort_streams(
            stream_ids, stats_cache, stream_m3u_map, channel_name, settings,
            custom_stream_ids=custom_stream_ids,
            catchup_stream_ids=catchup_stream_ids,
            stream_metadata_known_ids=stream_metadata_known_ids,
        )

    if field == "provider_order":
        return _sort_streams_by_m3u_account_priority(
            stream_ids, stream_m3u_map, settings, order, channel_name
        )

    if field == "quality":
        return _sort_streams_by_resolution_height(
            stream_ids,
            stats_cache,
            settings,
            order,
            channel_name,
            stream_m3u_map=stream_m3u_map,
            quality_tie_break_order=quality_tie_break_order,
            quality_m3u_tie_break_enabled=quality_m3u_tie_break_enabled,
        )

    if field == "stream_name":
        return _sort_streams_by_stream_name(
            stream_ids, stats_cache, order, channel_name, natural=False
        )

    if field == "stream_name_natural":
        return _sort_streams_by_stream_name(
            stream_ids, stats_cache, order, channel_name, natural=True
        )

    logger.warning(
        "[AUTO-CREATE-ENGINE] Channel '%s': unknown stream_sort_field=%r, "
        "falling back to smart sort",
        channel_name, field,
    )
    return _smart_sort_streams(
        stream_ids, stats_cache, stream_m3u_map, channel_name, settings,
        custom_stream_ids=custom_stream_ids,
        catchup_stream_ids=catchup_stream_ids,
        stream_metadata_known_ids=stream_metadata_known_ids,
    )


def _natural_sort_key(s: str) -> list:
    """Split string into text/number parts for natural sorting.

    "Olympics 2" < "Olympics 10" (unlike pure alphabetical).
    """
    return [int(c) if c.isdigit() else c.lower() for c in re.split(r'(\d+)', s)]


def _sort_key(stream: StreamContext, sort_field: str, sort_regex=None):
    """Get sort key for a stream based on the sort field.

    ``sort_regex`` may be a raw string (legacy path — compiled on every
    call, do not use in hot loops) or a pre-compiled pattern object from
    :func:`safe_regex.compile`. Callers that sort N streams should
    precompile once and pass the compiled object to amortize compilation
    cost across the N log N comparisons (see bd-eio04.15 — hot-path
    mitigation in the sort closure at ``_run_rules``).
    """
    if sort_field == "stream_name":
        return stream.stream_name.lower()
    elif sort_field == "stream_name_natural":
        return _natural_sort_key(stream.stream_name)
    elif sort_field == "group_name":
        return (stream.group_name or "").lower()
    elif sort_field == "quality":
        return stream.resolution_height or 0
    elif sort_field == "provider_order":
        return stream.m3u_position
    elif sort_field == "channel_number":
        return stream.stream_chno if stream.stream_chno is not None else float('inf')
    elif sort_field == "stream_name_regex":
        if sort_regex:
            # bd-eio04.15: route through safe_regex. A pre-compiled pattern
            # (preferred) bypasses repeated compilation; a raw string falls
            # back to safe_regex.search's internal one-shot compile. On
            # timeout or no-match the result is None, which collapses to
            # the (-1, 0, "") sentinel — unmatched streams sort to the
            # front in ascending order, which matches the pre-migration
            # behavior when the stdlib re.search returned None.
            m = safe_regex.search(sort_regex, stream.stream_name)
            if m is not None and m.groups():
                captured = m.group(1)
                try:
                    return (0, float(captured), captured)
                except (ValueError, TypeError):
                    return (0, 0, captured)
        return (-1, 0, "")
    elif sort_field == "smart_sort":
        # Sort by resolution (descending), then bitrate, then audio tracks.
        # Bitrate ranks media-time measurements above metadata-only values
        # (review P-3), the same rule as the Smart Sort Bitrate criterion.
        measured, rate = bitrate_rank(stream.bitrate_measured, stream.video_bitrate, stream.bitrate)
        return (-(stream.resolution_height or 0), -measured, -rate, -(stream.audio_tracks or 0))
    return stream.stream_name.lower()


def _get_rule_starting_number(rule) -> Optional[int]:
    """Extract the starting channel number from a rule's create_channel action.

    Returns the integer starting number, or None if the rule uses "auto"
    numbering, names a tenth, or has no create_channel action.

    A rule may name a tenth since bead enhancedchannelmanager-ay3iq, and that
    number is honoured at creation. It is deliberately NOT carried into the
    rule-level renumber pass: this value is handed to Dispatcharr's bulk
    ``assign/`` endpoint, which counts up in whole numbers from wherever it is
    told to start, so a start of 1.1 would renumber into 1.1, 2.1, 3.1 rather
    than along the tenths grid. Returning None instead skips the renumber pass,
    which is exactly what an "auto" rule already does (see the Auto gotcha in
    docs/user_guide/channel-pipeline/sort-vs-numbering.md). The numbers assigned
    at creation stand.
    """
    for action_data in rule.get_actions():
        if action_data.get("type") != "create_channel":
            continue
        spec = action_data.get("channel_number", "auto")
        if isinstance(spec, bool):
            return None
        if isinstance(spec, int):
            return spec
        if isinstance(spec, float):
            return int(spec) if spec.is_integer() else None
        if isinstance(spec, str):
            if spec == "auto":
                return None
            # Handle range strings like "500-999" — use the start
            if "-" in spec:
                try:
                    return int(spec.split("-")[0])
                except ValueError:
                    return None
            try:
                return int(spec)
            except ValueError:
                return None
    return None


# =============================================================================
# Timezone Filter
# =============================================================================

# Pattern: stream name contains EAST or WEST near the end, possibly followed by
# quality indicators (HD, FHD, UHD, SD, 4K, HEVC, H.264/5) or parenthesized/bracketed
# tags like (CX), [HD], etc.
# Module-level constant assembled from raw-string literal fragments (multi-line
# string concatenation); no runtime interpolation — safe by construction.
_TZ_SUFFIX_RE = re.compile(  # nosemgrep: no-bare-re-on-dynamic-pattern
    r'[\s\-_.\(|\[](EAST|WEST)[\s\)\]]*'
    r'(?:\s*(?:F?HD|UHD|SD|4K|HEVC|H\.?26[45]|\([^)]*\)|\[[^\]]*\]))*'
    r'\s*$',
    re.IGNORECASE
)


def _filter_by_timezone(stream_name: str, preference: str) -> bool:
    """Check whether a stream should be kept based on timezone preference.

    Returns True if the stream should be KEPT, False if it should be filtered out.

    Behaviour:
      - "both"  -> keep everything
      - "east"  -> keep east-suffixed + base (no suffix), filter out WEST
      - "west"  -> keep west-suffixed + base (no suffix), filter out EAST
    """
    if preference == "both":
        return True

    m = _TZ_SUFFIX_RE.search(stream_name)
    if not m:
        # No timezone suffix -> base stream, always keep
        return True

    suffix = m.group(1).upper()
    if preference == "east":
        keep = suffix != "WEST"
        if not keep:
            logger.debug("[AUTO-CREATE-ENGINE] Filtering out WEST stream: %r", stream_name)
        return keep
    if preference == "west":
        keep = suffix != "EAST"
        if not keep:
            logger.debug("[AUTO-CREATE-ENGINE] Filtering out EAST stream: %r", stream_name)
        return keep

    return True


# =============================================================================
# Auto-Rename After Renumber
# =============================================================================

async def _auto_rename_after_renumber(
    client,
    channel_ids: list[int],
    starting_number: int,
    settings
) -> int:
    """
    After renumbering channels, update channel names to reflect new numbers.

    Mirrors the logic in main.py:2147-2174 for the manual renumber endpoint.
    Returns the number of channels renamed.
    """
    if not settings or not getattr(settings, 'auto_rename_channel_number', False):
        logger.debug("[AUTO-CREATE-ENGINE] Skipped: auto_rename_channel_number is disabled")
        return 0
    if starting_number is None:
        logger.debug("[AUTO-CREATE-ENGINE] Skipped: starting_number is None")
        return 0

    logger.debug("[AUTO-CREATE-ENGINE] Processing %s channels starting at #%s", len(channel_ids), starting_number)
    renamed = 0
    for idx, channel_id in enumerate(channel_ids):
        try:
            channel = await client.get_channel(channel_id)
        except Exception as e:
            logger.warning(
                "[AUTO-CREATE-ENGINE] Failed to fetch channel %s for renumbering: %s",
                channel_id, redact_log_diagnostic(str(e)),
            )
            continue

        old_number = channel.get("channel_number")
        new_number = starting_number + idx
        channel_name = channel.get("name", "")

        if old_number is None or old_number == new_number or not channel_name:
            continue

        old_number_str = str(int(old_number) if old_number == int(old_number) else old_number)
        new_number_str = str(int(new_number) if new_number == int(new_number) else new_number)

        # Match the number as a standalone value (not part of a larger number)
        pattern = re.compile(r'(^|[^0-9])' + re.escape(old_number_str) + r'([^0-9]|$)')
        if pattern.search(channel_name):
            new_name = pattern.sub(r'\g<1>' + new_number_str + r'\g<2>', channel_name)
            if new_name != channel_name:
                try:
                    await client.update_channel(channel_id, {"name": new_name})
                    logger.info(
                        "[AUTO-CREATE-ENGINE] Channel %s: '%s' -> '%s'",
                        channel_id, channel_name, new_name
                    )
                    renamed += 1
                except Exception as e:
                    logger.warning(
                        "[AUTO-CREATE-ENGINE] Failed to rename channel %s: %s",
                        channel_id, redact_log_diagnostic(str(e)),
                    )

    return renamed


# =============================================================================
# Singleton Instance
# =============================================================================

_engine_instance: Optional[ChannelPipelineEngine] = None


def get_channel_pipeline_engine() -> Optional[ChannelPipelineEngine]:
    """Get the auto-creation engine instance."""
    return _engine_instance


def set_channel_pipeline_engine(engine: ChannelPipelineEngine):
    """Set the auto-creation engine instance."""
    global _engine_instance
    _engine_instance = engine


def reset_channel_pipeline_engine() -> None:
    """Clear the auto-creation engine singleton (bd-snryv).

    ``ChannelPipelineEngine.__init__`` captures ``self.client`` once and uses it
    for every live Dispatcharr call the pipeline makes thereafter (get_channels,
    update_channel, delete_channel, assign_channel_numbers, etc.) — it never
    re-fetches ``get_client()``. ``routers/channel_pipeline.py``'s
    ``_ensure_engine()`` helper only builds a fresh engine via
    ``init_channel_pipeline_engine(get_client())`` when ``get_channel_pipeline_engine()``
    returns ``None``; it never rebuilds an existing engine. Without this,
    a Dispatcharr credential rotation leaves auto-creation rule runs hitting
    Dispatcharr with stale credentials indefinitely — same bug class as the
    BandwidthTracker/StreamProber singletons (see
    ``routers.settings._restart_background_services``), just a different
    singleton. Mirrors ``dispatcharr_client.reset_client()``: clearing the
    singleton here is sufficient because ``_ensure_engine()`` already does
    "build if None" — the next call naturally rebuilds with the fresh client.
    """
    global _engine_instance
    _engine_instance = None


async def init_channel_pipeline_engine(client) -> ChannelPipelineEngine:
    """Initialize the auto-creation engine with a Dispatcharr client."""
    engine = ChannelPipelineEngine(client)
    set_channel_pipeline_engine(engine)
    return engine

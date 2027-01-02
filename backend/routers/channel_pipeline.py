"""
Auto-creation router — auto-creation pipeline CRUD, execution, import/export, schema.

Extracted from main.py (Phase 3 of v0.13.0 backend refactor).
"""
import asyncio
import gzip
import io
import json
import logging
import os
import stat
import tarfile
import tempfile
import time
import uuid
import zlib
from datetime import date, datetime
from typing import List, Literal, Optional

import httpx

import journal
import journal_residue
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, StrictInt, field_validator, model_validator
from starlette.responses import StreamingResponse
from starlette.background import BackgroundTask

from auth import RequireAdminIfEnabled, ResolveIsMcpServicePrincipalIfEnabled
from auth.dependencies import require_authenticated_human_admin
import upload_intake
from channel_pipeline_action_shape import flatten_actions_json, normalize_actions
from concurrency import run_cpu_bound
from database import get_session
from dispatcharr_client import get_client
from log_utils import redact_exception, redact_exception_text, redact_log_diagnostic
from services.dedup_matcher import (
    NameCleanMode,
    is_admissible,
    score_all,
)
from regex_lint import (
    lint_actions_json,
    lint_conditions_json,
    lint_pattern,
    violations_to_http_detail,
)
from yaml_safety import (
    IMPORT_MAX_CHARS,
    IMPORT_MAX_NODES,
    YamlSafetyError,
    limit_message,
    safe_load_bounded,
    yaml_error_detail,
)

# Debug-bundle upload bounds for analyze/from-bundle. The generator caps logs at
# 50 MiB and the rest of a bundle scales with the catalog (channels.json is about
# 0.6 KiB per channel), so these admit any bundle ECM produces with headroom while
# bounding what an upload can make the server inflate.
_BUNDLE_MAX_UPLOAD_BYTES = 128 * 1024 * 1024
_BUNDLE_MAX_TOTAL_BYTES = 512 * 1024 * 1024
_BUNDLE_MAX_MEMBERS = 256
_BUNDLE_MAX_RULES_BYTES = IMPORT_MAX_CHARS
_BUNDLE_MAX_DIAGNOSTIC_BYTES = 16 * 1024 * 1024
_UPLOAD_READ_CHUNK_BYTES = 1024 * 1024
# tarfile reads a GNU long-name/long-link or PAX header's whole body inside
# next(), and that body is not counted in any member's size. Real bundles need
# none or a few short ones (long or non-ASCII names).
_BUNDLE_EXTENDED_HEADER_MAX_BYTES = 64 * 1024
_BUNDLE_MAX_EXTENDED_HEADERS = 64
# Inflated bytes beyond the declared member sizes: headers, block padding and
# the bounded extended headers above.
_BUNDLE_INFLATE_ALLOWANCE_BYTES = 8 * 1024 * 1024

# Strong references to in-flight background pipeline tasks (bd-enfsy). Without
# this set, asyncio only weakly references created tasks and the GC could
# cancel them mid-run — fire-and-forget without supervision is a known
# footgun. Tasks remove themselves on completion via the done callback below.
_BACKGROUND_TASKS: set[asyncio.Task] = set()
_MCP_PLANNED_RUN_LOCK = asyncio.Lock()

logger = logging.getLogger(__name__)

# Fixed 500 details for the read-only preview fetches
# (enhancedchannelmanager-bvv0m). httpx text names the internal Dispatcharr URL
# and the query, so it is logged scrubbed and never returned.
_CHANNEL_FETCH_FAILED = "Failed to fetch channels from Dispatcharr."
_STREAM_FETCH_FAILED = "Failed to fetch streams from Dispatcharr."

# Scrub-on-read budget for an executions response (bvv0m). Measured on the
# dev box: about 11 us per string plus about 65 ns per character (500 short
# failed entries, 1,001 strings: 11 ms; 20 entries of 16,000-character HTML,
# 320 kB: 20 ms; the 500-entry 16k HTML worst case, 8 MB: 0.5 s). Under both
# limits the scrub costs at most about 35 ms and runs inline. A thread hop
# lets other loop work run first: an execution poll that hopped returned
# after a short pipeline evaluation had already finished
# (test_pipeline_responsiveness). Over either limit it goes to the CPU pool.
_INLINE_SCRUB_MAX_STRINGS = 2_000
_INLINE_SCRUB_MAX_CHARS = 200_000


async def _scrub_execution_payloads(payloads: list) -> list:
    """Scrub executions-API payloads, inline when small, else off the loop."""
    from models import execution_scrub_workload, scrub_execution_payloads

    strings, chars = execution_scrub_workload(payloads)
    if strings > _INLINE_SCRUB_MAX_STRINGS or chars > _INLINE_SCRUB_MAX_CHARS:
        return await run_cpu_bound(scrub_execution_payloads, payloads)
    return scrub_execution_payloads(payloads)

# NOTE (enhancedchannelmanager-dl0kk): route handler function names in this
# module (get_auto_creation_rules, create_auto_creation_rule,
# run_auto_creation_pipeline, _lint_auto_creation_rule_request, etc.)
# intentionally keep their old "auto_creation" names for now. FastAPI derives
# each endpoint's OpenAPI operationId from the handler function name when one
# isn't set explicitly, so renaming these here would change the external API
# contract ahead of schedule. The handler rename is coordinated with the
# API route path + MCP tool alias rename in a later phase — do not rename
# these in isolation.
router = APIRouter(tags=["Channel Pipeline"])


async def _group_names_for_messages(client) -> dict:
    """Channel group id -> name, for pre-flight messages (ly1ns).

    Operator text names groups, never their ID numbers. Best effort: a failed
    read is logged and the messages say the name could not be read.
    """
    try:
        groups = await client.get_channel_groups()
    except Exception as e:  # noqa: BLE001 - names never fail the pre-flight
        logger.warning(
            "[EVENT-SYNC] Could not read channel group names: %s",
            redact_log_diagnostic(str(e)),
        )
        return {}
    return {
        g.get("id"): g.get("name")
        for g in (groups if isinstance(groups, list) else [])
        if isinstance(g, dict)
    }


# =============================================================================
# Pydantic models
# =============================================================================


def _flatten_request_actions(actions):
    """Pydantic hook: store and validate actions in the FLAT shape (GH #1055).

    A nested ``{"type": ..., "params": {...}}`` action is accepted and
    flattened here, before regex lint, schema validation and storage, so every
    later step sees the values the executor will use. A key given both at the
    top level and inside ``params`` with different values is rejected (422):
    guessing which one the caller meant could silently store the wrong one.
    """
    flat, conflicts = normalize_actions(actions)
    if conflicts:
        raise ValueError("; ".join(conflicts))
    return flat


class CreateChannelPipelineRuleRequest(BaseModel):
    """Request to create an auto-creation rule."""
    name: str
    description: Optional[str] = None
    enabled: bool = True
    priority: int = 0
    active_from: Optional[date] = None
    active_until: Optional[date] = None
    m3u_account_id: Optional[int] = None
    target_group_id: Optional[int] = None
    conditions: list
    actions: list
    run_on_refresh: bool = False
    stop_on_first_match: bool = True
    sort_field: Optional[str] = None
    sort_order: str = "asc"
    probe_on_sort: bool = False
    sort_regex: Optional[str] = None
    stream_sort_field: Optional[str] = None
    stream_sort_order: str = "asc"
    quality_tie_break_order: str = "desc"
    quality_m3u_tie_break_enabled: bool = True
    normalization_group_ids: list[int] = Field(default_factory=list)
    required_provider_ids: list[StrictInt] = Field(default_factory=list)
    skip_struck_streams: bool = False
    orphan_action: str = "delete"
    # Default True for new rules (bd-p6ko9, GH #226) — see models.ChannelPipelineRule.
    match_scope_target_group: bool = True
    # Explicit rule-level scope group for merge lookups (GH #298, bd-kncun).
    # None = "Auto" (create_channel falls back to the action's target group;
    # merge_streams stays group-agnostic) — see models.ChannelPipelineRule.
    match_scope_group_id: Optional[int] = None
    # Manual-channel isolation (enhancedchannelmanager-orzck / W1). Default False
    # protects hand-built manual channels from being adopted as merge targets.
    allow_manual_channel_merge: bool = False
    # Fold match key (GH #645 / bead 0vao3). Opt-in: when True, the
    # create_channel if_exists merge lookup also compares by casefolded,
    # whitespace-stripped keys (match_fold.fold_match_key). Default False
    # keeps existing installs' matching behavior unchanged.
    fold_match_key: bool = False
    # Event Sync (ti939.1.3). Non-null makes the rule the event_sync KIND
    # (preview-only this phase — excluded from pipeline execution). Validated
    # by channel_pipeline_schema.validate_event_sync_config().
    event_sync_config: Optional[dict] = None

    _flatten_actions = field_validator("actions")(_flatten_request_actions)

    @model_validator(mode="after")
    def validate_active_window(self):
        if (
            self.active_from is not None
            and self.active_until is not None
            and self.active_until < self.active_from
        ):
            raise ValueError("active_until must be on or after active_from")
        self.required_provider_ids = sorted(set(self.required_provider_ids))
        if any(provider_id <= 0 for provider_id in self.required_provider_ids):
            raise ValueError("required_provider_ids must contain positive provider IDs")
        if self.required_provider_ids and len(self.required_provider_ids) < 2:
            raise ValueError("required_provider_ids must contain at least two distinct providers")
        return self


class UpdateChannelPipelineRuleRequest(BaseModel):
    """Request to update an auto-creation rule."""
    name: Optional[str] = None
    description: Optional[str] = None
    enabled: Optional[bool] = None
    priority: Optional[int] = None
    active_from: Optional[date] = None
    active_until: Optional[date] = None
    m3u_account_id: Optional[int] = None
    target_group_id: Optional[int] = None
    conditions: Optional[list] = None
    actions: Optional[list] = None
    run_on_refresh: Optional[bool] = None
    stop_on_first_match: Optional[bool] = None
    sort_field: Optional[str] = None
    sort_order: Optional[str] = None
    probe_on_sort: Optional[bool] = None
    sort_regex: Optional[str] = None
    stream_sort_field: Optional[str] = None
    stream_sort_order: Optional[str] = None
    quality_tie_break_order: Optional[str] = None
    quality_m3u_tie_break_enabled: Optional[bool] = None
    normalization_group_ids: Optional[list[int]] = None
    required_provider_ids: Optional[list[StrictInt]] = None
    skip_struck_streams: Optional[bool] = None
    orphan_action: Optional[str] = None
    match_scope_target_group: Optional[bool] = None
    # GH #298 (bd-kncun): None is a MEANINGFUL value here (the "Auto" choice),
    # so the update handler distinguishes "field present in request" from "field
    # absent" via ``model_fields_set`` rather than the ``is not None`` convention
    # used by the other optionals — otherwise a rule could never be reset to Auto.
    match_scope_group_id: Optional[int] = None
    # enhancedchannelmanager-orzck (W1): None = leave unchanged.
    allow_manual_channel_merge: Optional[bool] = None
    # GH #645 / bead 0vao3: None = leave unchanged.
    fold_match_key: Optional[bool] = None
    # Event Sync (ti939.1.3). None is MEANINGFUL (clears the config, reverting
    # the rule to the standard kind), so the update handler distinguishes
    # "field present" from "field absent" via ``model_fields_set`` — the same
    # convention as match_scope_group_id above.
    event_sync_config: Optional[dict] = None

    _flatten_actions = field_validator("actions")(_flatten_request_actions)

    @model_validator(mode="after")
    def validate_submitted_active_window(self):
        if (
            self.active_from is not None
            and self.active_until is not None
            and self.active_until < self.active_from
        ):
            raise ValueError("active_until must be on or after active_from")
        if self.required_provider_ids is not None:
            self.required_provider_ids = sorted(set(self.required_provider_ids))
            if any(provider_id <= 0 for provider_id in self.required_provider_ids):
                raise ValueError("required_provider_ids must contain positive provider IDs")
            if self.required_provider_ids and len(self.required_provider_ids) < 2:
                raise ValueError("required_provider_ids must contain at least two distinct providers")
        return self


class BulkUpdateChannelPipelineRulesRequest(UpdateChannelPipelineRuleRequest):
    """Bulk-update multiple rules. Only include fields to change (omit others)."""

    rule_ids: List[int] = Field(..., min_length=1, max_length=500)
    merge_streams_remove_non_matching: Optional[bool] = None

    @model_validator(mode="before")
    @classmethod
    def _reject_conditions_and_actions(cls, data):
        """bd-gjoe5: Bulk-update inherits conditions/actions from the single-rule
        update request, but the handler does not apply them — silently dropping
        them is the wrong default for an API contract. Reject the request so
        callers route conditions/actions edits through PUT /rules/{id} instead.
        event_sync_config (ti939.1.3) is rejected for the same reason: it is
        rule logic, not a scalar, and the bulk handler does not apply it.
        """
        if isinstance(data, dict) and (
            "conditions" in data
            or "actions" in data
            or "event_sync_config" in data
        ):
            raise ValueError(
                "conditions, actions and event_sync_config are not supported "
                "in bulk-update; use PUT /rules/{id}"
            )
        return data


class AnalyzeRuleBodyRequest(CreateChannelPipelineRuleRequest):
    """Analyze an UNSAVED rule body — advisory findings, no persistence
    (enhancedchannelmanager-m1s38.2).

    Reuses the create-rule field set so the rule builder can POST the same
    shape it would save, but relaxes and bounds it for live authoring:

    * ``name`` is optional — the analyzer runs while the rule is still being
      drafted, before the operator has typed a name.
    * ``conditions``/``actions`` are optional (an empty draft yields empty
      findings) and CAPPED at 200 each. No saved-rule cap exists today; 200
      is ~10x the largest rule seen in production and exists only to stop a
      giant pasted body from self-inflicting a slow AST-walk regex lint. The
      analyzer never executes user regex (regex_lint does a safe AST walk),
      so this is a work bound, not a ReDoS control. Advisory endpoint: the
      cap bounds the analyze request only — it never blocks a save.
    """

    name: str = ""
    conditions: list = Field(default_factory=list, max_length=200)
    actions: list = Field(default_factory=list, max_length=200)


class RunPipelineRequest(BaseModel):
    """Request to run the auto-creation pipeline."""
    dry_run: bool = False
    m3u_account_ids: Optional[List[int]] = None
    rule_ids: Optional[List[int]] = None


# GH #1018: the one trigger a dry run may preview AS. Only the M3U-refresh
# run defers creations behind the pending-merges queue (ADR-008 §D1), so it is
# the only trigger whose preview differs from the plain API dry run.
PreviewTrigger = Literal["m3u_refresh"]


class _PreviewTriggerMixin(BaseModel):
    """``preview_trigger``: run a DRY RUN under another trigger's semantics.

    With ``preview_trigger="m3u_refresh"`` the dry run makes the same
    create-versus-defer decision the unattended M3U-refresh run makes, so a
    stream that run would defer behind a pending merge is predicted as a
    deferral (with the blocking row id) instead of a create. Read-only:
    the queue is never written. Refused for a live run — it would change
    what a live API run does, which is not what it is for.
    """

    preview_trigger: Optional[PreviewTrigger] = None

    @model_validator(mode="after")
    def _preview_trigger_requires_dry_run(self):
        if self.preview_trigger is not None and not self.dry_run:
            raise ValueError("preview_trigger is only valid with dry_run=true")
        return self


class RunPipelinePreviewableRequest(_PreviewTriggerMixin, RunPipelineRequest):
    """``POST /run`` body. Kept separate from :class:`RunPipelineRequest`,
    whose dump is part of the MCP prepare/commit plan payload."""


class RunSelectedRulesRequest(_PreviewTriggerMixin):
    """Strict scope for an atomic selected-rule run."""
    dry_run: bool = False
    rule_ids: List[int] = Field(default_factory=list, max_length=500)


class CommitPipelinePlanRequest(BaseModel):
    plan_id: str
    plan_hash: str
    phase: str = "execute"


#: Execution-log action types a Create Channel event schedule writes
#: (bead njvjm); a prepared plan's preview lists them for MCP.
_EVENT_SCHEDULE_LOG_TYPES = frozenset({
    "event_date_window", "event_window_kept", "event_schedule_warning",
})


def _event_schedule_view(result: dict) -> list:
    """When event channels appear and why they leave, from a run's log.

    Bead njvjm (GH #1224). A prepared (plan) run is a real-mode run, so it
    has no ``dry_run_results``; its preview carries these rows instead. Only
    a scheduled window's entries qualify: they carry ``appears_at``, or are
    warnings, or are removals with an event reason.
    """
    rows = []
    for entry in result.get("execution_log") or []:
        for action in entry.get("actions_executed") or []:
            window = action.get("event_window") or {}
            scheduled = "appears_at" in window
            if action.get("type") == "event_schedule_warning":
                rows.append({
                    "stream_name": entry.get("stream_name"),
                    "description": action.get("description"),
                    "warning_code": action.get("warning_code"),
                })
            elif scheduled and (
                action.get("type") in _EVENT_SCHEDULE_LOG_TYPES
                or str(entry.get("stream_name", "")).startswith("[Orphan]")
            ):
                rows.append({
                    "stream_name": entry.get("stream_name"),
                    "description": action.get("description"),
                    "event_window": {k: v for k, v in window.items() if k != "now"},
                })
    return rows


def _pipeline_plan_view(result: dict) -> dict:
    """Keep only exact actions/targets and non-sensitive counters in a plan."""
    view = {
        "dry_run_results": result.get("dry_run_results", []),
        "streams_evaluated": result.get("streams_evaluated", 0),
        "streams_matched": result.get("streams_matched", 0),
        "channels_created": result.get("channels_created", 0),
        "channels_updated": result.get("channels_updated", 0),
        "groups_created": result.get("groups_created", 0),
        "streams_merged": result.get("streams_merged", 0),
        "streams_removed": result.get("streams_removed", 0),
        "channels_removed": result.get("channels_removed", 0),
        "channels_moved": result.get("channels_moved", 0),
        "rule_match_counts": result.get("rule_match_counts", {}),
    }
    event_schedule = _event_schedule_view(result)
    if event_schedule:
        view["event_schedule"] = event_schedule
    return view


class ImportYAMLRequest(BaseModel):
    """Request to import rules from YAML."""
    yaml_content: str = Field(max_length=IMPORT_MAX_CHARS)
    overwrite: bool = False


class SavePipelineYAMLRequest(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    yaml_content: str
    revision: str
    confirm_deletions: bool = Field(default=False, strict=True)


def _apply_merge_streams_remove_non_matching(actions: list, value: bool) -> list:
    """Set remove_non_matching on every merge_streams action (stored as flat keys on the action dict)."""
    out = []
    for a in actions:
        if not isinstance(a, dict):
            out.append(a)
            continue
        if a.get("type") != "merge_streams":
            out.append(a)
            continue
        out.append({**a, "remove_non_matching": bool(value)})
    return out


def _apply_rule_scalar_updates(
    rule, request: UpdateChannelPipelineRuleRequest
) -> dict:
    """Apply scalar columns from an update request (excluding conditions/actions body).

    Returns a diff dict of the form ``{field: {"before": old, "after": new}}``
    for every scalar column whose value actually changed. Fields set to the
    same value they already had are omitted so callers can avoid emitting
    no-op journal entries (bd-91mcq).
    """
    diff: dict = {}

    def _set(field: str, new_value) -> None:
        """Assign attribute and record a diff entry if the value changed."""
        old_value = getattr(rule, field)
        if old_value != new_value:
            diff[field] = {"before": old_value, "after": new_value}
        setattr(rule, field, new_value)

    if request.name is not None:
        _set("name", request.name)
    if request.description is not None:
        _set("description", request.description)
    if request.enabled is not None:
        _set("enabled", request.enabled)
    if request.priority is not None:
        _set("priority", request.priority)
    if "active_from" in request.model_fields_set:
        _set("active_from", request.active_from)
    if "active_until" in request.model_fields_set:
        _set("active_until", request.active_until)
    if request.m3u_account_id is not None:
        _set("m3u_account_id", request.m3u_account_id)
    if request.target_group_id is not None:
        _set("target_group_id", request.target_group_id)
    if request.run_on_refresh is not None:
        _set("run_on_refresh", request.run_on_refresh)
    if request.stop_on_first_match is not None:
        _set("stop_on_first_match", request.stop_on_first_match)
    # Explicit null means "No sorting"; an omitted field leaves sorting unchanged.
    if "sort_field" in request.model_fields_set:
        _set("sort_field", request.sort_field or None)
    if request.sort_order is not None:
        _set("sort_order", request.sort_order)
    if request.probe_on_sort is not None:
        _set("probe_on_sort", request.probe_on_sort)
    if request.sort_regex is not None:
        _set("sort_regex", request.sort_regex or None)
    if request.stream_sort_field is not None:
        _set("stream_sort_field", request.stream_sort_field or None)
    if request.stream_sort_order is not None:
        _set("stream_sort_order", request.stream_sort_order)
    if request.quality_tie_break_order is not None:
        _set("quality_tie_break_order", request.quality_tie_break_order)
    if request.quality_m3u_tie_break_enabled is not None:
        _set("quality_m3u_tie_break_enabled", request.quality_m3u_tie_break_enabled)
    if request.normalization_group_ids is not None:
        # NormalizationRuleGroup IDs go through a setter; diff by before/after
        # of the serialized value to keep comparison simple.
        before_norm = rule.normalization_group_ids
        rule.set_normalization_group_ids(request.normalization_group_ids)
        after_norm = rule.normalization_group_ids
        if before_norm != after_norm:
            diff["normalization_group_ids"] = {
                "before": before_norm,
                "after": after_norm,
            }
    if request.required_provider_ids is not None:
        before_required = rule.required_provider_ids
        rule.set_required_provider_ids(request.required_provider_ids)
        if before_required != rule.required_provider_ids:
            diff["required_provider_ids"] = {
                "before": before_required,
                "after": rule.required_provider_ids,
            }
    if request.skip_struck_streams is not None:
        _set("skip_struck_streams", request.skip_struck_streams)
    if request.orphan_action is not None:
        _set("orphan_action", request.orphan_action)
    if getattr(request, "match_scope_target_group", None) is not None:
        _set("match_scope_target_group", request.match_scope_target_group)
    # GH #298 (bd-kncun): only touch the scope group when the field was actually
    # supplied. ``model_fields_set`` lets an explicit ``None`` (reset to "Auto")
    # through, which the ``is not None`` convention above could not express.
    if "match_scope_group_id" in request.model_fields_set:
        _set("match_scope_group_id", request.match_scope_group_id)
    if getattr(request, "allow_manual_channel_merge", None) is not None:
        _set("allow_manual_channel_merge", request.allow_manual_channel_merge)
    if getattr(request, "fold_match_key", None) is not None:
        _set("fold_match_key", request.fold_match_key)

    return diff


def _validate_persisted_active_window(rule) -> None:
    """Validate the effective window after partial or bulk updates."""
    active_from = rule.active_from
    active_until = rule.active_until
    if (
        isinstance(active_from, date)
        and isinstance(active_until, date)
        and active_until < active_from
    ):
        raise HTTPException(status_code=400, detail={
            "message": "Invalid rule configuration",
            "errors": ["active_until must be on or after active_from"],
        })


def _yaml_error_detail(error: Exception, prefix: str = "Invalid YAML") -> str:
    """``"<prefix>: <problem> (line L, column C)"``, with no snippet.

    The shared ``yaml_safety.yaml_error_detail`` (moved there by bead
    enhancedchannelmanager-f88y3.5 so the dummy EPG import uses the same
    rule); kept under this name for the pipeline's callers.
    """
    return yaml_error_detail(error, prefix=prefix)


def _parse_yaml_active_date(value, field_name: str) -> Optional[date]:
    """Parse a YAML calendar date without depending on scalar quoting."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a YYYY-MM-DD calendar date")
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError(f"{field_name} must be a valid YYYY-MM-DD date")


def _resolve_normalization_group_ids(rule_data: dict, session) -> str | None:
    """Resolve normalization_group_ids from rule data, with backward compat for normalize_names."""
    norm_ids = rule_data.get("normalization_group_ids")
    if norm_ids is not None:
        return json.dumps(norm_ids) if norm_ids else None
    # Legacy: normalize_names=true -> all enabled groups
    if rule_data.get("normalize_names"):
        from models import NormalizationRuleGroup
        groups = session.query(NormalizationRuleGroup.id).filter(
            NormalizationRuleGroup.enabled == True
        ).order_by(NormalizationRuleGroup.priority).all()
        return json.dumps([g.id for g in groups]) if groups else None
    return None


def _validate_normalization_group_ids(
    submitted_ids: Optional[list[int]], session
) -> None:
    """bd-i75ax: Reject write requests that reference non-existent
    NormalizationRuleGroup IDs.

    Delta-on-write semantics: only the IDs the caller is *submitting* on this
    request are validated. Already-stored values are left alone — a previously
    valid stored ID whose group has since been deleted should not block an
    unrelated PUT (e.g. renaming the rule). The startup audit (bd-i75ax)
    confirmed zero stale IDs in production data; this guard prevents future
    typos and copy-paste from the wrong environment.

    Empty list and ``None`` are both valid (no normalization groups is a
    legitimate state — it means normalization is disabled for the rule).

    Raises:
        HTTPException(422) with detail.invalid_normalization_group_ids listing
        every offending ID, when any submitted ID is missing from
        normalization_rule_groups.
    """
    if not submitted_ids:
        # None or empty list — nothing to validate.
        return

    from models import NormalizationRuleGroup

    # De-dup before query to keep the IN-list small; preserves order on report.
    seen: set[int] = set()
    unique_ids: list[int] = []
    for gid in submitted_ids:
        if gid not in seen:
            seen.add(gid)
            unique_ids.append(gid)

    existing_rows = session.query(NormalizationRuleGroup.id).filter(
        NormalizationRuleGroup.id.in_(unique_ids)
    ).all()
    existing_ids = {row[0] for row in existing_rows}

    invalid_ids = [gid for gid in unique_ids if gid not in existing_ids]
    if invalid_ids:
        logger.warning(
            "[AUTO-CREATE] Rejecting write — invalid normalization_group_ids: %s",
            invalid_ids,
        )
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    "One or more normalization_group_ids do not exist in "
                    "normalization_rule_groups"
                ),
                "invalid_normalization_group_ids": invalid_ids,
            },
        )


async def _validate_required_provider_ids(submitted_ids: Optional[list[int]]) -> None:
    """Reject missing M3U account references; an unavailable lookup fails closed."""
    if not submitted_ids:
        return
    try:
        accounts = await get_client().get_m3u_accounts() or []
    except Exception as exc:
        logger.warning(
            "[AUTO-CREATE] Required-provider validation unavailable: %s",
            redact_log_diagnostic(str(exc)),
        )
        raise HTTPException(
            status_code=503,
            detail="M3U providers are unavailable; required providers were not saved",
        ) from exc
    existing_ids = {account.get("id") for account in accounts}
    invalid_ids = [provider_id for provider_id in submitted_ids if provider_id not in existing_ids]
    if invalid_ids:
        raise HTTPException(status_code=422, detail={
            "message": "One or more required_provider_ids do not exist",
            "invalid_required_provider_ids": invalid_ids,
        })


# =============================================================================
# Rule CRUD Endpoints
# =============================================================================


@router.get("/rules/yaml")
def get_pipeline_rules_yaml():
    from pipeline_yaml_editor import read_collection
    return read_collection()


@router.put("/rules/yaml")
async def save_pipeline_rules_yaml(request: SavePipelineYAMLRequest, _admin=RequireAdminIfEnabled):
    from pipeline_yaml_editor import save_collection
    return await save_collection(request.yaml_content, request.revision, request.confirm_deletions)


@router.get("/rules")
async def get_auto_creation_rules():
    """Get all auto-creation rules sorted by priority."""
    logger.debug("[AUTO-CREATE] GET /rules")
    try:
        from models import ChannelPipelineRule
        session = get_session()
        try:
            rules = session.query(ChannelPipelineRule).order_by(
                ChannelPipelineRule.priority
            ).all()
            logger.debug("[AUTO-CREATE] Returning %s rules to UI", len(rules))
            for r in rules:
                actions = r.get_actions()
                action_summary = ", ".join(f"{a.get('type', '?')}" for a in actions)
                logger.debug("[AUTO-CREATE]   Rule id=%s '%s': actions=[%s], raw_actions=%s", r.id, r.name, action_summary, r.actions)
            from operator_time import operator_today
            from selected_pipeline_rules import selected_rule_issues
            # One operator date for the whole list (bead oo2mx): each call
            # would otherwise read settings and the clock again.
            today = operator_today()
            payload = []
            for rule in rules:
                item = rule.to_dict()
                issues = selected_rule_issues(rule, today=today)
                item["runnable"] = not issues
                item["selection_issues"] = issues
                payload.append(item)
            return {"rules": payload}
        finally:
            session.close()
    except Exception as e:
        logger.error("[AUTO-CREATE] Failed to get auto-creation rules: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


# =============================================================================
# Rule analyzer (bd-0gntx Phase 1).
#
# Two endpoints:
#   POST /rules/analyze            — analyze rules currently in the DB.
#   POST /rules/analyze/from-bundle — analyze rules.yaml from an uploaded
#                                     debug bundle tar.gz, plus any
#                                     channel_groups_diagnostic.json.
# Both are advisory: findings are warnings/info, never errors. Saves are
# never blocked.
#
# Routes are declared BEFORE /rules/{rule_id} so the static "analyze"
# segment isn't captured by the rule_id path parameter.
# =============================================================================


@router.post("/rules/analyze")
async def analyze_auto_creation_rules():
    """Analyze all rules currently in the DB; return advisory findings.

    Response shape (see channel_pipeline_rule_analyzer.analyze_rules)::

        {
          "rules": [{"rule_id", "rule_name", "findings": [...]}],
          "summary": {"error": int, "warning": int, "info": int}
        }
    """
    logger.debug("[AUTO-CREATE] POST /rules/analyze")
    try:
        from channel_pipeline_rule_analyzer import analyze_rules
        from models import ChannelPipelineRule, NormalizationRuleGroup
        session = get_session()
        try:
            rules = session.query(ChannelPipelineRule).order_by(
                ChannelPipelineRule.priority
            ).all()
            rule_dicts = [r.to_dict() for r in rules]
            # Group enabled-state so the analyzer can flag rules that reference
            # DISABLED/missing normalization groups (enhancedchannelmanager-e8p1h).
            norm_groups = [
                g.to_dict()
                for g in session.query(NormalizationRuleGroup).all()
            ]
            result = analyze_rules(
                rule_dicts, normalization_groups=norm_groups,
            )
            logger.info(
                "[AUTO-CREATE] Analyzed %s rules: %s findings",
                len(rule_dicts),
                sum(result["summary"].values()),
            )
            return result
        finally:
            session.close()
    except Exception as e:
        logger.error("[AUTO-CREATE] Failed to analyze rules: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


async def _read_upload_capped(file: UploadFile, limit: int) -> bytearray:
    """Read an upload in chunks, refusing with 413 once it exceeds ``limit`` bytes."""
    content = bytearray()
    while True:
        chunk = await file.read(_UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            return content
        if len(content) + len(chunk) > limit:
            logger.warning("[AUTO-CREATE] Bundle upload refused: more than %d bytes", limit)
            raise HTTPException(
                status_code=413,
                detail="Upload exceeds %d MiB" % (limit // (1024 * 1024)),
            )
        content += chunk


class _BundleRefused(Exception):
    """A debug bundle refused before or while inflating it."""

    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class _CappedReader:
    """Count inflated bytes and refuse once they pass ``limit``.

    tarfile in stream mode pulls bounded chunks through this, so no tar
    construction can make the server decompress more than ``limit`` bytes.
    """

    def __init__(self, raw, limit: int):
        self._raw = raw
        self.limit = limit
        self.total = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = self.limit - self.total + 1
        data = self._raw.read(size)
        self.total += len(data)
        if self.total > self.limit:
            raise _BundleRefused(
                413,
                "Bundle exceeds %d MiB uncompressed"
                % (_BUNDLE_MAX_TOTAL_BYTES // (1024 * 1024)),
            )
        return data


class _BundleTarInfo(tarfile.TarInfo):
    """Refuse oversized extended headers and sparse entries before reading them.

    ``_proc_member`` is the dispatch point tarfile documents for subclass
    extension; checking ``self.size`` there happens before the header body is
    read. The GNU sparse readers are private, so the tests assert they still
    exist and that sparse bundles are refused, which fails loudly if a Python
    upgrade renames them.
    """

    _EXTENDED_TYPES = (
        tarfile.GNUTYPE_LONGNAME,
        tarfile.GNUTYPE_LONGLINK,
        tarfile.XHDTYPE,
        tarfile.XGLTYPE,
        tarfile.SOLARIS_XHDTYPE,
    )

    def _proc_member(self, tarfile_obj):
        if self.type in self._EXTENDED_TYPES:
            seen = getattr(tarfile_obj, "_ecm_extended_headers", 0) + 1
            tarfile_obj._ecm_extended_headers = seen
            if seen > _BUNDLE_MAX_EXTENDED_HEADERS:
                raise _BundleRefused(
                    413,
                    "Bundle has more than %d tar extended headers"
                    % _BUNDLE_MAX_EXTENDED_HEADERS,
                )
            if self.size > _BUNDLE_EXTENDED_HEADER_MAX_BYTES:
                raise _BundleRefused(
                    413,
                    "Bundle tar extended header exceeds %d KiB"
                    % (_BUNDLE_EXTENDED_HEADER_MAX_BYTES // 1024),
                )
        elif self.type == tarfile.GNUTYPE_SPARSE:
            raise _BundleRefused(400, "Bundle contains an unsupported sparse tar entry")
        return super()._proc_member(tarfile_obj)

    def _refuse_sparse(self, *_args):
        raise _BundleRefused(400, "Bundle contains an unsupported sparse tar entry")

    _proc_gnusparse_00 = _refuse_sparse
    _proc_gnusparse_01 = _refuse_sparse
    _proc_gnusparse_10 = _refuse_sparse


def _read_bundle_member(tf: tarfile.TarFile, member: tarfile.TarInfo, limit: int):
    """Read one bundle member, refusing with 413 once it exceeds ``limit`` bytes."""
    extracted = tf.extractfile(member)
    if extracted is None:
        return None
    raw = extracted.read(limit + 1)
    if len(raw) > limit:
        raise _BundleRefused(
            413, "%s exceeds %d bytes" % (member.name.rsplit("/", 1)[-1], limit)
        )
    return raw


def _scan_debug_bundle(content) -> tuple[Optional[str], Optional[dict]]:
    """Return ``(rules.yaml text, diagnostic)`` from a bundle, within the bounds.

    The archive is read as a stream: one pass, members in order, every inflated
    byte counted by :class:`_CappedReader`. A member's declared size bounds how
    far skipping it inflates, so the running total refuses a bomb before it is
    decompressed.

    Raises:
        _BundleRefused: A bound was exceeded or the archive uses sparse entries.
        tarfile.TarError, OSError, EOFError: The archive is not a valid tar.gz.
        UnicodeDecodeError: rules.yaml is not UTF-8.
    """
    reader = _CappedReader(
        gzip.GzipFile(fileobj=io.BytesIO(content), mode="rb"),
        _BUNDLE_MAX_TOTAL_BYTES + _BUNDLE_INFLATE_ALLOWANCE_BYTES,
    )
    rules_yaml_text: Optional[str] = None
    diagnostic: Optional[dict] = None
    with tarfile.open(fileobj=reader, mode="r|", tarinfo=_BundleTarInfo) as tf:
        members = 0
        declared_bytes = 0
        for member in tf:
            members += 1
            if members > _BUNDLE_MAX_MEMBERS:
                raise _BundleRefused(
                    413, "Bundle has more than %d members" % _BUNDLE_MAX_MEMBERS
                )
            declared_bytes += max(member.size, 0)
            if declared_bytes > _BUNDLE_MAX_TOTAL_BYTES:
                raise _BundleRefused(
                    413,
                    "Bundle exceeds %d MiB uncompressed"
                    % (_BUNDLE_MAX_TOTAL_BYTES // (1024 * 1024)),
                )
            if not member.isfile():
                continue
            # Match by basename so we tolerate bundles created with a leading
            # directory (the production generator ships flat).
            base = member.name.rsplit("/", 1)[-1]
            if base == "rules.yaml":
                raw = _read_bundle_member(tf, member, _BUNDLE_MAX_RULES_BYTES)
                if raw is not None:
                    rules_yaml_text = raw.decode("utf-8")
            elif base == "channel_groups_diagnostic.json":
                raw = _read_bundle_member(tf, member, _BUNDLE_MAX_DIAGNOSTIC_BYTES)
                if raw is not None:
                    try:
                        diagnostic = json.loads(raw)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        # The diagnostic is optional, so a corrupt one is
                        # dropped rather than failing the whole analysis.
                        diagnostic = None
    return rules_yaml_text, diagnostic


@router.post(
    "/rules/analyze/from-bundle",
    openapi_extra=upload_intake.multipart_openapi({"file": True}, title="DebugBundleUpload"),
)
async def analyze_auto_creation_rules_from_bundle(request: Request, _admin=RequireAdminIfEnabled):
    """Analyze rules.yaml inside an uploaded debug-bundle tar.gz.

    The bundle is read entirely in-memory and never persisted. The
    endpoint never touches the DB — you can paste in any user's bundle
    without exposing this ECM's data.

    Admin-only (bead w6nrx): the upload is spooled to the temp directory and
    then inflated, up to the bounds above, so it costs the server real disk
    and memory. No page calls it; the MCP ``analyze_channel_pipeline_rules``
    tool does, and ``RequireAdminIfEnabled`` admits the MCP key. The gate
    runs before the body is read (bead 73cht).

    Returns the same response shape as POST /rules/analyze. If the
    bundle includes ``channel_groups_diagnostic.json`` the
    ``MERGE_STREAMS_NO_TARGET_CHANNELS`` finding becomes available.
    """
    import yaml
    from channel_pipeline_rule_analyzer import analyze_rules

    # Bead 73cht: no File parameter, so the form is parsed here, not before
    # the route's dependencies; one rule for every upload route.
    async with upload_intake.upload_form(request, max_files=1) as form:
        file = upload_intake.form_file(form, "file")
        logger.debug(
            "[AUTO-CREATE] POST /rules/analyze/from-bundle filename=%s",
            file.filename,
        )

        try:
            content = await _read_upload_capped(file, _BUNDLE_MAX_UPLOAD_BYTES)
        except HTTPException:
            raise
        except Exception as e:
            logger.warning(
                "[AUTO-CREATE] Bundle upload could not be read: %s",
                redact_log_diagnostic(str(e)),
            )
            raise HTTPException(
                status_code=400, detail="Failed to read the uploaded file."
            )

    try:
        rules_yaml_text, diagnostic = _scan_debug_bundle(content)
    except _BundleRefused as e:
        logger.warning("[AUTO-CREATE] Bundle refused: %s", e.detail)
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="rules.yaml is not UTF-8 text")
    except (tarfile.TarError, EOFError, OSError, zlib.error) as e:
        logger.warning(
            "[AUTO-CREATE] Bundle is not a valid tar.gz archive: %s",
            redact_log_diagnostic(str(e)),
        )
        raise HTTPException(
            status_code=400,
            detail="Uploaded file is not a valid tar.gz archive.",
        )

    if rules_yaml_text is None:
        raise HTTPException(
            status_code=400,
            detail="Bundle does not contain a rules.yaml at the root.",
        )

    try:
        # Off the event loop (bead yx2pn): the bounded parser is pure Python.
        data = await asyncio.to_thread(
            safe_load_bounded, rules_yaml_text, max_nodes=IMPORT_MAX_NODES
        )
    except YamlSafetyError as e:
        logger.warning(
            "[AUTO-CREATE] Bundle rules.yaml refused: %s", redact_log_diagnostic(str(e))
        )
        raise HTTPException(
            status_code=400, detail=limit_message("rules.yaml", "import", e)
        )
    except yaml.YAMLError as e:
        # The parser's problem and position only, never its quoted snippet
        # (enhancedchannelmanager-f88y3.5; see ``_yaml_error_detail``).
        raise HTTPException(
            status_code=400,
            detail=_yaml_error_detail(e, prefix="rules.yaml is not valid YAML"),
        )

    if isinstance(data, list):
        rules_in = data
    elif isinstance(data, dict):
        rules_in = data.get("rules", [])
    else:
        rules_in = []

    if not isinstance(rules_in, list):
        raise HTTPException(
            status_code=400,
            detail="rules.yaml 'rules' must be a list.",
        )

    result = analyze_rules(rules_in, channel_groups_diagnostic=diagnostic)
    logger.info(
        "[AUTO-CREATE] Analyzed %s rules from bundle: %s findings",
        len(rules_in),
        sum(result["summary"].values()),
    )
    return result


@router.post("/rules/analyze-body")
async def analyze_channel_pipeline_rule_body(request: AnalyzeRuleBodyRequest):
    """Analyze an UNSAVED rule body; return advisory findings WITHOUT saving.

    Enables live authoring feedback in the rule builder (the rail is
    enhancedchannelmanager-m1s38.3). Same advisory-only contract and same
    response shape as ``POST /rules/analyze``::

        {
          "rules": [{"rule_id", "rule_name", "findings": [...]}],
          "summary": {"error": int, "warning": int, "info": int}
        }

    Advisory-only (bd-0gntx contract): findings are warnings/info, never a
    gate — this endpoint never refuses a save. It reuses the same
    ``analyze_rules`` engine as the saved-rule and from-bundle routes; the
    only new behavior vs those routes is that the body is caller-supplied
    (validated by ``AnalyzeRuleBodyRequest`` and length-capped) rather than
    read from the DB or a debug bundle.

    Auth: inherits the global ``/api/*`` gate (any authenticated user),
    matching the sibling ``/rules/analyze`` surface — no per-route admin
    dependency.
    """
    logger.debug("[AUTO-CREATE] POST /rules/analyze-body")
    try:
        from channel_pipeline_rule_analyzer import analyze_rules
        from models import NormalizationRuleGroup

        # The analyzer reads a dict shaped like a rule's to_dict(). Only the
        # fields it consumes are forwarded; the rest of the create-shaped body
        # (sort fields, etc.) is accepted for forward-compat but not needed by
        # any current check. match_scope_group_id and orphan_action feed
        # MERGE_SCOPE_PINNED_TO_OTHER_GROUP (GH #801, bead rtst2.1) so the rule
        # builder catches a wrong scope pin while the rule is still a draft.
        rule_dict = {
            "id": None,
            "name": request.name,
            "conditions": request.conditions,
            "actions": request.actions,
            "target_group_id": request.target_group_id,
            "normalization_group_ids": request.normalization_group_ids,
            "match_scope_target_group": request.match_scope_target_group,
            "match_scope_group_id": request.match_scope_group_id,
            "orphan_action": request.orphan_action,
        }

        # Richer findings (bd-m1s38.2): normalization-group enabled-state lets
        # the disabled-normalization-group advisory fire; live channel-group
        # counts let the merge-empty-target advisory fire. Both are best-effort
        # — the analyzer no-ops when they're absent — so a lookup failure must
        # NOT 500 an advisory endpoint; we log and degrade to fewer findings.
        norm_groups = None
        try:
            session = get_session()
            try:
                norm_groups = [
                    g.to_dict()
                    for g in session.query(NormalizationRuleGroup).all()
                ]
            finally:
                session.close()
        except Exception as e:
            logger.warning(
                "[AUTO-CREATE] analyze-body: normalization groups unavailable, "
                "skipping disabled-group advisory: %s", redact_log_diagnostic(str(e)),
            )

        # Only pay the Dispatcharr round-trip when the merge-empty-target check
        # could actually fire (a merge_streams action AND an explicit target
        # group). Keeps the common debounced authoring call from fetching all
        # channel groups on every keystroke.
        diagnostic = None
        has_merge = any(
            isinstance(a, dict) and a.get("type") == "merge_streams"
            for a in request.actions
        )
        if has_merge and request.target_group_id is not None:
            try:
                client = get_client()
                groups = await client.get_channel_groups() or []
                diagnostic = {
                    "groups": [
                        {
                            "id": g.get("id"),
                            "name": g.get("name"),
                            "channel_count": g.get("channel_count"),
                        }
                        for g in groups
                        if isinstance(g, dict)
                    ]
                }
            except Exception as e:
                logger.warning(
                    "[AUTO-CREATE] analyze-body: channel groups unavailable, "
                    "skipping merge-empty-target advisory: %s",
                    redact_log_diagnostic(str(e)),
                )

        result = analyze_rules(
            [rule_dict],
            channel_groups_diagnostic=diagnostic,
            normalization_groups=norm_groups,
        )
        logger.info(
            "[AUTO-CREATE] Analyzed unsaved rule body (%s conditions, "
            "%s actions): %s findings",
            len(request.conditions),
            len(request.actions),
            sum(result["summary"].values()),
        )
        return result
    except Exception as e:
        logger.error("[AUTO-CREATE] Failed to analyze rule body: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/rules/{rule_id}")
async def get_auto_creation_rule(rule_id: int):
    """Get a specific auto-creation rule by ID."""
    logger.debug("[AUTO-CREATE] GET /rules/%s", rule_id)
    try:
        from models import ChannelPipelineRule
        session = get_session()
        try:
            rule = session.query(ChannelPipelineRule).filter(
                ChannelPipelineRule.id == rule_id
            ).first()
            if not rule:
                raise HTTPException(status_code=404, detail="Rule not found")
            return rule.to_dict()
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to get auto-creation rule %s: %s",
            rule_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


def _lint_auto_creation_rule_request(
    conditions: Optional[list], actions: Optional[list], sort_regex: Optional[str]
) -> None:
    """Raise HTTP 422 if any pattern field fails the regex linter (bd-eio04.7).

    Auto-creation rules have regex-bearing fields scattered across:
      - ``sort_regex`` (top-level rule column)
      - Condition ``value`` for regex-flavored condition types
        (``stream_name_matches``, ``stream_group_matches``,
        ``tvg_id_matches``, ``channel_exists_matching``)
      - Action ``pattern`` for ``set_variable`` in ``regex_extract`` /
        ``regex_replace`` modes
      - Action ``name_transform_pattern`` on ``create_channel`` /
        ``create_group``
    """
    violations = []
    violations.extend(lint_pattern(sort_regex, field="sort_regex"))
    if conditions:
        violations.extend(lint_conditions_json(conditions, prefix="conditions"))
    if actions:
        violations.extend(lint_actions_json(actions, prefix="actions"))
    if violations:
        logger.warning(
            "[AUTO-CREATE] Rejected rule — %d lint violation(s): %s",
            len(violations),
            [(v.field, v.code) for v in violations],
        )
        raise HTTPException(
            status_code=422, detail=violations_to_http_detail(violations)
        )


@router.post("/rules")
async def create_auto_creation_rule(request: CreateChannelPipelineRuleRequest, _admin=RequireAdminIfEnabled):
    """Create a new auto-creation rule. Admin only."""
    try:
        from models import ChannelPipelineRule
        from channel_pipeline_schema import validate_rule

        # Validate conditions and actions
        logger.debug("[AUTO-CREATE] Creating rule '%s' with %s actions", request.name, len(request.actions))
        for j, action in enumerate(request.actions):
            logger.debug("[AUTO-CREATE]   Action %s: %s", j, action)
        # Lint regex patterns (bd-eio04.7) BEFORE schema validation so users
        # see the specific pattern error rather than a generic schema message.
        _lint_auto_creation_rule_request(
            request.conditions, request.actions, request.sort_regex
        )
        validation = validate_rule(request.conditions, request.actions)
        if not validation["valid"]:
            raise HTTPException(status_code=400, detail={
                "message": "Invalid rule configuration",
                "errors": validation["errors"]
            })

        # ti939.1.3: write-time validation of the event_sync config. Also
        # fills defaults (time_window_minutes/attach_threshold/enabled) in
        # place so the stored JSON is explicit.
        if request.event_sync_config is not None:
            from channel_pipeline_schema import validate_event_sync_config
            es_errors = validate_event_sync_config(request.event_sync_config)
            if es_errors:
                raise HTTPException(status_code=400, detail={
                    "message": "Invalid rule configuration",
                    "errors": es_errors
                })

        await _validate_required_provider_ids(request.required_provider_ids)

        session = get_session()
        try:
            # bd-j5p4k: write-time FK validation for normalization_group_ids.
            # Run BEFORE the DB insert so a bad ID can't create a partially
            # populated row. Mirrors the PUT/bulk-update guard added in
            # bd-i75ax — same delta-on-write semantics, same 422 shape.
            _validate_normalization_group_ids(
                request.normalization_group_ids, session
            )

            # Auto-assign priority: if requested priority already taken, append at end
            existing_priorities = [r.priority for r in session.query(ChannelPipelineRule).all()]
            if existing_priorities and request.priority in existing_priorities:
                priority = max(existing_priorities) + 1
            else:
                priority = request.priority

            rule = ChannelPipelineRule(
                name=request.name,
                description=request.description,
                enabled=request.enabled,
                priority=priority,
                active_from=request.active_from,
                active_until=request.active_until,
                m3u_account_id=request.m3u_account_id,
                target_group_id=request.target_group_id,
                conditions=json.dumps(request.conditions),
                actions=json.dumps(request.actions),
                run_on_refresh=request.run_on_refresh,
                stop_on_first_match=request.stop_on_first_match,
                sort_field=request.sort_field,
                sort_order=request.sort_order,
                probe_on_sort=request.probe_on_sort,
                sort_regex=request.sort_regex,
                stream_sort_field=request.stream_sort_field,
                stream_sort_order=request.stream_sort_order,
                quality_tie_break_order=request.quality_tie_break_order,
                quality_m3u_tie_break_enabled=request.quality_m3u_tie_break_enabled,
                normalization_group_ids=json.dumps(request.normalization_group_ids) if request.normalization_group_ids else None,
                required_provider_ids=json.dumps(request.required_provider_ids) if request.required_provider_ids else None,
                skip_struck_streams=request.skip_struck_streams,
                orphan_action=request.orphan_action,
                match_scope_target_group=request.match_scope_target_group,
                match_scope_group_id=request.match_scope_group_id,
                allow_manual_channel_merge=request.allow_manual_channel_merge,
                fold_match_key=request.fold_match_key,
                event_sync_config=(
                    json.dumps(request.event_sync_config)
                    if request.event_sync_config else None
                ),
            )
            session.add(rule)
            session.commit()
            session.refresh(rule)

            # Log to journal
            journaled = journal.log_entry(
                category="auto_creation",
                action_type="create",
                entity_id=rule.id,
                entity_name=rule.name,
                description=f"Created auto-creation rule '{rule.name}'"
            )

            logger.info("[AUTO-CREATE] Created rule id=%s name='%s'", rule.id, rule.name)
            return journal_residue.respond(
                rule.to_dict(), [journaled],
                context=f"create rule {rule.id}", log_tag="AUTO-CREATE",
            )
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[AUTO-CREATE] Failed to create auto-creation rule: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.put("/rules/{rule_id}")
async def update_auto_creation_rule(rule_id: int, request: UpdateChannelPipelineRuleRequest, _admin=RequireAdminIfEnabled):
    """Update an auto-creation rule. Admin only."""
    try:
        from models import ChannelPipelineRule
        from channel_pipeline_schema import validate_rule

        session = get_session()
        try:
            rule = session.query(ChannelPipelineRule).filter(
                ChannelPipelineRule.id == rule_id
            ).first()
            if not rule:
                raise HTTPException(status_code=404, detail="Rule not found")

            # bd-i75ax: write-time FK validation for normalization_group_ids.
            # Run BEFORE mutation so a bad ID can't leave partial scalar
            # changes on the row. Only validates IDs the caller submitted
            # (delta-on-write — does not re-check stored values).
            _validate_normalization_group_ids(
                request.normalization_group_ids, session
            )
            if "required_provider_ids" in request.model_fields_set:
                await _validate_required_provider_ids(request.required_provider_ids)

            _apply_rule_scalar_updates(rule, request)
            _validate_persisted_active_window(rule)

            # Validate and update conditions/actions if provided
            conditions = request.conditions if request.conditions is not None else rule.get_conditions()
            actions = request.actions if request.actions is not None else rule.get_actions()

            logger.debug("[AUTO-CREATE] Updating rule id=%s '%s' with %s actions", rule_id, rule.name, len(actions))
            for j, action in enumerate(actions):
                logger.debug("[AUTO-CREATE]   Action %s: %s", j, action)

            # Lint regex patterns (bd-eio04.7). Only fields actually
            # supplied on the PUT are linted — an operator renaming a rule
            # shouldn't hit a 422 for a pattern they didn't edit. Pre-lint
            # rows are surfaced separately by the startup scan.
            _lint_auto_creation_rule_request(
                request.conditions if request.conditions is not None else None,
                request.actions if request.actions is not None else None,
                request.sort_regex if request.sort_regex is not None else None,
            )

            validation = validate_rule(conditions, actions)
            if not validation["valid"]:
                raise HTTPException(status_code=400, detail={
                    "message": "Invalid rule configuration",
                    "errors": validation["errors"]
                })

            if request.conditions is not None:
                rule.conditions = json.dumps(request.conditions)
            if request.actions is not None:
                rule.actions = json.dumps(request.actions)

            # ti939.1.3: event_sync_config. Delta-on-write (bd-i75ax
            # convention): only a SUBMITTED config is validated — stored
            # configs on unrelated PUTs (e.g. a rename) are left alone.
            # ``model_fields_set`` lets an explicit null through (clears the
            # config, reverting the rule to the standard kind), same
            # convention as match_scope_group_id.
            if "event_sync_config" in request.model_fields_set:
                if request.event_sync_config is not None:
                    from channel_pipeline_schema import validate_event_sync_config
                    es_errors = validate_event_sync_config(request.event_sync_config)
                    if es_errors:
                        raise HTTPException(status_code=400, detail={
                            "message": "Invalid rule configuration",
                            "errors": es_errors
                        })
                rule.set_event_sync_config(request.event_sync_config)

            session.commit()
            session.refresh(rule)

            # Log to journal
            journaled = journal.log_entry(
                category="auto_creation",
                action_type="update",
                entity_id=rule.id,
                entity_name=rule.name,
                description=f"Updated auto-creation rule '{rule.name}'"
            )

            logger.info("[AUTO-CREATE] Updated rule id=%s name='%s'", rule.id, rule.name)
            return journal_residue.respond(
                rule.to_dict(), [journaled],
                context=f"update rule {rule.id}", log_tag="AUTO-CREATE",
            )
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to update auto-creation rule %s: %s",
            rule_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/rules/bulk-update")
async def bulk_update_auto_creation_rules(request: BulkUpdateChannelPipelineRulesRequest, _admin=RequireAdminIfEnabled):
    """Apply the same field changes to many rules. Omitted fields are left unchanged. Admin only."""
    from models import ChannelPipelineRule
    from channel_pipeline_schema import validate_rule

    payload = request.model_dump(exclude_unset=True)
    rule_ids = payload.pop("rule_ids", None) or []
    merge_streams_remove_non_matching = payload.pop("merge_streams_remove_non_matching", None)

    if not rule_ids:
        raise HTTPException(status_code=400, detail="rule_ids is required")
    if len(rule_ids) != len(set(rule_ids)):
        raise HTTPException(status_code=400, detail="duplicate rule_ids")
    if not payload and merge_streams_remove_non_matching is None:
        raise HTTPException(status_code=400, detail="No fields to update")

    scalar_update = UpdateChannelPipelineRuleRequest(**payload) if payload else UpdateChannelPipelineRuleRequest()

    # Lint sort_regex (bd-eio04.7) before any DB work. Bulk-update does not
    # accept conditions/actions, so only sort_regex can carry a pattern.
    _lint_auto_creation_rule_request(None, None, scalar_update.sort_regex)

    # Only mutations that touch rule logic (conditions/actions) need post-update
    # schema validation. Scalars-only bulk edits (enabled, priority, sort fields,
    # …) must not be blocked by pre-existing schema drift in untouched rows
    # (bd-z7xqy). Bulk-update does not accept raw conditions/actions, so today
    # the only logic mutation is merge_streams_remove_non_matching.
    mutated_rule_logic = merge_streams_remove_non_matching is not None

    session = get_session()
    try:
        # Single SELECT ... WHERE id IN (...) instead of N per-id queries
        # (bd-bh1hh: avoid N+1 — at max_length=500 this collapses 500 round
        # trips into 1).
        rules_by_id = {
            r.id: r for r in session.query(ChannelPipelineRule)
            .filter(ChannelPipelineRule.id.in_(rule_ids)).all()
        }
        missing = [rid for rid in rule_ids if rid not in rules_by_id]
        if missing:
            raise HTTPException(
                status_code=404,
                detail=f"Rules not found: {missing}",
            )

        # bd-i75ax: write-time FK validation for normalization_group_ids.
        # Validate the SUBMITTED ids once (they're applied identically to
        # every rule in scope), before any mutation. A bad ID must roll back
        # the entire bulk-update — not leave half the rules updated and the
        # other half rejected. Delta-on-write: stored values on rules in
        # scope are not re-checked.
        _validate_normalization_group_ids(
            scalar_update.normalization_group_ids, session
        )
        if "required_provider_ids" in scalar_update.model_fields_set:
            await _validate_required_provider_ids(
                scalar_update.required_provider_ids
            )

        # Track per-rule diffs so we can emit per-entity journal entries with a
        # shared batch_id after a successful commit (bd-91mcq). Matches the
        # pattern at backend/routers/channels.py:800 (bulk channel renumber).
        updated: list = []
        rule_diffs: list[tuple] = []  # (rule, scalar_diff, merge_streams_before, merge_streams_after)
        for rid in rule_ids:
            rule = rules_by_id[rid]

            scalar_diff: dict = {}
            if payload:
                scalar_diff = _apply_rule_scalar_updates(rule, scalar_update)
                _validate_persisted_active_window(rule)

            merge_before = None
            merge_after = None
            if merge_streams_remove_non_matching is not None:
                actions = rule.get_actions()
                new_actions = _apply_merge_streams_remove_non_matching(
                    actions, merge_streams_remove_non_matching
                )
                if new_actions != actions:
                    merge_before = actions
                    merge_after = new_actions
                rule.actions = json.dumps(new_actions)

            if mutated_rule_logic:
                conditions = rule.get_conditions()
                actions = rule.get_actions()
                validation = validate_rule(conditions, actions)
                if not validation["valid"]:
                    raise HTTPException(status_code=400, detail={
                        "message": f"Invalid rule configuration for rule id={rid}",
                        "errors": validation["errors"],
                    })
            updated.append(rule)
            rule_diffs.append((rule, scalar_diff, merge_before, merge_after))

        session.commit()
        # No per-rule session.refresh() — attached instances already reflect
        # the committed values. ChannelPipelineRule has no server_default or DB
        # triggers on the columns written here; updated_at uses a Python-side
        # onupdate callable which SQLAlchemy applies during flush, so it is
        # populated on the in-memory instance before to_dict() reads it.
        # (bd-bh1hh: drops another N SELECTs per bulk request.)

        # Emit one journal entry per rule that actually changed, all sharing
        # the same batch_id so forensics can group them. Skip rules where no
        # scalar column and no merge-streams action changed (bulk-toggle to
        # the existing value is a no-op).
        batch_id = str(uuid.uuid4())[:8]
        journaled: list = []
        for rule, scalar_diff, merge_before, merge_after in rule_diffs:
            if not scalar_diff and merge_before is None:
                continue

            description_parts = [
                f"{field}: {entry['before']} -> {entry['after']}"
                for field, entry in scalar_diff.items()
            ]
            if merge_before is not None:
                description_parts.append(
                    "merge_streams.remove_non_matching -> "
                    f"{merge_streams_remove_non_matching}"
                )
            description = (
                f"Bulk-updated rule '{rule.name}': " + ", ".join(description_parts)
            )

            before_value = {
                field: entry["before"] for field, entry in scalar_diff.items()
            }
            after_value = {
                field: entry["after"] for field, entry in scalar_diff.items()
            }
            if merge_before is not None:
                before_value["actions"] = merge_before
                after_value["actions"] = merge_after

            journaled.append(journal.log_entry(
                category="auto_creation",
                action_type="bulk_update",
                entity_id=rule.id,
                entity_name=rule.name,
                description=description,
                before_value=before_value,
                after_value=after_value,
                batch_id=batch_id,
            ))

        return journal_residue.respond(
            {"rules": [r.to_dict() for r in updated], "updated_count": len(updated)},
            journaled, context=f"bulk_update rules (batch={batch_id})", log_tag="AUTO-CREATE",
        )
    except HTTPException:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        logger.error("[AUTO-CREATE] Bulk update failed: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        session.close()


@router.delete("/rules/{rule_id}")
async def delete_auto_creation_rule(rule_id: int, _admin=RequireAdminIfEnabled):
    """Delete an auto-creation rule. Admin only."""
    logger.debug("[AUTO-CREATE] DELETE /rules/%s", rule_id)
    try:
        from models import ChannelPipelineRule
        session = get_session()
        try:
            rule = session.query(ChannelPipelineRule).filter(
                ChannelPipelineRule.id == rule_id
            ).first()
            if not rule:
                raise HTTPException(status_code=404, detail="Rule not found")

            rule_name = rule.name
            session.delete(rule)
            session.commit()

            # Log to journal
            journaled = journal.log_entry(
                category="auto_creation",
                action_type="delete",
                entity_id=rule_id,
                entity_name=rule_name,
                description=f"Deleted auto-creation rule '{rule_name}'"
            )

            logger.info("[AUTO-CREATE] Deleted rule id=%s name='%s'", rule_id, rule_name)
            return journal_residue.respond(
                {"status": "deleted", "id": rule_id}, [journaled],
                context=f"delete rule {rule_id}", log_tag="AUTO-CREATE",
            )
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to delete auto-creation rule %s: %s",
            rule_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/rules/reorder")
async def reorder_auto_creation_rules(rule_ids: List[int] = Body(...), _admin=RequireAdminIfEnabled):
    """Reorder auto-creation rules by setting priorities based on array order. Admin only."""
    logger.debug("[AUTO-CREATE] POST /rules/reorder - %d rules", len(rule_ids))
    try:
        from models import ChannelPipelineRule
        session = get_session()
        try:
            for priority, rule_id in enumerate(rule_ids):
                rule = session.query(ChannelPipelineRule).filter(
                    ChannelPipelineRule.id == rule_id
                ).first()
                if rule:
                    rule.priority = priority
            session.commit()
            return {"status": "reordered", "rule_ids": rule_ids}
        finally:
            session.close()
    except Exception as e:
        logger.error("[AUTO-CREATE] Failed to reorder auto-creation rules: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/rules/{rule_id}/toggle")
async def toggle_auto_creation_rule(rule_id: int, _admin=RequireAdminIfEnabled):
    """Toggle the enabled state of an auto-creation rule. Admin only."""
    logger.debug("[AUTO-CREATE] POST /rules/%s/toggle", rule_id)
    try:
        from models import ChannelPipelineRule
        session = get_session()
        try:
            rule = session.query(ChannelPipelineRule).filter(
                ChannelPipelineRule.id == rule_id
            ).first()
            if not rule:
                raise HTTPException(status_code=404, detail="Rule not found")

            rule.enabled = not rule.enabled
            session.commit()
            session.refresh(rule)

            return rule.to_dict()
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to toggle auto-creation rule %s: %s",
            rule_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/rules/{rule_id}/duplicate")
async def duplicate_auto_creation_rule(rule_id: int, _admin=RequireAdminIfEnabled):
    """Duplicate an auto-creation rule. Admin only."""
    logger.debug("[AUTO-CREATE] POST /rules/%s/duplicate", rule_id)
    try:
        from models import ChannelPipelineRule
        session = get_session()
        try:
            rule = session.query(ChannelPipelineRule).filter(
                ChannelPipelineRule.id == rule_id
            ).first()
            if not rule:
                raise HTTPException(status_code=404, detail="Rule not found")

            # Create a copy with a new name
            new_rule = ChannelPipelineRule(
                name=f"{rule.name} (Copy)",
                description=rule.description,
                enabled=False,  # Disabled by default
                priority=rule.priority + 1,
                active_from=rule.active_from,
                active_until=rule.active_until,
                m3u_account_id=rule.m3u_account_id,
                target_group_id=rule.target_group_id,
                conditions=rule.conditions,
                # GH #1055: copy the flat actions, never a legacy nested shape.
                actions=flatten_actions_json(rule.actions),
                run_on_refresh=rule.run_on_refresh,
                stop_on_first_match=rule.stop_on_first_match,
                sort_field=rule.sort_field,
                sort_order=rule.sort_order,
                stream_sort_field=rule.stream_sort_field,
                stream_sort_order=rule.stream_sort_order,
                quality_tie_break_order=rule.quality_tie_break_order,
                quality_m3u_tie_break_enabled=rule.quality_m3u_tie_break_enabled,
                normalization_group_ids=rule.normalization_group_ids,
                required_provider_ids=rule.required_provider_ids,
                skip_struck_streams=rule.skip_struck_streams,
                probe_on_sort=rule.probe_on_sort,
                sort_regex=rule.sort_regex,
                orphan_action=rule.orphan_action,
                match_scope_target_group=rule.match_scope_target_group,
                match_scope_group_id=rule.match_scope_group_id,
                allow_manual_channel_merge=rule.allow_manual_channel_merge,
                fold_match_key=rule.fold_match_key,
                # ti939.1.3: keep the KIND on duplication — dropping the
                # config would silently turn the copy into a standard rule
                # that executes in the pipeline.
                event_sync_config=rule.event_sync_config,
            )
            session.add(new_rule)
            session.commit()
            session.refresh(new_rule)

            # Log to journal (gjb01 audit-trail fix): duplication creates a
            # rule, so it journals a create entry like POST /rules does —
            # previously a duplicated-then-deleted rule left a delete-only
            # pair in the journal.
            journaled = journal.log_entry(
                category="auto_creation",
                action_type="create",
                entity_id=new_rule.id,
                entity_name=new_rule.name,
                description=(
                    f"Created auto-creation rule '{new_rule.name}' "
                    f"(duplicated from '{rule.name}')"
                ),
            )

            logger.info(
                "[AUTO-CREATE] Duplicated rule id=%s into id=%s name='%s'",
                rule_id, new_rule.id, new_rule.name,
            )
            return journal_residue.respond(
                new_rule.to_dict(), [journaled],
                context=f"duplicate rule {rule_id} as {new_rule.id}", log_tag="AUTO-CREATE",
            )
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to duplicate auto-creation rule %s: %s",
            rule_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


# =============================================================================
# Pipeline Execution Endpoints
# =============================================================================


async def _ensure_engine():
    """Get the auto-creation engine, initializing it if necessary."""
    from channel_pipeline_engine import get_channel_pipeline_engine, init_channel_pipeline_engine

    engine = get_channel_pipeline_engine()
    if not engine:
        client = get_client()
        engine = await init_channel_pipeline_engine(client)
    return engine


def _create_pending_execution(
    *,
    mode: str,
    triggered_by: str,
    rule_id: int | None = None,
    rule_name: str | None = None,
    selected_rules: list | None = None,
) -> int:
    """Create a status='running' execution row up front (bd-enfsy 202+poll).

    Returns the new execution id so the caller can return it in the 202
    response and the background task can finalize the same row when work
    completes.
    """
    from models import ChannelPipelineExecution

    session = get_session()
    try:
        execution = ChannelPipelineExecution(
            mode=mode,
            triggered_by=triggered_by,
            started_at=datetime.utcnow(),
            status="running",
            rule_id=rule_id,
            rule_name=rule_name,
        )
        if selected_rules:
            execution.set_selected_rule_outcomes([
                {
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "rule_kind": (
                        "event_sync" if rule.is_event_sync() else "standard"
                    ),
                    "status": "pending",
                }
                for rule in selected_rules
            ])
        session.add(execution)
        session.commit()
        session.refresh(execution)
        return execution.id
    finally:
        session.close()


def _safe_failure_message(error: BaseException) -> str:
    """``"<ExceptionType>: <text>"`` for a failed run's ``error_message``,
    built at write time without raw upstream text (bvv0m).

    The text is the ``upstream_error_detail`` mapping when the exception
    carries a Dispatcharr status, otherwise the exception text through
    ``scrub_upstream_error_text`` (URLs dropped, credentials masked), so local
    failures stay readable. A scrub failure gives a fixed message.
    """
    from dispatcharr_client import scrub_upstream_error_text, upstream_error_detail

    try:
        detail = upstream_error_detail(error) if isinstance(error, Exception) else None
        text = detail or scrub_upstream_error_text(str(error))
    except Exception:  # noqa: BLE001 - never fall back to the raw text
        text = "see the server log for details."
    return f"{type(error).__name__}: {text}"


def _mark_execution_failed(
    execution_id: int, error: BaseException, *, partial_replay: dict | None = None,
) -> None:
    """Mark a pre-created execution as failed and capture the error message."""
    from models import ChannelPipelineExecution

    session = get_session()
    try:
        execution = session.query(ChannelPipelineExecution).filter(
            ChannelPipelineExecution.id == execution_id
        ).first()
        if execution is None:
            logger.warning(
                "[AUTO-CREATE] Cannot mark execution %s failed — row was deleted",
                execution_id,
            )
            return
        # Only finalize if still running (don't clobber a completed/rolled_back
        # row). The guard is the conditional UPDATE (bead hjtln.25 DI25-1): it
        # takes the write lock first, so no finalization can commit between
        # the check and this transaction's commit. 0 rows means the run
        # already reached a terminal status, and there is nothing to mark.
        claimed = session.query(ChannelPipelineExecution).filter(
            ChannelPipelineExecution.id == execution_id,
            ChannelPipelineExecution.status == "running",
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
        execution.error_message = _safe_failure_message(error)
        selected_state = execution.get_selected_rule_outcome_state()
        if selected_state["integrity"] == "valid":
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
                for outcome in selected_state["outcomes"]
            ])
        if partial_replay is not None:
            execution.set_execution_log([{
                "type": "partial_replay_failure",
                **partial_replay,
            }])
            from models import ChannelPipelineSnapshot
            snapshot = session.query(ChannelPipelineSnapshot).filter(
                ChannelPipelineSnapshot.execution_id == execution_id
            ).first()
            if snapshot is not None:
                evidence = snapshot.get_channels_data()
                evidence["partial_replay"] = partial_replay
                snapshot.set_channels_data(evidence)
        session.commit()
    finally:
        session.close()


#: How many times a run's failed-marking is tried, and the backoff before each
#: retry (bead hjtln.25). The write fails mostly on SQLite's "database is
#: locked" while another writer holds the database, which clears quickly.
_MARK_FAILED_ATTEMPTS = 4
_MARK_FAILED_RETRY_DELAYS = (0.25, 0.5, 1.0)


async def _mark_execution_failed_with_retry(
    execution_id: int, error: BaseException, *,
    partial_replay: dict | None = None, attempts_done: int = 0,
) -> bool:
    """``_mark_execution_failed``, retried with a short backoff.

    A run left ``running`` cannot be rolled back (bead hjtln.22) until the
    next restart abandons it, so one failed write is not the end. After
    ``_MARK_FAILED_ATTEMPTS`` the failure is logged at WARNING and False
    returned; this never raises. The first attempt (``attempts_done=0``)
    runs before any await, so a cancellation cannot skip it.
    """
    last_error: Exception | None = None
    for attempt in range(attempts_done, _MARK_FAILED_ATTEMPTS):
        if attempt:
            await asyncio.sleep(_MARK_FAILED_RETRY_DELAYS[attempt - 1])
        try:
            _mark_execution_failed(execution_id, error, partial_replay=partial_replay)
            return True
        except Exception as mark_error:  # noqa: BLE001 - retried, then logged
            last_error = mark_error
    logger.warning(
        "[AUTO-CREATE] Could not mark execution %s failed after %s attempts "
        "(%s); it stays 'running', and cannot be rolled back, until the next "
        "restart abandons it",
        execution_id, _MARK_FAILED_ATTEMPTS, redact_exception(last_error),
    )
    return False


def _mark_execution_failed_now_or_retry(
    execution_id: int, error: BaseException, *, partial_replay: dict | None = None,
) -> None:
    """Mark the run failed now, synchronously; retry in the background if that fails.

    For callers that must not await: a cancelled request handler (an await
    there may be cancelled again) and a task done-callback.
    """
    try:
        _mark_execution_failed(execution_id, error, partial_replay=partial_replay)
        return
    except Exception as mark_error:  # noqa: BLE001 - retried below
        logger.warning(
            "[AUTO-CREATE] Marking execution %s failed raised (%s); retrying",
            execution_id, redact_exception(mark_error),
        )
    task = asyncio.get_running_loop().create_task(
        _mark_execution_failed_with_retry(
            execution_id, error, partial_replay=partial_replay, attempts_done=1,
        ),
        name=f"auto-creation-mark-failed-exec-{execution_id}",
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


def _claim_run_or_409(route: str) -> int:
    """Register a run about to start, or 409 while a revert is in flight.

    The pipeline-wide revert/run mutex (bead hjtln.26). Synchronous: the
    handler calls it before its first await, so no revert can claim between
    the check and the registration. The caller owns the claim until it hands
    it to :func:`_supervise_background_pipeline` (or releases it itself).
    """
    from channel_pipeline_engine import ROLLBACK_BLOCKS_RUN_DETAIL, claim_pipeline_run

    claim = claim_pipeline_run(f"POST {route}")
    if claim is None:
        logger.warning("[AUTO-CREATE] POST %s refused: %s", route, ROLLBACK_BLOCKS_RUN_DETAIL)
        raise HTTPException(status_code=409, detail=ROLLBACK_BLOCKS_RUN_DETAIL)
    return claim


def _release_run_claim(claim: int | None) -> None:
    from channel_pipeline_engine import release_pipeline_run

    release_pipeline_run(claim)


def _supervise_background_pipeline(
    coro, *, execution_id: int, label: str, run_claim: int | None = None,
) -> asyncio.Task:
    """Schedule a coroutine as a supervised background task.

    Wraps the coroutine in a try/except so any failure is captured to the
    pre-created execution row (status='failed' + error_message) — no silent
    fire-and-forget. Holds a strong reference to the task so the GC cannot
    cancel it mid-run.

    ``run_claim`` (bead hjtln.26) passes to the task once it is created: a
    done-callback releases it however the task ends, including a task
    cancelled before its first step, which never enters the runner. When
    scheduling fails, it stays with the caller.
    """
    async def _runner():
        try:
            await coro
            logger.info("[AUTO-CREATE] Background %s execution=%s completed", label, execution_id)
        except asyncio.CancelledError:
            logger.warning("[AUTO-CREATE] Background %s execution=%s cancelled", label, execution_id)
            await _mark_execution_failed_with_retry(
                execution_id, RuntimeError("Background task cancelled"),
            )
            raise
        except Exception as e:  # noqa: BLE001 — supervisor must catch broadly
            logger.error(
                "[AUTO-CREATE] Background %s execution=%s failed: %s",
                label, execution_id, redact_exception(e),
            )
            await _mark_execution_failed_with_retry(execution_id, e)

    runner = _runner()
    try:
        task = asyncio.create_task(
            runner, name=f"auto-creation-{label}-exec-{execution_id}"
        )
    except Exception as error:
        # create_task failed synchronously: neither coroutine can ever be
        # awaited. Close both before durable finalization so GC cannot emit a
        # delayed "was never awaited" warning in an unrelated request/test.
        runner.close()
        if asyncio.iscoroutine(coro):
            coro.close()
        from cloud_storage.upload_security import redact_secrets
        logger.error(
            "[AUTO-CREATE] Background %s execution=%s scheduling failed "
            "(%s: %s)",
            label, execution_id, type(error).__name__, redact_secrets(str(error)),
        )
        safe_error = RuntimeError("Background task scheduling failed")
        _mark_execution_failed(execution_id, safe_error)
        raise safe_error from None
    if run_claim is not None:
        task.add_done_callback(lambda _task: _release_run_claim(run_claim))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


def _refuse_preview_trigger_on_live_run(request, route: str) -> None:
    """Defence in depth for GH #1018: the request model already refuses it.

    ``preview_trigger`` on a live run would change what a live API run does,
    so the handlers re-check instead of trusting that validation ran (a
    ``model_construct`` caller or a future model change skips it). Read with
    ``getattr`` so a plain ``RunPipelineRequest`` (in-process callers, no
    such field) keeps the API trigger.
    """
    preview_trigger = getattr(request, "preview_trigger", None)
    if preview_trigger is not None and not request.dry_run:
        logger.warning(
            "[AUTO-CREATE] POST %s refused: preview_trigger=%s requires dry_run=true",
            route, preview_trigger,
        )
        raise HTTPException(
            status_code=422,
            detail="preview_trigger is only valid with dry_run=true",
        )


@router.post("/run", status_code=202)
async def run_auto_creation_pipeline(
    request: RunPipelinePreviewableRequest,
    _admin=RequireAdminIfEnabled,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Enqueue an auto-creation pipeline run and return immediately (bd-enfsy).

    Pipeline runs on large catalogs can take minutes — running them inside the
    request coroutine pinned an HTTP worker for the duration and forced us to
    exempt this prefix from the 30s request-timeout middleware (bd-zv6pi). We
    now pre-create the execution row, return its id, and run the pipeline in
    a supervised background task. Clients poll
    ``GET /api/auto-creation/executions/{id}`` until ``status`` is terminal
    (``completed`` / ``failed`` / ``rolled_back``).
    """
    if caller_is_mcp and not request.dry_run:
        raise HTTPException(status_code=409, detail="MCP execution requires prepare and commit")
    _refuse_preview_trigger_on_live_run(request, "/run")
    # A plain RunPipelineRequest (in-process callers) carries no
    # preview_trigger and keeps the API trigger unchanged.
    preview_trigger = getattr(request, "preview_trigger", None)
    logger.debug(
        "[AUTO-CREATE] POST /run - dry_run=%s preview_trigger=%s",
        request.dry_run, preview_trigger,
    )
    triggered_by = preview_trigger or "api"
    rule_ids = request.rule_ids
    m3u_account_ids = request.m3u_account_ids
    scoped_to_refresh_rules = False
    # `not rule_ids` is deliberate: [] means EVERY rule to the engine, so an
    # empty list is scoped exactly like an omitted one.
    if preview_trigger == "m3u_refresh" and not rule_ids:
        # dpwds: the refresh only executes its eligible rules, so the preview
        # must too, or it predicts deferrals the refresh would never perform.
        # It also honours the refresh task's own gates and account scope,
        # through the task's own functions so the two cannot drift.
        from database import get_session
        from task_registry import get_registry
        from tasks.channel_pipeline import (
            _run_on_refresh_suppressed,
            select_refresh_eligible_rules,
        )

        task = get_registry().get_task_instance("auto_creation")
        if task is not None and not task.is_enabled:
            raise HTTPException(status_code=409, detail={
                "code": "refresh_suppressed",
                "message": (
                    "The auto-creation task is disabled, so no rule runs after an "
                    "M3U refresh. Enable the task to preview what a refresh would do."
                ),
            })
        suppressed, why = _run_on_refresh_suppressed()
        if suppressed:
            reason = (
                "the ECM_DISABLE_RUN_ON_REFRESH environment variable is set"
                if why == "break_glass_env"
                else "the circuit breaker is tripped (reset it on the Channel Pipeline page)"
            )
            raise HTTPException(status_code=409, detail={
                "code": "refresh_suppressed",
                "message": (
                    f"Rules do not run after an M3U refresh right now: {reason}."
                ),
            })
        if task is not None and not m3u_account_ids:
            m3u_account_ids = list(getattr(task, "m3u_account_ids", None) or []) or None

        session = get_session()
        try:
            rule_ids, _names = select_refresh_eligible_rules(session)
        finally:
            session.close()
        if not rule_ids:
            raise HTTPException(status_code=409, detail={
                "code": "no_refresh_rules",
                "message": (
                    "No enabled rule would run on an M3U refresh (a rule needs "
                    "Run on M3U refresh enabled, or Event Sync auto-run, and "
                    "an active date window), so there is nothing to preview."
                ),
            })
        scoped_to_refresh_rules = True
    # 409 while a revert is in flight (bead hjtln.26); a dry run is a run too.
    claim = _claim_run_or_409("/run")
    handed_off = False
    try:
        engine = await _ensure_engine()
        execution_id = _create_pending_execution(
            mode="dry_run" if request.dry_run else "execute",
            triggered_by=triggered_by,
        )
        _supervise_background_pipeline(
            engine.run_pipeline(
                dry_run=request.dry_run,
                triggered_by=triggered_by,
                m3u_account_ids=m3u_account_ids,
                rule_ids=rule_ids,
                execution_id=execution_id,
            ),
            execution_id=execution_id,
            label="run_pipeline",
            run_claim=claim,
        )
        handed_off = True
        content = {
            "execution_id": execution_id,
            "status": "running",
            "message": "Pipeline started; poll /api/channel-pipeline/executions/{id} for status",
        }
        if scoped_to_refresh_rules:
            content["rule_ids"] = rule_ids
        return JSONResponse(status_code=202, content=content)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to enqueue auto-creation pipeline: %s", redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        if not handed_off:
            _release_run_claim(claim)


@router.post("/run-selected", status_code=202)
async def run_selected_auto_creation_rules(
    request: RunSelectedRulesRequest,
    _admin=RequireAdminIfEnabled,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Run exactly the selected runnable rules after atomic validation."""
    from selected_pipeline_rules import (
        SelectedRuleValidationError,
        load_selected_rule_snapshots,
    )

    if caller_is_mcp and not request.dry_run:
        raise HTTPException(
            status_code=409,
            detail="MCP execution requires prepare and commit",
        )

    _refuse_preview_trigger_on_live_run(request, "/run-selected")

    if not request.rule_ids:
        raise HTTPException(status_code=400, detail={
            "code": "empty_rule_selection",
            "message": "Select at least one rule",
        })
    if len(request.rule_ids) != len(set(request.rule_ids)):
        raise HTTPException(status_code=400, detail={
            "code": "duplicate_rule_ids",
            "message": "rule_ids must be unique",
        })

    try:
        rules = load_selected_rule_snapshots(request.rule_ids)
    except SelectedRuleValidationError as error:
        detail = {"code": error.code, "message": error.message}  # stored-exception-text: SelectedRuleValidationError messages are fixed text (selected_pipeline_rules.py)
        if error.rule_ids:
            detail["rule_ids"] = error.rule_ids
        if error.issues:
            detail["issues"] = error.issues
        raise HTTPException(
            status_code=404 if error.code == "unknown_rule_ids" else 409,
            detail=detail,
        )

    triggered_by = request.preview_trigger or "api"
    # 409 while a revert is in flight (bead hjtln.26).
    claim = _claim_run_or_409("/run-selected")
    handed_off = False
    try:
        engine = await _ensure_engine()
        execution_id = _create_pending_execution(
            mode="dry_run" if request.dry_run else "execute",
            triggered_by=triggered_by,
            selected_rules=rules,
        )
        canonical_rule_ids = [rule.id for rule in rules]
        _supervise_background_pipeline(
            engine.run_pipeline(
                dry_run=request.dry_run,
                triggered_by=triggered_by,
                rule_ids=canonical_rule_ids,
                execution_id=execution_id,
                require_all_rule_ids=True,
            ),
            execution_id=execution_id,
            label="run_selected_rules",
            run_claim=claim,
        )
        handed_off = True
        return JSONResponse(status_code=202, content={
            "execution_id": execution_id,
            "status": "running",
            "rule_ids": canonical_rule_ids,
            "message": "Selected rules started; poll execution status",
        })
    except HTTPException:
        raise
    except Exception as error:
        logger.error(
            "[AUTO-CREATE] Failed to enqueue selected rules: %s", redact_exception(error)
        )
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        if not handed_off:
            _release_run_claim(claim)


def _plan_principal(principal) -> str:
    return str(
        getattr(principal, "id", None)
        or getattr(principal, "username", None)
        or getattr(principal, "role", None)
        or "api"
    )


def _replay_skip_warnings(write_plan, outcome) -> list:
    """Durable, operator-visible record of planned writes the replay skipped.

    A skipped write is cosmetic degradation, not failure (PR #1014 review
    item 3): the channel work completed, but a planned logo was not created
    (``soft_failure``) or an update that only carried that logo was not sent
    (``dependency_skipped``). Without this the execution reads as if every
    planned operation executed.
    """
    warnings = []
    for entry in getattr(outcome, "skipped", []) or []:
        index = entry.get("index")
        write = write_plan.writes[index] if index is not None and index < len(write_plan.writes) else None
        method = entry.get("method")
        if entry.get("reason") == "soft_failure":
            message = (
                f"Planned write {index} ({method}) failed upstream and was skipped; "
                f"the rest of the plan completed. The affected channel has no logo "
                f"from this run."
            )
        else:
            message = (
                f"Planned write {index} ({method}) was not sent: every field it carried "
                f"depended on a skipped write. The channel's existing values were left unchanged."
            )
        warning = {
            "type": "replay_write_skipped",
            "index": index,
            "method": method,
            "reason": entry.get("reason"),
            "message": message,
        }
        if entry.get("error_type"):
            warning["error_type"] = entry["error_type"]
        if write is not None and write.method == "update_channel" and write.args:
            target = write.args[0]
            if isinstance(target, int) and target >= 0:
                warning["channel_id"] = target
        warnings.append(warning)
    return warnings


def _planned_run_warnings(result: dict) -> list:
    """Preserve the warning surface produced during shadow planning."""
    warnings = list(result.get("normalization_warnings", []))
    warnings.extend(result.get("event_sync_warnings", []))
    non_reversible_ids = sorted(result.get("non_reversible_channel_ids", []))
    if non_reversible_ids:
        warnings.append({
            "type": "non_reversible_profile_changes",
            "count": len(non_reversible_ids),
            "channel_ids": non_reversible_ids,
            "message": (
                "This run changed channel-profile membership. Channel-profile "
                "membership has no reversible previous state, so Rollback and "
                "Undo will NOT restore it."
            ),
        })
    from channel_pipeline_engine import non_reversible_radio_warnings

    warnings.extend(non_reversible_radio_warnings(
        result.get("non_reversible_radio_channel_ids", [])
    ))
    ownership_ids = sorted(
        result.get("profile_ownership_unestablished_channel_ids", [])
    )
    if ownership_ids:
        warnings.append({
            "type": "profile_ownership_not_established",
            "count": len(ownership_ids),
            "channel_ids": ownership_ids,
            "message": (
                "Channel profiles were applied, but the pipeline-ownership marker "
                "could not be written, so precedence is not established."
            ),
        })
    return warnings


async def _compute_pipeline_plan_payload(request: RunPipelineRequest) -> dict:
    """Compute the canonical pipeline decision and writes without persisting it."""
    from channel_pipeline_engine import ChannelPipelineEngine
    from services.pipeline_write_plan import PlanningDispatcharrClient
    live_engine = await _ensure_engine()
    planning_client = PlanningDispatcharrClient(live_engine.client)
    engine = ChannelPipelineEngine(planning_client)
    result = await engine.run_pipeline(
        dry_run=False, triggered_by="api", m3u_account_ids=request.m3u_account_ids,
        rule_ids=request.rule_ids, record_execution=False, plan_only=True,
        skip_prerefresh=True,
    )
    scoped_rules = await engine._load_rules(request.rule_ids)
    event_master_groups = {
        config["master_group_id"]
        for rule in scoped_rules
        if rule.is_event_sync()
        for config in [rule.get_event_sync_config() or {}]
        if config.get("master_group_id") is not None
    }
    snapshot = [
        {
            "id": channel.get("id"), "name": channel.get("name"),
            "channel_group_id": channel.get("channel_group_id"),
            "epg_data_id": channel.get("epg_data_id"), "tvg_id": channel.get("tvg_id"),
            "stream_ids": [item.get("id") if isinstance(item, dict) else item for item in channel.get("streams", [])],
            **({"event_sync_master": True} if channel.get("auto_created", False) else {}),
        }
        for channel in (engine._existing_channels or [])
        if not channel.get("auto_created", False)
        or channel.get("channel_group_id") in event_master_groups
    ]
    payload = {
        "request": request.model_dump(exclude={"dry_run"}),
        "result": result,
        "write_plan": planning_client.plan.as_dict(),
        "snapshot": snapshot,
    }
    return payload


def _without_event_window_clock(rows):
    """``rows`` with each event-window verdict's ``now`` removed.

    Bead njvjm: the Create Channel event window (2eqie) records the instant
    it judged each stream against, so a plan prepared at one second and
    re-planned at commit a few seconds later differed in that value alone
    and the commit was refused as drift. ``now`` is observational; the
    verdict's status and times, which decide the writes, are kept.
    """
    if not isinstance(rows, list):
        return rows
    cleaned = []
    for row in rows:
        if isinstance(row, dict):
            row = dict(row)
            if isinstance(row.get("event_window"), dict):
                row["event_window"] = {
                    k: v for k, v in row["event_window"].items() if k != "now"
                }
            if isinstance(row.get("actions_executed"), list):
                row["actions_executed"] = _without_event_window_clock(row["actions_executed"])
        cleaned.append(row)
    return cleaned


def _canonical_pipeline_decision(payload: dict) -> dict:
    """Remove observational timing only; retain every decision-bearing value."""
    result = dict(payload["result"])
    result.pop("duration_seconds", None)
    for key in ("execution_log", "dry_run_results"):
        if key in result:
            result[key] = _without_event_window_clock(result[key])
    return {
        "write_plan": payload["write_plan"], "result": result,
        "snapshot": payload["snapshot"],
    }


async def _materialize_pipeline_plan(request: RunPipelineRequest, principal: str = "api") -> dict:
    """Build and persist the exact post-refresh write plan without side effects."""
    from services.mutation_plan_store import canonical_hash, mutation_plan_store
    payload = await _compute_pipeline_plan_payload(request)
    summary = _pipeline_plan_view(payload["result"])
    from services.pipeline_write_plan import PipelineWritePlan, PlannedWrite
    raw = payload["write_plan"]
    accounting = PipelineWritePlan(
        writes=[PlannedWrite(**item) for item in raw["writes"]],
        channel_preconditions=raw["channel_preconditions"],
        group_preconditions=raw.get("group_preconditions", {}),
        profile_preconditions=raw.get("profile_preconditions", {}),
    ).accounting()
    if max(accounting.values()) >= 500:
        raise HTTPException(status_code=413, detail={
            "message": "planned pipeline reaches the 500-operation hard cap",
            **accounting,
        })
    payload["accounting"] = accounting
    state_hash = canonical_hash(payload["write_plan"])
    plan = mutation_plan_store.create("channel_pipeline", payload, state_hash, principal)
    return {
        "phase": "execute",
        "plan_id": plan.plan_id, "plan_hash": plan.payload_hash,
        "expires_at": plan.expires_at, "preview": summary,
        **accounting,
    }


@router.post("/run/prepare")
async def prepare_auto_creation_pipeline(request: RunPipelineRequest, _admin=RequireAdminIfEnabled):
    """Prepare refresh phase when needed, otherwise materialize exact writes."""
    from services.mutation_plan_store import canonical_hash, mutation_plan_store
    engine = await _ensure_engine()
    rules = await engine._load_rules(request.rule_ids)
    account_ids: set[int] = set()
    cache: dict = {}
    for rule in rules:
        config = rule.get_event_sync_config()
        if config and config.get("refresh_providers_before_run"):
            account_ids.update(
                await engine._resolve_event_sync_refresh_accounts(config, cache)
            )
    if account_ids:
        payload = {
            "request": request.model_dump(exclude={"dry_run"}),
            "account_ids": sorted(account_ids),
        }
        accounting = {
            "write_count": len(payload["account_ids"]),
            "unique_target_count": len(payload["account_ids"]),
        }
        if max(accounting.values()) >= 500:
            raise HTTPException(status_code=413, detail={
                "message": "provider refresh reaches the 500-operation hard cap", **accounting,
            })
        payload["accounting"] = accounting
        plan = mutation_plan_store.create(
            "channel_pipeline_refresh", payload, canonical_hash(payload["account_ids"]),
            _plan_principal(_admin),
        )
        return {
            "phase": "refresh", "plan_id": plan.plan_id,
            "plan_hash": plan.payload_hash, "expires_at": plan.expires_at,
            "preview": {"m3u_account_ids_to_refresh": payload["account_ids"]},
            **accounting,
        }
    return await _materialize_pipeline_plan(request, _plan_principal(_admin))


class _CommitRun:
    """What a ``/run/commit`` has created so far, for its failure handler."""

    def __init__(self) -> None:
        self.execution_id: int | None = None
        self.replay_outcome = None


@router.post("/run/commit", status_code=202)
async def commit_auto_creation_pipeline(request: CommitPipelinePlanRequest, _admin=RequireAdminIfEnabled):
    """Validate drift, consume once, then execute the prepared pipeline scope.

    Exempt from the request timeout (main.py ``_TIMEOUT_EXEMPT_ROUTES``, bead
    hjtln.25). A run that ends any other way than the handled 409/424 paths,
    including a cancelled handler (on this stack, event-loop teardown at
    shutdown; a client disconnect does not cancel it), is marked ``failed``
    here rather than left ``running``, which no rollback could touch until
    the next restart (bead hjtln.22).

    The execute phase is a pipeline run for the revert/run mutex (bead
    hjtln.26): 409 while a revert is in flight, checked before the plan is
    consumed so the same plan can be committed afterwards; and while it
    runs, reverts are refused. The refresh phase writes no channel and does
    not take part. A replay compensation that outlives this handler keeps
    reverts refused on its own (``_COMPENSATION_TASKS``).
    """
    claim = _claim_run_or_409("/run/commit") if request.phase == "execute" else None
    run = _CommitRun()
    try:
        return await _commit_planned_pipeline(request, _admin, run)
    except HTTPException:
        # Every HTTPException raised after the run row exists (409 drift, 424
        # partial replay) has already marked the run failed with its evidence.
        raise
    except BaseException as error:
        if run.execution_id is not None:
            _fail_interrupted_commit(run, error)
        raise
    finally:
        _release_run_claim(claim)


def _fail_interrupted_commit(run: _CommitRun, error: BaseException) -> None:
    """Mark a commit's run failed, after its replay compensation has finished.

    Synchronous on purpose: an await in a cancelled handler can be cancelled
    again. A row the handler already finalized (an error after its commit to
    'completed') is left as it is; ``_mark_execution_failed`` touches only a
    ``running`` row. When the replay's compensation task is still running
    (the request was cancelled twice), the row stays ``running`` until it is
    done, so a rollback (refused while running, bead hjtln.22) cannot overlap
    the compensation's own Dispatcharr writes; a done-callback marks it then.
    """
    execution_id = run.execution_id
    compensation = getattr(run.replay_outcome, "compensation", None)
    cancelled = isinstance(error, asyncio.CancelledError)

    def finalize(task) -> None:
        # Built from the compensation's actual outcome, once it is done
        # (review DI25-5), not guessed while it may still be running.
        partial_replay = None
        if task is None:
            note = ""
        elif task.cancelled():
            note = "; its replay compensation was cancelled before it finished"
        elif task.exception() is not None:
            note = "; its replay compensation failed (see the server log)"
            logger.error(
                "[AUTO-CREATE] Commit execution=%s replay compensation raised: %s",
                execution_id, redact_exception(task.exception()),
            )
        else:
            note = "; its replay compensation ran"
            partial_replay = _partial_replay_evidence(task.result())
        cause = (
            RuntimeError(
                "The /run/commit request was cancelled before the run finished" + note
            )
            if cancelled else error
        )
        _mark_execution_failed_now_or_retry(
            execution_id, cause, partial_replay=partial_replay,
        )

    if compensation is not None and not compensation.done():
        logger.warning(
            "[AUTO-CREATE] Commit execution=%s interrupted while its replay "
            "compensation is still running; it is marked failed when that ends",
            execution_id,
        )
        compensation.add_done_callback(finalize)
        return
    finalize(compensation)


def _partial_replay_evidence(exc) -> dict:
    """The durable record of how far a planned replay got (GH #1009)."""
    return {
        "failed_index": exc.failed_index,
        "failed_write": exc.failed_write,
        "failed_outcome": exc.failed_outcome,
        "completed_targets": exc.completed,
        "not_applied": exc.not_applied,
        "pre_mutation": exc.pre_mutation,
        "compensation_errors": exc.compensation_errors,
    }


_COMPENSATION_STILL_WRITING = (
    "a previous commit's compensation is still writing; retry shortly"
)


def _refuse_while_compensation_runs() -> None:
    """409 while an earlier commit's replay compensation is still running.

    A cancelled commit releases ``_MCP_PLANNED_RUN_LOCK`` while its shielded
    compensation may still be writing Dispatcharr (bead hjtln.25, review
    DI25-2); a new replay must not run alongside it.
    """
    from services.pipeline_write_plan import _COMPENSATION_TASKS

    if any(not task.done() for task in _COMPENSATION_TASKS):
        logger.warning("[AUTO-CREATE] POST /run/commit refused: %s", _COMPENSATION_STILL_WRITING)
        raise HTTPException(status_code=409, detail=_COMPENSATION_STILL_WRITING)


async def _commit_planned_pipeline(request: CommitPipelinePlanRequest, _admin, run: _CommitRun):
    from services.mutation_plan_store import mutation_plan_store
    from services.pipeline_write_plan import (
        PipelineWritePlan, PlannedWrite, PartialReplayError, ReplayOutcome,
        replay_write_plan, validate_read_set,
        journal_entries_for_plan,
    )
    if request.phase == "execute":
        # Checked before the plan is consumed, so the caller can retry the
        # same plan; checked again under the lock below.
        _refuse_while_compensation_runs()
    try:
        operation = "channel_pipeline_refresh" if request.phase == "refresh" else "channel_pipeline"
        plan = mutation_plan_store.consume(
            request.plan_id, operation, request.plan_hash,
            principal=_plan_principal(_admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc  # local-exception-text: mutation_plan_store refusals are four fixed strings
    if request.phase == "refresh":
        accounting = plan.payload.get("accounting", {})
        if max(accounting.get("write_count", 500), accounting.get("unique_target_count", 500)) >= 500:
            raise HTTPException(status_code=413, detail="provider refresh plan exceeds hard cap")
        from tasks.m3u_refresh import M3URefreshTask
        task = M3URefreshTask()
        task.update_config({"account_ids": plan.payload["account_ids"], "skip_inactive": True})
        refresh_result = await task.execute()
        if isinstance(refresh_result, dict) and refresh_result.get("success") is False:
            raise HTTPException(status_code=502, detail="planned provider refresh failed")
        next_request = RunPipelineRequest(dry_run=False, **plan.payload["request"])
        next_plan = await _materialize_pipeline_plan(next_request, plan.principal)
        return {
            "requires_confirmation": True,
            "completed_phase": "refresh",
            **next_plan,
        }
    if request.phase != "execute":
        raise HTTPException(status_code=409, detail="unknown pipeline plan phase")
    raw = plan.payload["write_plan"]
    write_plan = PipelineWritePlan(
        writes=[PlannedWrite(**item) for item in raw["writes"]],
        channel_preconditions=raw["channel_preconditions"],
        group_preconditions=raw.get("group_preconditions", {}),
        profile_preconditions=raw.get("profile_preconditions", {}),
    )
    async with _MCP_PLANNED_RUN_LOCK:
        # Only a lock holder starts a compensation, so once this commit holds
        # the lock none can start before its own replay. The plan is already
        # consumed here, like the drift 409s below.
        _refuse_while_compensation_runs()
        engine = await _ensure_engine()
        from services.mutation_plan_store import canonical_hash
        original_decision_hash = canonical_hash(_canonical_pipeline_decision(plan.payload))
        next_payload = await _compute_pipeline_plan_payload(
            RunPipelineRequest(dry_run=False, **plan.payload["request"])
        )
        next_accounting = PipelineWritePlan(
            writes=[PlannedWrite(**item) for item in next_payload["write_plan"]["writes"]],
            channel_preconditions=next_payload["write_plan"]["channel_preconditions"],
            group_preconditions=next_payload["write_plan"].get("group_preconditions", {}),
            profile_preconditions=next_payload["write_plan"].get("profile_preconditions", {}),
        ).accounting()
        if max(next_accounting.values()) >= 500:
            raise HTTPException(status_code=413, detail={
                "message": "refreshed pipeline reaches the 500-operation hard cap",
                **next_accounting,
            })
        current_decision_hash = canonical_hash(_canonical_pipeline_decision(next_payload))
        if current_decision_hash != original_decision_hash:
            raise HTTPException(
                status_code=409,
                detail="pipeline decision inputs drifted; prepare a new plan",
            )
        try:
            await validate_read_set(engine.client, write_plan)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=f"pipeline state drifted: {exc}") from exc  # local-exception-text: validate_read_set names only ECM ids
        execution_id = run.execution_id = _create_pending_execution(
            mode="execute", triggered_by="api",
        )
        replay_outcome = run.replay_outcome = ReplayOutcome()
        started = time.time()
        # Durable recovery evidence is committed immediately before the first
        # external write while the same planned-run lock is held.  Store both
        # the current rollback snapshot and the exact replay program in the
        # snapshot blob; a partial upstream failure can therefore be audited
        # and compensated even if the process dies before finalization.
        from models import ChannelPipelineSnapshot
        evidence_session = get_session()
        try:
            targeted_channel_ids: set[int] = set()
            for write in write_plan.writes:
                if write.method == "assign_channel_numbers":
                    targeted_channel_ids.update(value for value in write.args[0] if value > 0)
                elif write.method == "update_profile_channel" and write.args[1] > 0:
                    targeted_channel_ids.add(write.args[1])
                elif write.method in {"update_channel", "delete_channel"} and write.args[0] > 0:
                    targeted_channel_ids.add(write.args[0])
            recovery_channels = [
                channel for channel in next_payload["snapshot"]
                if channel.get("id") in targeted_channel_ids
            ]
            snapshot = ChannelPipelineSnapshot(
                execution_id=execution_id,
                channel_count=len(recovery_channels),
            )
            snapshot.set_channels_data({
                "channels": recovery_channels,
                "execution_plan": plan.payload["write_plan"],
                "plan_hash": plan.payload_hash,
            })
            evidence_session.add(snapshot)
            evidence_session.commit()
        finally:
            evidence_session.close()
        # Revalidate after the durable-evidence commit, immediately adjacent to
        # first replay. No internal DB/file work occurs between this and the
        # replay's first upstream call.
        try:
            await validate_read_set(engine.client, write_plan)
        except ValueError as exc:
            _mark_execution_failed_now_or_retry(execution_id, exc)
            raise HTTPException(status_code=409, detail=f"pipeline state drifted: {exc}") from exc  # local-exception-text: validate_read_set names only ECM ids
        try:
            replay_options = {"read_set_validated": True}
            if any(write.event_sync for write in write_plan.writes):
                replay_options["execution_id"] = execution_id
            _, remap = await replay_write_plan(
                engine.client, write_plan, outcome=replay_outcome, **replay_options
            )
        except PartialReplayError as exc:
            _mark_execution_failed_now_or_retry(
                execution_id, exc, partial_replay=_partial_replay_evidence(exc),
            )
            # 424 Failed Dependency, not 502 (GH #1009): the failure is ECM's
            # own, recorded on the execution row, and the body says exactly
            # what was and was not applied. A 502/504 is what proxies emit and
            # would leave the caller unable to tell whether a retry is safe.
            # ``pre_mutation`` is True only when nothing landed AND the first
            # write was provably rejected (e.g. 429) before upstream mutated.
            # ``failed_outcome`` distinguishes that rejection from a failure
            # whose upstream effect is unknown (lost response, 5xx);
            # ``not_applied`` lists only the writes that were never attempted.
            # ``completed_writes`` is forward-call history, not current state.
            raise HTTPException(
                status_code=424,
                detail={
                    "message": "pipeline replay partially failed",
                    "execution_id": execution_id,
                    "failed_index": exc.failed_index,
                    "failed_write": exc.failed_write,
                    "failed_outcome": exc.failed_outcome,
                    "pre_mutation": exc.pre_mutation,
                    "completed_writes": exc.completed,
                    "not_applied": exc.not_applied,
                    "compensation_errors": exc.compensation_errors,
                },
            ) from exc

        def remapped(value):
            if isinstance(value, int) and value < 0:
                return remap.get(value, value)
            if isinstance(value, list):
                return [remapped(item) for item in value]
            if isinstance(value, dict):
                return {key: remapped(item) for key, item in value.items()}
            return value

        from models import ChannelPipelineExecution
        planned_journal = journal_entries_for_plan(
            write_plan, remap, execution_id, outcome=replay_outcome
        )
        # One transaction for the whole plan; ``False`` means none of it was
        # written (bead ftidn). The count rides on the 202 below.
        journal_unwritten = 0
        if planned_journal and not journal_residue.note(
            journal.log_entries(entries=planned_journal),
            kind=journal_residue.MUTATION,
            context=f"pipeline commit execution {execution_id} ({len(planned_journal)} rows)",
            log_tag="AUTO-CREATE",
        ):
            journal_unwritten = len(planned_journal)
        replay_skip_warnings = _replay_skip_warnings(write_plan, replay_outcome)
        result = remapped(plan.payload["result"])
        for summary in result.get("event_sync", []):
            for decision in summary.get("cleanup", {}).get("decisions", []):
                if decision["decision"] == "would_detach":
                    decision["decision"] = "detached"
        review_counts: dict[int, dict] = {}
        from services.event_sync_review_store import enqueue_review_candidates
        for review in result.get("planned_review_candidates", []):
            review_session = get_session()
            try:
                review_counts[review["rule_id"]] = enqueue_review_candidates(
                    review_session, review["rule_id"], review["candidates"]
                )
            finally:
                review_session.close()
        for summary in result.get("event_sync", []):
            counts = review_counts.get(summary.get("rule_id"))
            if counts:
                summary["review_enqueued"] = counts["enqueued"]
                summary["review_refreshed"] = counts["refreshed"]
        session = get_session()
        try:
            execution = session.query(ChannelPipelineExecution).filter(ChannelPipelineExecution.id == execution_id).one()
            from models import ChannelPipelineConflict
            for conflict in result.get("planned_conflicts", []):
                row = ChannelPipelineConflict(
                    execution_id=execution_id,
                    stream_id=conflict["stream_id"],
                    stream_name=conflict["stream_name"],
                    winning_rule_id=conflict["winning_rule_id"],
                    conflict_type=conflict["conflict_type"],
                    resolution="first_rule_wins",
                    description="Multiple channel-pipeline rules matched during planned execution",
                )
                row.set_losing_rule_ids(conflict["losing_rule_ids"])
                session.add(row)
            failed_actions = result.get("failed_actions", [])
            execution.status = (
                "capped" if result.get("capped") else
                "completed_with_errors" if failed_actions else "completed"
            )
            if failed_actions:
                execution.error_message = engine._summarize_failed_actions(failed_actions)
            execution.completed_at = datetime.utcnow()
            execution.duration_seconds = time.time() - started
            execution.streams_evaluated = result.get("streams_evaluated", 0)
            execution.streams_matched = result.get("streams_matched", 0)
            execution.channels_created = result.get("channels_created", 0)
            execution.channels_updated = result.get("channels_updated", 0)
            execution.groups_created = result.get("groups_created", 0)
            execution.streams_merged = result.get("streams_merged", 0)
            execution.channels_touched = result.get("channels_touched", 0)
            execution.streams_skipped = result.get("streams_skipped", 0)
            execution.streams_excluded = result.get("streams_excluded", 0)
            execution.set_created_entities(result.get("created_entities", []))
            execution.set_modified_entities(result.get("modified_entities", []))
            execution_log = list(result.get("execution_log", []))
            execution_log.extend(replay_skip_warnings)
            execution.set_execution_log(execution_log)
            execution.set_warnings(_planned_run_warnings(result) + replay_skip_warnings)
            event_summaries = [
                {key: value for key, value in summary.items() if key != "review_candidates"}
                for summary in result.get("event_sync", [])
            ]
            execution.set_event_sync_summary(event_summaries)
            scoped_rules = await engine._load_rules(plan.payload["request"].get("rule_ids"))
            execution.is_event_sync = bool(event_summaries) and not any(
                not rule.is_event_sync() for rule in scoped_rules
            )
            session.commit()
        finally:
            session.close()
        await engine._update_rule_stats(scoped_rules, result)
    return JSONResponse(status_code=202, content={
        "execution_id": execution_id, "status": "completed",
        "journalRowsUnwritten": journal_unwritten,
    })


@router.post("/rules/{rule_id}/run", status_code=202)
async def run_auto_creation_rule(rule_id: int, dry_run: bool = False, _admin=RequireAdminIfEnabled):
    """Enqueue a single-rule auto-creation run and return immediately (bd-enfsy).

    See ``run_auto_creation_pipeline`` for the 202 + poll contract.
    """
    logger.debug("[AUTO-CREATE] POST /rules/%s/run - dry_run=%s", rule_id, dry_run)
    # 409 while a revert is in flight (bead hjtln.26).
    claim = _claim_run_or_409("/rules/{rule_id}/run")
    handed_off = False
    try:
        engine = await _ensure_engine()
        # Verify the rule exists before enqueuing — otherwise the pre-created
        # execution row violates the rule_id FK constraint and the caller would
        # see a 500 instead of a clean 404. Capture the name so the execution
        # row keeps it for display even if the rule is later deleted (matches
        # the engine's pre-existing behavior).
        from models import ChannelPipelineRule
        session = get_session()
        try:
            rule = session.query(ChannelPipelineRule).filter(
                ChannelPipelineRule.id == rule_id
            ).first()
            if rule is None:
                raise HTTPException(status_code=404, detail="Rule not found")
            rule_name = rule.name
        finally:
            session.close()

        execution_id = _create_pending_execution(
            mode="dry_run" if dry_run else "execute",
            triggered_by="api",
            rule_id=rule_id,
            rule_name=rule_name,
        )
        _supervise_background_pipeline(
            engine.run_rule(
                rule_id=rule_id,
                dry_run=dry_run,
                triggered_by="api",
                execution_id=execution_id,
            ),
            execution_id=execution_id,
            label="run_rule",
            run_claim=claim,
        )
        handed_off = True
        return JSONResponse(
            status_code=202,
            content={
                "execution_id": execution_id,
                "status": "running",
                "rule_id": rule_id,
                "message": "Rule run started; poll /api/channel-pipeline/executions/{id} for status",
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to enqueue auto-creation rule %s: %s",
            rule_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        if not handed_off:
            _release_run_claim(claim)


@router.get("/circuit-breaker")
async def get_run_on_refresh_circuit_breaker():
    """Return the run-on-refresh circuit-breaker state (bd-exo4j / GH #473).

    ``disabled`` True means a previous auto-creation run was abandoned (ECM
    stopped without a clean shutdown while it ran, likely an OOM crash; a
    graceful stop records the run as interrupted instead, GH #1206) and the
    startup crash-sentinel tripped the breaker, so
    auto-creation will NOT auto-fire after M3U refresh until an operator clears
    it via ``POST /reset-circuit-breaker``. Manual "Run Now" is never gated.
    Lets the frontend distinguish auto-disabled from user-disabled.
    """
    from config import get_settings
    settings = get_settings()
    return {
        "disabled": bool(getattr(settings, "auto_creation_run_on_refresh_disabled", False)),
        "reason": "abandoned_run" if getattr(settings, "auto_creation_run_on_refresh_disabled", False) else None,
    }


@router.post("/reset-circuit-breaker")
async def reset_run_on_refresh_circuit_breaker(_admin=RequireAdminIfEnabled):
    """Clear the run-on-refresh circuit breaker (bd-exo4j / GH #473).

    A DELIBERATE operator act — re-enables the post-refresh auto-fire chain
    that the startup crash-sentinel disabled after an abandoned (OOM-killed)
    run. The breaker NEVER auto-resets on its own, so this endpoint is the only
    in-band recovery path. Idempotent: clearing an already-clear breaker is a
    no-op success.
    """
    from config import get_settings, save_settings
    settings = get_settings()
    was_disabled = bool(getattr(settings, "auto_creation_run_on_refresh_disabled", False))
    if was_disabled:
        settings.auto_creation_run_on_refresh_disabled = False
        save_settings(settings)
        logger.warning(
            "[AUTO-CREATE] Run-on-refresh circuit breaker CLEARED by operator — "
            "auto-creation will auto-fire after M3U refresh again."
        )
        try:
            journaled = journal.log_entry(
                category="auto_creation",
                action_type="circuit_breaker_reset",
                entity_name="Auto-Creation",
                description="Operator cleared the run-on-refresh circuit breaker.",
                user_initiated=True,
            )
        except Exception as e:  # pragma: no cover — journal best-effort
            logger.warning(
                "[AUTO-CREATE] Failed to journal breaker reset: %s",
                redact_log_diagnostic(str(e)),
            )
            journaled = None
        return journal_residue.respond(
            {"success": True, "was_disabled": was_disabled, "disabled": False},
            [journaled], context="circuit_breaker_reset", log_tag="AUTO-CREATE",
        )
    return {"success": True, "was_disabled": was_disabled, "disabled": False, "journalRowsUnwritten": 0}


@router.get("/executions")
async def get_auto_creation_executions(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    rule_id: Optional[int] = None,
    status: Optional[str] = None
):
    """Get auto-creation execution history."""
    logger.debug("[AUTO-CREATE] GET /executions - limit=%s offset=%s rule_id=%s status=%s", limit, offset, rule_id, status)
    try:
        from models import ChannelPipelineExecution, ChannelPipelineSnapshot
        session = get_session()
        try:
            query = session.query(ChannelPipelineExecution)

            if rule_id is not None:
                query = query.filter(ChannelPipelineExecution.rule_id == rule_id)
            if status is not None:
                query = query.filter(ChannelPipelineExecution.status == status)

            total = query.count()
            executions = query.order_by(
                ChannelPipelineExecution.started_at.desc(),
                ChannelPipelineExecution.id.desc(),
            ).offset(offset).limit(limit).all()

            # Derive has_snapshot (ADR-010 §D6) — a boolean from the existence
            # of an ChannelPipelineSnapshot row, NOT a denormalized column (which
            # could drift from the FK truth). uc51o.6 (MCP) and uc51o.7 (UI)
            # gate the snapshot-restore affordance on this flag. Resolve it with
            # ONE query over the page's execution ids (an IN over the snapshot
            # FK index) — never one query per execution (no N+1).
            page_ids = [e.id for e in executions]
            snapshotted_ids: set[int] = set()
            if page_ids:
                snapshotted_ids = {
                    row[0]
                    for row in session.query(
                        ChannelPipelineSnapshot.execution_id
                    ).filter(
                        ChannelPipelineSnapshot.execution_id.in_(page_ids)
                    ).all()
                }

            execution_dicts = []
            for e in executions:
                d = e.to_dict(scrub=False)
                d["has_snapshot"] = e.id in snapshotted_ids
                execution_dicts.append(d)
            # Scrub on read (bvv0m): older rows can hold long raw upstream text.
            execution_dicts = await _scrub_execution_payloads(execution_dicts)

            return {
                "executions": execution_dicts,
                "total": total,
                "limit": limit,
                "offset": offset
            }
        finally:
            session.close()
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to get auto-creation executions: %s", redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


_EXECUTION_LOG_CATEGORIES = frozenset({
    "assigned",
    "created",
    "errors",
    "excluded",
    "merged",
    "removed",
    "skipped",
    "updated",
})


def _execution_log_action_category(action: dict) -> Optional[str]:
    """Return the UI filter category for one persisted execution-log action."""
    action_type = action.get("type")
    description = str(action.get("description") or "").casefold()
    if action_type in {"create_channel", "create_group"}:
        return "created"
    if action_type in {"merge_streams", "merge_stream"}:
        if "no existing channel found" in description or "stream skipped" in description:
            return "skipped"
        return "merged"
    if action_type == "skip" or "skipped" in description:
        return "skipped"
    if action_type in {"update_channel", "set_stream_priority"}:
        return "updated"
    if action_type == "remove_from_channel":
        return "removed"
    if action.get("action") == "excluded" or "excluded:" in description:
        return "excluded"
    if action_type in {
        "assign_logo",
        "assign_tvg_id",
        "assign_epg",
        "assign_profile",
        "set_channel_number",
        "set_radio",
    }:
        return "assigned"
    return None


def _execution_log_entry_categories(entry: object) -> set[str]:
    """Return every exposed filter category matched by a stored log entry."""
    if not isinstance(entry, dict):
        return set()
    categories = set()
    actions = entry.get("actions_executed")
    if not isinstance(actions, list):
        return categories
    for action in actions:
        if not isinstance(action, dict):
            continue
        if not action.get("success"):
            categories.add("errors")
        category = _execution_log_action_category(action)
        if category:
            categories.add(category)
    return categories


def _parse_execution_log_categories(value: Optional[str]) -> set[str]:
    """Validate the comma-separated execution-log categories accepted by the UI."""
    if not value:
        return set()
    categories = value.split(",")
    if any(not category or category not in _EXECUTION_LOG_CATEGORIES for category in categories):
        raise HTTPException(status_code=422, detail="Invalid execution-log category")
    if len(categories) != len(set(categories)):
        raise HTTPException(status_code=422, detail="Duplicate execution-log category")
    return set(categories)


@router.get("/executions/{execution_id}")
async def get_auto_creation_execution(
    execution_id: int,
    include_entities: bool = False,
    include_log: bool = False,
    log_search: Optional[str] = Query(None, max_length=200),
    log_categories: Optional[str] = Query(None, max_length=200),
    log_limit: int = Query(500, ge=1, le=500),
    log_offset: int = Query(0, ge=0),
):
    """Get details of a specific execution."""
    logger.debug("[AUTO-CREATE] GET /executions/%s", execution_id)
    try:
        from models import ChannelPipelineConflict, ChannelPipelineExecution
        session = get_session()
        try:
            execution = session.query(ChannelPipelineExecution).filter(
                ChannelPipelineExecution.id == execution_id
            ).first()
            if not execution:
                raise HTTPException(status_code=404, detail="Execution not found")

            result = execution.to_dict(include_entities=include_entities, scrub=False)
            if include_log:
                execution_log = execution.get_execution_log()
                categories = _parse_execution_log_categories(log_categories)
                filter_counts = {category: 0 for category in _EXECUTION_LOG_CATEGORIES}
                categorized_entries = []
                for entry in execution_log:
                    entry_categories = _execution_log_entry_categories(entry)
                    categorized_entries.append((entry, entry_categories))
                    for category in entry_categories:
                        filter_counts[category] += 1

                search_term = log_search.casefold() if log_search else None
                filtered_log = [
                    entry
                    for entry, entry_categories in categorized_entries
                    if (
                        search_term is None
                        or search_term in str(
                            entry.get("stream_name", "")
                            if isinstance(entry, dict)
                            else ""
                        ).casefold()
                    )
                    and (not categories or bool(entry_categories & categories))
                ]
                result["execution_log"] = filtered_log[
                    log_offset:log_offset + log_limit
                ]
                result["execution_log_total"] = len(execution_log)
                result["execution_log_filtered_total"] = len(filtered_log)
                result["execution_log_filter_counts"] = filter_counts
                result["execution_log_limit"] = log_limit
                result["execution_log_offset"] = log_offset

            # Include conflicts
            conflicts = session.query(ChannelPipelineConflict).filter(
                ChannelPipelineConflict.execution_id == execution_id
            ).all()
            result["conflicts"] = [c.to_dict() for c in conflicts]

            # Scrub on read (bvv0m), log page only: older rows hold raw
            # upstream text, and the stored row is not rewritten.
            (result,) = await _scrub_execution_payloads([result])
            return result
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to get auto-creation execution %s: %s",
            execution_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/executions/{execution_id}/snapshot")
async def get_auto_creation_execution_snapshot(execution_id: int):
    """Get the pre-run channel<->stream snapshot for an execution (ADR-010).

    Returns the snapshot payload — the manual (non-Dispatcharr-auto-created)
    channels captured BEFORE this execution mutated anything, with
    ``stream_ids`` (IDs only — never URLs, §D1), plus ``snapshot_time`` and
    ``channel_count``. Read-only — no admin guard (consistent with the
    router's other GETs; the global auth middleware already covers it). The
    WRITE restore endpoint (Phase 3, uc51o.4) WILL be admin-gated.

    Returns 404 when the execution has no snapshot (e.g. a dry-run, a legacy
    run, or a run whose capture failed and logged-and-proceeded — §D2).
    """
    logger.debug("[AUTO-CREATE] GET /executions/%s/snapshot", execution_id)
    try:
        from models import ChannelPipelineSnapshot
        session = get_session()
        try:
            snapshot = session.query(ChannelPipelineSnapshot).filter(
                ChannelPipelineSnapshot.execution_id == execution_id
            ).first()
            if not snapshot:
                raise HTTPException(
                    status_code=404,
                    detail="No snapshot for this execution",
                )
            return snapshot.to_dict()
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to get snapshot for execution %s: %s",
            execution_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


#: Engine result flags of a revert refused before it read or wrote anything.
_REVERT_REFUSAL_FLAGS = (
    "rollback_in_progress",        # bead hjtln.20: same execution
    "other_revert_in_progress",    # bead hjtln.26: another execution's revert
    "run_in_progress",             # bead hjtln.22: that run is still running
    "pipeline_run_in_progress",    # bead hjtln.26: any run in flight
    "compensation_in_progress",    # bead hjtln.26: replay compensation writing
)


def _revert_refused_before_start(result: dict) -> bool:
    return any(result.get(flag) for flag in _REVERT_REFUSAL_FLAGS)


#: Skipped channel ids a restore's journal line names; the rest are counted.
_MAX_JOURNALED_SKIPPED_IDS = 20


def _skipped_deleted_suffix(result: dict) -> str:
    """The journal's note on snapshot channels a restore skipped because
    Dispatcharr reports them as not found (bead hjtln.36), naming the first
    :data:`_MAX_JOURNALED_SKIPPED_IDS` ids and counting the rest; empty when
    there are none."""
    skipped = [item for item in result.get("skipped_channels") or [] if isinstance(item, dict)]
    if not skipped:
        return ""
    shown = ", ".join(str(item.get("id")) for item in skipped[:_MAX_JOURNALED_SKIPPED_IDS])
    hidden = len(skipped) - _MAX_JOURNALED_SKIPPED_IDS
    more = f" and {hidden} more" if hidden > 0 else ""
    return f", skipped {len(skipped)} not found since the run (channels {shown}{more})"


def _left_in_place_label(item: dict) -> str:
    """``"<type> <id>: <why>"`` for one entity a snapshot restore left in
    place: the recognised M3U-link refusal, else the HTTP status."""
    if item.get("refusal") == "m3u_account_linked":
        why = "linked to an M3U account"
    else:
        why = f"HTTP {item.get('statusCode')}"
    return f"{item.get('entityType')} {item.get('entityId')}: {why}"


def _left_in_place_suffix(result: dict) -> str:
    """The journal's note on run-created channels and groups a snapshot
    restore left in place because Dispatcharr refused their delete for good
    (beads ew4p6 and 9bnrd), naming the first
    :data:`_MAX_JOURNALED_SKIPPED_IDS` with the reason and counting the rest;
    empty when there are none."""
    left = [
        item for item in result.get("entities_not_reverted") or []
        if isinstance(item, dict)
    ]
    if not left:
        return ""
    shown = "; ".join(
        _left_in_place_label(item) for item in left[:_MAX_JOURNALED_SKIPPED_IDS]
    )
    hidden = len(left) - _MAX_JOURNALED_SKIPPED_IDS
    more = f"; and {hidden} more" if hidden > 0 else ""
    return (
        f", left {len(left)} created item(s) in place that Dispatcharr "
        f"refused to delete ({shown}{more})"
    )


#: How the journal names each kind of reference a restore dropped.
_DROPPED_REFERENCE_LABELS = {
    "streams": "stream",
    "channel_group_id": "group",
    "epg_data_id": "EPG entry",
}

#: How the journal names what a restore did with each dropped reference.
_DROPPED_REFERENCE_RESULTS = {
    "removed": " removed",
    "kept_current": " kept as current",
    "set_to_none": " set to none",
}


def _dropped_references_suffix(result: dict) -> str:
    """The journal's note on references a snapshot restore left out because
    Dispatcharr no longer has them (bead hjtln.38), naming the first
    :data:`_MAX_JOURNALED_SKIPPED_IDS` and counting the rest; empty when
    there are none."""
    dropped = [item for item in result.get("dropped_references") or [] if isinstance(item, dict)]
    if not dropped:
        return ""
    shown = ", ".join(
        f"channel {item.get('id')} "
        f"{_DROPPED_REFERENCE_LABELS.get(item.get('field'), 'reference')} "
        f"{item.get('referenceId')}"
        f"{_DROPPED_REFERENCE_RESULTS.get(item.get('result'), '')}"
        for item in dropped[:_MAX_JOURNALED_SKIPPED_IDS]
    )
    hidden = len(dropped) - _MAX_JOURNALED_SKIPPED_IDS
    more = f" and {hidden} more" if hidden > 0 else ""
    return (
        f", dropped {len(dropped)} reference(s) no longer in Dispatcharr "
        f"({shown}{more})"
    )


@router.post("/executions/{execution_id}/rollback")
async def rollback_auto_creation_execution(
    execution_id: int,
    confirm: bool = Query(
        False,
        description=(
            "Acknowledgement of the optimistic-overwrite warning (ADR-010 §D5), "
            "REQUIRED only when the execution has a pre-run snapshot. When a "
            "snapshot exists, rollback performs a FULL restore that overwrites "
            "the current stream assignments of every snapshot channel with the "
            "pre-run state — any changes made after the run will be LOST. "
            "Executions with NO snapshot ignore this flag and keep the legacy "
            "delete-created-only behaviour (no confirm needed)."
        ),
    ),
    _admin=RequireAdminIfEnabled,
):
    """Rollback an auto-creation execution. Admin only.

    UNIFIED REVERT (ADR-010 §D8, uc51o.5). The behaviour is chosen from whether
    the execution has a pre-run snapshot:

    * **Snapshot present** — performs the FULL whole-run restore (delegates to
      the same path as ``/restore-snapshot``): re-adds streams the run removed,
      removes streams it added, restores drifted metadata. Because this is an
      OPTIMISTIC OVERWRITE that can clobber edits made after the run, it
      REQUIRES ``confirm=true``; without it the call is refused with HTTP 409
      and a message explaining the overwrite. The response carries
      ``removed_channels`` / ``restored_channels`` / ``failed_channels``.
    * **No snapshot** — the legacy delete-created-only rollback, BYTE-COMPATIBLE
      with the pre-uc51o.5 behaviour (no ``confirm`` required). The response
      carries ``entities_removed`` / ``entities_restored``.

    Status codes:
      * 409 — the execution has a snapshot and ``confirm`` was not set, a
        rollback or snapshot restore of this execution is already in
        progress (bead hjtln.20), the run is still running (bead
        hjtln.22), or another execution's revert, any pipeline run or a
        replay compensation is in flight (bead hjtln.26). In all but the
        first case nothing was changed or journaled.
      * 400 — other guard failures (already rolled back, dry-run, nothing to
        undo).
      * 200 — rollback performed (legacy or restore shape; on the restore path
        ``success`` is False with ``failed_channels`` when any channel failed;
        on the journal-driven paths ``success`` is False with
        ``retryable: true`` when a write failed, and the run stays open for a
        retry; bead hjtln.17).
    """
    logger.debug(
        "[AUTO-CREATE] POST /executions/%s/rollback (confirm=%s)",
        execution_id, confirm,
    )
    try:
        from channel_pipeline_engine import get_channel_pipeline_engine, init_channel_pipeline_engine

        # Get or initialize engine
        engine = get_channel_pipeline_engine()
        if not engine:
            client = get_client()
            engine = await init_channel_pipeline_engine(client)

        result = await engine.rollback_execution(
            execution_id, rolled_back_by="api", confirm=confirm,
        )

        if not result["success"]:
            # Another rollback or restore of this execution is in flight
            # (bead hjtln.20), the run itself is still running (bead
            # hjtln.22), or another execution's revert, any pipeline run or
            # a replay compensation is in flight (bead hjtln.26): nothing was
            # read or written; 409, no journal.
            if _revert_refused_before_start(result):
                raise HTTPException(status_code=409, detail=result.get("error"))
            # Snapshot present + no confirm → 409 (acknowledge the overwrite,
            # uc51o.5). The restore path still returns success=False WITH
            # restore counts on a partial failure; that is handled below as a
            # 200 success-with-warnings, so only guard failures land here.
            if result.get("requires_confirm"):
                raise HTTPException(status_code=409, detail=result.get("error"))
            # A restore that was ATTEMPTED returns counts even when success is
            # False (partial failure), and so does a journal-driven rollback
            # left ``retryable`` (bead hjtln.17) — let those fall through to
            # 200 so the caller sees what was not reverted. Only pre-attempt
            # guard failures become 400.
            if "restored_channels" not in result and not result.get("retryable"):
                raise HTTPException(
                    status_code=400, detail=result.get("error", "Rollback failed"),
                )

        # Journal — the description adapts to whichever revert path ran. The
        # snapshot-restore path returns removed_channels/restored_channels; the
        # legacy path returns entities_removed/entities_restored.
        rule_name = result.get("rule_name", f"Execution {execution_id}")
        session = get_session()
        try:
            if "restored_channels" in result:
                # Full snapshot-restore path.
                removed = result.get("removed_channels", 0)
                restored = result.get("restored_channels", 0)
                failed = len(result.get("failed_channels", []))
                description = (
                    f"Rolled back '{rule_name}' via snapshot restore: "
                    f"removed {removed} created channel(s), "
                    f"restored {restored} channel(s)"
                    + _skipped_deleted_suffix(result)
                    + _dropped_references_suffix(result)
                    + _left_in_place_suffix(result)
                    + (f", {failed} failed" if failed else "")
                )
            else:
                # Legacy delete-created-only path.
                removed = result.get("entities_removed", 0)
                restored = result.get("entities_restored", 0)
                skipped_numbers = len(result.get("skipped_number_restores") or [])
                skipped_fields = len(result.get("skipped_field_restores") or [])
                overwritten_fields = len(result.get("overwritten_field_changes") or [])
                replaced_lists = len(result.get("stream_list_changes") or [])
                shared_numbers = len({
                    item.get("channelId") for item in result.get("number_collisions") or []
                })
                not_reverted = result.get("streams_not_restored") or []
                streams_not_removed = sum(
                    1 for item in not_reverted
                    if item.get("reason") in ("remove_failed", "remove_rejected")
                )
                streams_not_restored = len(not_reverted) - streams_not_removed
                entities_not_reverted = len(result.get("entities_not_reverted") or [])
                # Bead hjtln.17: a rollback with failed writes is not marked
                # rolled back, and the journal says it needs a retry.
                verb = "Rolled back" if result.get("success") else "Partially rolled back"
                description = (
                    f"{verb} '{rule_name}': removed {removed} channel(s), "
                    f"restored {restored} entit{'y' if restored == 1 else 'ies'}"
                    # Bead wbqlf: a number left as found. The engine sends
                    # none since beads 96wbv and rmjpm.
                    + (f", left {skipped_numbers} channel number(s) as found"
                       if skipped_numbers else "")
                    # Bead hjtln.30: a field restored over a later change,
                    # and a field that could not be restored.
                    + (f", overwrote {overwritten_fields} later field change(s)"
                       if overwritten_fields else "")
                    + (f", could not restore {skipped_fields} field(s)"
                       if skipped_fields else "")
                    # Review M1 (round 1): recorded stream lists written
                    # back over a list that had changed.
                    + (f", replaced {replaced_lists} channel stream list(s) that had changed"
                       if replaced_lists else "")
                    # Bead 96wbv: a restored number another channel uses.
                    + (f", restored {shared_numbers} channel number(s) another channel also uses"
                       if shared_numbers else "")
                    # Bead hjtln.9: a removed stream that could not be put back.
                    + (f", could not put back {streams_not_restored} removed stream(s)"
                       if streams_not_restored else "")
                    + (f", could not take off {streams_not_removed} added stream(s)"
                       if streams_not_removed else "")
                    + (f", could not revert {entities_not_reverted} channel(s) or group(s)"
                       if entities_not_reverted else "")
                    + ("; retry the rollback" if not result.get("success") else "")
                )
            journaled = journal.log_entry(
                category="auto_creation",
                action_type="rollback",
                entity_id=execution_id,
                entity_name=rule_name,
                description=description,
            )
        finally:
            session.close()

        return journal_residue.respond(
            result, [journaled],
            context=f"rollback execution {execution_id}", log_tag="AUTO-CREATE",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to rollback auto-creation execution %s: %s",
            execution_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/executions/{execution_id}/rollback-preview")
async def preview_auto_creation_rollback(
    execution_id: int,
    _admin=RequireAdminIfEnabled,
):
    """What a rollback of this execution would do to channel fields, without
    doing it (beads hjtln.30 and 96wbv). Admin only. Read-only: writes
    nothing to Dispatcharr or ECM and journals nothing.

    A no-snapshot run, whether or not it merged streams (bead rmjpm), puts
    the channel number, logo, tvg_id, EPG and stream-profile values it wrote
    back to their pre-run values, even over a change made after the run. The response lists, for
    the confirmation:

    * ``overwritten_field_changes`` — fields whose current value
      (``replacedValue``) the rollback would replace with the pre-run value
      (``restoredValue``); a channel number is ``field: "channel_number"``;
    * ``skipped_field_restores`` — fields it cannot restore, with ``reason``;
    * ``stream_list_changes`` — for a run that merged nothing, each channel
      whose recorded stream list the rollback writes back over a list that
      has changed: ``removedStreams`` (taken off), ``restoredStreams`` (put
      back), ``orderOnly`` (only the order changes) or ``unread``;
    * ``number_collisions`` — restored channel numbers another channel would
      then also use (``number``, ``otherChannelId``, ``otherChannelName``).
      Dispatcharr allows duplicate numbers, so they are restored anyway.
      ``number_collisions_checked`` is False when the channel list could
      not be read.

    ``field_restores_checked`` is False (lists empty) for any other run. The
    rollback result lists all three again, since the state can change before
    the rollback runs.

    Status codes: 200 — preview; 404 — unknown execution.
    """
    try:
        from channel_pipeline_engine import get_channel_pipeline_engine, init_channel_pipeline_engine

        engine = get_channel_pipeline_engine()
        if not engine:
            client = get_client()
            engine = await init_channel_pipeline_engine(client)

        result = await engine.preview_rollback(execution_id)
        if not result.get("success"):
            raise HTTPException(status_code=404, detail=result.get("error", "Execution not found"))
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to preview rollback of execution %s: %s",
            execution_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/executions/{execution_id}/restore-snapshot")
async def restore_auto_creation_snapshot(
    execution_id: int,
    confirm: bool = Query(
        False,
        description=(
            "Required acknowledgement of the optimistic-overwrite warning "
            "(ADR-010 §D5). Must be true. Reverting OVERWRITES the current "
            "stream assignments of every snapshot channel with the state "
            "captured before this run — ANY changes made after the run "
            "(manual edits, Dispatcharr drift) WILL BE LOST. This cannot be "
            "undone."
        ),
    ),
    _admin=RequireAdminIfEnabled,
):
    """Whole-run revert from the pre-run snapshot (ADR-010 §D8). Admin only.

    SAFETY-CRITICAL DESTRUCTIVE WRITE. This overwrites live Dispatcharr channels
    with the snapshot's pre-run stream-set + metadata (OPTIMISTIC OVERWRITE,
    §D5) — it intentionally clobbers any changes made since the snapshot was
    captured. The caller MUST have surfaced the §D5 pre-revert warning; the
    ``confirm=true`` parameter is the API-level acknowledgement so a raw call
    cannot skip it.

    Returns a structured result — ``removed_channels`` / ``restored_channels``
    counts plus per-item ``skipped_channels``, ``dropped_references`` and
    ``failed_channels`` lists. Partial failures are SURFACED (a failed write): the
    operation does NOT abort on the first failure and does NOT report blanket
    success if any item failed. A snapshot channel Dispatcharr reports as not
    found (a 404 on its own resource, deleted since the run, with the
    connection confirmed by a channel-list read) is listed in
    ``skipped_channels`` with reason ``channel_deleted``; it is not a failure
    and does not hold the run open (bead hjtln.36). A stream, channel group
    or EPG entry a read confirms Dispatcharr no longer has is listed in
    ``dropped_references`` with its ``result``: a stream is ``removed`` from
    the list, the group is ``kept_current`` (left out of the write), the EPG
    entry is ``set_to_none`` (bead hjtln.38). A channel or group the run
    created whose delete Dispatcharr refused for good (a permanent 4xx, as
    the no-snapshot rollback classifies it) is left in place and listed in
    ``entities_not_reverted`` with its ``statusCode``, plus ``refusal``
    ``m3u_account_linked`` for a group an M3U account links; it is not a
    failure and does not hold the run open (beads ew4p6 and 9bnrd).

    Status codes:
      * 400 — ``confirm`` not set (warning unacknowledged), or the execution is
        a dry-run / already reverted.
      * 404 — no snapshot for this execution (use ``/rollback`` instead).
      * 409 — a rollback or snapshot restore of this execution is already in
        progress (bead hjtln.20), the run is still running (bead
        hjtln.22), or another execution's revert, any pipeline run or a
        replay compensation is in flight (bead hjtln.26); nothing was
        changed, nothing journaled.
      * 200 — restore attempted. ``success`` is False (with the failures
        listed) when any channel failed; True when all succeeded.
    """
    logger.debug(
        "[AUTO-CREATE] POST /executions/%s/restore-snapshot (confirm=%s)",
        execution_id, confirm,
    )

    if not confirm:
        # The §D5 warning is mandatory and the ONLY mitigation for the
        # overwrite risk in v1 — refuse to act without explicit acknowledgement.
        raise HTTPException(
            status_code=400,
            detail=(
                "Restore requires confirm=true. Reverting overwrites the "
                "current stream assignments of every snapshot channel with the "
                "pre-run state; any changes made after the run will be lost. "
                "This cannot be undone."
            ),
        )

    try:
        from channel_pipeline_engine import get_channel_pipeline_engine, init_channel_pipeline_engine

        engine = get_channel_pipeline_engine()
        if not engine:
            client = get_client()
            engine = await init_channel_pipeline_engine(client)

        result = await engine.restore_snapshot(execution_id, restored_by="api")

        # Refused before it started (beads hjtln.20, hjtln.22, hjtln.26):
        # nothing was read or written; 409, no journal.
        if _revert_refused_before_start(result):
            raise HTTPException(status_code=409, detail=result.get("error"))

        # No snapshot → 404 with guidance to use /rollback (ADR-010 §D8 step 1).
        if result.get("no_snapshot"):
            raise HTTPException(status_code=404, detail=result.get("error"))

        # Guard failures (dry-run, already reverted, not found) → 400.
        # A restore that was ATTEMPTED returns success/failure with counts;
        # only the pre-attempt guards carry no count keys.
        if not result.get("success") and "restored_channels" not in result:
            error = result.get("error", "Restore failed")
            status = 404 if "not found" in error.lower() else 400
            raise HTTPException(status_code=status, detail=error)

        # Journal the restore (mirrors the rollback endpoint's journaling).
        rule_name = result.get("rule_name", f"Execution {execution_id}")
        removed = result.get("removed_channels", 0)
        restored = result.get("restored_channels", 0)
        failed = len(result.get("failed_channels", []))
        session = get_session()
        try:
            journaled = journal.log_entry(
                category="auto_creation",
                action_type="restore_snapshot",
                entity_id=execution_id,
                entity_name=rule_name,
                description=(
                    f"Restored snapshot for '{rule_name}': "
                    f"removed {removed} created channel(s), "
                    f"restored {restored} channel(s)"
                    + _skipped_deleted_suffix(result)
                    + _dropped_references_suffix(result)
                    + _left_in_place_suffix(result)
                    + (f", {failed} failed" if failed else "")
                ),
            )
        finally:
            session.close()

        return journal_residue.respond(
            result, [journaled],
            context=f"restore_snapshot execution {execution_id}", log_tag="AUTO-CREATE",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to restore snapshot for execution %s: %s",
            execution_id, redact_exception(e),
        )
        raise HTTPException(status_code=500, detail="Internal server error")


# =============================================================================
# YAML Import/Export Endpoints
# =============================================================================


@router.get("/export/yaml")
async def export_auto_creation_rules_yaml():
    """Export all auto-creation rules as YAML.

    Includes portable name fields (group_name, target_group_name, m3u_account_name)
    alongside numeric IDs so rules can be shared between ECM instances.
    """
    logger.debug("[AUTO-CREATE-YAML] GET /export/yaml")
    try:
        import yaml
        from models import ChannelPipelineRule
        session = get_session()
        try:
            rules = session.query(ChannelPipelineRule).order_by(
                ChannelPipelineRule.priority
            ).all()

            # Build id→name lookup maps for portable export
            client = get_client()
            group_id_to_name = {}
            m3u_id_to_name = {}
            try:
                start = time.time()
                groups = await client.get_channel_groups()
                elapsed_ms = (time.time() - start) * 1000
                logger.debug("[AUTO-CREATE-YAML] Fetched channel groups in %.1fms", elapsed_ms)
                group_id_to_name = {g["id"]: g["name"] for g in groups}
            except Exception as e:
                logger.warning(
                    "[AUTO-CREATE-YAML] Could not fetch channel groups for YAML export: %s",
                    redact_log_diagnostic(str(e)),
                )
            try:
                start = time.time()
                m3u_accounts = await client.get_m3u_accounts()
                elapsed_ms = (time.time() - start) * 1000
                logger.debug("[AUTO-CREATE-YAML] Fetched M3U accounts in %.1fms", elapsed_ms)
                m3u_id_to_name = {a["id"]: a["name"] for a in m3u_accounts}
            except Exception as e:
                logger.warning(
                    "[AUTO-CREATE-YAML] Could not fetch M3U accounts for YAML export: %s",
                    redact_log_diagnostic(str(e)),
                )

            export_data = {
                "version": 1,
                "exported_at": datetime.utcnow().isoformat() + "Z",
                "rules": []
            }

            for rule in rules:
                required_provider_ids = rule.get_required_provider_ids()
                required_provider_names = [
                    m3u_id_to_name.get(provider_id)
                    for provider_id in required_provider_ids
                ]
                if not all(
                    isinstance(name, str) and name.strip()
                    for name in required_provider_names
                ):
                    required_provider_names = []
                _qto = getattr(rule, "quality_tie_break_order", None)
                if isinstance(_qto, str) and _qto.strip():
                    yaml_quality_tie = _qto.strip().lower()
                    if yaml_quality_tie not in ("asc", "desc"):
                        yaml_quality_tie = "desc"
                else:
                    yaml_quality_tie = "desc"

                _qmte = getattr(rule, "quality_m3u_tie_break_enabled", True)
                yaml_quality_m3u_enabled = (
                    _qmte if isinstance(_qmte, bool) else True
                )

                rule_dict = {
                    "name": rule.name,
                    "description": rule.description,
                    "enabled": rule.enabled,
                    "priority": rule.priority,
                    "active_from": (
                        rule.active_from.isoformat()
                        if isinstance(rule.active_from, date) else None
                    ),
                    "active_until": (
                        rule.active_until.isoformat()
                        if isinstance(rule.active_until, date) else None
                    ),
                    "m3u_account_id": rule.m3u_account_id,
                    "m3u_account_name": m3u_id_to_name.get(rule.m3u_account_id),
                    "target_group_id": rule.target_group_id,
                    "target_group_name": group_id_to_name.get(rule.target_group_id),
                    "conditions": rule.get_conditions(),
                    "actions": rule.get_actions(),
                    "run_on_refresh": rule.run_on_refresh,
                    "stop_on_first_match": rule.stop_on_first_match,
                    "sort_field": rule.sort_field,
                    "sort_order": rule.sort_order or "asc",
                    "sort_regex": rule.sort_regex,
                    "stream_sort_field": rule.stream_sort_field,
                    "stream_sort_order": rule.stream_sort_order or "asc",
                    "quality_tie_break_order": yaml_quality_tie,
                    "quality_m3u_tie_break_enabled": yaml_quality_m3u_enabled,
                    "normalization_group_ids": rule.get_normalization_group_ids(),
                    "required_provider_ids": (
                        rule.required_provider_ids
                        if isinstance(rule.get_required_provider_ids_error(), str)
                        else required_provider_ids
                    ),
                    "required_provider_names": required_provider_names,
                    "skip_struck_streams": rule.skip_struck_streams or False,
                    "probe_on_sort": rule.probe_on_sort or False,
                    "orphan_action": rule.orphan_action or "delete",
                    "match_scope_target_group": rule.match_scope_target_group or False,
                    "match_scope_group_id": rule.match_scope_group_id,
                    "allow_manual_channel_merge": rule.allow_manual_channel_merge or False,
                    "fold_match_key": rule.fold_match_key or False,
                    # ti939.1.3 (PR #612 review): export the event_sync KIND —
                    # omitting it would make an export→import round-trip
                    # resurrect the rule as a standard rule whose dormant
                    # conditions/actions execute.
                    "event_sync_config": rule.get_event_sync_config(),
                }

                # Add group_name to actions that have group_id
                for action in rule_dict["actions"]:
                    gid = action.get("group_id")
                    if gid is not None and gid in group_id_to_name:
                        action["group_name"] = group_id_to_name[gid]

                export_data["rules"].append(rule_dict)

            # safe_dump: the import reads with the bounded safe loader, which
            # refuses any !!python tag the full dumper could write (…-zmcuc).
            yaml_content = yaml.safe_dump(export_data, default_flow_style=False, sort_keys=False)

            return PlainTextResponse(
                content=yaml_content,
                media_type="text/yaml",
                headers={
                    "Content-Disposition": "attachment; filename=auto-creation-rules.yaml"
                }
            )
        finally:
            session.close()
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to export auto-creation rules: %s", redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/import/yaml")
async def import_auto_creation_rules_yaml(request: ImportYAMLRequest, _admin=RequireAdminIfEnabled):
    """Import auto-creation rules from YAML.

    Supports portable name fields. Complete exported required-provider names
    resolve to local IDs so cross-installation imports ignore stale source IDs;
    exports without a complete name map retain IDs for same-install recovery.
    """
    logger.debug("[AUTO-CREATE-YAML] POST /import/yaml - overwrite=%s", request.overwrite)
    try:
        import yaml
        from models import ChannelPipelineRule
        from channel_pipeline_schema import validate_rule

        # Parse YAML
        try:
            # Off the event loop (bead yx2pn): the bounded parser is pure Python.
            data = await asyncio.to_thread(
                safe_load_bounded, request.yaml_content, max_nodes=IMPORT_MAX_NODES
            )
        except YamlSafetyError as e:
            logger.warning(
                "[AUTO-CREATE-YAML] Import refused: %s", redact_log_diagnostic(str(e))
            )
            raise HTTPException(
                status_code=400, detail=limit_message("Rule import", "import", e)
            )
        except yaml.YAMLError as e:
            # The operator's own parse error: the problem and its position are
            # actionable. The quoted snippet is left out: PyYAML cuts it with
            # " ... ", which splits a URL so the URL rules no longer match and
            # an Xtream Codes user or password survives the scrub
            # (enhancedchannelmanager-f88y3.2 review S1).
            raise HTTPException(status_code=400, detail=_yaml_error_detail(e))

        # Accept both {"rules": [...]} and a bare list of rules
        if isinstance(data, list):
            data = {"rules": data}

        if not isinstance(data, dict) or "rules" not in data:
            raise HTTPException(status_code=400, detail="YAML must contain a 'rules' array or be a list of rules")
        if not isinstance(data["rules"], list) or not all(
            isinstance(rule, dict) for rule in data["rules"]
        ):
            raise HTTPException(status_code=400, detail="'rules' must be a list of rule mappings")
        logger.debug("[AUTO-CREATE-YAML] Parsed YAML with %s rules", len(data["rules"]))

        # Build name→id lookup maps for portable import
        client = get_client()
        group_name_to_id = {}
        m3u_name_to_id = {}
        m3u_ids = set()
        m3u_lookup_available = False
        try:
            start = time.time()
            groups = await client.get_channel_groups()
            elapsed_ms = (time.time() - start) * 1000
            logger.debug("[AUTO-CREATE-YAML] Fetched channel groups in %.1fms", elapsed_ms)
            group_name_to_id = {g["name"].lower(): g["id"] for g in groups}
        except Exception as e:
            logger.warning(
                "[AUTO-CREATE-YAML] Could not fetch channel groups for YAML import: %s",
                redact_log_diagnostic(str(e)),
            )
        try:
            start = time.time()
            m3u_accounts = await client.get_m3u_accounts()
            elapsed_ms = (time.time() - start) * 1000
            logger.debug("[AUTO-CREATE-YAML] Fetched M3U accounts in %.1fms", elapsed_ms)
            m3u_name_to_id = {a["name"].lower(): a["id"] for a in m3u_accounts}
            m3u_ids = {a["id"] for a in m3u_accounts}
            m3u_lookup_available = True
        except Exception as e:
            logger.warning(
                "[AUTO-CREATE-YAML] Could not fetch M3U accounts for YAML import: %s",
                redact_log_diagnostic(str(e)),
            )

        session = get_session()
        try:
            imported = []
            errors = []
            warnings = []

            for i, rule_data in enumerate(data["rules"]):
                rule_name = rule_data.get('name', f'Rule {i}')
                logger.debug("[AUTO-CREATE-YAML] Processing rule %s: '%s'", i, rule_name)
                for j, action in enumerate(rule_data.get("actions", [])):
                    logger.debug("[AUTO-CREATE-YAML]   Action %s from YAML: type=%s, params={%s}", j, action.get('type'), ', '.join('%s=%s' % (k, v) for k, v in action.items() if k != 'type'))
                for j, cond in enumerate(rule_data.get("conditions", [])):
                    logger.debug("[AUTO-CREATE-YAML]   Condition %s from YAML: type=%s, value=%s, connector=%s", j, cond.get('type'), cond.get('value'), cond.get('connector'))
                # GH #1055: store actions flat. A nested ``params`` wrapper is
                # flattened before group_name resolution and validation; a key
                # given both ways with different values rejects the rule.
                if "actions" in rule_data:
                    flat_actions, action_conflicts = normalize_actions(rule_data["actions"])
                    if action_conflicts:
                        errors.append({
                            "rule_index": i,
                            "rule_name": rule_name,
                            "errors": action_conflicts,
                        })
                        continue
                    rule_data["actions"] = flat_actions
                # Resolve portable name fields to local IDs
                # target_group_name → target_group_id
                if not rule_data.get("target_group_id") and rule_data.get("target_group_name"):
                    name = rule_data["target_group_name"]
                    resolved_id = group_name_to_id.get(name.lower())
                    if resolved_id:
                        rule_data["target_group_id"] = resolved_id
                    else:
                        warnings.append(f"Rule '{rule_data.get('name', f'Rule {i}')}': target_group_name '{name}' not found locally")

                # m3u_account_name → m3u_account_id
                if not rule_data.get("m3u_account_id") and rule_data.get("m3u_account_name"):
                    name = rule_data["m3u_account_name"]
                    resolved_id = m3u_name_to_id.get(name.lower())
                    if resolved_id:
                        rule_data["m3u_account_id"] = resolved_id
                    else:
                        warnings.append(f"Rule '{rule_data.get('name', f'Rule {i}')}': m3u_account_name '{name}' not found locally")

                # Resolve group_name → group_id in actions
                for action in rule_data.get("actions", []):
                    if not action.get("group_id") and action.get("group_name"):
                        name = action["group_name"]
                        resolved_id = group_name_to_id.get(name.lower())
                        if resolved_id:
                            action["group_id"] = resolved_id
                        else:
                            warnings.append(f"Rule '{rule_data.get('name', f'Rule {i}')}': action group_name '{name}' not found locally")
                    # Strip transient name fields from stored data
                    action.pop("group_name", None)

                required_ids_present = "required_provider_ids" in rule_data
                required_names_present = "required_provider_names" in rule_data
                required_ids = rule_data.get("required_provider_ids")
                required_names = rule_data.get("required_provider_names")
                if required_names_present and required_names not in (None, []):
                    if not isinstance(required_names, list):
                        errors.append({
                            "rule_index": i,
                            "rule_name": rule_name,
                            "errors": ["required_provider_names must be a list"],
                        })
                        continue
                    required_ids = []
                    unresolved_names = []
                    for name in required_names:
                        resolved_id = m3u_name_to_id.get(str(name).lower())
                        if resolved_id is None:
                            unresolved_names.append(name)
                        else:
                            required_ids.append(resolved_id)
                    if unresolved_names:
                        errors.append({
                            "rule_index": i,
                            "rule_name": rule_name,
                            "errors": [
                                "Required provider name(s) not found locally: "
                                + ", ".join(map(str, unresolved_names))
                            ],
                        })
                        continue
                    rule_data["required_provider_ids"] = required_ids
                elif not required_ids_present:
                    required_ids = []

                if required_ids not in (None, []):
                    valid_shape = (
                        isinstance(required_ids, list)
                        and all(
                            isinstance(item, int) and not isinstance(item, bool) and item > 0
                            for item in required_ids
                        )
                        and len(set(required_ids)) >= 2
                    )
                    invalid_ids = (
                        [item for item in required_ids if item not in m3u_ids]
                        if valid_shape and m3u_lookup_available else []
                    )
                    if not valid_shape or not m3u_lookup_available or invalid_ids:
                        errors.append({
                            "rule_index": i,
                            "rule_name": rule_name,
                            "errors": [
                                "required_provider_ids must contain at least two distinct, existing providers"
                                + (f"; missing IDs: {invalid_ids}" if invalid_ids else "")
                            ],
                        })
                        continue
                    rule_data["required_provider_ids"] = sorted(set(required_ids))
                elif required_ids is None or required_ids == []:
                    rule_data["required_provider_ids"] = []
                else:
                    errors.append({
                        "rule_index": i,
                        "rule_name": rule_name,
                        "errors": ["required_provider_ids must be a list"],
                    })
                    continue

                # Strip transient name fields from rule-level data
                rule_data.pop("target_group_name", None)
                rule_data.pop("m3u_account_name", None)
                rule_data.pop("required_provider_names", None)
                # Validate rule
                conditions = rule_data.get("conditions", [])
                actions = rule_data.get("actions", [])
                logger.debug("[AUTO-CREATE-YAML] Rule '%s': validating %s conditions, %s actions", rule_name, len(conditions), len(actions))
                for j, action in enumerate(actions):
                    logger.debug("[AUTO-CREATE-YAML]   Action %s pre-validate: type=%s, all_keys=%s", j, action.get('type'), list(action.keys()))
                validation = validate_rule(conditions, actions)

                if not validation["valid"]:
                    errors.append({
                        "rule_index": i,
                        "rule_name": rule_data.get("name", f"Rule {i}"),
                        "errors": validation["errors"]
                    })
                    continue

                # ti939.1.3 (PR #612 review): an imported event_sync_config
                # MUST route through the same write-time validator as
                # POST/PUT — an unvalidated import path would bypass the
                # schema-enforced scoping rail. Invalid configs reject the
                # rule with the standard import error shape. Also fills
                # defaults in place so the stored JSON is explicit.
                event_sync_config = rule_data.get("event_sync_config")
                if event_sync_config is not None:
                    from channel_pipeline_schema import validate_event_sync_config
                    es_errors = validate_event_sync_config(event_sync_config)
                    if es_errors:
                        errors.append({
                            "rule_index": i,
                            "rule_name": rule_data.get("name", f"Rule {i}"),
                            "errors": es_errors
                        })
                        continue

                try:
                    required_provider_ids = rule_data.get("required_provider_ids") or []
                    active_from = _parse_yaml_active_date(
                        rule_data.get("active_from"), "active_from"
                    )
                    active_until = _parse_yaml_active_date(
                        rule_data.get("active_until"), "active_until"
                    )
                    if (
                        active_from is not None
                        and active_until is not None
                        and active_until < active_from
                    ):
                        raise ValueError(
                            "active_until must be on or after active_from"
                        )
                except ValueError as exc:
                    errors.append({
                        "rule_index": i,
                        "rule_name": rule_data.get("name", f"Rule {i}"),
                        "errors": [str(exc)],  # stored-exception-text: fixed date-field messages raised just above and by _parse_yaml_active_date
                    })
                    continue

                # Check if rule with same name exists
                existing = session.query(ChannelPipelineRule).filter(
                    ChannelPipelineRule.name == rule_data.get("name")
                ).first()

                if existing:
                    if request.overwrite:
                        # Update existing rule
                        existing.description = rule_data.get("description")
                        existing.enabled = rule_data.get("enabled", True)
                        existing.priority = rule_data.get("priority", 0)
                        existing.active_from = active_from
                        existing.active_until = active_until
                        existing.m3u_account_id = rule_data.get("m3u_account_id")
                        existing.target_group_id = rule_data.get("target_group_id")
                        existing.conditions = json.dumps(conditions)
                        existing.actions = json.dumps(actions)
                        existing.run_on_refresh = rule_data.get("run_on_refresh", False)
                        existing.stop_on_first_match = rule_data.get("stop_on_first_match", True)
                        existing.sort_field = rule_data.get("sort_field")
                        existing.sort_order = rule_data.get("sort_order", "asc")
                        existing.sort_regex = rule_data.get("sort_regex")
                        existing.stream_sort_field = rule_data.get("stream_sort_field")
                        existing.stream_sort_order = rule_data.get("stream_sort_order", "asc")
                        existing.quality_tie_break_order = rule_data.get("quality_tie_break_order", "desc")
                        if "quality_m3u_tie_break_enabled" in rule_data:
                            existing.quality_m3u_tie_break_enabled = bool(
                                rule_data.get("quality_m3u_tie_break_enabled")
                            )
                        existing.normalization_group_ids = _resolve_normalization_group_ids(rule_data, session)
                        existing.set_required_provider_ids(required_provider_ids)
                        existing.skip_struck_streams = rule_data.get("skip_struck_streams", False)
                        existing.probe_on_sort = rule_data.get("probe_on_sort", False)
                        existing.orphan_action = rule_data.get("orphan_action", "delete")
                        existing.match_scope_target_group = rule_data.get("match_scope_target_group", True)
                        existing.match_scope_group_id = rule_data.get("match_scope_group_id")
                        existing.allow_manual_channel_merge = rule_data.get("allow_manual_channel_merge", False)
                        existing.fold_match_key = rule_data.get("fold_match_key", False)
                        # ti939.1.3: preserve (or clear) the event_sync KIND
                        # on overwrite-import. Import-update overwrites every
                        # field unconditionally, so an exported standard rule
                        # correctly imports as standard (None clears).
                        existing.set_event_sync_config(event_sync_config)
                        logger.debug("[AUTO-CREATE-YAML] Rule '%s': updated existing (id=%s), stored actions=%s", rule_name, existing.id, existing.actions)
                        imported.append({"name": existing.name, "action": "updated"})
                    else:
                        errors.append({
                            "rule_index": i,
                            "rule_name": rule_data.get("name"),
                            "errors": ["Rule with this name already exists"]
                        })
                        continue
                else:
                    # Create new rule
                    rule = ChannelPipelineRule(
                        name=rule_data.get("name", f"Imported Rule {i}"),
                        description=rule_data.get("description"),
                        enabled=rule_data.get("enabled", True),
                        priority=rule_data.get("priority", 0),
                        active_from=active_from,
                        active_until=active_until,
                        m3u_account_id=rule_data.get("m3u_account_id"),
                        target_group_id=rule_data.get("target_group_id"),
                        conditions=json.dumps(conditions),
                        actions=json.dumps(actions),
                        run_on_refresh=rule_data.get("run_on_refresh", False),
                        stop_on_first_match=rule_data.get("stop_on_first_match", True),
                        sort_field=rule_data.get("sort_field"),
                        sort_order=rule_data.get("sort_order", "asc"),
                        sort_regex=rule_data.get("sort_regex"),
                        stream_sort_field=rule_data.get("stream_sort_field"),
                        stream_sort_order=rule_data.get("stream_sort_order", "asc"),
                        quality_tie_break_order=rule_data.get("quality_tie_break_order", "desc"),
                        quality_m3u_tie_break_enabled=bool(rule_data.get("quality_m3u_tie_break_enabled", True)),
                        normalization_group_ids=_resolve_normalization_group_ids(rule_data, session),
                        required_provider_ids=(json.dumps(required_provider_ids)
                                               if required_provider_ids else None),
                        skip_struck_streams=rule_data.get("skip_struck_streams", False),
                        probe_on_sort=rule_data.get("probe_on_sort", False),
                        orphan_action=rule_data.get("orphan_action", "delete"),
                        match_scope_target_group=rule_data.get("match_scope_target_group", True),
                        match_scope_group_id=rule_data.get("match_scope_group_id"),
                        allow_manual_channel_merge=rule_data.get("allow_manual_channel_merge", False),
                        fold_match_key=rule_data.get("fold_match_key", False),
                        # ti939.1.3: keep the event_sync KIND on import-create
                        # (validated above; None = standard kind).
                        event_sync_config=(
                            json.dumps(event_sync_config)
                            if event_sync_config else None
                        ),
                    )
                    session.add(rule)
                    logger.debug("[AUTO-CREATE-YAML] Rule '%s': created new, stored actions=%s", rule_name, rule.actions)
                    imported.append({"name": rule.name, "action": "created"})

            session.commit()

            # De-duplicate priorities: if any rules share the same priority,
            # re-assign sequential priorities preserving relative order (by id)
            all_rules = session.query(ChannelPipelineRule).order_by(
                ChannelPipelineRule.priority, ChannelPipelineRule.id
            ).all()
            priorities = [r.priority for r in all_rules]
            if len(priorities) != len(set(priorities)):
                logger.info("[AUTO-CREATE-YAML] Duplicate priorities detected after import, re-assigning sequentially")
                for idx, rule in enumerate(all_rules):
                    rule.priority = idx
                session.commit()

            # Log to journal
            journaled: list = []
            if imported:
                journaled.append(journal.log_entry(
                    category="auto_creation",
                    action_type="import",
                    entity_id=None,
                    entity_name="YAML Import",
                    description=f"Imported {len(imported)} auto-creation rules from YAML"
                ))

            result = {
                "success": True,
                "imported": imported,
                "errors": errors
            }
            if warnings:
                result["warnings"] = warnings
            return journal_residue.respond(
                result, journaled, context="import rules yaml", log_tag="AUTO-CREATE-YAML",
            )
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to import auto-creation rules: %s", redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


# =============================================================================
# Validation & Schema Endpoints
# =============================================================================


# =============================================================================
# Component B — no-write scored fuzzy preview (enhancedchannelmanager-jnzst)
# =============================================================================

# DoS guard ceilings. The preview is an N×M scoring pass (every stream against
# every channel in the scoped groups); without caps a broad group set could be
# turned into a CPU-amplification vector. These bound the worst case.
_PREVIEW_MAX_GROUPS = 25
_PREVIEW_MAX_STREAMS = 2000
_PREVIEW_MAX_CHANNELS = 2000
_PREVIEW_FETCH_PAGE_SIZE = 500


class ScoredTriple(BaseModel):
    """One scored (stream, channel) pair surfaced by the preview."""

    stream_id: int
    stream_name: str
    channel_id: str
    channel_name: str
    score: float
    callsign_verdict: str  # "match" | "conflict" | "absent"
    signal: str


class FuzzyPreviewResponse(BaseModel):
    """Paginated, write-free preview of scored fuzzy matches."""

    triples: List[ScoredTriple]
    total: int
    page: int
    page_size: int
    total_pages: int
    min_score: float
    truncated: bool  # True when the candidate pool hit a DoS ceiling


@router.get("/fuzzy-preview", response_model=FuzzyPreviewResponse)
async def preview_fuzzy_matches(
    group_ids: List[int] = Query(
        ..., description="Channel-group IDs to scope the preview to (non-empty)"
    ),
    min_score: float = Query(
        ..., ge=0.0, le=1.0,
        description="Minimum score to include a triple. May be below the 0.60 "
                    "confidence floor here — the preview deliberately exposes "
                    "sub-floor scores for inspection (it never writes).",
    ),
    allow_no_callsign: bool = Query(
        False,
        description="Q1 opt-in. When True, a no-callsign ('absent') pair is "
                    "admissible at score >= 0.90 (NO_CALLSIGN_FLOOR). Default "
                    "False = require a parseable callsign on both sides. An M1 "
                    "callsign 'conflict' is NEVER admissible regardless.",
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    _admin=RequireAdminIfEnabled,
) -> FuzzyPreviewResponse:
    """Score streams against channels in the given groups — ZERO writes.

    This is the read-only sibling of the scored-fuzzy rule path: it runs the
    SAME shared core (``services.dedup_matcher.score_all``) AND the SAME
    admission policy (``services.dedup_matcher.is_admissible``) so operators can
    inspect exactly what a rule WOULD do before committing. It never calls any
    mutating Dispatcharr method.

    Admission (FIX 2 — single source of truth). Returned triples are
    ADMISSIBLE-only: an M1 callsign ``conflict`` is NEVER returned (even at
    ``min_score == 0``), and a no-callsign ``absent`` pair is returned only when
    ``allow_no_callsign`` is True and its score reaches ``NO_CALLSIGN_FLOOR``
    (0.90). This is what makes the two MCP write tools (which assign purely on
    ``score`` from these triples) inherit M1/M2 with no consumer-side policy —
    they can only ever see admissible pairs.

    The ``min_score`` floor clamp is deliberately NOT applied here (unlike the
    dedup candidate lookup): a sub-0.60 ``min_score`` lets an operator see
    borderline ``match``-verdict pairs. ``conflict``/``absent`` admission is
    still governed by the shared policy, so sub-floor ``min_score`` cannot
    re-admit an incident-class false positive.

    Validation (DoS hardening): ``group_ids`` must be non-empty (an empty list
    would mean "all groups" → an unbounded N×M scoring pass), free of
    duplicates and negatives, and capped at ``_PREVIEW_MAX_GROUPS``. The fetched
    stream and channel pools are each capped; hitting a cap sets ``truncated``.
    """
    # --- Validate group_ids (reject empty=all, dup, negative; cap count) ---
    if not group_ids:
        raise HTTPException(status_code=400, detail="group_ids must be non-empty")
    if any(g < 0 for g in group_ids):
        raise HTTPException(status_code=400, detail="group_ids must be non-negative")
    if len(set(group_ids)) != len(group_ids):
        raise HTTPException(status_code=400, detail="group_ids must not contain duplicates")
    if len(group_ids) > _PREVIEW_MAX_GROUPS:
        raise HTTPException(
            status_code=400,
            detail=f"group_ids exceeds the cap of {_PREVIEW_MAX_GROUPS}",
        )

    client = get_client()
    allowed = set(group_ids)
    truncated = False

    # --- Fetch channels in the scoped groups (capped) ---
    channels: list[dict] = []
    try:
        for gid in group_ids:
            cpage = 1
            while True:
                resp = await client.get_channels(
                    page=cpage, page_size=_PREVIEW_FETCH_PAGE_SIZE, channel_group=gid
                )
                batch = resp.get("results", []) if isinstance(resp, dict) else (resp or [])
                channels.extend(batch)
                if len(channels) >= _PREVIEW_MAX_CHANNELS:
                    channels = channels[:_PREVIEW_MAX_CHANNELS]
                    truncated = True
                    break
                if not isinstance(resp, dict) or not resp.get("next"):
                    break
                cpage += 1
            if truncated:
                break
    except Exception as e:
        logger.warning(
            "[AUTO-CREATE] fuzzy-preview channel fetch failed: %s", redact_log_diagnostic(str(e))
        )
        raise HTTPException(status_code=500, detail=_CHANNEL_FETCH_FAILED)

    # --- Fetch streams in the scoped groups (capped) ---
    streams: list[dict] = []
    try:
        group_names = [
            await client._channel_group_name_for_id(gid) for gid in group_ids
        ]
        for gname in group_names:
            if not gname or truncated:
                continue
            spage = 1
            while True:
                resp = await client.get_streams(
                    page=spage, page_size=_PREVIEW_FETCH_PAGE_SIZE,
                    channel_group_name=gname,
                )
                batch = resp.get("results", []) if isinstance(resp, dict) else (resp or [])
                streams.extend(batch)
                if len(streams) >= _PREVIEW_MAX_STREAMS:
                    streams = streams[:_PREVIEW_MAX_STREAMS]
                    truncated = True
                    break
                if not isinstance(resp, dict) or not resp.get("next"):
                    break
                spage += 1
    except Exception as e:
        logger.warning(
            "[AUTO-CREATE] fuzzy-preview stream fetch failed: %s", redact_log_diagnostic(str(e))
        )
        raise HTTPException(status_code=500, detail=_STREAM_FETCH_FAILED)

    # Build the candidate (channel) list scoped to the allowed groups and the
    # per-candidate tvg_id map for the override rung.
    candidates: list[tuple[str, str]] = []
    cand_tvg: dict[str, str] = {}
    for ch in channels:
        if ch.get("channel_group_id") not in allowed:
            continue
        cid, cname = ch.get("id"), ch.get("name")
        if cid is None or not cname:
            continue
        candidates.append((str(cid), cname))
        if ch.get("tvg_id"):
            cand_tvg[str(cid)] = ch["tvg_id"]

    # Score every (stream, candidate) pair via the shared core. Offload the
    # CPU-bound scoring off the event loop.
    def _score_all_pairs() -> list[ScoredTriple]:
        out: list[ScoredTriple] = []
        for s in streams:
            sid, sname = s.get("id"), s.get("name")
            if sid is None or not sname:
                continue
            stvg = s.get("tvg_id")
            for cid, cname, sm in score_all(
                sname, candidates,
                stream_tvg_id=stvg, candidate_tvg_ids=cand_tvg,
                mode=NameCleanMode.LOCALS,
            ):
                # Shared admission policy — conflict never returned, absent only
                # at >= NO_CALLSIGN_FLOOR when allow_no_callsign, match at
                # >= min_score (FIX 2). The MCP write tools inherit M1/M2 here.
                if not is_admissible(
                    sm, min_score=min_score, allow_no_callsign=allow_no_callsign
                ):
                    continue
                out.append(ScoredTriple(
                    stream_id=int(sid), stream_name=sname,
                    channel_id=cid, channel_name=cname,
                    score=round(sm.score, 4),
                    callsign_verdict=sm.callsign_verdict,
                    signal=sm.signal,
                ))
        # Highest score first, deterministic tie-break on ids.
        out.sort(key=lambda t: (-t.score, t.stream_id, t.channel_id))
        return out

    all_triples = await run_cpu_bound(_score_all_pairs)

    # --- REAL pagination ---
    total = len(all_triples)
    total_pages = (total + page_size - 1) // page_size if total else 0
    start = (page - 1) * page_size
    page_slice = all_triples[start:start + page_size]

    logger.debug(
        "[AUTO-CREATE] fuzzy-preview groups=%s streams=%d channels=%d "
        "min_score=%.2f total=%d page=%d truncated=%s",
        group_ids, len(streams), len(candidates), min_score, total, page, truncated,
    )

    return FuzzyPreviewResponse(
        triples=page_slice,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
        min_score=min_score,
        truncated=truncated,
    )


# =============================================================================
# Event Sync preview — dry-run matching, ZERO writes (bead ti939.1.4)
# =============================================================================

# Per-stream candidate cap: candidates arrive best-first from the matcher, so
# truncation only trims the diagnostic tail. Stream-level counts (which is
# what reconciles against the summary) are unaffected.
_EVENT_PREVIEW_MAX_CANDIDATES_PER_STREAM = 10
# Sample cap inside one parse-failure group; ``count`` always carries the
# full total so a silently broken pattern stays loud even when sampled.
_EVENT_PREVIEW_MAX_FAILURE_SAMPLES = 25


class EventSyncPreviewRequest(BaseModel):
    """Preview an event_sync rule: a saved rule id OR an inline config.

    Exactly one source must be provided — ``event_sync_config`` exists so the
    rule editor can preview BEFORE saving (bead ti939.1.4).
    """

    rule_id: Optional[int] = None
    event_sync_config: Optional[dict] = None
    cleanup_rule_id: Optional[int] = Field(default=None, strict=True, gt=0)

    @model_validator(mode="after")
    def _exactly_one_source(self):
        if (self.rule_id is None) == (self.event_sync_config is None):
            raise ValueError(
                "provide exactly one of rule_id (preview a saved rule) or "
                "event_sync_config (preview before saving)"
            )
        if self.cleanup_rule_id is not None and (
            self.rule_id is not None or not (self.event_sync_config or {}).get("detach_stale_streams")
        ):
            raise ValueError("cleanup_rule_id requires an inline cleanup-enabled config")
        return self


async def _load_event_sync_preview_config(request: EventSyncPreviewRequest) -> dict:
    """Resolve + validate the config to preview (saved rule or inline)."""
    from channel_pipeline_schema import validate_event_sync_config

    if request.rule_id is not None:
        from models import ChannelPipelineRule
        session = get_session()
        try:
            rule = session.query(ChannelPipelineRule).filter(
                ChannelPipelineRule.id == request.rule_id
            ).first()
            if not rule:
                raise HTTPException(status_code=404, detail="Rule not found")
            config = rule.get_event_sync_config()
            if config is None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Rule {request.rule_id} is not an event_sync rule "
                        f"(no event_sync_config)"
                    ),
                )
        finally:
            session.close()
    else:
        # Shallow copy: the validator fills defaults in place and the
        # request object must not be mutated.
        config = dict(request.event_sync_config)

    # Inline configs are unvalidated by definition; stored configs are
    # re-validated so a config predating a schema rail (or hand-edited via
    # import) fails loudly here instead of previewing under stale semantics.
    errors = validate_event_sync_config(config)
    if errors:
        raise HTTPException(status_code=400, detail={
            "message": "Invalid event_sync_config",
            "errors": errors,
        })
    return config


async def _fetch_and_resolve_event_sync(
    config: dict,
    client,
    effective_master_group_id: int,
    *,
    decisions=None,
    exclusions=None,
) -> dict:
    """Fetch master channels + secondary streams and resolve them — the ONE
    fetch/resolve path shared by the preview endpoint and the debug-bundle
    matching-diagnostics section (bead 03nji).

    ZERO-WRITE: only READ Dispatcharr methods are called, and scoring runs
    through ``services.event_sync_resolver.resolve_event_sync`` — the same
    pure matcher the attach path uses. No scoring/band/attach policy lives
    here; this helper only gathers the resolver's inputs and returns its
    output, so preview and the debug bundle cannot fork a second matcher path.

    ``effective_master_group_id`` is the Channel-Group-Override-resolved id
    the caller already computed from the pre-flight group settings.

    Returns a dict: ``resolution`` (EventSyncResolution), ``name_to_id``,
    ``master_names``, ``master_channels``, ``group_names``, ``truncated``.
    """
    from functools import partial

    from fastapi.concurrency import run_in_threadpool

    from services import event_sync_staleness
    from services.event_sync_resolver import (
        SecondaryStream,
        build_master_name_to_id,
        resolve_event_sync,
    )
    from stream_prober import extract_m3u_account_id

    master_group_id = config["master_group_id"]
    secondary_group_ids = config["secondary_group_ids"]
    truncated = False

    # --- Fetch the master group's channels (capped, paginated) -----------
    master_channels: list[dict] = []
    try:
        cpage = 1
        while True:
            resp = await client.get_channels(
                page=cpage, page_size=_PREVIEW_FETCH_PAGE_SIZE,
                channel_group=effective_master_group_id,
            )
            batch = resp.get("results", []) if isinstance(resp, dict) else (resp or [])
            master_channels.extend(
                ch for ch in batch
                if ch.get("channel_group_id") == effective_master_group_id
            )
            if len(master_channels) >= _PREVIEW_MAX_CHANNELS:
                master_channels = master_channels[:_PREVIEW_MAX_CHANNELS]
                truncated = True
                break
            if not isinstance(resp, dict) or not resp.get("next"):
                break
            cpage += 1
    except Exception as e:
        logger.warning(
            "[EVENT-SYNC] master-channel fetch failed: %s", redact_log_diagnostic(str(e))
        )
        raise HTTPException(status_code=500, detail="Failed to fetch master channels from Dispatcharr.")

    # Identity name -> current channel id, re-resolved on THIS call (stateless
    # recompute; the matcher never sees ids). bead parse-from-stream: identity
    # is the attached stream's name when parse_master_from_stream is on.
    try:
        name_to_id = await build_master_name_to_id(
            master_channels, client,
            bool(config.get("parse_master_from_stream")),
        )
    except Exception as e:
        logger.warning(
            "[EVENT-SYNC] master identity build failed: %s", redact_log_diagnostic(str(e))
        )
        raise HTTPException(status_code=500, detail="Failed to resolve master channel identities.")
    master_names = sorted(name_to_id)

    # Master-group reality echo (bead at41p) — when master_group_id and the
    # effective (Channel-Group-Override-resolved) id diverge, "I set the master
    # to X" and "the matcher read group Y" are different facts; log the remap
    # plus how many channels/identities that group actually yielded, so an empty
    # or generic master group is visible at the fetch boundary rather than only
    # inferable from a downstream usable=0. Observability only.
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "[EVENT-SYNC] fetch master_group=%s effective_master_group=%s "
            "master_channels=%d master_identities=%d "
            "parse_master_from_stream=%s truncated=%s",
            master_group_id, effective_master_group_id,
            len(master_channels), len(master_names),
            bool(config.get("parse_master_from_stream")), truncated,
        )

    # --- Fetch the secondary groups' streams (capped, paginated) ---------
    group_names: dict[int, str | None] = {}
    secondary_streams: list[SecondaryStream] = []
    try:
        accounts = await client.get_m3u_accounts() or []
        account_names = {a.get("id"): a.get("name") for a in accounts}
        # bead jqwfq Stage 1: previous-day stream-name membership per account
        # (latest pre-midnight M3USnapshot), feeding each SecondaryStream's
        # name_seen_before_today staleness signal. Sync DB read → threadpool.
        # Best-effort: a failed lookup means freshness unknown (None flags),
        # never a failed preview — the rail fails open by construction.
        stale_lookup: dict = {}
        try:
            stale_lookup = await run_in_threadpool(
                event_sync_staleness.previous_day_names,
                [a.get("id") for a in accounts if a.get("id") is not None],
                event_sync_staleness.local_midnight_utc(),
            )
        except Exception as e:
            logger.warning(
                "[EVENT-SYNC] staleness lookup failed (%s) — stream-name "
                "freshness unknown for this preview", redact_log_diagnostic(str(e)),
            )
        # bead jiscc: provider-scoped secondary scopes. m3u_account_id filters
        # the fetch to one provider; None = the whole group.
        secondary_scopes = config.get("secondary") or [
            {"group_id": g, "m3u_account_id": None}
            for g in secondary_group_ids
        ]
        for scope in secondary_scopes:
            gid = scope["group_id"]
            provider_filter = scope.get("m3u_account_id")
            gname = await client._channel_group_name_for_id(gid)
            group_names[gid] = gname
            if not gname:
                logger.warning(
                    "[EVENT-SYNC] secondary group %s has no resolvable "
                    "channel-group name; skipping fetch", gid,
                )
                continue
            if truncated:
                break
            spage = 1
            while True:
                resp = await client.get_streams(
                    page=spage, page_size=_PREVIEW_FETCH_PAGE_SIZE,
                    channel_group_name=gname,
                    m3u_account=provider_filter,
                )
                batch = resp.get("results", []) if isinstance(resp, dict) else (resp or [])
                for s in batch:
                    # Mirror the engine fetch's name+id guard: a no-id stream
                    # is unattachable and must not diverge dry-run parity.
                    if not s.get("name") or s.get("id") is None:
                        continue
                    account_id = extract_m3u_account_id(s.get("m3u_account"))
                    secondary_streams.append(SecondaryStream(
                        name=s["name"],
                        group_id=gid,
                        stream_id=s.get("id"),
                        provider=account_names.get(account_id),
                        provider_id=account_id,
                        # bead jqwfq: True/False/None staleness signal —
                        # snapshot groups are keyed by group NAME.
                        name_seen_before_today=(
                            event_sync_staleness.name_seen_before_today(
                                stale_lookup, account_id, gname, s["name"],
                            )
                        ),
                    ))
                if len(secondary_streams) >= _PREVIEW_MAX_STREAMS:
                    secondary_streams = secondary_streams[:_PREVIEW_MAX_STREAMS]
                    truncated = True
                    break
                if not isinstance(resp, dict) or not resp.get("next"):
                    break
                spage += 1
        # bead 6xxmp: optionally fetch the MASTER group's own streams as a
        # self-attach source (group_id = master_group_id).
        if config.get("include_master_group_streams") and not truncated:
            mgname = await client._channel_group_name_for_id(master_group_id)
            group_names[master_group_id] = mgname
            if not mgname:
                logger.warning(
                    "[EVENT-SYNC] master group %s has no resolvable "
                    "channel-group name; skipping self-attach fetch",
                    master_group_id,
                )
            else:
                spage = 1
                while True:
                    resp = await client.get_streams(
                        page=spage, page_size=_PREVIEW_FETCH_PAGE_SIZE,
                        channel_group_name=mgname,
                    )
                    batch = resp.get("results", []) if isinstance(resp, dict) else (resp or [])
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
                            # bead jqwfq: same staleness signal for the
                            # master-group self-attach source.
                            name_seen_before_today=(
                                event_sync_staleness.name_seen_before_today(
                                    stale_lookup, account_id, mgname,
                                    s["name"],
                                )
                            ),
                        ))
                    if len(secondary_streams) >= _PREVIEW_MAX_STREAMS:
                        secondary_streams = secondary_streams[:_PREVIEW_MAX_STREAMS]
                        truncated = True
                        break
                    if not isinstance(resp, dict) or not resp.get("next"):
                        break
                    spage += 1
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("[EVENT-SYNC] stream fetch failed: %s", redact_log_diagnostic(str(e)))
        raise HTTPException(status_code=500, detail=_STREAM_FETCH_FAILED)

    # bead 6xxmp: stream ids already on a master channel — the resolver drops
    # the master group's own already-attached streams so preview's would-attach
    # count matches the run's attach count.
    attached_stream_ids: set[int] = set()
    for ch in master_channels:
        for s in ch.get("streams", []):
            sid = s["id"] if isinstance(s, dict) else s
            if sid is not None:
                attached_stream_ids.add(sid)

    # --- Resolve (CPU-bound scoring off the event loop) ------------------
    resolution = await run_cpu_bound(
        partial(
            resolve_event_sync, config, master_names, secondary_streams,
            decisions=decisions, exclusions=exclusions,
            attached_stream_ids=attached_stream_ids,
        )
    )
    return {
        "resolution": resolution,
        "name_to_id": name_to_id,
        "master_names": master_names,
        "master_channels": master_channels,
        "group_names": group_names,
        "truncated": truncated,
        # bead 2ey2y: the previous-day snapshot lookup, exposed so callers can
        # compute snapshot COVERAGE over the resolved rows (inert-rail
        # warning) — empty dict when no account had a qualifying snapshot or
        # the lookup itself failed (fail-open).
        "stale_lookup": stale_lookup,
    }


@router.post("/event-sync-preview")
async def preview_event_sync(
    request: EventSyncPreviewRequest, _admin=RequireAdminIfEnabled
):
    """Dry-run event matching against live master channels — ZERO writes.

    Phase 1A of Event Sync (epic ti939): runs the read-only pre-flight, then
    fetches the master group's channels and the secondary groups' streams
    from Dispatcharr and resolves matches through
    ``services.event_sync_resolver.resolve_event_sync`` — the EXACT function
    the Phase 1B attach path will call, so preview scoring and future attach
    scoring cannot diverge (dry-run parity by construction).

    A pre-flight failure does NOT block the preview — the operator must see
    the misconfiguration alongside what the matcher would still do. This
    endpoint never calls any mutating Dispatcharr method: no merges, no
    channel mutations, and it never toggles Dispatcharr group settings.

    Summary counts (would_attach / ambiguous_skipped / unmatched /
    parse_failed / excluded_by_operator) reconcile exactly with the
    ``streams`` detail rows: each stream carries exactly one disposition
    and the five counts sum to ``secondary_streams``. Master channels are re-resolved by name on every
    call (stateless recompute — duplicate-named masters map to the lowest
    channel id, deterministically).
    """
    from services.event_sync_preflight import (
        build_event_sync_master_rule_lookup,
        build_staleness_rail_warning,
        check_event_sync_group_settings,
        count_snapshot_covered_streams,
        resolve_effective_master_group_id,
    )
    from services.event_sync_exclusion_store import load_exclusion_keys
    from services.event_sync_resolver import (
        DISPOSITION_AMBIGUOUS,
        DISPOSITION_EXCLUDED,
        DISPOSITION_PARSE_FAILED,
        DISPOSITION_UNMATCHED,
        DISPOSITION_WOULD_ATTACH,
    )
    from services.event_sync_review import (
        ATTACH_SOURCE_REVIEW_QUEUE,
        PROVIDER_ID_UNKNOWN,
        REVIEW_STATUS_ACCEPTED,
        REVIEW_STATUS_PENDING,
        REVIEW_STATUS_REJECTED,
        master_event_key,
        stream_name_hash,
    )
    from services.event_sync_review_store import (
        load_pending_fingerprints,
        load_review_decisions,
    )

    config = await _load_event_sync_preview_config(request)
    preview_rule_id = request.rule_id if request.rule_id is not None else request.cleanup_rule_id
    master_group_id = config["master_group_id"]
    secondary_group_ids = config["secondary_group_ids"]
    client = get_client()

    # ti939.3.2: review-queue state for a SAVED rule. Decisions feed the
    # shared resolver (so the preview predicts exactly what a run would do
    # — accepted pairings show as would_attach via review_queue, rejected
    # ones are suppressed); pending fingerprints only decorate candidate
    # rows. Inline (unsaved) configs have no rule id and therefore no
    # queue state — matching the run they could ever produce.
    decisions = None
    pending_fps: frozenset = frozenset()
    exclusion_keys: frozenset = frozenset()
    if preview_rule_id is not None:
        session = get_session()
        try:
            decisions = load_review_decisions(session, preview_rule_id)
            pending_fps = load_pending_fingerprints(session, preview_rule_id)
            # ti939.3.5: operator never-attach exclusions feed the SAME
            # shared resolver, so the preview predicts exactly what a run
            # would suppress (excluded pairings report as
            # excluded_by_operator, never as would_attach).
            exclusion_keys = load_exclusion_keys(session, preview_rule_id)
        except Exception as e:
            logger.warning(
                "[EVENT-SYNC] preview: failed to load review-queue state "
                "for rule %s (%s) — previewing without it",
                request.rule_id, redact_log_diagnostic(str(e)),
            )
            decisions = None
            pending_fps = frozenset()
            exclusion_keys = frozenset()
        finally:
            session.close()

    # --- Pre-flight (READ-ONLY; failures surface, never block) -----------
    # bead yjchp: cross-rule context — when a failing secondary group is
    # ANOTHER enabled event_sync rule's MASTER, the failure message must
    # not advise disabling auto_channel_sync (masters require it ON).
    # Best-effort: a lookup failure falls back to the generic messages.
    other_master_rules: dict = {}
    try:
        from models import ChannelPipelineRule

        session = get_session()
        try:
            enabled_rules = session.query(ChannelPipelineRule).filter(
                ChannelPipelineRule.enabled == True  # noqa: E712
            ).all()
            other_master_rules = build_event_sync_master_rule_lookup(
                enabled_rules, exclude_rule_id=request.rule_id
            )
        finally:
            session.close()
    except Exception as e:
        logger.warning(
            "[EVENT-SYNC] preview: failed to build cross-rule pre-flight "
            "context (%s) — pre-flight messages fall back to the generic "
            "advice", redact_log_diagnostic(str(e)),
        )

    # Fetch group settings ONCE and reuse for both the pre-flight and the
    # Channel Group Override resolution below (bead override).
    try:
        all_settings = await client.get_all_m3u_group_settings()
        preflight = await check_event_sync_group_settings(
            client, config, all_settings=all_settings,
            other_master_rules=other_master_rules,
            group_names=await _group_names_for_messages(client),
        )
    except Exception as e:
        logger.warning("[EVENT-SYNC] preview pre-flight failed: %s", redact_log_diagnostic(str(e)))
        raise HTTPException(status_code=500, detail="Event Sync pre-flight failed.")

    # Follow a Channel Group Override: when the master group is an auto-synced
    # SOURCE, Dispatcharr places its channels in the override TARGET group, so
    # the master channels must be fetched from there — not the raw
    # master_group_id, which would come back empty (bead override).
    effective_master_group_id = resolve_effective_master_group_id(
        all_settings, master_group_id
    )

    # Shared fetch + resolve (bead 03nji) — the ONE fetch/resolve path the
    # preview endpoint and the debug-bundle matching diagnostics both call, so
    # a second resolver invocation can never drift from this one. Master
    # channels, secondary streams, name→id map, and the CPU-bound resolve all
    # live in the helper; the endpoint keeps only the request-shaped
    # serialization below.
    fetched = await _fetch_and_resolve_event_sync(
        config, client, effective_master_group_id, decisions=decisions,
        exclusions=exclusion_keys,
    )
    if config.get("detach_stale_streams") is True:
        from services.event_sync_cleanup import plan_cleanup
        fetched["cleanup"] = await plan_cleanup(client, preview_rule_id, config)
        fetched["cleanup"].pop("operations")
    resolution = fetched["resolution"]
    name_to_id = fetched["name_to_id"]
    group_names = fetched["group_names"]
    master_channels = fetched["master_channels"]
    truncated = fetched["truncated"]

    # bead 2ey2y: inert-rail warning — when assume_current_date +
    # demote_stale_dateless are both on but NO previous-day snapshot covers
    # any resolved secondary stream, the stale-dateless guard fails open
    # silently. Surface that as an explicit pre-flight WARNING (never a
    # failure — nothing is misconfigured; the rail just has no data yet).
    snapshot_covered = count_snapshot_covered_streams(
        resolution.resolved, group_names, fetched["stale_lookup"]
    )
    staleness_warning = build_staleness_rail_warning(
        config,
        secondary_stream_count=len(resolution.resolved),
        snapshot_covered_count=snapshot_covered,
    )
    if staleness_warning is not None:
        preflight["warnings"].append(staleness_warning)

    # --- Build detail rows; counts derive from the SAME iteration so they
    # reconcile with the rows by construction. --------------------------
    counts = {
        DISPOSITION_WOULD_ATTACH: 0,
        DISPOSITION_AMBIGUOUS: 0,
        DISPOSITION_UNMATCHED: 0,
        DISPOSITION_PARSE_FAILED: 0,
        # ti939.3.5: operator never-attach exclusions — fifth disposition;
        # the five counts sum to secondary_streams.
        DISPOSITION_EXCLUDED: 0,
    }
    streams_out: list[dict] = []
    unmatched_out: list[dict] = []
    failure_groups: dict[tuple[int, str], dict] = {}
    would_attach_via_review = 0
    candidates_pending_review = 0
    # bead jqwfq Stage 1: staleness-signal summary — how many stream names
    # positively predate today (stale-suspect) and how many have unknown
    # freshness (no snapshot / capped group / unknown provider).
    stale_suspect_streams = 0
    freshness_unknown_streams = 0

    # ti939.3.2: per-candidate queue markers ('pending review' /
    # 'previously accepted/rejected'), computed from the SAME fingerprints
    # the resolver keys decisions on.
    has_queue_state = bool(pending_fps) or (
        decisions is not None and (decisions.accepted or decisions.rejected)
    )

    def _candidate_review_status(resolved, candidate) -> str | None:
        if not has_queue_state:
            return None
        event_key = master_event_key(candidate.parsed)
        if event_key is None:
            return None
        provider = (
            resolved.stream.provider_id
            if resolved.stream.provider_id is not None
            else PROVIDER_ID_UNKNOWN
        )
        fp = (provider, stream_name_hash(resolved.stream.name), event_key)
        if decisions is not None and fp in decisions.accepted:
            return REVIEW_STATUS_ACCEPTED
        if decisions is not None and fp in decisions.rejected:
            return REVIEW_STATUS_REJECTED
        if fp in pending_fps:
            return REVIEW_STATUS_PENDING
        return None

    # ti939.3.5: per-candidate operator-exclusion marker, computed from the
    # SAME fingerprints the resolver filters on (candidates render from the
    # UNFILTERED matcher result, so an excluded pairing stays visible in
    # the table with this marker — transparency, mirroring rejected rows).
    def _candidate_excluded(resolved, candidate) -> bool:
        if not exclusion_keys:
            return False
        event_key = master_event_key(candidate.parsed)
        if event_key is None:
            return False
        provider = (
            resolved.stream.provider_id
            if resolved.stream.provider_id is not None
            else PROVIDER_ID_UNKNOWN
        )
        fp = (provider, stream_name_hash(resolved.stream.name), event_key)
        return fp in exclusion_keys

    for r in resolution.resolved:
        counts[r.disposition] += 1
        if r.disposition == DISPOSITION_WOULD_ATTACH \
                and r.attach_source == ATTACH_SOURCE_REVIEW_QUEUE:
            would_attach_via_review += 1
        if r.stream.name_seen_before_today is True:
            stale_suspect_streams += 1
        elif r.stream.name_seen_before_today is None:
            freshness_unknown_streams += 1
        parsed_start = (
            r.result.parsed.start.isoformat() if r.result.parsed.start else None
        )
        streams_out.append({
            "stream_id": r.stream.stream_id,
            "stream_name": r.stream.name,
            "group_id": r.stream.group_id,
            "provider": r.stream.provider,
            "parsed_title": r.result.parsed.title,
            "parsed_start": parsed_start,
            "matched_pattern": r.result.parsed.matched_pattern,
            "disposition": r.disposition,
            "unmatchable_reason": r.result.unmatchable_reason,
            # ti939.2.1: machine-readable reason when disposition is
            # "ambiguous" — "contested_top_candidates" (the PR #613 contested
            # rail) or "top_candidate_ambiguous_band". Preview inherits the
            # rail automatically (same resolver as the attach path).
            "ambiguous_reason": r.ambiguous_reason,
            # bead jqwfq Stage 1: tri-state staleness signal — True (name
            # present in the account's previous-day M3U snapshot: stale
            # suspect), False (captured uncapped and absent: seen first
            # today), None (unknown — fail-open).
            "name_seen_before_today": r.stream.name_seen_before_today,
            # ti939.3.2: "threshold" | "review_queue" when would_attach —
            # a queue-driven attach prediction is visibly not a score-driven
            # one. None for every other disposition.
            "attach_source": r.attach_source,
            # S5 (bead sf8dj): diagnostic provenance — the optional relaxations
            # (assume_current_date / time_window_ignored / lowered_threshold /
            # master_from_stream) that admitted this would-attach row. Empty
            # for a plain in-window default-threshold match. Additive field.
            "matched_via": [
                {"key": key, "label": label} for key, label in r.matched_via
            ],
            # ti939.3.5: masters this stream will NEVER attach to (operator
            # exclusion). Non-empty whenever any pairing was suppressed —
            # including rows that still attach/queue against OTHER masters.
            "excluded_masters": list(r.excluded_masters),
            "would_attach_master": (
                {
                    "channel_id": name_to_id.get(r.best.master_name),
                    "name": r.best.master_name,
                }
                if r.best is not None else None
            ),
            "candidates": [
                {
                    "master_channel_name": c.master_name,
                    "master_channel_id": name_to_id.get(c.master_name),
                    "master_parsed_title": c.parsed.title,
                    "master_parsed_start": (
                        c.parsed.start.isoformat() if c.parsed.start else None
                    ),
                    "score": round(c.score, 4),
                    "band": c.band,
                    "team_verdict": c.team_verdict,
                    "time_delta_minutes": round(c.time_delta_minutes, 1),
                    "reject_reason": (
                        c.reject_reasons[0] if c.reject_reasons else None
                    ),
                    # ti939.3.2 queue marker: 'pending' | 'accepted' |
                    # 'rejected' | None for this exact pairing fingerprint.
                    "review_status": _candidate_review_status(r, c),
                    # ti939.3.5: operator never-attach marker for this
                    # exact pairing fingerprint.
                    "excluded": _candidate_excluded(r, c),
                }
                for c in r.result.candidates[:_EVENT_PREVIEW_MAX_CANDIDATES_PER_STREAM]
            ],
        })
        if streams_out[-1]["candidates"]:
            candidates_pending_review += sum(
                1 for c in streams_out[-1]["candidates"]
                if c["review_status"] == REVIEW_STATUS_PENDING
            )

        if r.disposition == DISPOSITION_UNMATCHED:
            top = r.result.candidates[0] if r.result.candidates else None
            unmatched_out.append({
                "stream_id": r.stream.stream_id,
                "stream_name": r.stream.name,
                "group_id": r.stream.group_id,
                "provider": r.stream.provider,
                "parsed_title": r.result.parsed.title,
                "parsed_start": parsed_start,
                "best_candidate": (
                    {
                        "master_channel_name": top.master_name,
                        "score": round(top.score, 4),
                        "band": top.band,
                        "reject_reason": (
                            top.reject_reasons[0] if top.reject_reasons else None
                        ),
                    }
                    if top is not None else None
                ),
            })
        elif r.disposition == DISPOSITION_PARSE_FAILED:
            key = (r.stream.group_id, r.result.unmatchable_reason or "unknown")
            bucket = failure_groups.setdefault(key, {
                "group_id": r.stream.group_id,
                "group_name": group_names.get(r.stream.group_id),
                "reason": r.result.unmatchable_reason,
                "count": 0,
                "stream_names": [],
            })
            bucket["count"] += 1
            if len(bucket["stream_names"]) < _EVENT_PREVIEW_MAX_FAILURE_SAMPLES:
                bucket["stream_names"].append(r.stream.name)

    # --- Unmatched-stream promotion plan (bead ti939.4.1) -----------------
    # Present ONLY when the config opted in — a promotion-less preview
    # payload stays byte-identical (AC-1). The plan comes from the SAME
    # pure helper the live run's executor calls over the same resolver
    # output (services.event_sync_promote.build_promotion_plan), fed with
    # the target group's CURRENT channels, so "would promote" here equals
    # what a run would create/adopt on unchanged data (dry-run parity by
    # construction).
    promotion_out: dict | None = None
    promote_annotations: dict[tuple, dict] = {}
    if config.get("promote_unmatched"):
        from services.event_sync_promote import build_promotion_plan

        promote_target_group_id = config["promote_target_group_id"]
        target_channels: list[dict] = []
        try:
            tpage = 1
            while True:
                resp = await client.get_channels(
                    page=tpage, page_size=_PREVIEW_FETCH_PAGE_SIZE,
                    channel_group=promote_target_group_id,
                )
                batch = (
                    resp.get("results", []) if isinstance(resp, dict)
                    else (resp or [])
                )
                target_channels.extend(
                    ch for ch in batch
                    if ch.get("channel_group_id") == promote_target_group_id
                )
                if len(target_channels) >= _PREVIEW_MAX_CHANNELS:
                    target_channels = target_channels[:_PREVIEW_MAX_CHANNELS]
                    truncated = True
                    break
                if not isinstance(resp, dict) or not resp.get("next"):
                    break
                tpage += 1
        except Exception as e:
            logger.warning(
                "[EVENT-SYNC] preview: promotion target-group fetch failed "
                "(%s) — planning against an empty group (every unit shows "
                "as create)", redact_log_diagnostic(str(e)),
            )
            target_channels = []

        existing_name_to_id: dict[str, int] = {}
        for ch in target_channels:
            cname, cid = ch.get("name"), ch.get("id")
            if not cname or cid is None:
                continue
            lowered = cname.lower()
            if lowered not in existing_name_to_id \
                    or cid < existing_name_to_id[lowered]:
                existing_name_to_id[lowered] = cid

        plan = build_promotion_plan(
            config, resolution.resolved, existing_name_to_id
        )
        units_out = []
        for unit in plan.units:
            for row in unit.rows:
                promote_annotations[(row.stream.group_id,
                                     row.stream.stream_id)] = {
                    "would_promote": True,
                    "promote_action": unit.action,
                    "promote_channel_name": unit.channel_name,
                }
            units_out.append({
                "channel_name": unit.channel_name,
                "action": unit.action,
                "event_key": unit.event_key,
                "dateless": unit.dateless,
                "existing_channel_id": unit.existing_channel_id,
                "streams": [
                    {
                        "stream_id": row.stream.stream_id,
                        "stream_name": row.stream.name,
                        "provider": row.stream.provider,
                        "group_id": row.stream.group_id,
                        "disposition": row.disposition,
                    }
                    for row in unit.rows
                ],
            })
        for unit in plan.capped_units:
            for row in unit.rows:
                promote_annotations[(row.stream.group_id,
                                     row.stream.stream_id)] = {
                    "would_promote": False,
                    "promote_action": None,
                    "promote_channel_name": unit.channel_name,
                    "promote_capped": True,
                }
        promotion_out = {
            "enabled": True,
            "target_group_id": promote_target_group_id,
            "would_promote": len(plan.units),
            "would_promote_streams": plan.stream_count,
            "would_create": plan.would_create,
            "would_attach_existing": plan.would_attach_existing,
            "cap": plan.cap,
            "capped": plan.capped,
            "cap_overage": plan.cap_overage,
            "units": units_out,
        }
        # Annotate the unmatched rows in place — the operator reads the
        # unmatched table first, so the promotion verdict belongs on it.
        for row in unmatched_out:
            note = promote_annotations.get(
                (row["group_id"], row["stream_id"])
            )
            if note is not None:
                row.update(note)
            else:
                # Complete-identity gate: an unmatched row with no
                # annotation has no complete parsed identity (or lost the
                # cap) — say so explicitly rather than leaving the column
                # blank-and-ambiguous.
                row.setdefault("would_promote", False)

    logger.info(
        "[EVENT-SYNC] preview master_group=%s secondaries=%s masters=%d "
        "streams=%d would_attach=%d ambiguous=%d unmatched=%d parse_failed=%d "
        "excluded_by_operator=%d preflight_ok=%s truncated=%s "
        "stale_suspect=%d freshness_unknown=%d snapshot_covered=%d "
        "would_promote=%s",
        master_group_id, secondary_group_ids, len(master_channels),
        len(resolution.resolved), counts[DISPOSITION_WOULD_ATTACH],
        counts[DISPOSITION_AMBIGUOUS], counts[DISPOSITION_UNMATCHED],
        counts[DISPOSITION_PARSE_FAILED], counts[DISPOSITION_EXCLUDED],
        preflight["ok"], truncated,
        stale_suspect_streams, freshness_unknown_streams, snapshot_covered,
        promotion_out["would_promote"] if promotion_out else "off",
    )

    return {
        # bead ti939.4.1: promotion keys appear ONLY when the config opted
        # in (promotion_out is None otherwise → the two ** expansions are
        # empty and the payload is byte-identical to the pre-feature shape).
        **({"promotion": promotion_out} if promotion_out is not None else {}),
        **({"cleanup": fetched["cleanup"]} if "cleanup" in fetched else {}),
        "preflight": preflight,
        "summary": {
            "secondary_streams": len(resolution.resolved),
            "would_attach": counts[DISPOSITION_WOULD_ATTACH],
            "ambiguous_skipped": counts[DISPOSITION_AMBIGUOUS],
            "unmatched": counts[DISPOSITION_UNMATCHED],
            "parse_failed": counts[DISPOSITION_PARSE_FAILED],
            # ti939.3.5: streams whose only viable pairing carries an
            # operator never-attach exclusion (fifth disposition).
            "excluded_by_operator": counts[DISPOSITION_EXCLUDED],
            "master_channels": len(master_channels),
            "master_channels_unparsed": len(resolution.unparsed_master_names),
            # ti939.3.2: how many would_attach rows come from prior review
            # accepts (subset of would_attach) and how many rendered
            # candidate pairings are sitting in the pending review queue.
            "would_attach_via_review": would_attach_via_review,
            "candidates_pending_review": candidates_pending_review,
            # bead jqwfq Stage 1: staleness-signal counts. stale_suspect =
            # names positively present in the previous-day snapshot;
            # freshness_unknown = no verdict possible (no qualifying
            # snapshot, unknown provider, uncaptured or capped group).
            "stale_suspect_streams": stale_suspect_streams,
            "freshness_unknown_streams": freshness_unknown_streams,
            # bead ti939.4.1: promotion counts — units (= channels) and the
            # justifying streams across them. Keys present only on
            # promotion-enabled previews (AC-1 payload parity).
            **({
                "would_promote": promotion_out["would_promote"],
                "would_promote_streams": promotion_out[
                    "would_promote_streams"],
            } if promotion_out is not None else {}),
        },
        "streams": streams_out,
        "unmatched_streams": unmatched_out,
        "parse_failures": [
            failure_groups[key] for key in sorted(failure_groups)
        ],
        "unparsed_master_channels": list(resolution.unparsed_master_names),
        "truncated": truncated,
    }


@router.post("/validate")
async def validate_auto_creation_rule(
    conditions: list = Body(...),
    actions: list = Body(...)
):
    """Validate conditions and actions without creating a rule."""
    logger.debug("[AUTO-CREATE] POST /validate")
    try:
        from channel_pipeline_schema import validate_rule
        # Offload regex compile/validation off event loop (bd-w3z4h)
        result = await run_cpu_bound(validate_rule, conditions, actions)
        return result
    except Exception as e:
        logger.error(
            "[AUTO-CREATE] Failed to validate auto-creation rule: %s", redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/schema/conditions")
async def get_auto_creation_condition_schema():
    """Get the schema for available condition types."""
    from channel_pipeline_schema import ConditionType

    conditions = []
    for ct in list(ConditionType):
        condition_info = {
            "type": ct.value,
            "category": "logical" if ct.value in ("and", "or", "not") else
                        "special" if ct.value in ("always", "never") else
                        "channel" if ct.value.startswith("channel_") or ct.value in ("has_channel", "normalized_name_in_group") else
                        "stream"
        }

        # Add value type hints
        if ct.value in ("stream_name_matches", "stream_name_contains", "stream_group_matches",
                        "tvg_id_matches", "channel_exists_with_name", "channel_exists_matching"):
            condition_info["value_type"] = "string"
            condition_info["description"] = f"Pattern to match"
        elif ct.value in ("quality_min", "quality_max"):
            condition_info["value_type"] = "integer"
            condition_info["description"] = "Resolution height (e.g., 720, 1080)"
        elif ct.value in ("tvg_id_exists", "logo_exists", "has_channel"):
            condition_info["value_type"] = "boolean"
            condition_info["description"] = "Whether the property exists"
        elif ct.value == "provider_is":
            condition_info["value_type"] = "integer|array"
            condition_info["description"] = "M3U account ID(s)"
        elif ct.value == "codec_is":
            condition_info["value_type"] = "string|array"
            condition_info["description"] = "Video codec (e.g., h264, hevc)"
        elif ct.value == "channel_in_group":
            condition_info["value_type"] = "integer"
            condition_info["description"] = "Channel group ID"
        elif ct.value == "normalized_name_in_group":
            condition_info["value_type"] = "integer"
            condition_info["description"] = "Group ID — matches if normalized stream name equals a channel name in this group"
        elif ct.value == "normalized_name_not_in_group":
            condition_info["value_type"] = "integer"
            condition_info["description"] = "Group ID — matches if normalized stream name does NOT equal any channel name in this group"
        elif ct.value == "normalized_name_exists":
            condition_info["value_type"] = "none"
            condition_info["description"] = "Matches if normalized stream name equals a channel name in ANY group"
        elif ct.value == "normalized_name_not_exists":
            condition_info["value_type"] = "none"
            condition_info["description"] = "Matches if normalized stream name does NOT equal any channel name in any group"
        elif ct.value in ("and", "or"):
            condition_info["value_type"] = "array"
            condition_info["description"] = "Array of sub-conditions"
        elif ct.value == "not":
            condition_info["value_type"] = "array"
            condition_info["description"] = "Single condition to negate"

        conditions.append(condition_info)

    return {"conditions": conditions}


@router.get("/schema/actions")
async def get_auto_creation_action_schema():
    """Get the schema for available action types.

    Each entry's ``params`` map is a CATALOGUE of the parameters that action
    type takes, not the shape to send. On the wire (create/update/import and
    in every GET) an action is FLAT: the parameters sit next to ``type``, as
    ``wire_format.example`` shows. A nested ``{"type": ..., "params": {...}}``
    action is still accepted and flattened (GH #1055).
    """
    from channel_pipeline_schema import ActionType

    wire_format = {
        "shape": "flat",
        "description": (
            "Send each action as one flat object: 'type' plus that type's "
            "parameters as sibling keys. The 'params' map on each action type "
            "below lists those parameters; it is not a wrapper to send. A "
            "nested {'type': ..., 'params': {...}} action is accepted and "
            "flattened, but a key given both at the top level and inside "
            "'params' with different values is rejected."
        ),
        "example": {
            "type": ActionType.CREATE_CHANNEL.value,
            "name_template": "{stream_name}",
            "channel_number": "1000-1299",
            "group_id": 12,
            "if_exists": "merge",
        },
    }

    actions = [
        {
            "type": ActionType.CREATE_CHANNEL.value,
            "description": "Create a new channel",
            "params": {
                "name_template": {"type": "string", "default": "{stream_name}", "description": "Template for channel name"},
                "channel_number": {"type": "string|integer", "default": "auto", "description": "'auto', '{provider_channel_number}', specific number, or 'min-max' range"},
                "group_id": {"type": "integer", "optional": True, "description": "Target channel group ID"},
                "if_exists": {"type": "string", "enum": ["skip", "merge", "update"], "default": "skip", "description": "Behavior if channel exists"},
                "tvg_id_mode": {"type": "string", "enum": ["inherit", "none"], "default": "inherit", "description": "Optional; omitted or JSON null uses 'inherit'. Use the string 'none' to suppress inheritance. 'inherit' copies the stream's tvg_id onto a NEW channel; 'none' creates the channel without it and skips THIS action's tvg_id back-fill when if_exists is 'update'. Existing tvg_ids and EPG assignments are never cleared, and other actions (assign_epg with set_tvg_id, assign_tvg_id) can still set one."},
                "event_date_window": {"type": "boolean", "default": True, "description": "Event date window (GH #1223). When true (default), a stream whose NAME carries an event date outside the window is skipped: no channel is created and the execution log says why. Past: the date is more than one day before today. Too far ahead: the date is more than event_lookahead_minutes after the start of today. Dates are read in the Settings timezone; names with no confident date are never skipped, and a numeric date that reads both day-first and month-first is skipped only when both readings are outside. false creates channels regardless of dates in names."},
                "event_lookahead_minutes": {"type": "integer", "default": 129600, "minimum": 0, "maximum": 5256000, "description": "How far ahead of an event's start (in minutes; the editor shows days) a channel may be created. Default 129600 (90 days, the {date+N} range cap). Omitted or JSON null uses the default. Ignored when event_date_window is false."},
                "event_show_before_minutes": {"type": "integer", "optional": True, "minimum": 0, "maximum": 5256000, "description": "Event schedule (GH #1224). When set, the channel appears this many minutes before the event's START (the date plus the time of day read after it, e.g. 'Jan 1 2027 20:00' or '8:15 PM ET'; a date with no time starts at local midnight in the Settings timezone). Before that there is no channel at all; the dry run says when it will appear. Replaces event_lookahead_minutes. Omitted or JSON null: unset (the look-ahead applies)."},
                "event_duration_minutes": {"type": "integer", "default": 180, "minimum": 1, "maximum": 10080, "description": "Event schedule: the assumed event length in minutes (providers list only a start). Default 180, as dummy EPG. Ignored for a date-only name, which is an all-day event ending at the next local midnight. Used with event_remove_after_minutes."},
                "event_remove_after_minutes": {"type": "integer", "optional": True, "minimum": 0, "maximum": 43200, "description": "Event schedule: the stream stops counting for the rule this many minutes after the assumed end (start + event_duration_minutes; for a name with a date but no time, an all-day event, the next local midnight), so the next run removes its channel per the rule's orphan_action, with an 'event ended' reason; orphan_action 'none' keeps it (with a warning). Omitted or JSON null: unset (the 2-day grace applies). ECM does not run rules at event times: give the rule its own schedule."}
            }
        },
        {
            "type": ActionType.CREATE_GROUP.value,
            "description": "Create a new channel group",
            "params": {
                "name_template": {"type": "string", "default": "{stream_group}", "description": "Template for group name"},
                "if_exists": {"type": "string", "enum": ["skip", "use_existing"], "default": "use_existing", "description": "Behavior if group exists"}
            }
        },
        {
            "type": ActionType.MERGE_STREAMS.value,
            "description": "Merge multiple streams into one channel",
            "params": {
                "target": {"type": "string", "enum": ["new_channel", "existing_channel", "auto"], "default": "auto"},
                "match_by": {"type": "string", "enum": ["tvg_id", "normalized_name", "stream_group"], "default": "tvg_id", "description": "DEPRECATED no-op (bd-0emgo.1): validated but never consumed at runtime. Use loose_name_match to control fuzzy vs exact matching."},
                "loose_name_match": {"type": "boolean", "default": False, "description": "When false (default), target=auto merges only on EXACT normalized-name equality. When true, restores the legacy fuzzy cascade (core-name/deparen/word-prefix/call-sign)."},
                "find_channel_by": {"type": "string", "enum": ["name_exact", "name_regex", "tvg_id"], "optional": True},
                "find_channel_value": {"type": "string", "optional": True},
                "quality_preference": {"type": "array", "default": [1080, 720, 480], "description": "Quality order preference"},
                "max_streams": {"type": "integer", "default": 5}
            }
        },
        {
            "type": ActionType.ASSIGN_LOGO.value,
            "description": "Assign a logo to the channel",
            "params": {
                "value": {"type": "string", "description": "'from_stream' or URL"}
            }
        },
        {
            "type": ActionType.ASSIGN_TVG_ID.value,
            "description": "Assign a TVG ID (EPG ID) to the channel",
            "params": {
                "value": {"type": "string", "description": "'from_stream' or specific value"}
            }
        },
        {
            "type": ActionType.ASSIGN_EPG.value,
            "description": "Assign an EPG source to the channel",
            "params": {
                "epg_id": {"type": "integer", "description": "EPG source ID"}
            }
        },
        {
            "type": ActionType.ASSIGN_PROFILE.value,
            "description": "Assign a stream profile to the channel",
            "params": {
                "profile_id": {"type": "integer", "description": "Stream profile ID"}
            }
        },
        {
            "type": ActionType.UNASSIGN_PROFILE.value,
            "description": "Remove a stream profile from the channel",
            "params": {
                "target": {"type": "string", "enum": ["selected", "all"], "default": "selected", "description": "Remove only the selected profile, or explicitly remove any assigned stream profile"},
                "profile_id": {"type": "integer", "required_when": "target=selected", "description": "Stream profile ID to remove only when currently assigned"},
            },
        },
        {
            "type": ActionType.UNASSIGN_CHANNEL_PROFILE.value,
            "description": "Remove the channel from selected or all channel profiles",
            "params": {
                "target": {"type": "string", "enum": ["selected", "all"], "default": "selected", "description": "Remove only selected memberships, or explicitly remove every membership"},
                "channel_profile_ids": {"type": "array", "items": "integer", "required_when": "target=selected", "description": "Channel profile IDs to remove"},
            },
        },
        {
            "type": ActionType.SET_CHANNEL_NUMBER.value,
            "description": "Set the channel number",
            "params": {
                "value": {"type": "string|integer", "description": "'auto', '{provider_channel_number}', specific number, or 'min-max' range"}
            }
        },
        {
            "type": ActionType.SET_RADIO.value,
            "description": "Mark the channel as radio, or as not radio (Dispatcharr 0.32+). A channel Dispatcharr auto-created gets the flag on its override; that change is not undone by rollback.",
            "params": {
                "is_radio": {"type": "boolean", "default": True, "description": "true marks the channel as radio, false as not radio"}
            }
        },
        {
            "type": ActionType.SKIP.value,
            "description": "Skip this stream (don't create channel)"
        },
        {
            "type": ActionType.STOP_PROCESSING.value,
            "description": "Stop processing further rules for this stream"
        },
        {
            "type": ActionType.LOG_MATCH.value,
            "description": "Log a debug message",
            "params": {
                "message": {"type": "string", "description": "Message to log (supports templates)"}
            }
        }
    ]

    return {"wire_format": wire_format, "actions": actions}


@router.get("/schema/template-variables")
async def get_auto_creation_template_variables():
    """Get available template variables for name templates."""
    from channel_pipeline_schema import TemplateVariables

    return {
        "variables": [
            {"name": "{stream_name}", "description": "Original stream name"},
            {"name": "{stream_group}", "description": "Stream's group name from M3U"},
            {"name": "{tvg_id}", "description": "Stream's EPG ID"},
            {"name": "{tvg_name}", "description": "Stream's EPG name"},
            {"name": "{quality}", "description": "Resolution as string (e.g., '1080p')"},
            {"name": "{quality_raw}", "description": "Resolution as number (e.g., 1080)"},
            {"name": "{provider}", "description": "M3U account name"},
            {"name": "{provider_id}", "description": "M3U account ID"},
            {"name": "{provider_channel_number}", "description": "Channel number supplied by the M3U provider"},
            {"name": "{normalized_name}", "description": "Name after normalization rules"}
        ]
    }


# =============================================================================
# Debug Bundle
# =============================================================================
#
# Bundle generation walks every channel + every stream in the catalog. On a
# 15K-channel install that is hundreds of Dispatcharr round-trips and easily
# exceeds the 30s ECM_REQUEST_TIMEOUT_SECONDS middleware budget (bd-cns7j).
#
# Architecture (matches the bd-enfsy 202+poll pattern used by /run):
#   POST /debug-bundle              → 202 + {job_id, status: "running"};
#                                     dispatches a supervised background task.
#   GET  /debug-bundle/{job_id}     → JSON status while running/failed;
#                                     FileResponse(application/gzip) when ready
#                                     (job and temp artifact evicted on read).
#
# Job state lives in-memory; completed artifacts use private temporary files.
# An independent 30-min timer removes abandoned jobs and artifacts.
#
# Inside the worker, page fetches and stream-detail batches run via
# asyncio.gather with a bounded semaphore so a 15K-channel catalog finishes
# in seconds instead of minutes.

_DEBUG_BUNDLE_PAGE_SIZE = 100
_DEBUG_BUNDLE_FETCH_CONCURRENCY = 8
_DEBUG_BUNDLE_JOB_TTL_SECONDS = 1800  # 30 minutes
_DEBUG_BUNDLE_MAX_RETAINED_JOBS = 4
# Finished bundles wait for download in the temp directory under these names.
# One older than twice the TTL belongs to no job (see
# sweep_orphaned_debug_bundles).
_DEBUG_BUNDLE_ARTIFACT_PREFIX = "ecm-debug-bundle-"
_DEBUG_BUNDLE_ARTIFACT_SUFFIX = ".tar.gz"
_DEBUG_BUNDLE_ORPHAN_AGE_SECONDS = 2 * _DEBUG_BUNDLE_JOB_TTL_SECONDS
# The accepted design sizes the default rotating set at 50 MiB. Keep bundle
# ingestion at that bound even if an operator configures a larger on-disk set.
_DEBUG_BUNDLE_LOG_BYTES_LIMIT = 50 * 1024 * 1024

# Resilience for the upstream fan-out (bd-59x51). A debug bundle is generated
# precisely when something is already wrong — often when Dispatcharr itself is
# slow or overloaded. So the build must NEVER hard-fail on a transient upstream
# fault: retry each page/batch a few times with exponential backoff, and if it
# still fails, drop that slice and record it in the manifest rather than aborting
# the whole bundle. A partial-but-stamped bundle beats no diagnostics at all.
_DEBUG_BUNDLE_FETCH_RETRIES = 3  # total attempts per page/batch
_DEBUG_BUNDLE_RETRY_BASE_DELAY = 0.5  # seconds; doubles each retry (0.5s, 1s, ...)


def _is_retryable_upstream_error(exc: BaseException) -> bool:
    """True for transient upstream faults worth retrying: a 5xx response, or a
    transport/timeout error. A 4xx is the caller's fault and is NOT retried."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return isinstance(exc, (httpx.TransportError, httpx.TimeoutException))


async def _with_retry(coro_factory, *, what: str):
    """Await ``coro_factory()`` with bounded retry + exponential backoff on
    transient upstream faults (5xx / transport / timeout).

    ``coro_factory`` is a zero-arg callable returning a fresh awaitable per
    attempt (a coroutine can only be awaited once). Non-retryable errors raise
    immediately; the last error is re-raised after retries are exhausted.
    """
    last_exc: Optional[BaseException] = None
    for attempt in range(_DEBUG_BUNDLE_FETCH_RETRIES):
        try:
            return await coro_factory()
        except Exception as e:
            if not _is_retryable_upstream_error(e):
                raise
            last_exc = e
            if attempt < _DEBUG_BUNDLE_FETCH_RETRIES - 1:
                delay = _DEBUG_BUNDLE_RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning(
                    "[AUTO-CREATE] Debug bundle: %s failed (attempt %d/%d), "
                    "retrying in %.1fs: %s",
                    what, attempt + 1, _DEBUG_BUNDLE_FETCH_RETRIES, delay,
                    redact_log_diagnostic(str(e)),
                )
                await asyncio.sleep(delay)
    assert last_exc is not None  # loop ran >=1 time, so this is set on failure
    raise last_exc


class _DebugBundleJob:
    """In-memory state for one debug-bundle build (bd-cns7j)."""

    __slots__ = (
        "status",
        "created_at",
        "completed_at",
        "error",
        "filename",
        "owner_key",
        "artifact_path",
        "expiry_handle",
    )

    def __init__(self, owner_key: str = "test") -> None:
        self.status: str = "running"  # running | completed | failed
        self.created_at: float = time.time()
        self.completed_at: float | None = None
        self.error: str | None = None
        self.filename: str | None = None
        self.owner_key = owner_key
        self.artifact_path: str | None = None
        self.expiry_handle: asyncio.TimerHandle | None = None


_DEBUG_BUNDLE_JOBS: dict[str, _DebugBundleJob] = {}


def _remove_debug_bundle_job(job_id: str) -> None:
    job = _DEBUG_BUNDLE_JOBS.pop(job_id, None)
    if job is None:
        return
    if job.expiry_handle is not None:
        job.expiry_handle.cancel()
        job.expiry_handle = None
    if job.artifact_path is not None:
        try:
            os.unlink(job.artifact_path)
        except FileNotFoundError:
            # Another cleanup path may already have removed this artifact.
            pass
        job.artifact_path = None


def discard_debug_bundle_jobs() -> None:
    """Drop every debug-bundle job and delete its artifact. Run at shutdown:
    the jobs live only in this process, so nothing could download them later."""
    for job_id in list(_DEBUG_BUNDLE_JOBS):
        _remove_debug_bundle_job(job_id)


def _clear_debug_bundle_jobs_for_tests() -> None:
    discard_debug_bundle_jobs()


def sweep_orphaned_debug_bundles() -> int:
    """Delete debug-bundle artifacts no job can still own; return how many.

    Run at startup and before each new bundle job (bead pdkke). A job's
    artifact goes when it is downloaded, expires, or the job is discarded, but
    a process killed before that leaves it in the temp directory. Only regular
    files named like an artifact, owned by this user and older than
    ``_DEBUG_BUNDLE_ORPHAN_AGE_SECONDS`` (twice the job TTL, so never a live
    job's, even another ECM process's) are removed; a symlink is never
    followed. Never raises.
    """
    directory = tempfile.gettempdir()
    cutoff = time.time() - _DEBUG_BUNDLE_ORPHAN_AGE_SECONDS
    uid = os.getuid()
    removed = 0
    try:
        entries = list(os.scandir(directory))
    except OSError as exc:
        logger.debug("[AUTO-CREATE] Debug bundle sweep could not list the temp directory: %s",
                     redact_exception_text(exc))
        return 0
    for entry in entries:
        name = entry.name
        if not (name.startswith(_DEBUG_BUNDLE_ARTIFACT_PREFIX)
                and name.endswith(_DEBUG_BUNDLE_ARTIFACT_SUFFIX)):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                    or info.st_mtime >= cutoff):
                continue
            os.unlink(entry.path)
            removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.debug("[AUTO-CREATE] Debug bundle sweep skipped one file: %s",
                         redact_exception_text(exc))
    if removed:
        logger.info("[AUTO-CREATE] Removed %s orphaned debug bundle artifact(s)", removed)
    return removed


def _expire_debug_bundle_job(job_id: str, expected_job: _DebugBundleJob) -> None:
    if _DEBUG_BUNDLE_JOBS.get(job_id) is expected_job:
        _remove_debug_bundle_job(job_id)


def _schedule_debug_bundle_expiry(job_id: str, job: _DebugBundleJob) -> None:
    job.expiry_handle = asyncio.get_running_loop().call_later(
        _DEBUG_BUNDLE_JOB_TTL_SECONDS,
        _expire_debug_bundle_job,
        job_id,
        job,
    )


def _prune_old_debug_bundle_jobs() -> None:
    """Drop terminal jobs whose completion-based TTL has elapsed."""
    now = time.time()
    stale = [
        jid
        for jid, job in _DEBUG_BUNDLE_JOBS.items()
        if job.status != "running"
        and job.completed_at is not None
        and now - job.completed_at >= _DEBUG_BUNDLE_JOB_TTL_SECONDS
    ]
    for jid in stale:
        _remove_debug_bundle_job(jid)
    if stale:
        logger.debug("[AUTO-CREATE] Pruned %s expired debug-bundle jobs", len(stale))


def _bound_debug_bundle_job_retention() -> None:
    terminal = sorted(
        (
            (job.created_at, job_id)
            for job_id, job in _DEBUG_BUNDLE_JOBS.items()
            if job.status != "running"
        )
    )
    excess = len(_DEBUG_BUNDLE_JOBS) - _DEBUG_BUNDLE_MAX_RETAINED_JOBS + 1
    for _, job_id in terminal[:max(0, excess)]:
        _remove_debug_bundle_job(job_id)


def _debug_bundle_principal_key(admin) -> str:
    return f"user:{admin.id}"


def _allocate_debug_bundle_file() -> tuple[int, str]:
    """Create an empty, private artifact file; return its descriptor and path."""
    return tempfile.mkstemp(
        prefix=_DEBUG_BUNDLE_ARTIFACT_PREFIX, suffix=_DEBUG_BUNDLE_ARTIFACT_SUFFIX
    )


def _persist_debug_bundle(payload: bytes) -> str:
    descriptor, path = _allocate_debug_bundle_file()
    return _write_debug_bundle_file(descriptor, path, payload)


def _write_debug_bundle_file(descriptor: int, path: str, payload: bytes) -> str:
    """Write ``payload`` through ``descriptor``, fsync it and close it.

    Closes the descriptor in every case and unlinks ``path`` on failure.
    """
    try:
        os.fchmod(descriptor, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("debug bundle artifact write made no progress")
            view = view[written:]
        os.fsync(descriptor)
        return path
    except Exception:
        try:
            os.unlink(path)
        except FileNotFoundError:
            # The failed write may not have left an artifact to remove.
            pass
        raise
    finally:
        os.close(descriptor)


def _add_tar_entry(tf: tarfile.TarFile, name: str, data: str, scrub):
    """Add a text file to a tar archive, credential-scrubbed on the way in.

    ``scrub`` is the LAST redaction stage of the bundle and is a REQUIRED
    positional argument so that adding a new member cannot silently skip it
    (bead …-d0hoc). Per-producer scrubbing is necessary but not sufficient: the
    leak this guards against reached ``channels.csv`` and ``channels.json``
    through a producer that believed it had already obfuscated its URLs, and
    every member added since would have inherited the same assumption. Pass
    :func:`obfuscate.scrub_credential_values` bound to the harvested values.
    """
    encoded = scrub(data).encode("utf-8")
    info = tarfile.TarInfo(name=name)
    info.size = len(encoded)
    info.mtime = time.time()
    tf.addfile(info, io.BytesIO(encoded))


def _log_line_timestamp(line: str) -> str | None:
    """Return a validated JSON or legacy ring timestamp from one log line."""
    try:
        payload = json.loads(line)
        timestamp = payload.get("ts") if isinstance(payload, dict) else None
        if isinstance(timestamp, str):
            datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            return timestamp
    except (json.JSONDecodeError, TypeError, ValueError):
        # Non-JSON lines may still use the legacy text timestamp parsed below.
        pass

    prefix = line.split(" - ", 1)[0]
    try:
        datetime.strptime(prefix, "%Y-%m-%d %H:%M:%S,%f")
    except ValueError:
        return None
    return prefix


def _log_member_metadata(
    *,
    member: str,
    source: str,
    source_files: list[str],
    text: str,
    max_bytes: int,
    backup_count: int,
    truncated: bool,
    saturated: bool,
    overwrite_count: int | None = None,
    fallback_reason: str | None = None,
    possible_overlap: bool | None = None,
) -> dict:
    """Describe the exact scrubbed text that will be added to the archive."""
    lines = text.splitlines()
    timestamps: list[str] = []
    parse_failures = 0
    for line in lines:
        timestamp = _log_line_timestamp(line)
        if timestamp is None:
            parse_failures += 1
        else:
            timestamps.append(timestamp)
    metadata = {
        "member": member,
        "source": source,
        "source_files": source_files,
        "first_timestamp": timestamps[0] if timestamps else None,
        "last_timestamp": timestamps[-1] if timestamps else None,
        "line_count": len(lines),
        "byte_count": len(text.encode("utf-8")),
        "truncated": truncated,
        "saturated": saturated,
        "timestamp_parse_failures": parse_failures,
        "rotation_settings": {
            "max_bytes": max_bytes,
            "backup_count": backup_count,
        },
    }
    if overwrite_count is not None:
        metadata["overwrite_count"] = overwrite_count
    if fallback_reason is not None:
        metadata["fallback_reason"] = fallback_reason
    if possible_overlap is not None:
        metadata["possible_overlap"] = possible_overlap
    return metadata


async def _fetch_all_channels(client) -> tuple[list[dict], dict]:
    """Fetch the full channel catalog with parallel pagination (bd-cns7j).

    Returns ``(channels, report)``. ``report`` describes fetch completeness so
    the manifest can flag a partial bundle (bd-59x51): a transient upstream 504
    on a single page is retried, and if it still fails that page is skipped —
    the whole build is never aborted just because Dispatcharr was slow on one
    page (the build runs precisely when upstream is likely struggling).
    """
    report: dict = {"complete": True, "expected_pages": 1, "failed_pages": []}
    # Page 1 is load-bearing (it yields the total count); retry it but let a
    # hard failure here propagate — with no first page there is no catalog.
    first = await _with_retry(
        lambda: client.get_channels(page=1, page_size=_DEBUG_BUNDLE_PAGE_SIZE),
        what="channel page 1",
    )
    channels: list[dict] = list(first.get("results", []))
    total_count = first.get("count")
    if total_count is not None and isinstance(total_count, int) and total_count > 0:
        total_pages = (total_count + _DEBUG_BUNDLE_PAGE_SIZE - 1) // _DEBUG_BUNDLE_PAGE_SIZE
        report["expected_pages"] = total_pages
        if total_pages > 1:
            sem = asyncio.Semaphore(_DEBUG_BUNDLE_FETCH_CONCURRENCY)

            async def fetch_page(p: int) -> list[dict]:
                async with sem:
                    res = await _with_retry(
                        lambda: client.get_channels(page=p, page_size=_DEBUG_BUNDLE_PAGE_SIZE),
                        what=f"channel page {p}",
                    )
                    return res.get("results", []) or []

            pages = list(range(2, total_pages + 1))
            tail = await asyncio.gather(
                *(fetch_page(p) for p in pages),
                return_exceptions=True,
            )
            for p, page_results in zip(pages, tail):
                if isinstance(page_results, BaseException):
                    report["failed_pages"].append(p)
                    logger.warning(
                        "[AUTO-CREATE] Debug bundle: channel page %d gave up after "
                        "%d attempts; skipping (bundle will be partial): %s",
                        p, _DEBUG_BUNDLE_FETCH_RETRIES, redact_exception_text(page_results),
                    )
                    continue
                channels.extend(page_results)
        if report["failed_pages"]:
            report["complete"] = False
            logger.warning(
                "[AUTO-CREATE] Debug bundle: %d/%d channel pages failed; "
                "collected %d channels (partial)",
                len(report["failed_pages"]), total_pages, len(channels),
            )
        return channels, report
    # Fallback for backends that don't return ``count`` — sequential walk.
    page = 2
    cursor = first
    while cursor.get("next"):
        try:
            cursor = await _with_retry(
                lambda: client.get_channels(page=page, page_size=_DEBUG_BUNDLE_PAGE_SIZE),
                what=f"channel page {page}",
            )
        except Exception as e:
            report["complete"] = False
            report["failed_pages"].append(page)
            logger.warning(
                "[AUTO-CREATE] Debug bundle: sequential channel page %d gave up "
                "after %d attempts; stopping walk (bundle will be partial): %s",
                page, _DEBUG_BUNDLE_FETCH_RETRIES, redact_log_diagnostic(str(e)),
            )
            break
        channels.extend(cursor.get("results", []) or [])
        page += 1
    report["expected_pages"] = page - 1 + len(report["failed_pages"])
    return channels, report


async def _fetch_stream_details(client, stream_ids: list[int], obfuscate_url) -> tuple[dict, dict]:
    """Fetch stream metadata in parallel batches (bd-cns7j).

    Returns ``(lookup, report)``. Each batch is retried on a transient upstream
    fault (bd-59x51); a batch that still fails is skipped (its streams simply
    fall back to empty detail) and counted in ``report`` so the manifest can
    flag the bundle as partial.
    """
    lookup: dict = {}
    report: dict = {"complete": True, "expected_batches": 0, "failed_batches": 0}
    if not stream_ids:
        return lookup, report
    batches = [
        stream_ids[i:i + _DEBUG_BUNDLE_PAGE_SIZE]
        for i in range(0, len(stream_ids), _DEBUG_BUNDLE_PAGE_SIZE)
    ]
    report["expected_batches"] = len(batches)
    sem = asyncio.Semaphore(_DEBUG_BUNDLE_FETCH_CONCURRENCY)

    async def fetch_batch(batch: list[int]) -> list:
        async with sem:
            try:
                return await _with_retry(
                    lambda: client.get_streams_by_ids(batch),
                    what="stream batch",
                )
            except Exception as e:
                report["failed_batches"] += 1
                logger.warning(
                    "[AUTO-CREATE] Debug bundle: stream batch gave up after %d "
                    "attempts; skipping (bundle will be partial): %s",
                    _DEBUG_BUNDLE_FETCH_RETRIES, redact_log_diagnostic(str(e)),
                )
                return []

    results = await asyncio.gather(*(fetch_batch(b) for b in batches))
    if report["failed_batches"]:
        report["complete"] = False
    for streams in results:
        for s in streams:
            m3u_acct = s.get("m3u_account")
            if isinstance(m3u_acct, dict):
                m3u_id = m3u_acct.get("id")
            else:
                m3u_id = m3u_acct
            lookup[s.get("id")] = {
                "name": s.get("name", ""),
                "m3u_account_id": m3u_id,
                "url": obfuscate_url(s.get("url", "")) if s.get("url") else "",
            }
    return lookup, report


def _event_sync_matching_stream_row(r, name_to_id: dict) -> dict:
    """Serialize one ``ResolvedStream`` into a debug-bundle matching row
    (bead 03nji).

    Pure READ of the resolver's output — no scoring, no band/attach policy.
    ``best_candidate`` is the attach winner for a would_attach row, else the
    top-ranked candidate so a rejected/ambiguous/unmatched row still shows
    WHY it did not attach (score, band, reject reason). It is ``None`` only
    when nothing was in the time window at all.
    """
    parsed = r.result.parsed
    parsed_start = parsed.start.isoformat() if parsed.start else None
    best = r.best if r.best is not None else (
        r.result.candidates[0] if r.result.candidates else None
    )
    best_out = None
    if best is not None:
        best_out = {
            "master_channel_name": best.master_name,
            "master_channel_id": name_to_id.get(best.master_name),
            "master_parsed_title": best.parsed.title,
            "master_parsed_start": (
                best.parsed.start.isoformat() if best.parsed.start else None
            ),
            "score": round(best.score, 4),
            "band": best.band,
            "team_verdict": best.team_verdict,
            "time_delta_minutes": round(best.time_delta_minutes, 1),
            "reject_reason": (
                best.reject_reasons[0] if best.reject_reasons else None
            ),
        }
    return {
        "stream_id": r.stream.stream_id,
        "stream_name": r.stream.name,
        "group_id": r.stream.group_id,
        "provider": r.stream.provider,
        "parsed_title": parsed.title,
        "parsed_start": parsed_start,
        "matched_pattern": parsed.matched_pattern,
        "disposition": r.disposition,
        "unmatchable_reason": r.result.unmatchable_reason,
        "ambiguous_reason": r.ambiguous_reason,
        "attach_source": r.attach_source,
        # bead jqwfq Stage 1: tri-state staleness signal (True = name present
        # in the previous-day snapshot, False = captured-uncapped absent,
        # None = unknown / fail-open).
        "name_seen_before_today": r.stream.name_seen_before_today,
        "matched_via": [
            {"key": key, "label": label} for key, label in r.matched_via
        ],
        # ti939.3.5: masters suppressed by an operator never-attach exclusion.
        "excluded_masters": list(r.excluded_masters),
        "best_candidate": best_out,
    }


async def _build_event_sync_matching_section(client) -> dict:
    """Debug-bundle matching diagnostics for Event Sync (bead 03nji).

    For each ENABLED event_sync rule, run the ZERO-WRITE resolver via the
    shared :func:`_fetch_and_resolve_event_sync` path — the EXACT fetch/resolve
    the preview endpoint uses, so this section can never fork the matcher — and
    serialize the full per-stream evidence a user needs to PROVE OUT matching:
    parsed title/time, best-candidate master, score, band, disposition, time
    delta, team verdict, reject/parse-fail reason, ``matched_via`` provenance,
    plus per-rule unparsed master names and summary counts.

    Observability only: nothing here scores, bands, or attaches. Each rule is
    isolated — one rule's fetch/resolve failure records an ``error`` on that
    rule's entry and never aborts the bundle.
    """
    from channel_pipeline_schema import (
        effective_pin_master_stream_first,
        validate_event_sync_config,
    )
    from models import ChannelPipelineRule
    from services.event_sync_preflight import (
        build_event_sync_master_rule_lookup,
        build_staleness_rail_warning,
        check_event_sync_group_settings,
        count_snapshot_covered_streams,
        resolve_effective_master_group_id,
    )
    from services.event_sync_exclusion_store import load_exclusion_keys
    from services.event_sync_resolver import (
        DISPOSITION_AMBIGUOUS,
        DISPOSITION_EXCLUDED,
        DISPOSITION_PARSE_FAILED,
        DISPOSITION_UNMATCHED,
        DISPOSITION_WOULD_ATTACH,
    )
    from services.event_sync_review_store import load_review_decisions

    section: dict = {
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "rule_count": 0,
        "rules": [],
    }

    session = get_session()
    try:
        rules = session.query(ChannelPipelineRule).order_by(
            ChannelPipelineRule.priority, ChannelPipelineRule.id
        ).all()
        event_sync_rules = [r for r in rules if r.enabled and r.is_event_sync()]
    finally:
        session.close()

    if not event_sync_rules:
        section["note"] = (
            "No enabled event_sync rules — nothing to prove out. Enable an "
            "Event Sync rule and regenerate the bundle to capture matching "
            "diagnostics."
        )
        return section

    # Fetch group settings ONCE for Channel-Group-Override resolution shared
    # across all rules (the same read the preview pre-flight performs).
    try:
        all_settings = await client.get_all_m3u_group_settings()
    except Exception as e:
        logger.warning(
            "[EVENT-SYNC] debug bundle: group-settings fetch failed: %s",
            redact_log_diagnostic(str(e)))
        all_settings = {}

    for rule in event_sync_rules:
        rule_entry: dict = {
            "rule_id": rule.id,
            "rule_name": rule.name,
            "enabled": rule.enabled,
        }
        try:
            config = rule.get_event_sync_config()
            if config is None:
                rule_entry["error"] = "event_sync_config is missing or corrupt"
                section["rules"].append(rule_entry)
                continue
            errors = validate_event_sync_config(config)
            if errors:
                rule_entry["error"] = f"invalid event_sync_config: {errors}"
                section["rules"].append(rule_entry)
                continue

            master_group_id = config["master_group_id"]
            effective_master_group_id = resolve_effective_master_group_id(
                all_settings, master_group_id
            )

            # Pre-flight status (bead yjchp): "why didn't this rule fire on
            # refresh" is not diagnosable from a bundle without it — the
            # unattended run gates on exactly this check. Reuses the
            # already-fetched all_settings and the cross-rule master lookup
            # (fix for the 'disable auto-sync would break the other rule'
            # advice). Recorded BEFORE the fetch/resolve so it survives a
            # later per-rule failure; its own failure must not sink the
            # bundle (error string, existing pattern).
            try:
                rule_entry["preflight"] = await check_event_sync_group_settings(
                    client, config, all_settings=all_settings,
                    other_master_rules=build_event_sync_master_rule_lookup(
                        event_sync_rules, exclude_rule_id=rule.id
                    ),
                    group_names=await _group_names_for_messages(client),
                )
            except Exception as e:  # noqa: BLE001 — never sink the bundle
                logger.warning(
                    "[EVENT-SYNC] debug bundle: pre-flight failed for rule "
                    "%s (%s): %s", rule.id, rule.name, redact_log_diagnostic(str(e)))
                rule_entry["preflight"] = {
                    "error": _safe_failure_message(e),
                }

            # Review-queue decisions feed the resolver so the bundle predicts
            # exactly what a live run would do (mirrors the preview endpoint).
            decisions = None
            exclusion_keys: frozenset = frozenset()
            dsession = get_session()
            try:
                decisions = load_review_decisions(dsession, rule.id)
                # ti939.3.5: exclusions ride along so the bundle predicts
                # exactly what a live run would suppress.
                exclusion_keys = load_exclusion_keys(dsession, rule.id)
            except Exception as e:
                logger.warning(
                    "[EVENT-SYNC] debug bundle: review-queue load failed for "
                    "rule %s (%s) — resolving without it",
                    rule.id, redact_log_diagnostic(str(e)))
                decisions = None
                exclusion_keys = frozenset()
            finally:
                dsession.close()

            fetched = await _fetch_and_resolve_event_sync(
                config, client, effective_master_group_id, decisions=decisions,
                exclusions=exclusion_keys,
            )
            resolution = fetched["resolution"]
            name_to_id = fetched["name_to_id"]

            counts = {
                DISPOSITION_WOULD_ATTACH: 0,
                DISPOSITION_AMBIGUOUS: 0,
                DISPOSITION_UNMATCHED: 0,
                DISPOSITION_PARSE_FAILED: 0,
                DISPOSITION_EXCLUDED: 0,
            }
            streams_out = []
            stale_suspect = 0
            freshness_unknown = 0
            for r in resolution.resolved:
                counts[r.disposition] = counts.get(r.disposition, 0) + 1
                if r.stream.name_seen_before_today is True:
                    stale_suspect += 1
                elif r.stream.name_seen_before_today is None:
                    freshness_unknown += 1
                streams_out.append(
                    _event_sync_matching_stream_row(r, name_to_id))

            # bead 2ey2y: inert-rail warning (same computation as the preview
            # endpoint) — appended to the pre-flight's warnings list so the
            # bundle shows WHY the stale-dateless guard did nothing.
            # setdefault: the pre-flight above may have failed into the
            # {"error": ...} shape and still deserves the warning.
            staleness_warning = build_staleness_rail_warning(
                config,
                secondary_stream_count=len(resolution.resolved),
                snapshot_covered_count=count_snapshot_covered_streams(
                    resolution.resolved, fetched["group_names"],
                    fetched["stale_lookup"],
                ),
            )
            if staleness_warning is not None:
                rule_entry["preflight"].setdefault(
                    "warnings", []).append(staleness_warning)

            rule_entry.update({
                "master_group_id": master_group_id,
                "effective_master_group_id": effective_master_group_id,
                "secondary_group_ids": list(
                    config.get("secondary_group_ids", [])),
                "matching_controls": {
                    "attach_threshold": config.get("attach_threshold"),
                    "enforce_time_window": config.get(
                        "enforce_time_window", True),
                    "time_window_minutes": config.get("time_window_minutes"),
                    "assume_current_date": config.get(
                        "assume_current_date", False),
                    # bead jqwfq: the stale-dateless demote rail knob —
                    # inert unless assume_current_date is also on.
                    "demote_stale_dateless": config.get(
                        "demote_stale_dateless", True),
                    "parse_master_from_stream": config.get(
                        "parse_master_from_stream", False),
                    # bead g73sm: effective value (an absent key follows
                    # parse_master_from_stream) and whether it was set.
                    "pin_master_stream_first":
                        effective_pin_master_stream_first(config),
                    "pin_master_stream_first_explicit": isinstance(
                        config.get("pin_master_stream_first"), bool),
                    "include_master_group_streams": config.get(
                        "include_master_group_streams", False),
                    # bead yjchp: the refresh-trigger opt-in — without it an
                    # unattended M3U refresh never runs this rule, the #1
                    # "why didn't it fire" root cause.
                    "auto_run": config.get("auto_run", False),
                },
                "summary": {
                    "secondary_streams": len(resolution.resolved),
                    "would_attach": counts[DISPOSITION_WOULD_ATTACH],
                    "ambiguous_skipped": counts[DISPOSITION_AMBIGUOUS],
                    "unmatched": counts[DISPOSITION_UNMATCHED],
                    "parse_failed": counts[DISPOSITION_PARSE_FAILED],
                    # ti939.3.5: operator never-attach exclusions.
                    "excluded_by_operator": counts[DISPOSITION_EXCLUDED],
                    "master_channels": len(fetched["master_channels"]),
                    "master_channels_unparsed": len(
                        resolution.unparsed_master_names),
                    # bead jqwfq Stage 1: staleness-signal counts (same
                    # semantics as the preview summary fields).
                    "stale_suspect_streams": stale_suspect,
                    "freshness_unknown_streams": freshness_unknown,
                },
                "streams": streams_out,
                "unparsed_master_channels": list(
                    resolution.unparsed_master_names),
                "truncated": fetched["truncated"],
            })
        except Exception as e:  # noqa: BLE001 — one rule must not sink the bundle
            logger.warning(
                "[EVENT-SYNC] debug bundle: rule %s (%s) diagnostics failed: "
                "%s", rule.id, rule.name, redact_log_diagnostic(str(e)))
            rule_entry["error"] = _safe_failure_message(e)
        section["rules"].append(rule_entry)

    section["rule_count"] = len(section["rules"])
    return section


async def _build_debug_bundle() -> tuple[str, bytes]:
    """Build the debug bundle and return (filename, bytes).

    Pure work function — no HTTP / endpoint awareness. Used by the background
    worker dispatched from POST /debug-bundle.
    """
    logger.info("[AUTO-CREATE] Generating debug bundle")
    start = time.time()
    client = get_client()

    from csv_handler import generate_csv
    from log_utils import (
        get_persistent_log_policy,
        get_registered_sensitive_value_forms,
        get_ring_buffer_snapshot,
        snapshot_persistent_logs,
    )
    from models import ChannelPipelineRule
    from obfuscate import obfuscate_text, obfuscate_url, scrub_credential_values
    from routers.backup import APP_VERSION, _collect_credential_values
    from config import CONFIG_DIR as LOG_CONFIG_DIR
    from config import get_settings as get_config_settings

    # -- 0. Harvest the credential VALUES this instance holds ---------
    #
    # THE PRIMARY CREDENTIAL RULE IS BY VALUE, NOT BY URL SHAPE (bead …-d0hoc).
    # This must run BEFORE anything is obfuscated, because every later scrub
    # takes these values as input. The shape rule in ``obfuscate.py`` is a
    # fallback for credentials no account record holds; on its own it is the
    # rule that shipped 316 copies of a real username and password in a bundle
    # that looked obfuscated, because it was anchored on a path shape
    # Dispatcharr does not emit.
    #
    # ``_collect_credential_values`` is the backup artifact's harvester, reused
    # verbatim so the two redactors cannot drift on what counts as a credential:
    # a new credential-bearing key added to either denylist starts contributing
    # its value to BOTH artifacts automatically.
    m3u_accounts: list = []
    m3u_accounts_fetched = False
    try:
        m3u_accounts = await client.get_m3u_accounts() or []
        m3u_accounts_fetched = True
    except Exception:
        logger.warning(
            "[AUTO-CREATE] Debug bundle: could not fetch M3U accounts; the "
            "value-based credential rule is DEGRADED for this bundle and only "
            "the URL-shape fallback applies"
        )
    epg_sources: list = []
    try:
        epg_sources = await client.get_epg_sources() or []
    except Exception as epg_lookup_err:
        logger.warning(
            "[AUTO-CREATE] Debug bundle: could not fetch EPG sources (%s); EPG "
            "credential values are not known to the value-based rule",
            redact_log_diagnostic(str(epg_lookup_err)),
        )
    settings_obj = get_config_settings()
    settings_dict = settings_obj.model_dump()
    known_secrets, known_identities = _collect_credential_values({
        "m3u_accounts": m3u_accounts,
        "epg_sources": epg_sources,
        "settings": settings_dict,
    })
    registered_sensitive_forms = get_registered_sensitive_value_forms()

    def scrub_url(value: str) -> str:
        return obfuscate_url(value, known_secrets, known_identities)

    def scrub_log_line(value: str) -> str:
        return obfuscate_text(value, known_secrets, known_identities)

    def scrub_member(value: str) -> str:
        return scrub_credential_values(value, known_secrets, known_identities)

    # -- 0b. Profile-reconcile inputs --------------------------------
    # Keep the non-collapsed account rows alongside the deterministic winners:
    # either view alone hides cross-account selection conflicts. The account
    # rows come from the credential harvest above; the collapse helper receives
    # that same list so it does not refetch the accounts.
    per_account_group_settings = []
    if not m3u_accounts_fetched:
        # Do not serialize unavailable source data as authoritative empty views.
        # Keep the message fixed because the failed response may echo a credential
        # value that the step-0 harvest could not learn and therefore cannot scrub.
        m3u_group_settings_data = {
            "source_available": False,
            "error": "M3U account source unavailable",
        }
    else:
        for account in m3u_accounts:
            for setting in account.get("channel_groups", []):
                per_account_group_settings.append({
                    **setting,
                    "m3u_account_id": account.get("id"),
                    "m3u_account_name": account.get("name", ""),
                })
        m3u_group_settings_data = {
            "source_available": True,
            "per_account": per_account_group_settings,
            "collapsed": {},
        }
        try:
            m3u_group_settings_data["collapsed"] = (
                await client.get_all_m3u_group_settings(m3u_accounts) or {}
            )
        except Exception as e:  # noqa: BLE001 — diagnostics must fail soft
            logger.warning(
                "[AUTO-CREATE] Debug bundle: could not derive collapsed M3U "
                "group settings: %s",
                redact_log_diagnostic(str(e)),
            )
            m3u_group_settings_data["error"] = _safe_failure_message(e)
    m3u_group_settings_str = json.dumps(
        m3u_group_settings_data, indent=2, default=str
    )

    channel_profiles_data = {"profiles": []}
    try:
        profiles = await client.get_channel_profiles() or []
        channel_profiles_data["profiles"] = [
            {"id": profile.get("id"), "name": profile.get("name", "")}
            for profile in profiles
        ]
    except Exception as e:  # noqa: BLE001 — diagnostics must fail soft
        logger.warning(
            "[AUTO-CREATE] Debug bundle: could not fetch channel profiles: %s",
            redact_log_diagnostic(str(e)),
        )
        channel_profiles_data["error"] = _safe_failure_message(e)
    channel_profiles_str = json.dumps(channel_profiles_data, indent=2, default=str)

    # -- 1. Fetch channels and groups from Dispatcharr ----------------
    all_channels, channels_report = await _fetch_all_channels(client)
    groups = await client.get_channel_groups() or []
    group_lookup = {g.get("id"): g.get("name", "") for g in groups}

    # -- 2. channels.json — channels with streams and stats -----------
    all_stream_ids: set = set()
    for ch in all_channels:
        all_stream_ids.update(ch.get("streams", []))

    stream_ids_list = list(all_stream_ids)
    stream_detail_lookup, streams_report = await _fetch_stream_details(
        client, stream_ids_list, scrub_url
    )

    # Load stream stats from DB
    from models import StreamStats
    stats_session = get_session()
    try:
        stats_records = stats_session.query(StreamStats).filter(
            StreamStats.stream_id.in_(stream_ids_list)
        ).all() if stream_ids_list else []
        stream_stats_lookup = {s.stream_id: s for s in stats_records}
    finally:
        stats_session.close()

    # Build channels with embedded stream info, sorted by channel_number
    channels_json_data = []
    for ch in sorted(all_channels, key=lambda c: c.get("channel_number", 0) or 0):
        stream_ids = ch.get("streams", [])
        streams_data = []
        for position, sid in enumerate(stream_ids, start=1):
            detail = stream_detail_lookup.get(sid, {})
            stat = stream_stats_lookup.get(sid)
            stream_entry = {
                "id": sid,
                "position": position,
                "name": detail.get("name", ""),
                "m3u_account_id": detail.get("m3u_account_id"),
                "url": detail.get("url", ""),
            }
            if stat:
                stream_entry["stats"] = {
                    "probe_status": stat.probe_status,
                    "resolution": stat.resolution,
                    "fps": stat.fps,
                    "video_codec": stat.video_codec,
                    "audio_codec": stat.audio_codec,
                    "audio_channels": stat.audio_channels,
                    "bitrate": stat.bitrate,
                    "video_bitrate": stat.video_bitrate,
                    "is_black_screen": stat.is_black_screen or False,
                    "is_low_fps": stat.is_low_fps or False,
                    "is_low_bitrate": stat.is_low_bitrate or False,
                    "is_unstable": stat.is_unstable,
                    "is_stalled": stat.is_stalled or False,
                    "consecutive_failures": stat.consecutive_failures or 0,
                    "last_probed": stat.last_probed.isoformat() + "Z" if stat.last_probed else None,
                }
            streams_data.append(stream_entry)

        channels_json_data.append({
            "id": ch.get("id"),
            "name": ch.get("name", ""),
            "channel_number": ch.get("channel_number"),
            "channel_group_name": group_lookup.get(ch.get("channel_group_id"), ""),
            "stream_count": len(stream_ids),
            "streams": streams_data,
        })
    channels_json_str = json.dumps(channels_json_data, indent=2)

    # -- 3. channels.csv — full export with obfuscated URLs -----------
    csv_channels = []
    for ch in sorted(all_channels, key=lambda c: c.get("channel_number", 0) or 0):
        stream_ids = ch.get("streams", [])
        stream_urls = [
            stream_detail_lookup.get(sid, {}).get("url", "")
            for sid in stream_ids
            if stream_detail_lookup.get(sid, {}).get("url")
        ]
        csv_channels.append({
            "channel_number": ch.get("channel_number"),
            "name": ch.get("name", ""),
            "group_name": group_lookup.get(ch.get("channel_group_id"), ""),
            "tvg_id": ch.get("tvg_id", ""),
            "gracenote_id": ch.get("tvc_guide_stationid", ""),
            "logo_url": "",
            "stream_urls": ";".join(stream_urls),
        })
    csv_content = generate_csv(csv_channels)

    # -- 4. rules.yaml — reuse export logic --------------------------
    import yaml
    session = get_session()
    try:
        rules = session.query(ChannelPipelineRule).order_by(
            ChannelPipelineRule.priority
        ).all()

        # Reuses the accounts fetched in step 0 for the credential harvest —
        # one upstream call, not two, and the same records feed both uses.
        m3u_id_to_name = {}
        if m3u_accounts_fetched:
            m3u_id_to_name = {
                a["id"]: a["name"] for a in m3u_accounts if "id" in a
            }
        else:
            # M3U-name lookup is decorative for the YAML export — when it
            # fails we still export rules with raw m3u_account_ids and the
            # operator can re-import on a host with M3U access.
            logger.warning(
                "[AUTO-CREATE-EXPORT] Could not fetch M3U accounts for name "
                "resolution; exporting raw m3u_account_ids"
            )

        export_rules = {
            "version": 1,
            "exported_at": datetime.utcnow().isoformat() + "Z",
            "rules": [],
        }
        for rule in rules:
            rule_dict = {
                "name": rule.name,
                "description": rule.description,
                "enabled": rule.enabled,
                "priority": rule.priority,
                "m3u_account_id": rule.m3u_account_id,
                "m3u_account_name": m3u_id_to_name.get(rule.m3u_account_id),
                "target_group_id": rule.target_group_id,
                "target_group_name": group_lookup.get(rule.target_group_id),
                "conditions": rule.get_conditions(),
                "actions": rule.get_actions(),
                "run_on_refresh": rule.run_on_refresh,
                "stop_on_first_match": rule.stop_on_first_match,
                "sort_field": rule.sort_field,
                "sort_order": rule.sort_order or "asc",
                "sort_regex": rule.sort_regex,
                "stream_sort_field": rule.stream_sort_field,
                "stream_sort_order": rule.stream_sort_order or "asc",
                "normalization_group_ids": rule.get_normalization_group_ids(),
                "skip_struck_streams": rule.skip_struck_streams or False,
                "probe_on_sort": rule.probe_on_sort or False,
                "orphan_action": rule.orphan_action or "delete",
            }
            for action in rule_dict["actions"]:
                gid = action.get("group_id")
                if gid is not None and gid in group_lookup:
                    action["group_name"] = group_lookup[gid]
            export_rules["rules"].append(rule_dict)

        rule_count = len(rules)
        # safe_dump: /rules/analyze/from-bundle reads this member back with the
        # bounded safe loader (…-zmcuc).
        yaml_content = yaml.safe_dump(export_rules, default_flow_style=False, sort_keys=False)
    finally:
        session.close()

    # -- 5. settings.json — user settings with secrets redacted -------
    # ``settings_dict`` was materialized in step 0 (its credential values are an
    # input to the value-based rule) and is redacted in place here.
    # Import the canonical credential-field set from the backup router so the
    # two redactors can never drift (bd-jmi1c P0-1 / bd-46g4t). Prior to this
    # the local tuple omitted both the Dispatcharr ``api_key`` (legacy, leak
    # since v0.16.0-0004) and the new ``dispatcharr_api_key`` field.
    from routers.backup import _SETTINGS_CREDENTIAL_FIELDS as _BACKUP_CREDS
    # Redact sensitive fields, using the backup router's
    # ``_SETTINGS_CREDENTIAL_FIELDS`` verbatim.
    #
    # This used to append a local ``_DEBUG_BUNDLE_EXTRA = ("discord_webhook_url",
    # "telegram_chat_id")`` with the note that those two "aren't credential-class
    # in the backup contract but are still PII". That note described a real
    # defect rather than a real distinction: bead …-9kwzp.9 established that the
    # backup contract must redact them too (they are the ``9ej7f`` read-redaction
    # partition, withheld from the MCP principal on GET /api/settings), and
    # ``_SETTINGS_CREDENTIAL_FIELDS`` now derives them from
    # ``config.ADMIN_ONLY_READ_REDACTED_FIELDS``. The local extension is gone so
    # this bundle cannot drift from the artifact contract in either direction —
    # note the debug bundle was the STRICTER of the two, which is exactly how the
    # backup-side gap stayed invisible.
    _REDACTED = "***REDACTED***"
    for key in _BACKUP_CREDS:
        if settings_dict.get(key):
            settings_dict[key] = _REDACTED
    # Redact Dispatcharr URL credentials (keep host/port for debugging)
    if settings_dict.get("url"):
        from urllib.parse import urlparse, urlunparse
        parsed = urlparse(settings_dict["url"])
        if parsed.username or parsed.password:
            clean = parsed._replace(netloc=f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname)
            settings_dict["url"] = urlunparse(clean)
    if settings_dict.get("username"):
        settings_dict["username"] = _REDACTED
    settings_json_str = json.dumps(settings_dict, indent=2)

    # -- 6. task_schedules.json — scheduled task configuration --------
    # vkktd.2: the child ``task_schedules`` rows carry an ``enabled`` that is
    # ALWAYS seeded True; FIRING is gated by BOTH that child flag AND the PARENT
    # ``scheduled_tasks.enabled`` (task_engine requires both). Exporting only the
    # child made a gated-OFF task read "enabled: true" in the bundle and cost a
    # multi-hour diagnosis. Annotate every schedule with the parent gate and an
    # explicit ``effective_enabled = parent.enabled AND child.enabled`` so the
    # real firing gate is unambiguous, and keep the frozen next_run_at / null
    # last_run_at (already in to_dict) as the corroborating "never fired" signal.
    from models import TaskSchedule, ScheduledTask
    sched_session = get_session()
    try:
        parent_enabled_by_task = {
            row.task_id: row.enabled
            for row in sched_session.query(
                ScheduledTask.task_id, ScheduledTask.enabled
            ).all()
        }
        schedules = sched_session.query(TaskSchedule).order_by(
            TaskSchedule.task_id, TaskSchedule.id
        ).all()
        schedules_data = []
        for s in schedules:
            d = s.to_dict()
            parent_enabled = parent_enabled_by_task.get(s.task_id)
            # ``enabled`` from to_dict() is the CHILD schedule flag. Expose it
            # under an unambiguous alias plus the parent gate and the effective
            # (firing) gate. ``effective_enabled`` is None only when the parent
            # scheduled_tasks row is missing (state can't be determined).
            d["child_schedule_enabled"] = s.enabled
            d["parent_task_enabled"] = parent_enabled
            d["effective_enabled"] = (
                bool(parent_enabled) and bool(s.enabled)
                if parent_enabled is not None else None
            )
            schedules_data.append(d)
    finally:
        sched_session.close()
    task_schedules_str = json.dumps(schedules_data, indent=2)

    # -- 6b. normalization_rules.yaml — group + rule definitions ------
    # The auto-creation rules above reference normalization_group_ids (e.g.
    # [1,2,5,6,7,8]); without the group definitions we can't reason about
    # what normalize() actually does to a stream name. Capture all groups
    # with their rules nested in priority order. Strip ids/timestamps from
    # the rule body — they aren't useful for diagnosis and add noise — but
    # keep the group id so the cross-reference from rules.yaml resolves.
    from models import NormalizationRule, NormalizationRuleGroup
    norm_session = get_session()
    try:
        groups_q = norm_session.query(NormalizationRuleGroup).order_by(
            NormalizationRuleGroup.priority, NormalizationRuleGroup.id
        ).all()
        rules_by_group: dict[int, list] = {}
        for r in norm_session.query(NormalizationRule).order_by(
            NormalizationRule.group_id, NormalizationRule.priority, NormalizationRule.id
        ).all():
            rules_by_group.setdefault(r.group_id, []).append(r)

        norm_export = {
            "version": 1,
            "exported_at": datetime.utcnow().isoformat() + "Z",
            "groups": [],
        }
        for g in groups_q:
            group_rules = []
            for r in rules_by_group.get(g.id, []):
                rule_dict = {
                    "name": r.name,
                    "description": r.description,
                    "enabled": r.enabled,
                    "priority": r.priority,
                    "condition_type": r.condition_type,
                    "condition_value": r.condition_value,
                    "case_sensitive": r.case_sensitive,
                    "tag_group_id": r.tag_group_id,
                    "tag_match_position": r.tag_match_position,
                    "require_delimiter": r.require_delimiter,
                    "tag_group_name": r.tag_group.name if r.tag_group else None,
                    "conditions": r.get_conditions(),
                    "condition_logic": r.condition_logic,
                    "action_type": r.action_type,
                    "action_value": r.action_value,
                    "else_action_type": r.else_action_type,
                    "else_action_value": r.else_action_value,
                    "stop_processing": r.stop_processing,
                    "is_builtin": r.is_builtin,
                }
                group_rules.append(rule_dict)
            norm_export["groups"].append({
                "id": g.id,  # Kept so auto-creation rules' normalization_group_ids resolve.
                "name": g.name,
                "description": g.description,
                "enabled": g.enabled,
                "priority": g.priority,
                "is_builtin": g.is_builtin,
                "rule_count": len(group_rules),
                "rules": group_rules,
            })
        norm_group_count = len(groups_q)
        norm_rule_count = sum(len(v) for v in rules_by_group.values())
    finally:
        norm_session.close()
    norm_yaml_content = yaml.safe_dump(norm_export, default_flow_style=False, sort_keys=False, allow_unicode=True)

    # -- 7. channel_groups_diagnostic.json — Channel Manager mismatch diagnosis
    # Run BEFORE logs.txt is captured so [GROUPS-DIAG] lines land in the log dump too.
    from routers.channel_groups import build_channel_groups_diagnostic
    try:
        cg_diagnostic = build_channel_groups_diagnostic(groups, all_channels)
        cg_diagnostic_str = json.dumps(cg_diagnostic, indent=2, default=str)
    except Exception as e:
        logger.warning(
            "[AUTO-CREATE] Debug bundle: channel groups diagnostic failed: %s",
            redact_log_diagnostic(str(e)),
        )
        cg_diagnostic_str = json.dumps({"error": _safe_failure_message(e)})

    # -- 7b. event_sync_matching.json — per-rule matching diagnostics (bead
    # 03nji). Runs the ZERO-WRITE resolver for every enabled event_sync rule so
    # a user hitting a matching problem can export a bundle that PROVES OUT what
    # the matcher decided (parse/score/band/disposition/reject reason per
    # stream). Runs BEFORE logs.txt so its [EVENT-SYNC] lines land in the dump.
    try:
        event_sync_matching = await _build_event_sync_matching_section(client)
    except Exception as e:  # noqa: BLE001 — never sink the whole bundle
        logger.warning(
            "[AUTO-CREATE] Debug bundle: event_sync matching section failed: %s",
            redact_log_diagnostic(str(e)))
        event_sync_matching = {"error": _safe_failure_message(e), "rules": []}
    event_sync_matching_str = json.dumps(event_sync_matching, indent=2, default=str)
    event_sync_rule_count = len(event_sync_matching.get("rules", []))

    # -- 8. logs — persistent rotating set, ring fallback ------------
    applied_log_policy = get_persistent_log_policy()
    applied_log_max_bytes = (
        applied_log_policy.max_bytes
        if applied_log_policy is not None
        else settings_obj.backend_log_file_max_bytes
    )
    applied_log_backup_count = (
        applied_log_policy.backup_count
        if applied_log_policy is not None
        else settings_obj.backend_log_file_backup_count
    )
    persistent_snapshot = await asyncio.to_thread(
        snapshot_persistent_logs,
        LOG_CONFIG_DIR,
        backup_count=applied_log_backup_count,
        max_total_bytes=_DEBUG_BUNDLE_LOG_BYTES_LIMIT,
    )
    ring_snapshot = get_ring_buffer_snapshot()

    def collect_log_members() -> tuple[list[tuple[str, str]], list[dict]]:
        persistent_text = "\n".join(
            source.data.decode("utf-8", errors="replace").rstrip("\n")
            for source in persistent_snapshot.files
            if source.data
        )
        ring_text = "\n".join(ring_snapshot.lines)

        def finalized_log_text(text: str) -> str:
            # Apply producer-level obfuscation and the final literal-value sweep
            # before measuring metadata. _add_tar_entry repeats it idempotently.
            scrubbed_lines = (
                scrub_log_line(line.rstrip("\r\n")) for line in io.StringIO(text)
            )
            scrubbed = scrub_member("\n".join(scrubbed_lines))
            for form in registered_sensitive_forms:
                scrubbed = scrubbed.replace(form, "***REDACTED***")
            return scrubbed

        contents: list[tuple[str, str]] = []
        members: list[dict] = []
        rotation_settings = {
            "max_bytes": applied_log_max_bytes,
            "backup_count": applied_log_backup_count,
        }
        if persistent_text:
            logs_text = finalized_log_text(persistent_text)
            source_files = [source.name for source in persistent_snapshot.files]
            degraded_reason = persistent_snapshot.reason
            if degraded_reason is None and persistent_snapshot.handler_degraded:
                degraded_reason = "persistent_handler_degraded"
            degraded = persistent_snapshot.incomplete or persistent_snapshot.handler_degraded
            contents.append(("logs.txt", logs_text))
            members.append(
                _log_member_metadata(
                    member="logs.txt",
                    source="rotating_files",
                    source_files=source_files,
                    text=logs_text,
                    **rotation_settings,
                    truncated=(
                        persistent_snapshot.incomplete
                        or persistent_snapshot.rotation_saturated
                        or persistent_snapshot.byte_limit_reached
                    ),
                    saturated=persistent_snapshot.rotation_saturated,
                    fallback_reason=degraded_reason if degraded else None,
                    possible_overlap=True if degraded else None,
                )
            )
            if degraded:
                finalized_ring_text = finalized_log_text(ring_text)
                contents.append(("logs-ring-fallback.txt", finalized_ring_text))
                members.append(
                    _log_member_metadata(
                        member="logs-ring-fallback.txt",
                        source="ring_buffer",
                        source_files=[],
                        text=finalized_ring_text,
                        **rotation_settings,
                        truncated=ring_snapshot.overwrite_count > 0,
                        saturated=ring_snapshot.saturated,
                        overwrite_count=ring_snapshot.overwrite_count,
                        fallback_reason=degraded_reason or "persistent_snapshot_degraded",
                        possible_overlap=True,
                    )
                )
        else:
            logs_text = finalized_log_text(ring_text)
            if persistent_snapshot.reason is not None:
                fallback_reason = persistent_snapshot.reason
            elif persistent_snapshot.handler_degraded:
                fallback_reason = "persistent_logging_unavailable"
            else:
                fallback_reason = "no_persisted_log_files"
            contents.append(("logs.txt", logs_text))
            members.append(
                _log_member_metadata(
                    member="logs.txt",
                    source="ring_buffer",
                    source_files=[],
                    text=logs_text,
                    **rotation_settings,
                    truncated=ring_snapshot.overwrite_count > 0,
                    saturated=ring_snapshot.saturated,
                    overwrite_count=ring_snapshot.overwrite_count,
                    fallback_reason=fallback_reason,
                    possible_overlap=False,
                )
            )
        return contents, members

    log_member_contents, log_members = await asyncio.to_thread(collect_log_members)

    # -- 9. manifest.json --------------------------------------------
    total_streams = len(all_stream_ids)
    probed_success = sum(1 for s in stream_stats_lookup.values() if s.probe_status == "success")
    probed_failed = sum(1 for s in stream_stats_lookup.values() if s.probe_status in ("failed", "timeout"))
    black_screen_count = sum(1 for s in stream_stats_lookup.values() if s.is_black_screen)
    low_fps_count = sum(1 for s in stream_stats_lookup.values() if s.is_low_fps)

    # data_completeness (bd-59x51): whether every upstream page/batch came back.
    # When False, the channel/stream data above is PARTIAL — a reader must not
    # treat counts as authoritative. This is surfaced so a slow Dispatcharr that
    # timed out some pages yields a usable, honestly-labelled bundle instead of
    # a hard failure right when diagnostics are most needed.
    data_complete = bool(channels_report.get("complete")) and bool(streams_report.get("complete"))

    manifest = {
        "ecm_version": APP_VERSION,
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "channel_count": len(all_channels),
        "rule_count": rule_count,
        "group_count": len(groups),
        "stream_count": total_streams,
        "normalization_group_count": norm_group_count,
        "normalization_rule_count": norm_rule_count,
        "event_sync_rule_count": event_sync_rule_count,
        "m3u_group_setting_count": len(per_account_group_settings),
        "channel_profile_count": len(channel_profiles_data["profiles"]),
        "log_members": log_members,
        "data_completeness": {
            "complete": data_complete,
            "channels": channels_report,
            "streams": streams_report,
        },
        # bead …-d0hoc: state what the credential scrub could actually do, so a
        # reader is never left inferring safety from the fact that hostnames
        # look replaced. COUNTS ONLY — putting the values here would be the
        # leak this exists to close. ``value_rule_active`` False means the
        # upstream account fetch failed and only the URL-shape fallback ran.
        "credential_scrub": {
            "value_rule_active": bool(known_secrets),
            "known_credential_values": len(known_secrets) + len(known_identities),
            "m3u_accounts_fetched": m3u_accounts_fetched,
            "epg_sources_fetched": bool(epg_sources),
        },
        "stream_stats": {
            "probed_success": probed_success,
            "probed_failed": probed_failed,
            "unprobed": total_streams - probed_success - probed_failed,
            "black_screen": black_screen_count,
            "low_fps": low_fps_count,
            "low_bitrate": sum(1 for s in stream_stats_lookup.values() if s.is_low_bitrate),
            "unstable": sum(1 for s in stream_stats_lookup.values() if s.is_unstable),
            "stalled": sum(1 for s in stream_stats_lookup.values() if s.is_stalled),
        },
    }
    manifest_str = json.dumps(manifest, indent=2)
    if not data_complete:
        logger.warning(
            "[AUTO-CREATE] Debug bundle is PARTIAL — channels: %s, streams: %s",
            channels_report, streams_report,
        )

    # -- 10. Pack into tar.gz ----------------------------------------
    #
    # EVERY member goes through ``scrub_member`` — the literal value sweep — on
    # its way into the archive. This is the stage that makes the invariant a
    # property of the ARTIFACT rather than a property each producer has to
    # remember: a member added later inherits the scrub whether or not its
    # author thought about credentials, which is exactly the assumption that
    # failed in bead …-d0hoc.
    def pack_bundle() -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            _add_tar_entry(tf, "channels.json", channels_json_str, scrub_member)
            _add_tar_entry(tf, "channels.csv", csv_content, scrub_member)
            _add_tar_entry(tf, "rules.yaml", yaml_content, scrub_member)
            _add_tar_entry(tf, "normalization_rules.yaml", norm_yaml_content, scrub_member)
            _add_tar_entry(tf, "settings.json", settings_json_str, scrub_member)
            _add_tar_entry(tf, "task_schedules.json", task_schedules_str, scrub_member)
            _add_tar_entry(tf, "channel_groups_diagnostic.json", cg_diagnostic_str, scrub_member)
            _add_tar_entry(tf, "event_sync_matching.json", event_sync_matching_str, scrub_member)
            _add_tar_entry(tf, "m3u_group_settings.json", m3u_group_settings_str, scrub_member)
            _add_tar_entry(tf, "channel_profiles.json", channel_profiles_str, scrub_member)
            for log_member_name, log_member_text in log_member_contents:
                _add_tar_entry(tf, log_member_name, log_member_text, scrub_member)
            _add_tar_entry(tf, "manifest.json", manifest_str, scrub_member)
        return buf.getvalue()

    payload = await asyncio.to_thread(pack_bundle)

    elapsed_ms = (time.time() - start) * 1000
    filename = f"ecm-debug-bundle-{datetime.utcnow():%Y%m%d-%H%M%S}.tar.gz"
    logger.info(
        "[AUTO-CREATE] Debug bundle generated in %.1fms (%s channels, %s rules, %s bytes)",
        elapsed_ms, len(all_channels), rule_count, len(payload),
    )
    return filename, payload


async def _run_debug_bundle_job(job_id: str) -> None:
    """Worker: build the bundle and store the result on the job row.

    Wrapped in try/except so failures land on the job (status='failed' +
    error) instead of vanishing into the asyncio task void. Mirrors the
    bd-enfsy supervision shape but specialized for the in-memory job dict.
    """
    job = _DEBUG_BUNDLE_JOBS.get(job_id)
    if job is None:
        logger.warning("[AUTO-CREATE] Debug bundle job %s missing before start", job_id)
        return
    try:
        filename, payload = await _build_debug_bundle()
        # The path exists before the write starts (bead pdkke). A cancellation
        # here does not stop the write, which is shielded so the worker thread
        # always runs and closes the descriptor; the path is removed now.
        # Otherwise the file was left in the temp directory with nothing
        # holding its name.
        descriptor, artifact_path = _allocate_debug_bundle_file()
        try:
            await asyncio.shield(asyncio.to_thread(
                _write_debug_bundle_file, descriptor, artifact_path, payload,
            ))
        except (Exception, asyncio.CancelledError):
            try:
                os.unlink(artifact_path)
            except FileNotFoundError:
                # The failed write already removed it.
                pass
            raise
        payload_size = len(payload)
        del payload
        if _DEBUG_BUNDLE_JOBS.get(job_id) is not job:
            os.unlink(artifact_path)
            return
        job.filename = filename
        job.artifact_path = artifact_path
        job.status = "completed"
        job.completed_at = time.time()
        logger.info(
            "[AUTO-CREATE] Debug bundle job %s completed (%s bytes)",
            job_id, payload_size,
        )
    except asyncio.CancelledError:
        job.status = "failed"
        job.error = "Background task cancelled"
        job.completed_at = time.time()
        logger.warning("[AUTO-CREATE] Debug bundle job %s cancelled", job_id)
        raise
    except Exception as e:  # noqa: BLE001 — supervisor must catch broadly
        job.status = "failed"
        job.error = _safe_failure_message(e)
        job.completed_at = time.time()
        logger.error(
            "[AUTO-CREATE] Debug bundle job %s failed: %s", job_id, redact_exception(e)
        )
    finally:
        if job.completed_at is not None and _DEBUG_BUNDLE_JOBS.get(job_id) is job:
            _schedule_debug_bundle_expiry(job_id, job)


@router.post("/debug-bundle", status_code=202)
async def start_debug_bundle(
    admin=Depends(require_authenticated_human_admin),
):
    """Enqueue debug-bundle generation; return job id for polling (bd-cns7j).

    Generation walks the full catalog from Dispatcharr and was previously
    inline in the request, which timed out on large installs (>~10K channels).
    The work now runs in a supervised background task; the client polls
    ``GET /api/auto-creation/debug-bundle/{job_id}`` until the artifact is
    available.
    """
    _prune_old_debug_bundle_jobs()
    await asyncio.to_thread(sweep_orphaned_debug_bundles)
    owner_key = _debug_bundle_principal_key(admin)
    for existing_job_id, existing_job in _DEBUG_BUNDLE_JOBS.items():
        if existing_job.status == "running":
            if existing_job.owner_key != owner_key:
                raise HTTPException(
                    status_code=409,
                    detail="A debug bundle generation is already in progress",
                )
            return JSONResponse(
                status_code=202,
                content={
                    "job_id": existing_job_id,
                    "status": "running",
                    "message": "Debug bundle generation already in progress",
                },
            )
    _bound_debug_bundle_job_retention()
    job_id = uuid.uuid4().hex
    job = _DebugBundleJob(owner_key)
    _DEBUG_BUNDLE_JOBS[job_id] = job

    task = asyncio.create_task(
        _run_debug_bundle_job(job_id),
        name=f"debug-bundle-{job_id}",
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)

    logger.info("[AUTO-CREATE] Debug bundle job %s enqueued", job_id)
    return JSONResponse(
        status_code=202,
        content={
            "job_id": job_id,
            "status": "running",
            "message": "Debug bundle generation started; poll /api/channel-pipeline/debug-bundle/{job_id} for status",
        },
    )


@router.get("/debug-bundle/{job_id}")
async def get_debug_bundle(
    job_id: str,
    admin=Depends(require_authenticated_human_admin),
):
    """Poll/download a debug-bundle job (bd-cns7j).

    - ``running``  → 200 with ``{job_id, status: "running"}``
    - ``failed``   → 200 with ``{job_id, status: "failed", error}``
    - ``completed`` → ``application/gzip`` attachment; the job is evicted on read
    - missing job  → 404
    """
    job = _DEBUG_BUNDLE_JOBS.get(job_id)
    if job is None or job.owner_key != _debug_bundle_principal_key(admin):
        raise HTTPException(status_code=404, detail="Debug bundle job not found")
    if job.status == "running":
        return {"job_id": job_id, "status": "running"}
    if job.status == "failed":
        return {"job_id": job_id, "status": "failed", "error": job.error or "unknown error"}
    # completed
    filename = job.filename or "ecm-debug-bundle.tar.gz"
    if job.artifact_path is None:
        raise HTTPException(status_code=500, detail="Debug bundle artifact unavailable")
    return FileResponse(
        job.artifact_path,
        media_type="application/gzip",
        filename=filename,
        background=BackgroundTask(_remove_debug_bundle_job, job_id),
    )


# =============================================================================
# Lint findings (bd-eio04.7) — read-only view of the startup migration scan.
# =============================================================================


@router.get("/lint-findings")
async def get_auto_creation_lint_findings():
    """Return the cached lint findings for auto-creation rules.

    See ``routers/normalization.py::get_normalization_lint_findings`` for
    semantics. Findings are scoped to ``rule_type='auto_creation'``.
    """
    logger.debug("[AUTO-CREATE] GET /lint-findings")
    try:
        from models import RuleLintFinding
        from tasks.rule_lint_scan import RULE_TYPE_AUTO_CREATION

        session = get_session()
        try:
            findings = session.query(RuleLintFinding).filter(
                RuleLintFinding.rule_type == RULE_TYPE_AUTO_CREATION
            ).order_by(RuleLintFinding.rule_id, RuleLintFinding.id).all()
            return {"findings": [f.to_dict() for f in findings]}
        finally:
            session.close()
    except Exception as e:
        logger.error("[AUTO-CREATE] Failed to get lint findings: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")

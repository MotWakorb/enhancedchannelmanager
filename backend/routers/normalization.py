"""
Normalization router — normalization rule management and testing endpoints.

Extracted from main.py (Phase 2 of v0.13.0 backend refactor).
"""
import asyncio
import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager
from threading import RLock
from typing import List, Literal, Optional

import yaml
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

import journal
import journal_residue
from auth import RequireAdminIfEnabled, ResolveIsMcpServicePrincipalIfEnabled
from auth.routes import limiter
from concurrency import run_cpu_bound
from log_utils import (
    redact_exception,
    redact_exception_text,
    stored_exception_text,
)
from config import get_settings
from database import get_database_url, get_session
from dispatcharr_client import get_client
from regex_lint import (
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

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/normalization", tags=["Normalization"])

# Every route that writes takes ``RequireAdminIfEnabled`` (bead
# enhancedchannelmanager-f88y3.8; the mapping CRUD and apply-to-channels were
# gated earlier). Reads, the export and the compute-only POSTs (``/test``,
# ``/test-batch``, ``/normalize``, ``/mappings/resolve``) stay open to any
# authenticated caller. The MCP service principal is admitted.

# Serialize local mapping CRUD; generic readers do not take this lock.
_mapping_lock = RLock()


@contextmanager
def _mapping_write_session():
    # A generic StaticPool session must not see or roll back a mapping's
    # uncommitted writes. NullPool closes this private connection on exit.
    engine = create_engine(get_database_url(), poolclass=NullPool)
    try:
        with Session(engine, autoflush=False) as session:
            yield session
    finally:
        engine.dispose()


class ChannelNameMappingRequest(BaseModel):
    preferred_name: str = Field(min_length=1, max_length=255)
    aliases: list[str] = Field(max_length=1000)

    @field_validator("preferred_name", "aliases")
    @classmethod
    def validate_names(cls, value):
        names = [value] if isinstance(value, str) else value
        for name in names:
            if not name.strip() or len(name) > 255 or any(ord(c) < 32 for c in name):
                raise ValueError("Names must be non-blank, single-line text of at most 255 characters")
        return value


@router.get("/mappings")
def get_channel_name_mappings():
    from models import ChannelNameMapping
    with _mapping_lock, get_session() as session:
        return {"mappings": [m.to_dict() for m in session.query(ChannelNameMapping).order_by(ChannelNameMapping.id).all()]}


def _save_channel_name_mapping(request: ChannelNameMappingRequest, mapping_id: int | None = None):
    from models import ChannelNameAlias, ChannelNameMapping
    with _mapping_lock, _mapping_write_session() as session:
        if mapping_id is not None:
            # First acquire SQLite's writer lock and delete the CURRENT set,
            # not an ORM collection that another writer may have replaced.
            session.query(ChannelNameAlias).filter_by(mapping_id=mapping_id).delete(synchronize_session=False)
        mapping = session.get(ChannelNameMapping, mapping_id) if mapping_id is not None else ChannelNameMapping()
        if mapping is None:
            raise HTTPException(404, "Mapping not found")
        # Reserve the preferred identity as well, making repeated resolution stable.
        names = {}
        for name in [request.preferred_name, *request.aliases]:
            names.setdefault(name.casefold(), name)
        try:
            mapping.preferred_name = request.preferred_name
            session.add(mapping)
            session.flush()
            mapping.aliases = [ChannelNameAlias(name=name, match_key=key) for key, name in names.items()]
            session.flush()
            result = mapping.to_dict()
            session.commit()
            return result
        except IntegrityError:
            session.rollback()
            raise HTTPException(409, "An alias or preferred name is already owned by another mapping")


@router.post("/mappings", status_code=201)
def create_channel_name_mapping(request: ChannelNameMappingRequest, _admin=RequireAdminIfEnabled):
    return _save_channel_name_mapping(request)


@router.put("/mappings/{mapping_id}")
def update_channel_name_mapping(mapping_id: int, request: ChannelNameMappingRequest, _admin=RequireAdminIfEnabled):
    return _save_channel_name_mapping(request, mapping_id)


@router.delete("/mappings/{mapping_id}", status_code=204)
def delete_channel_name_mapping(mapping_id: int, _admin=RequireAdminIfEnabled):
    from models import ChannelNameAlias, ChannelNameMapping
    with _mapping_lock, _mapping_write_session() as session:
        session.query(ChannelNameAlias).filter_by(mapping_id=mapping_id).delete(synchronize_session=False)
        mapping = session.get(ChannelNameMapping, mapping_id)
        if mapping is None:
            raise HTTPException(404, "Mapping not found")
        session.delete(mapping)
        session.commit()


# Request models
class CreateRuleGroupRequest(BaseModel):
    name: str
    description: Optional[str] = None
    enabled: bool = True
    priority: int = 0


class UpdateRuleGroupRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    enabled: Optional[bool] = None
    priority: Optional[int] = None


class CreateRuleRequest(BaseModel):
    group_id: int
    name: str
    description: Optional[str] = None
    enabled: bool = True
    priority: int = 0
    # Legacy single condition (optional if using compound conditions)
    condition_type: Optional[str] = None  # always, contains, starts_with, ends_with, regex, tag_group
    condition_value: Optional[str] = None
    case_sensitive: bool = False
    # Tag group condition (for condition_type='tag_group')
    tag_group_id: Optional[int] = None
    tag_match_position: Optional[str] = None  # 'prefix', 'suffix', or 'contains'
    # bd-0emgo.2: require a strong delimiter (':', '-', '|', '/') adjacent to the
    # matched tag rather than a bare space (only strip "NFL: X", keep "NFL X").
    require_delimiter: bool = False
    # Compound conditions (takes precedence over legacy fields if set)
    conditions: Optional[List[dict]] = None  # [{type, value, negate, case_sensitive}]
    condition_logic: str = "AND"  # "AND" or "OR"
    # Action configuration
    action_type: str  # remove, replace, regex_replace, strip_prefix, strip_suffix, normalize_prefix
    action_value: Optional[str] = None
    # Else action (executed when condition doesn't match)
    else_action_type: Optional[str] = None
    else_action_value: Optional[str] = None
    stop_processing: bool = False


class UpdateRuleRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    enabled: Optional[bool] = None
    priority: Optional[int] = None
    # Legacy single condition
    condition_type: Optional[str] = None
    condition_value: Optional[str] = None
    case_sensitive: Optional[bool] = None
    # Tag group condition
    tag_group_id: Optional[int] = None
    tag_match_position: Optional[str] = None
    # bd-0emgo.2: per-rule strong-delimiter requirement (league strip).
    require_delimiter: Optional[bool] = None
    # Compound conditions
    conditions: Optional[List[dict]] = None
    condition_logic: Optional[str] = None
    # Action configuration
    action_type: Optional[str] = None
    action_value: Optional[str] = None
    # Else action
    else_action_type: Optional[str] = None
    else_action_value: Optional[str] = None
    stop_processing: Optional[bool] = None


class TestRuleRequest(BaseModel):
    text: str
    condition_type: str
    condition_value: Optional[str] = None
    case_sensitive: bool = False
    stop_processing: bool = False
    # Tag group condition
    tag_group_id: Optional[int] = None
    tag_match_position: Optional[str] = None  # 'prefix', 'suffix', or 'contains'
    # bd-0emgo.2: strong-delimiter requirement for the tag match.
    require_delimiter: bool = False
    # Compound conditions (takes precedence if set)
    conditions: Optional[List[dict]] = None  # [{type, value, negate, case_sensitive}]
    condition_logic: str = "AND"  # "AND" or "OR"
    action_type: str
    action_value: Optional[str] = None
    # Else action
    else_action_type: Optional[str] = None
    else_action_value: Optional[str] = None


class TestRulesBatchRequest(BaseModel):
    texts: list[str]


@router.post("/mappings/resolve")
def resolve_channel_name_mappings(request: TestRulesBatchRequest):
    from normalization_engine import get_normalization_engine
    with get_session() as session:
        engine = get_normalization_engine(session)
        return {"results": [{"original": name, "preferred_name": engine.resolve_preferred_name(name)}
                            for name in dict.fromkeys(request.texts)]}


class ReorderRulesRequest(BaseModel):
    rule_ids: list[int]  # Rules in new priority order


class ReorderGroupsRequest(BaseModel):
    group_ids: list[int]  # Groups in new priority order


class ApplyChannelAction(BaseModel):
    """Per-channel action override for apply-to-channels execute mode.

    ``action`` is constrained to a Literal so invalid inputs are rejected by
    FastAPI/Pydantic at the request boundary with HTTP 422 — the endpoint
    itself only surfaces semantic/runtime errors (e.g., "target channel not
    found", "rename would collide") in the ``errors[]`` list of its response.
    """
    channel_id: int
    action: Literal["rename", "merge", "skip"]
    merge_target_id: Optional[int] = None


class ApplyToChannelsRequest(BaseModel):
    """Request body for POST /api/normalization/apply-to-channels.

    When ``dry_run`` is true (default), the endpoint returns the diff without
    mutating anything. When ``dry_run`` is false, ``actions`` is consulted
    per-channel to decide whether to rename, merge, or skip.
    """
    actions: Optional[List[ApplyChannelAction]] = None
    plan_id: Optional[str] = None
    plan_hash: Optional[str] = None


@router.get("/rules")
async def get_all_normalization_rules():
    """Get all normalization rules organized by group."""
    logger.debug("[NORMALIZE] GET /rules")
    try:
        from normalization_engine import get_normalization_engine
        session = get_session()
        try:
            engine = get_normalization_engine(session)
            rules = engine.get_all_rules()
            return {"groups": rules}
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to get normalization rules: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/groups")
async def get_normalization_groups():
    """Get all normalization rule groups."""
    logger.debug("[NORMALIZE] GET /groups")
    try:
        from models import NormalizationRuleGroup
        session = get_session()
        try:
            groups = session.query(NormalizationRuleGroup).order_by(
                NormalizationRuleGroup.priority
            ).all()
            return {"groups": [g.to_dict() for g in groups]}
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to get normalization groups: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/groups")
async def create_normalization_group(
    request: CreateRuleGroupRequest, _admin=RequireAdminIfEnabled,
):
    """Create a new normalization rule group."""
    logger.debug("[NORMALIZE] POST /groups - name=%s", request.name)
    try:
        from models import NormalizationRuleGroup
        session = get_session()
        try:
            group = NormalizationRuleGroup(
                name=request.name,
                description=request.description,
                enabled=request.enabled,
                priority=request.priority,
                is_builtin=False
            )
            session.add(group)
            session.commit()
            session.refresh(group)
            logger.info("[NORMALIZE] Created group id=%s name=%s", group.id, group.name)
            return group.to_dict()
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to create normalization group: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/groups/{group_id}")
async def get_normalization_group(group_id: int):
    """Get a normalization rule group by ID."""
    logger.debug("[NORMALIZE] GET /groups/%s", group_id)
    try:
        from models import NormalizationRuleGroup, NormalizationRule
        session = get_session()
        try:
            group = session.query(NormalizationRuleGroup).filter(
                NormalizationRuleGroup.id == group_id
            ).first()
            if not group:
                raise HTTPException(status_code=404, detail="Group not found")

            # Include rules in response
            rules = session.query(NormalizationRule).filter(
                NormalizationRule.group_id == group_id
            ).order_by(NormalizationRule.priority).all()

            result = group.to_dict()
            result["rules"] = [r.to_dict() for r in rules]
            return result
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[NORMALIZE] Failed to get normalization group %s: %s", group_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.patch("/groups/{group_id}")
async def update_normalization_group(
    group_id: int, request: UpdateRuleGroupRequest, _admin=RequireAdminIfEnabled,
):
    """Update a normalization rule group."""
    logger.debug("[NORMALIZE] PATCH /groups/%s", group_id)
    try:
        from models import NormalizationRuleGroup
        session = get_session()
        try:
            group = session.query(NormalizationRuleGroup).filter(
                NormalizationRuleGroup.id == group_id
            ).first()
            if not group:
                raise HTTPException(status_code=404, detail="Group not found")

            if request.name is not None:
                group.name = request.name
            if request.description is not None:
                group.description = request.description
            if request.enabled is not None:
                group.enabled = request.enabled
            if request.priority is not None:
                group.priority = request.priority

            session.commit()
            session.refresh(group)
            logger.info("[NORMALIZE] Updated group id=%s name=%s", group.id, group.name)
            return group.to_dict()
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[NORMALIZE] Failed to update normalization group %s: %s", group_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


def _strip_normalization_group_ref(session, group_id: int) -> int:
    """Remove ``group_id`` from every ChannelPipelineRule.normalization_group_ids.

    Called when a NormalizationRuleGroup is deleted (GH #465 / bd-miut3) so no
    auto-creation rule is left holding a dangling reference. Operates on the
    caller's session WITHOUT committing — the caller owns the transaction.

    Returns the number of rules that were modified.
    """
    from models import ChannelPipelineRule

    # Prefilter on the JSON text column to avoid loading every rule. The id can
    # appear as a list element in any position, so match the digits and verify
    # precisely with the parsed list below (the LIKE is only a cheap narrowing).
    candidates = session.query(ChannelPipelineRule).filter(
        ChannelPipelineRule.normalization_group_ids.isnot(None),
        ChannelPipelineRule.normalization_group_ids.like(f"%{group_id}%"),
    ).all()

    cleaned = 0
    for rule in candidates:
        ids = rule.get_normalization_group_ids()
        if group_id in ids:
            rule.set_normalization_group_ids([i for i in ids if i != group_id])
            cleaned += 1
    return cleaned


@router.delete("/groups/{group_id}")
async def delete_normalization_group(group_id: int, _admin=RequireAdminIfEnabled):
    """Delete a normalization rule group and all its rules."""
    logger.debug("[NORMALIZE] DELETE /groups/%s", group_id)
    try:
        from models import NormalizationRuleGroup, NormalizationRule
        session = get_session()
        try:
            group = session.query(NormalizationRuleGroup).filter(
                NormalizationRuleGroup.id == group_id
            ).first()
            if not group:
                raise HTTPException(status_code=404, detail="Group not found")

            # Delete all rules in this group first
            session.query(NormalizationRule).filter(
                NormalizationRule.group_id == group_id
            ).delete()

            # Delete the group
            session.delete(group)

            # Cascade-clean the deleted id out of every auto-creation rule that
            # references it via normalization_group_ids (GH #465 / bd-miut3).
            # Without this the rule keeps a dangling id; the rule editor reloads
            # it but can't render a checkbox for the now-missing group, and the
            # write-time validator (_validate_normalization_group_ids) then
            # rejects any save with 422 — the operator can only recover by
            # "Clear all + re-select". Same transaction as the delete so the
            # group removal and the reference cleanup commit atomically.
            cleaned_rules = _strip_normalization_group_ref(session, group_id)

            session.commit()
            logger.info(
                "[NORMALIZE] Deleted group id=%s (cleaned %d auto-creation rule reference(s))",
                group_id, cleaned_rules,
            )
            return {"status": "deleted", "id": group_id, "rules_cleaned": cleaned_rules}
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[NORMALIZE] Failed to delete normalization group %s: %s", group_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/groups/reorder")
async def reorder_normalization_groups(
    request: ReorderGroupsRequest, _admin=RequireAdminIfEnabled,
):
    """Reorder normalization rule groups."""
    logger.debug("[NORMALIZE] POST /groups/reorder - count=%s", len(request.group_ids))
    try:
        from models import NormalizationRuleGroup
        session = get_session()
        try:
            for priority, group_id in enumerate(request.group_ids):
                session.query(NormalizationRuleGroup).filter(
                    NormalizationRuleGroup.id == group_id
                ).update({"priority": priority})
            session.commit()
            return {"status": "reordered", "group_ids": request.group_ids}
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to reorder normalization groups: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/rules/{rule_id}")
async def get_normalization_rule(rule_id: int):
    """Get a normalization rule by ID."""
    logger.debug("[NORMALIZE] GET /rules/%s", rule_id)
    try:
        from models import NormalizationRule
        session = get_session()
        try:
            rule = session.query(NormalizationRule).filter(
                NormalizationRule.id == rule_id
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
            "[NORMALIZE] Failed to get normalization rule %s: %s", rule_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


def _lint_normalization_rule_request(request) -> None:
    """Raise HTTP 422 if the rule's pattern fields fail the regex linter.

    Lints (bd-eio04.7):
      - ``condition_value`` when ``condition_type == "regex"``
      - Any pattern inside the compound ``conditions[]`` JSON (regex types)

    Replacement strings on ``action_value`` / ``else_action_value`` are
    templates, not regexes, so they are not linted here.
    """
    violations = []
    if getattr(request, "condition_type", None) == "regex":
        violations.extend(
            lint_pattern(getattr(request, "condition_value", None), field="condition_value")
        )
    conditions = getattr(request, "conditions", None)
    if conditions:
        violations.extend(lint_conditions_json(conditions, prefix="conditions"))
    if violations:
        logger.warning(
            "[NORMALIZE] Rejected rule — %d lint violation(s): %s",
            len(violations),
            [(v.field, v.code) for v in violations],
        )
        raise HTTPException(
            status_code=422, detail=violations_to_http_detail(violations)
        )


def _refuse_unevaluated_compound_conditions(request) -> None:
    """Raise HTTP 422 if a compound condition uses a type the engine cannot evaluate.

    The engine evaluates compound entries only for ``COMPOUND_CONDITION_TYPES``;
    any other type never matches (and, negated, always matches), so storing it
    produces a rule that silently does the wrong thing. Only conditions in the
    request are checked: a PATCH that leaves ``conditions`` out keeps a row
    stored before this check existed loading and behaving as it did.

    The submitted type is not echoed into the message.
    """
    from normalization_engine import COMPOUND_CONDITION_TYPES

    conditions = getattr(request, "conditions", None)
    if not conditions:
        return
    details = []
    for idx, cond in enumerate(conditions):
        ctype = cond.get("type", "always")
        if isinstance(ctype, str) and ctype in COMPOUND_CONDITION_TYPES:
            continue
        if ctype == "tag_group":
            message = (
                f"Condition {idx + 1}: Tag Group is not supported in compound "
                "conditions. Use a simple Tag Group rule instead."
            )
        else:
            message = (
                f"Condition {idx + 1} has a type compound conditions do not "
                "support."
            )
        message += " Allowed types: " + ", ".join(sorted(COMPOUND_CONDITION_TYPES)) + "."
        details.append({
            "field": f"conditions[{idx}].type",
            "code": "UNSUPPORTED_CONDITION_TYPE",
            "message": message,
        })
    if details:
        logger.warning(
            "[NORMALIZE] Rejected rule — %d unsupported compound condition type(s) at %s",
            len(details),
            [d["field"] for d in details],
        )
        raise HTTPException(status_code=422, detail={
            "error": {
                "code": "UNSUPPORTED_CONDITION_TYPE",
                "message": details[0]["message"],
                "details": details,
            }
        })


@router.post("/rules")
async def create_normalization_rule(
    request: CreateRuleRequest, _admin=RequireAdminIfEnabled,
):
    """Create a new normalization rule."""
    logger.debug("[NORMALIZE] POST /rules - name=%s group_id=%s", request.name, request.group_id)
    try:
        from models import NormalizationRule, NormalizationRuleGroup
        _refuse_unevaluated_compound_conditions(request)
        _lint_normalization_rule_request(request)
        session = get_session()
        try:
            # Verify group exists
            group = session.query(NormalizationRuleGroup).filter(
                NormalizationRuleGroup.id == request.group_id
            ).first()
            if not group:
                raise HTTPException(status_code=404, detail="Group not found")

            # Serialize conditions to JSON if provided
            conditions_json = json.dumps(request.conditions) if request.conditions else None

            rule = NormalizationRule(
                group_id=request.group_id,
                name=request.name,
                description=request.description,
                enabled=request.enabled,
                priority=request.priority,
                condition_type=request.condition_type,
                condition_value=request.condition_value,
                case_sensitive=request.case_sensitive,
                tag_group_id=request.tag_group_id,
                tag_match_position=request.tag_match_position,
                require_delimiter=request.require_delimiter,
                conditions=conditions_json,
                condition_logic=request.condition_logic,
                action_type=request.action_type,
                action_value=request.action_value,
                else_action_type=request.else_action_type,
                else_action_value=request.else_action_value,
                stop_processing=request.stop_processing,
                is_builtin=False
            )
            session.add(rule)
            session.commit()
            session.refresh(rule)
            logger.info("[NORMALIZE] Created rule id=%s name=%s", rule.id, rule.name)
            return rule.to_dict()
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[NORMALIZE] Failed to create normalization rule: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.patch("/rules/{rule_id}")
async def update_normalization_rule(
    rule_id: int, request: UpdateRuleRequest, _admin=RequireAdminIfEnabled,
):
    """Update a normalization rule."""
    logger.debug("[NORMALIZE] PATCH /rules/%s", rule_id)
    try:
        from models import NormalizationRule
        # Lint any pattern-bearing fields on the update request. The helper
        # only lints what's actually supplied — PATCH semantics are
        # preserved (unset fields pass through unchanged).
        _refuse_unevaluated_compound_conditions(request)
        _lint_normalization_rule_request(request)
        session = get_session()
        try:
            rule = session.query(NormalizationRule).filter(
                NormalizationRule.id == rule_id
            ).first()
            if not rule:
                raise HTTPException(status_code=404, detail="Rule not found")

            if request.name is not None:
                rule.name = request.name
            if request.description is not None:
                rule.description = request.description
            if request.enabled is not None:
                rule.enabled = request.enabled
            if request.priority is not None:
                rule.priority = request.priority
            if request.condition_type is not None:
                rule.condition_type = request.condition_type
            if request.condition_value is not None:
                rule.condition_value = request.condition_value
            if request.case_sensitive is not None:
                rule.case_sensitive = request.case_sensitive
            if request.tag_group_id is not None:
                rule.tag_group_id = request.tag_group_id
            if request.tag_match_position is not None:
                rule.tag_match_position = request.tag_match_position
            if request.require_delimiter is not None:
                rule.require_delimiter = request.require_delimiter
            if request.conditions is not None:
                rule.conditions = json.dumps(request.conditions) if request.conditions else None
            if request.condition_logic is not None:
                rule.condition_logic = request.condition_logic
            if request.action_type is not None:
                rule.action_type = request.action_type
            if request.action_value is not None:
                rule.action_value = request.action_value
            if request.else_action_type is not None:
                rule.else_action_type = request.else_action_type
            if request.else_action_value is not None:
                rule.else_action_value = request.else_action_value
            if request.stop_processing is not None:
                rule.stop_processing = request.stop_processing

            session.commit()
            session.refresh(rule)
            logger.info("[NORMALIZE] Updated rule id=%s name=%s", rule.id, rule.name)
            return rule.to_dict()
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[NORMALIZE] Failed to update normalization rule %s: %s", rule_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/rules/{rule_id}")
async def delete_normalization_rule(rule_id: int, _admin=RequireAdminIfEnabled):
    """Delete a normalization rule."""
    logger.debug("[NORMALIZE] DELETE /rules/%s", rule_id)
    try:
        from models import NormalizationRule
        session = get_session()
        try:
            rule = session.query(NormalizationRule).filter(
                NormalizationRule.id == rule_id
            ).first()
            if not rule:
                raise HTTPException(status_code=404, detail="Rule not found")

            session.delete(rule)
            session.commit()
            logger.info("[NORMALIZE] Deleted rule id=%s", rule_id)
            return {"status": "deleted", "id": rule_id}
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "[NORMALIZE] Failed to delete normalization rule %s: %s", rule_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/groups/{group_id}/rules/reorder")
async def reorder_normalization_rules(
    group_id: int, request: ReorderRulesRequest, _admin=RequireAdminIfEnabled,
):
    """Reorder normalization rules within a group."""
    logger.debug("[NORMALIZE] POST /groups/%s/rules/reorder - count=%s", group_id, len(request.rule_ids))
    try:
        from models import NormalizationRule
        session = get_session()
        try:
            for priority, rule_id in enumerate(request.rule_ids):
                session.query(NormalizationRule).filter(
                    NormalizationRule.id == rule_id,
                    NormalizationRule.group_id == group_id
                ).update({"priority": priority})
            session.commit()
            return {"status": "reordered", "group_id": group_id, "rule_ids": request.rule_ids}
        finally:
            session.close()
    except Exception as e:
        logger.error(
            "[NORMALIZE] Failed to reorder rules in group %s: %s", group_id, redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/test")
async def test_normalization_rule(request: TestRuleRequest):
    """Test a rule configuration against sample text without saving."""
    logger.debug("[NORMALIZE] POST /test - action_type=%s condition_type=%s", request.action_type, request.condition_type)
    try:
        from normalization_engine import get_normalization_engine
        session = get_session()
        try:
            engine = get_normalization_engine(session)
            # Offload CPU-bound regex/rule eval to thread pool (bd-w3z4h)
            result = await run_cpu_bound(
                engine.test_rule,
                text=request.text,
                condition_type=request.condition_type,
                condition_value=request.condition_value or "",
                case_sensitive=request.case_sensitive,
                action_type=request.action_type,
                action_value=request.action_value or "",
                conditions=request.conditions,
                condition_logic=request.condition_logic,
                tag_group_id=request.tag_group_id,
                tag_match_position=request.tag_match_position or "contains",
                else_action_type=request.else_action_type,
                else_action_value=request.else_action_value,
                require_delimiter=request.require_delimiter,
                stop_processing=request.stop_processing,
            )
            return result
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to test normalization rule: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/test-batch")
@limiter.limit("30/minute")
async def test_normalization_batch(request: Request, body: TestRulesBatchRequest):
    """Test all enabled rules against multiple sample texts."""
    logger.debug("[NORMALIZE] POST /test-batch - count=%s", len(body.texts))
    try:
        from normalization_engine import get_normalization_engine
        session = get_session()
        try:
            engine = get_normalization_engine(session)
            # Offload batch evaluation off event loop (bd-w3z4h)
            results = await run_cpu_bound(engine.test_rules_batch, body.texts)
            return {
                "results": [
                    {
                        "original": r.original,
                        "normalized": r.normalized,
                        "rules_applied": r.rules_applied,
                        "transformations": [
                            {"rule_id": t[0], "before": t[1], "after": t[2]}
                            for t in r.transformations
                        ]
                    }
                    for r in results
                ]
            }
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to test normalization batch: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/normalize")
async def normalize_text(request: TestRulesBatchRequest):
    """Normalize one or more texts using all enabled rules."""
    logger.debug("[NORMALIZE] POST /normalize - count=%s", len(request.texts))
    try:
        from normalization_engine import get_normalization_engine
        session = get_session()
        try:
            engine = get_normalization_engine(session)
            # Offload batch evaluation off event loop (bd-w3z4h)
            results = await run_cpu_bound(engine.test_rules_batch, request.texts)
            return {
                "results": [
                    {"original": r.original, "normalized": r.normalized}
                    for r in results
                ]
            }
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to normalize texts: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/rule-stats")
async def get_normalization_rule_stats(limit: int = 500):
    """Get statistics on how many streams each rule matches.

    Fetches streams from Dispatcharr and tests each enabled rule individually
    to count how many streams it would match.

    Args:
        limit: Maximum number of streams to test (default 500, max 2000)

    Returns:
        Dict with rule_stats (list of {rule_id, rule_name, group_name, match_count})
        and metadata (total_streams_tested, total_rules)
    """
    logger.debug("[NORMALIZE] GET /rule-stats - limit=%s", limit)
    try:
        from models import NormalizationRule, NormalizationRuleGroup
        from normalization_engine import get_normalization_engine

        # Cap the limit to avoid performance issues
        limit = min(limit, 2000)

        # Fetch streams from Dispatcharr
        client = get_client()
        start = time.time()
        streams_result = await client.get_streams(page=1, page_size=limit)
        elapsed_ms = (time.time() - start) * 1000
        logger.debug("[NORMALIZE] get_streams completed in %.1fms", elapsed_ms)
        streams = streams_result.get("results", [])
        stream_names = [s.get("name", "") for s in streams if s.get("name")]

        if not stream_names:
            return {
                "rule_stats": [],
                "total_streams_tested": 0,
                "total_rules": 0
            }

        session = get_session()
        try:
            engine = get_normalization_engine(session)

            # Get all rules with their groups
            groups = session.query(NormalizationRuleGroup).order_by(
                NormalizationRuleGroup.priority
            ).all()
            group_map = {g.id: g.name for g in groups}

            rules = session.query(NormalizationRule).order_by(
                NormalizationRule.group_id,
                NormalizationRule.priority
            ).all()

            # Offload the R×S regex loop to the thread pool (bd-w3z4h).
            # 500 streams × 100 rules = 50k regex evals — blocks the event loop
            # for several seconds if run inline.
            def _count_matches():
                counts = []
                for rule in rules:
                    count = 0
                    for name in stream_names:
                        m = engine._match_condition(name, rule)
                        if m.matched:
                            count += 1
                    counts.append(count)
                return counts

            match_counts = await run_cpu_bound(_count_matches)
            rule_stats = []
            for rule, match_count in zip(rules, match_counts):
                rule_stats.append({
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "group_id": rule.group_id,
                    "group_name": group_map.get(rule.group_id, "Unknown"),
                    "enabled": rule.enabled,
                    "match_count": match_count,
                    "match_percentage": round(match_count / len(stream_names) * 100, 1) if stream_names else 0
                })

            return {
                "rule_stats": rule_stats,
                "total_streams_tested": len(stream_names),
                "total_rules": len(rules)
            }
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to get rule stats: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/migration/status")
async def get_normalization_migration_status():
    """Get the status of the normalization rules migration."""
    logger.debug("[NORMALIZE] GET /migration/status")
    try:
        from normalization_migration import get_migration_status
        session = get_session()
        try:
            status = get_migration_status(session)
            return status
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to get migration status: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/migration/run")
async def run_normalization_migration(
    force: bool = False, migrate_settings: bool = True, _admin=RequireAdminIfEnabled,
):
    """Create demo normalization rules.

    Creates editable demo rules that are disabled by default. Users can enable
    the rule groups they want to use.

    Args:
        force: If True, recreate rules even if they already exist
        migrate_settings: If True, also migrate user's custom_normalization_tags
    """
    logger.debug("[NORMALIZE] POST /migration/run - force=%s migrate_settings=%s", force, migrate_settings)
    try:
        from normalization_migration import create_demo_rules

        # Get user settings to migrate
        custom_normalization_tags = []

        if migrate_settings:
            settings = get_settings()
            custom_normalization_tags = settings.custom_normalization_tags or []

        session = get_session()
        try:
            result = create_demo_rules(
                session,
                force=force,
                custom_normalization_tags=custom_normalization_tags
            )
            return result
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to create demo rules: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/export")
async def export_normalization_rules():
    """Export all normalization rules and groups as YAML."""
    logger.debug("[NORMALIZE] GET /export")
    try:
        from models import NormalizationRuleGroup, NormalizationRule
        session = get_session()
        try:
            groups = session.query(NormalizationRuleGroup).order_by(
                NormalizationRuleGroup.priority
            ).all()

            export_data = {
                "normalization_rules": {
                    "version": 1,
                    "groups": []
                }
            }

            for group in groups:
                rules = session.query(NormalizationRule).filter(
                    NormalizationRule.group_id == group.id
                ).order_by(NormalizationRule.priority).all()

                group_data = {
                    "name": group.name,
                    "description": group.description,
                    "enabled": group.enabled,
                    "is_builtin": group.is_builtin,
                    "rules": []
                }

                for rule in rules:
                    rule_data = {
                        "name": rule.name,
                        "description": rule.description,
                        "enabled": rule.enabled,
                        "condition_type": rule.condition_type,
                        "condition_value": rule.condition_value,
                        "case_sensitive": rule.case_sensitive,
                        "action_type": rule.action_type,
                        "action_value": rule.action_value,
                        "stop_processing": rule.stop_processing,
                        "is_builtin": rule.is_builtin,
                    }

                    # Include compound conditions if present
                    if rule.conditions:
                        rule_data["conditions"] = json.loads(rule.conditions) if isinstance(rule.conditions, str) else rule.conditions
                        rule_data["condition_logic"] = rule.condition_logic or "AND"

                    # Include tag group reference by name for portability
                    if rule.tag_group_id:
                        from models import TagGroup
                        tag_group = session.query(TagGroup).filter(TagGroup.id == rule.tag_group_id).first()
                        if tag_group:
                            rule_data["tag_group_name"] = tag_group.name
                        rule_data["tag_match_position"] = rule.tag_match_position
                        # bd-0emgo.2: export the strong-delimiter flag so the
                        # league-strip fix round-trips through export/import.
                        rule_data["require_delimiter"] = rule.require_delimiter

                    # Include else action if present
                    if rule.else_action_type:
                        rule_data["else_action_type"] = rule.else_action_type
                        rule_data["else_action_value"] = rule.else_action_value

                    group_data["rules"].append(rule_data)

                export_data["normalization_rules"]["groups"].append(group_data)

            # safe_dump: the import reads with the bounded safe loader, which
            # refuses any !!python tag the full dumper could write (…-zmcuc).
            yaml_content = yaml.safe_dump(export_data, default_flow_style=False, sort_keys=False, allow_unicode=True)
            return Response(
                content=yaml_content,
                media_type="application/x-yaml",
                headers={"Content-Disposition": "attachment; filename=normalization-rules.yaml"}
            )
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to export normalization rules: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")


class ImportRulesRequest(BaseModel):
    yaml_content: str = Field(max_length=IMPORT_MAX_CHARS)
    overwrite: bool = False  # If true, delete existing non-builtin groups first


@router.post("/import")
async def import_normalization_rules(
    request: ImportRulesRequest, _admin=RequireAdminIfEnabled,
):
    """Import normalization rules and groups from YAML."""
    logger.debug("[NORMALIZE] POST /import - overwrite=%s", request.overwrite)
    try:
        # Off the event loop (bead yx2pn): the bounded parser is pure Python.
        data = await asyncio.to_thread(
            safe_load_bounded, request.yaml_content, max_nodes=IMPORT_MAX_NODES
        )
    except YamlSafetyError as e:
        logger.warning("[NORMALIZE] Import refused: %s", redact_exception_text(e))
        raise HTTPException(
            status_code=400, detail=limit_message("Normalization import", "import", e)
        )
    except yaml.YAMLError as e:
        # Problem plus line and column only: the quoted snippet can carry a
        # credential URL (enhancedchannelmanager-f88y3.5).
        raise HTTPException(status_code=400, detail=yaml_error_detail(e))

    if not isinstance(data, dict) or "normalization_rules" not in data:
        raise HTTPException(status_code=400, detail="Missing 'normalization_rules' key in YAML")

    rules_data = data["normalization_rules"]
    if not isinstance(rules_data, dict) or "groups" not in rules_data:
        raise HTTPException(status_code=400, detail="Missing 'groups' key in normalization_rules")
    if not isinstance(rules_data["groups"], list) or not all(
        isinstance(group, dict) for group in rules_data["groups"]
    ):
        raise HTTPException(
            status_code=400,
            detail="'groups' in normalization_rules must be a list of mappings",
        )

    try:
        from models import NormalizationRuleGroup, NormalizationRule, TagGroup
        session = get_session()
        try:
            # If overwrite, delete existing non-builtin groups
            if request.overwrite:
                existing_groups = session.query(NormalizationRuleGroup).filter(
                    NormalizationRuleGroup.is_builtin == False
                ).all()
                for g in existing_groups:
                    session.query(NormalizationRule).filter(
                        NormalizationRule.group_id == g.id
                    ).delete()
                    session.delete(g)
                session.flush()

            # Build tag group name -> id map for resolving references
            tag_groups = session.query(TagGroup).all()
            tag_group_map = {tg.name: tg.id for tg in tag_groups}

            created_groups = 0
            created_rules = 0
            skipped_groups = 0

            max_priority = session.query(NormalizationRuleGroup).count()

            for group_data in rules_data["groups"]:
                group_name = group_data.get("name")
                if not group_name:
                    continue

                # Skip if group with same name already exists (unless overwrite)
                existing = session.query(NormalizationRuleGroup).filter(
                    NormalizationRuleGroup.name == group_name
                ).first()
                if existing:
                    skipped_groups += 1
                    continue

                group = NormalizationRuleGroup(
                    name=group_name,
                    description=group_data.get("description"),
                    enabled=group_data.get("enabled", True),
                    priority=max_priority,
                    is_builtin=False,  # Always create as non-builtin on import
                )
                session.add(group)
                session.flush()  # Get the group ID
                max_priority += 1
                created_groups += 1

                for rule_priority, rule_data in enumerate(group_data.get("rules", [])):
                    # Resolve tag group reference by name
                    tag_group_id = None
                    if "tag_group_name" in rule_data:
                        tag_group_id = tag_group_map.get(rule_data["tag_group_name"])

                    conditions_json = None
                    if "conditions" in rule_data and rule_data["conditions"]:
                        conditions_json = json.dumps(rule_data["conditions"])

                    rule = NormalizationRule(
                        group_id=group.id,
                        name=rule_data.get("name", "Imported Rule"),
                        description=rule_data.get("description"),
                        enabled=rule_data.get("enabled", True),
                        priority=rule_priority,
                        condition_type=rule_data.get("condition_type"),
                        condition_value=rule_data.get("condition_value"),
                        case_sensitive=rule_data.get("case_sensitive", False),
                        tag_group_id=tag_group_id,
                        tag_match_position=rule_data.get("tag_match_position"),
                        require_delimiter=rule_data.get("require_delimiter", False),
                        conditions=conditions_json,
                        condition_logic=rule_data.get("condition_logic", "AND"),
                        action_type=rule_data.get("action_type", "remove"),
                        action_value=rule_data.get("action_value"),
                        else_action_type=rule_data.get("else_action_type"),
                        else_action_value=rule_data.get("else_action_value"),
                        stop_processing=rule_data.get("stop_processing", False),
                        is_builtin=False,
                    )
                    session.add(rule)
                    created_rules += 1

            session.commit()
            logger.info("[NORMALIZE] Imported %s groups, %s rules, skipped %s groups",
                        created_groups, created_rules, skipped_groups)
            return {
                "status": "imported",
                "created_groups": created_groups,
                "created_rules": created_rules,
                "skipped_groups": skipped_groups,
            }
        finally:
            session.close()
    except HTTPException:
        raise
    except Exception as e:
        # Scrubbed chain as a normal argument; never the raw traceback or
        # str(e) as the detail (enhancedchannelmanager-f88y3.5, review F6).
        logger.error(
            "[NORMALIZE] Failed to import normalization rules: %s", redact_exception(e)
        )
        raise HTTPException(status_code=500, detail="Failed to import normalization rules.")


# -----------------------------------------------------------------------------
# Apply-to-channels: force re-normalize existing channel names (GH-104).
# -----------------------------------------------------------------------------


_NUM_PREFIX_RE = re.compile(r'^(\d+\s*\|\s*)')


def _split_channel_number_prefix(name: str) -> tuple[str, str]:
    """Split a channel name into (number_prefix, core_name).

    Matches the behavior of channel_pipeline_executor.py:519-521 so renames here
    preserve the "107 | " style prefix when present.
    """
    m = _NUM_PREFIX_RE.match(name or "")
    prefix = m.group(0) if m else ""
    core = (name or "")[len(prefix):]
    return prefix, core


async def _build_apply_diff(client, engine) -> list[dict]:
    """Walk all channels and compute normalization diff rows.

    Returns one dict per channel whose normalized name differs from current,
    tagged with collision info when a different channel already owns the
    proposed name.
    """
    # Fetch all channels (paginate — some deployments have thousands)
    all_channels: list[dict] = []
    page = 1
    while True:
        result = await client.get_channels(page=page, page_size=500)
        batch = result.get("results", []) or []
        all_channels.extend(batch)
        if not result.get("next"):
            break
        page += 1

    # Fetch groups once so preview can surface group names
    groups_by_id: dict[int, str] = {}
    try:
        groups = await client.get_channel_groups()
        for g in groups or []:
            if isinstance(g, dict) and g.get("id") is not None:
                groups_by_id[g["id"]] = g.get("name") or ""
    except Exception as e:
        logger.warning(
            "[NORMALIZE] Failed to fetch channel groups for preview: %s", redact_exception_text(e)
        )

    # Index current names so we can detect collisions when renaming.
    # Key: lower-cased name WITH number prefix so "107 | RTL" and "RTL" don't collide.
    channel_by_name_lower: dict[str, dict] = {}
    for ch in all_channels:
        nm = (ch.get("name") or "").lower()
        if nm:
            channel_by_name_lower.setdefault(nm, ch)

    diffs: list[dict] = []
    for ch in all_channels:
        current_name = ch.get("name") or ""
        if not current_name:
            continue
        prefix, core = _split_channel_number_prefix(current_name)
        try:
            norm_result = engine.normalize(core)
        except Exception as e:
            logger.warning("[NORMALIZE] Normalization failed for channel %s '%s': %s",
                           ch.get("id"), current_name, redact_exception_text(e))
            continue

        # The engine owns cleanup; a matched stop preserves its exact output.
        normalized_core = norm_result.normalized or core.strip()
        proposed_name = f"{prefix}{normalized_core}" if prefix else normalized_core

        # Skip rows where nothing would change
        if proposed_name == current_name or not normalized_core:
            continue

        # Serialize per-rule trace so the preview UI can show which rules
        # fired and how they rewrote the core name. Shape mirrors
        # /test-batch's `transformations` output so the same frontend
        # display component can consume both (bd-eio04.12).
        transformations_serialized: list[dict] = []
        for t in getattr(norm_result, "transformations", []) or []:
            # NormalizationResult.transformations is a list of (rule_id, before, after) tuples.
            # rule_id is usually an int but can be the sentinel "legacy_tag" string.
            try:
                rule_id, before, after = t
            except (TypeError, ValueError):
                continue
            transformations_serialized.append({
                "rule_id": rule_id,
                "before": before,
                "after": after,
            })

        # Check for collision: another channel already owns the proposed name.
        collision_ch: Optional[dict] = None
        proposed_lower = proposed_name.lower()
        candidate = channel_by_name_lower.get(proposed_lower)
        if candidate and candidate.get("id") != ch.get("id"):
            collision_ch = candidate

        group_id = ch.get("channel_group_id") or ch.get("channel_group")
        target_group_id = None
        target_group_name = None
        if collision_ch:
            target_group_id = (
                collision_ch.get("channel_group_id")
                or collision_ch.get("channel_group")
            )
            if target_group_id is not None:
                target_group_name = groups_by_id.get(target_group_id)

        diffs.append({
            "channel_id": ch.get("id"),
            "current_name": current_name,
            "proposed_name": proposed_name,
            "normalized_core": normalized_core,
            "channel_number_prefix": prefix,
            "group_id": group_id,
            "group_name": groups_by_id.get(group_id) if group_id is not None else None,
            "collision": bool(collision_ch),
            "collision_target_id": collision_ch.get("id") if collision_ch else None,
            "collision_target_name": collision_ch.get("name") if collision_ch else None,
            "collision_target_group_id": target_group_id,
            "collision_target_group_name": target_group_name,
            "suggested_action": "merge" if collision_ch else "rename",
            "transformations": transformations_serialized,
        })

    return diffs


# Module-level lock prevents two concurrent bulk apply-executes from
# stomping each other's renames/merges (bd-eio04.12). Only the execute
# path holds it — dry-run reads are safe to run concurrently because they
# don't mutate anything.
_APPLY_TO_CHANNELS_EXECUTE_LOCK = asyncio.Lock()


def _compute_rule_set_hash(engine) -> str:
    """Stable hash of the enabled rule-set for audit-log correlation.

    Hash is computed from (rule_id, condition_type, condition_value,
    action_type, action_value) tuples in priority order so that any
    meaningful change to the active rule-set produces a different hash.
    Returns a 12-char prefix of the SHA-256 hex digest for log-friendly
    identifiers.
    """
    try:
        from models import NormalizationRule, NormalizationRuleGroup
        session = getattr(engine, "db", None) or get_session()
        rules = (
            session.query(NormalizationRule)
            .join(NormalizationRuleGroup, NormalizationRule.group_id == NormalizationRuleGroup.id)
            .filter(NormalizationRule.enabled.is_(True))
            .filter(NormalizationRuleGroup.enabled.is_(True))
            .order_by(NormalizationRuleGroup.priority, NormalizationRule.priority)
            .all()
        )
        parts = [
            f"{r.id}|{r.condition_type}|{r.condition_value or ''}|{r.action_type}|{r.action_value or ''}"
            for r in rules
        ]
        digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
        return digest[:12]
    except Exception as e:
        logger.warning(
            "[NORMALIZE] Failed to compute rule-set hash for audit log: %s",
            redact_exception_text(e),
        )
        return "unknown"


@router.post("/apply-to-channels")
@limiter.limit("5/minute")
async def apply_normalization_to_channels(
    request: Request,
    dry_run: bool = True,
    body: Optional[ApplyToChannelsRequest] = None,
    _admin=RequireAdminIfEnabled,
    caller_is_mcp: bool = ResolveIsMcpServicePrincipalIfEnabled,
):
    """Apply enabled normalization rules to existing channels.

    When ``dry_run`` is true (default), returns the per-channel diff without
    mutating anything. When ``dry_run`` is false, per-row ``actions`` decide
    whether to rename, merge into an existing channel, or skip. Journal
    entries are written for each rename/merge so users can audit and undo.

    Admin-gated when auth is enabled: non-admin callers receive HTTP 403
    (bd-ei4m9). Rate-limited to 5/minute per remote address to prevent
    runaway bulk-apply loops (bd-eio04.12). Execute mode takes a module-
    level lock so only one bulk rename/merge can run concurrently — a
    second caller sees HTTP 409.
    """
    if caller_is_mcp and not dry_run and not (body and body.plan_id and body.plan_hash):
        raise HTTPException(status_code=409, detail="MCP execution requires a prepared plan")
    logger.debug("[NORMALIZE] POST /apply-to-channels dry_run=%s actions=%s",
                 dry_run, len((body.actions if body else None) or []))

    # Execute-mode guard: only one concurrent bulk apply at a time
    # (bd-eio04.12). Dry-run reads are safe to interleave because they
    # don't mutate anything. We grab the lock BEFORE touching Dispatcharr
    # so a second caller sees 409 instead of racing the diff compute.
    acquired = False
    if not dry_run:
        if _APPLY_TO_CHANNELS_EXECUTE_LOCK.locked():
            raise HTTPException(
                status_code=409,
                detail="Another bulk apply-to-channels is already in progress",
            )
        # acquire() on an unlocked Lock completes immediately on the current
        # task. The check-then-acquire is best-effort; a concurrent caller
        # that wins the race will release quickly and the second caller
        # proceeds. The mutual-exclusion guarantee that matters is that only
        # one task is inside the critical section at a time.
        await _APPLY_TO_CHANNELS_EXECUTE_LOCK.acquire()
        acquired = True

    try:
        try:
            from normalization_engine import get_normalization_engine
            client = get_client()
            session = get_session()
            try:
                engine = get_normalization_engine(session)
                diffs = await _build_apply_diff(client, engine)
                rule_set_hash = _compute_rule_set_hash(engine) if not dry_run else None
            finally:
                session.close()
        except HTTPException:
            raise
        except Exception as e:
            logger.error(
                "[NORMALIZE] Failed to compute apply-to-channels diff: %s", redact_exception(e)
            )
            raise HTTPException(status_code=500, detail="Internal server error")

        if dry_run:
            response = {
                "dry_run": True,
                "diffs": diffs,
                "channels_with_changes": len(diffs),
            }
            if body and body.actions:
                from services.mutation_plan_store import canonical_hash, mutation_plan_store
                actions = [action.model_dump() for action in body.actions]
                # Materialize every object whose contents a rename/merge can
                # overwrite. This is read-only and occurs before plan issuance.
                preconditions: dict[str, dict] = {}
                diffs_by_id = {item.get("channel_id"): item for item in diffs}
                for action in body.actions:
                    if action.action == "skip":
                        continue
                    ids = [action.channel_id]
                    if action.action == "merge":
                        target = action.merge_target_id or diffs_by_id.get(action.channel_id, {}).get("collision_target_id")
                        if target is not None:
                            ids.append(target)
                    for channel_id in ids:
                        if str(channel_id) in preconditions:
                            continue
                        channel = await client.get_channel(channel_id)
                        preconditions[str(channel_id)] = {
                            "name": channel.get("name"),
                            "streams": list(channel.get("streams", []) or []),
                        }
                payload = {"actions": actions, "diffs": diffs, "preconditions": preconditions}
                write_count = sum(
                    2 if action["action"] == "merge" else 1
                    for action in actions if action["action"] != "skip"
                )
                accounting = {
                    "write_count": write_count,
                    "unique_target_count": len(preconditions),
                }
                if max(accounting.values()) >= 500:
                    raise HTTPException(status_code=413, detail={
                        "message": "normalization plan reaches the 500-operation hard cap",
                        **accounting,
                    })
                payload["accounting"] = accounting
                plan = mutation_plan_store.create(
                    "normalization_apply", payload, canonical_hash(diffs),
                    str(getattr(_admin, "id", None) or getattr(_admin, "role", None) or "api"),
                )
                response.update({
                    "plan_id": plan.plan_id, "plan_hash": plan.payload_hash,
                    "expires_at": plan.expires_at, **accounting,
                })
            return response

        # MCP planned execution validates and consumes before the first write.
        # Human UI calls remain compatible and use their existing explicit-action flow.
        if body and (body.plan_id or body.plan_hash):
            if not body.plan_id or not body.plan_hash:
                raise HTTPException(status_code=409, detail="plan_id and plan_hash are both required")
            from services.mutation_plan_store import canonical_hash, mutation_plan_store
            try:
                principal = str(getattr(_admin, "id", None) or getattr(_admin, "role", None) or "api")
                plan = mutation_plan_store.consume(
                    body.plan_id, "normalization_apply", body.plan_hash,
                    principal=principal,
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            supplied_actions = [action.model_dump() for action in (body.actions or [])]
            if supplied_actions != plan.payload["actions"] or canonical_hash(diffs) != plan.state_hash:
                raise HTTPException(status_code=409, detail="normalization targets drifted; prepare a new plan")
            accounting = plan.payload["accounting"]
            if max(accounting.values()) >= 500:
                raise HTTPException(status_code=413, detail="normalization plan exceeds hard cap")
            # Fetch and validate every relevant object before the first write.
            # Execution below uses these frozen values rather than a later read.
            for channel_id, expected in plan.payload["preconditions"].items():
                current = await client.get_channel(int(channel_id))
                actual = {"name": current.get("name"), "streams": list(current.get("streams", []) or [])}
                if actual != expected:
                    raise HTTPException(status_code=409, detail="normalization channel state drifted; prepare a new plan")
            diffs = plan.payload["diffs"]
            planned_channels = plan.payload["preconditions"]
        else:
            planned_channels = None

        # Execute mode --------------------------------------------------------
        # Index diffs by channel_id for quick lookup against caller actions.
        diffs_by_id = {d["channel_id"]: d for d in diffs if d.get("channel_id") is not None}

        # Default: skip everything that wasn't explicitly called out (safest).
        actions_by_id: dict[int, ApplyChannelAction] = {}
        if body and body.actions:
            for a in body.actions:
                actions_by_id[a.channel_id] = a

        renamed: list[dict] = []
        merged: list[dict] = []
        skipped: list[dict] = []
        errors: list[dict] = []
        # Every journal write's result, for journalRowsUnwritten (bead ftidn).
        norm_journaled: list = []

        for channel_id, diff in diffs_by_id.items():
            requested = actions_by_id.get(channel_id)
            if requested is None:
                skipped.append({"channel_id": channel_id, "reason": "no action specified"})
                continue

            action = (requested.action or "skip").lower()
            if action == "skip":
                skipped.append({"channel_id": channel_id, "reason": "skip"})
                continue

            if action == "rename":
                # Refuse to rename into a collision: caller should choose merge.
                if diff.get("collision"):
                    errors.append({
                        "channel_id": channel_id,
                        "error": "rename would collide with existing channel; choose merge or skip",
                    })
                    continue
                new_name = diff["proposed_name"]
                current_name = diff["current_name"]
                try:
                    await client.update_channel(channel_id, {"name": new_name})
                    norm_journaled.append(journal.log_entry(
                        category="channel",
                        action_type="rename",
                        entity_id=channel_id,
                        entity_name=new_name,
                        description=f"Renamed channel '{current_name}' → '{new_name}' via normalization apply-to-channels",
                        before_value={"name": current_name},
                        after_value={"name": new_name},
                        user_initiated=True,
                    ))
                    renamed.append({
                        "channel_id": channel_id,
                        "old_name": current_name,
                        "new_name": new_name,
                    })
                    logger.info("[NORMALIZE] Renamed channel id=%s '%s' -> '%s'",
                                channel_id, current_name, new_name)
                except Exception as e:
                    logger.warning(
                        "[NORMALIZE] Failed to rename channel %s: %s",
                        channel_id, redact_exception(e),
                    )
                    errors.append({"channel_id": channel_id, "error": stored_exception_text(e)})
                continue

            if action == "merge":
                target_id = requested.merge_target_id or diff.get("collision_target_id")
                if not target_id:
                    errors.append({
                        "channel_id": channel_id,
                        "error": "merge requested but no merge target identified",
                    })
                    continue
                if planned_channels is not None:
                    source_channel = {"id": channel_id, **planned_channels[str(channel_id)]}
                    target_channel = {"id": target_id, **planned_channels[str(target_id)]}
                else:
                    try:
                        source_channel = await client.get_channel(channel_id)
                        target_channel = await client.get_channel(target_id)
                    except Exception as e:
                        logger.warning("[NORMALIZE] Failed to fetch channels for merge %s -> %s: %s",
                                       channel_id, target_id, redact_exception(e))
                        errors.append({"channel_id": channel_id, "error": stored_exception_text(e)})
                        continue

                # Merge streams into target preserving order, deduping by id.
                target_streams = list(target_channel.get("streams", []) or [])
                seen = set(target_streams)
                added = 0
                for sid in source_channel.get("streams", []) or []:
                    if sid not in seen:
                        target_streams.append(sid)
                        seen.add(sid)
                        added += 1

                try:
                    if added:
                        await client.update_channel(target_id, {"streams": target_streams})
                    await client.delete_channel(channel_id)
                except Exception as e:
                    logger.warning("[NORMALIZE] Merge failed %s -> %s: %s",
                                   channel_id, target_id, redact_exception(e))
                    errors.append({"channel_id": channel_id, "error": stored_exception_text(e)})
                    continue

                norm_journaled.append(journal.log_entry(
                    category="channel",
                    action_type="merge",
                    entity_id=target_id,
                    entity_name=target_channel.get("name") or "",
                    description=(
                        f"Merged '{source_channel.get('name') or ''}' into "
                        f"'{target_channel.get('name') or ''}' via normalization apply-to-channels"
                    ),
                    before_value={
                        "source_channel": {
                            "id": channel_id,
                            "name": source_channel.get("name"),
                            "stream_count": len(source_channel.get("streams") or []),
                        },
                        "target_channel": {
                            "id": target_id,
                            "name": target_channel.get("name"),
                            "stream_count": len(target_channel.get("streams") or []),
                        },
                    },
                    after_value={
                        "target_channel_id": target_id,
                        "streams_added": added,
                        "deleted_source_id": channel_id,
                    },
                    user_initiated=True,
                ))
                merged.append({
                    "channel_id": channel_id,
                    "target_id": target_id,
                    "streams_added": added,
                })
                logger.info("[NORMALIZE] Merged channel %s into %s (+%s streams)",
                            channel_id, target_id, added)
                continue

            errors.append({
                "channel_id": channel_id,
                "error": f"unknown action '{requested.action}'",
            })

        # Bulk-apply audit entry (bd-eio04.12). Captures who (user_initiated
        # flag), counts for each outcome, and the rule-set hash so reviewers
        # can correlate the run against the rules that were active at the
        # time. Entity-level rename/merge entries are written above.
        actor_name = "apply-to-channels"
        if _admin is not None:
            try:
                actor_name = _admin.username or actor_name
            except AttributeError:
                pass

        norm_journaled.append(journal.log_entry(
            category="channel",
            action_type="bulk_apply_normalization",
            entity_name=actor_name,
            description=(
                f"Bulk normalization apply-to-channels: "
                f"renamed={len(renamed)}, merged={len(merged)}, "
                f"skipped={len(skipped)}, errors={len(errors)}"
            ),
            before_value={
                "actor": actor_name,
                "rule_set_hash": rule_set_hash,
                "channels_considered": len(diffs_by_id),
            },
            after_value={
                "renamed": len(renamed),
                "merged": len(merged),
                "skipped": len(skipped),
                "errors": len(errors),
            },
            user_initiated=True,
        ))

        return journal_residue.respond({
            "dry_run": False,
            "status": "completed",
            "renamed": renamed,
            "merged": merged,
            "skipped": skipped,
            "errors": errors,
            "rule_set_hash": rule_set_hash,
        }, norm_journaled, context="normalization apply-to-channels", log_tag="NORMALIZATION")
    finally:
        if not dry_run and acquired:
            _APPLY_TO_CHANNELS_EXECUTE_LOCK.release()


# =============================================================================
# Lint findings (bd-eio04.7) — read-only view of the startup migration scan.
# =============================================================================


@router.get("/lint-findings")
async def get_normalization_lint_findings():
    """Return the cached lint findings for normalization rules.

    Findings are produced by the one-time startup scan (bd-eio04.7 migration
    pass) and also refreshed implicitly by write-time validation (write-time
    rejections never reach here because they fail with 422). UI surfaces
    these so pre-lint rows that would now fail can be fixed by the operator.
    The scan does not modify or disable any rule — this is a pure view.
    """
    logger.debug("[NORMALIZE] GET /lint-findings")
    try:
        from models import RuleLintFinding
        from tasks.rule_lint_scan import RULE_TYPE_NORMALIZATION

        session = get_session()
        try:
            findings = session.query(RuleLintFinding).filter(
                RuleLintFinding.rule_type == RULE_TYPE_NORMALIZATION
            ).order_by(RuleLintFinding.rule_id, RuleLintFinding.id).all()
            return {"findings": [f.to_dict() for f in findings]}
        finally:
            session.close()
    except Exception as e:
        logger.error("[NORMALIZE] Failed to get lint findings: %s", redact_exception(e))
        raise HTTPException(status_code=500, detail="Internal server error")

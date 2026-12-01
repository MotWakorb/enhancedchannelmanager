"""
Dummy EPG router — profile CRUD, channel assignments, preview, and XMLTV output.
"""
import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from auth import RequireAdminIfEnabled
from cache import get_cache
from concurrency import run_cpu_bound
from database import get_session
from dispatcharr_client import get_client
from log_utils import redact_log_diagnostic
from regex_lint import (
    lint_pattern,
    lint_substitution_pairs,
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

router = APIRouter(prefix="/api/dummy-epg", tags=["Dummy EPG"])

# Every route that writes takes ``RequireAdminIfEnabled`` (bead
# enhancedchannelmanager-f88y3.8), including ``POST /generate``, which rebuilds
# the shared XMLTV cache every client is served. Reads, the XMLTV feeds, the
# export and the two ``/preview`` POSTs (which write nothing) stay open. The
# MCP service principal is admitted.

cache = get_cache()


def _route_failure(detail: str, error: BaseException) -> HTTPException:
    """Log ``error`` scrubbed and return a 500 with a fixed ``detail``.

    ``str(error)`` is never the detail (enhancedchannelmanager-gkq8x): the
    XMLTV routes' exception is httpx text naming the internal Dispatcharr URL,
    and a database error quotes profile content. The app-level handler masks
    a 500 for HTTP clients, but the detail is still consumed in process.
    """
    logger.warning("[DUMMY-EPG] %s %s", detail, redact_log_diagnostic(str(error)))
    return HTTPException(status_code=500, detail=detail)


# =============================================================================
# Pydantic models
# =============================================================================


class SubstitutionPairModel(BaseModel):
    find: str
    replace: str
    is_regex: bool = False
    enabled: bool = True


class PatternVariantModel(BaseModel):
    name: str = "Default"
    title_pattern: Optional[str] = None
    time_pattern: Optional[str] = None
    date_pattern: Optional[str] = None
    title_template: Optional[str] = None
    description_template: Optional[str] = None
    channel_logo_url_template: Optional[str] = None
    program_poster_url_template: Optional[str] = None
    pattern_builder_examples: Optional[str] = None
    upcoming_title_template: Optional[str] = None
    upcoming_description_template: Optional[str] = None
    ended_title_template: Optional[str] = None
    ended_description_template: Optional[str] = None
    fallback_title_template: Optional[str] = None
    fallback_description_template: Optional[str] = None


class ProfileCreateRequest(BaseModel):
    name: str
    enabled: bool = True
    name_source: str = "channel"
    stream_index: int = 1
    title_pattern: Optional[str] = None
    time_pattern: Optional[str] = None
    date_pattern: Optional[str] = None
    substitution_pairs: list[SubstitutionPairModel] = []
    title_template: Optional[str] = None
    description_template: Optional[str] = None
    upcoming_title_template: Optional[str] = None
    upcoming_description_template: Optional[str] = None
    ended_title_template: Optional[str] = None
    ended_description_template: Optional[str] = None
    fallback_title_template: Optional[str] = None
    fallback_description_template: Optional[str] = None
    event_timezone: str = "US/Eastern"
    output_timezone: Optional[str] = None
    program_duration: int = 180
    categories: Optional[str] = None
    channel_logo_url_template: Optional[str] = None
    program_poster_url_template: Optional[str] = None
    tvg_id_template: str = "ecm-{channel_number}"
    include_date_tag: bool = False
    include_live_tag: bool = False
    include_new_tag: bool = False
    pattern_builder_examples: Optional[str] = None
    pattern_variants: Optional[list[PatternVariantModel]] = None
    channel_group_ids: Optional[list[int]] = None


class ProfileUpdateRequest(BaseModel):
    name: Optional[str] = None
    enabled: Optional[bool] = None
    name_source: Optional[str] = None
    stream_index: Optional[int] = None
    title_pattern: Optional[str] = None
    time_pattern: Optional[str] = None
    date_pattern: Optional[str] = None
    substitution_pairs: Optional[list[SubstitutionPairModel]] = None
    title_template: Optional[str] = None
    description_template: Optional[str] = None
    upcoming_title_template: Optional[str] = None
    upcoming_description_template: Optional[str] = None
    ended_title_template: Optional[str] = None
    ended_description_template: Optional[str] = None
    fallback_title_template: Optional[str] = None
    fallback_description_template: Optional[str] = None
    event_timezone: Optional[str] = None
    output_timezone: Optional[str] = None
    program_duration: Optional[int] = None
    categories: Optional[str] = None
    channel_logo_url_template: Optional[str] = None
    program_poster_url_template: Optional[str] = None
    tvg_id_template: Optional[str] = None
    include_date_tag: Optional[bool] = None
    include_live_tag: Optional[bool] = None
    include_new_tag: Optional[bool] = None
    pattern_builder_examples: Optional[str] = None
    pattern_variants: Optional[list[PatternVariantModel]] = None
    channel_group_ids: Optional[list[int]] = None


class ImportYAMLRequest(BaseModel):
    """Request to import profiles from YAML."""
    yaml_content: str = Field(max_length=IMPORT_MAX_CHARS)
    overwrite: bool = False


class PreviewRequest(BaseModel):
    sample_name: str
    substitution_pairs: list[SubstitutionPairModel] = []
    title_pattern: Optional[str] = None
    time_pattern: Optional[str] = None
    date_pattern: Optional[str] = None
    title_template: Optional[str] = None
    description_template: Optional[str] = None
    upcoming_title_template: Optional[str] = None
    upcoming_description_template: Optional[str] = None
    ended_title_template: Optional[str] = None
    ended_description_template: Optional[str] = None
    fallback_title_template: Optional[str] = None
    fallback_description_template: Optional[str] = None
    event_timezone: str = "US/Eastern"
    output_timezone: Optional[str] = None
    program_duration: int = 180
    channel_logo_url_template: Optional[str] = None
    program_poster_url_template: Optional[str] = None
    pattern_variants: Optional[list[PatternVariantModel]] = None
    # When true, response includes a per-template trace of placeholders,
    # pipe transforms (input→output) and conditional branches taken —
    # powers the preview UI's expandable trace view.
    include_trace: bool = False


class BatchPreviewRequest(BaseModel):
    sample_names: list[str]
    substitution_pairs: list[SubstitutionPairModel] = []
    title_pattern: Optional[str] = None
    time_pattern: Optional[str] = None
    date_pattern: Optional[str] = None
    title_template: Optional[str] = None
    description_template: Optional[str] = None
    upcoming_title_template: Optional[str] = None
    upcoming_description_template: Optional[str] = None
    ended_title_template: Optional[str] = None
    ended_description_template: Optional[str] = None
    fallback_title_template: Optional[str] = None
    fallback_description_template: Optional[str] = None
    event_timezone: str = "US/Eastern"
    output_timezone: Optional[str] = None
    program_duration: int = 180
    channel_logo_url_template: Optional[str] = None
    program_poster_url_template: Optional[str] = None
    pattern_variants: Optional[list[PatternVariantModel]] = None


# =============================================================================
# Profile CRUD
# =============================================================================


@router.get("/profiles")
async def list_profiles(db: Session = Depends(get_session)):
    """List all profiles with assignment count."""
    logger.debug("[DUMMY-EPG] GET /profiles")
    try:
        from models import DummyEPGProfile
        profiles = db.query(DummyEPGProfile).all()
        result = []
        for profile in profiles:
            d = profile.to_dict()
            d["group_count"] = len(profile.get_channel_group_ids())
            result.append(d)
        return result
    except Exception as e:
        raise _route_failure("Failed to list dummy EPG profiles.", e)
    finally:
        db.close()


def _lint_dummy_epg_profile_request(req) -> None:
    """Raise HTTP 422 if any pattern field on the profile request fails
    the regex linter (bd-eio04.7).

    Lints:
      - ``title_pattern``, ``time_pattern``, ``date_pattern`` (top-level)
      - ``find`` on substitution pairs flagged ``is_regex=True``
      - Pattern fields inside each ``pattern_variants`` entry
    """
    violations = []
    for name in ("title_pattern", "time_pattern", "date_pattern"):
        violations.extend(lint_pattern(getattr(req, name, None), field=name))

    sub_pairs = getattr(req, "substitution_pairs", None)
    if sub_pairs:
        # Pydantic models need to be serialized so the helper sees dicts.
        pairs_as_dicts = [
            p.model_dump() if hasattr(p, "model_dump") else p for p in sub_pairs
        ]
        violations.extend(
            lint_substitution_pairs(pairs_as_dicts, prefix="substitution_pairs")
        )

    variants = getattr(req, "pattern_variants", None)
    if variants:
        for idx, variant in enumerate(variants):
            v = variant.model_dump() if hasattr(variant, "model_dump") else variant
            if not isinstance(v, dict):
                continue
            for name in ("title_pattern", "time_pattern", "date_pattern"):
                violations.extend(
                    lint_pattern(
                        v.get(name), field=f"pattern_variants[{idx}].{name}"
                    )
                )

    if violations:
        logger.warning(
            "[DUMMY-EPG] Rejected profile — %d lint violation(s): %s",
            len(violations),
            [(v.field, v.code) for v in violations],
        )
        raise HTTPException(
            status_code=422, detail=violations_to_http_detail(violations)
        )


@router.post("/profiles")
async def create_profile(
    req: ProfileCreateRequest,
    db: Session = Depends(get_session),
    _admin=RequireAdminIfEnabled,
):
    """Create a new Dummy EPG profile."""
    logger.debug("[DUMMY-EPG] POST /profiles name=%s", req.name)
    try:
        from models import DummyEPGProfile
        # Lint regex patterns before any DB work (bd-eio04.7).
        _lint_dummy_epg_profile_request(req)
        # Check for duplicate name
        existing = db.query(DummyEPGProfile).filter(
            DummyEPGProfile.name == req.name
        ).first()
        if existing:
            logger.warning("[DUMMY-EPG] Profile name already exists: %s", req.name)
            raise HTTPException(status_code=409, detail=f"Profile with name '{req.name}' already exists")

        profile = DummyEPGProfile(
            name=req.name,
            enabled=req.enabled,
            name_source=req.name_source,
            stream_index=req.stream_index,
            title_pattern=req.title_pattern,
            time_pattern=req.time_pattern,
            date_pattern=req.date_pattern,
            title_template=req.title_template,
            description_template=req.description_template,
            upcoming_title_template=req.upcoming_title_template,
            upcoming_description_template=req.upcoming_description_template,
            ended_title_template=req.ended_title_template,
            ended_description_template=req.ended_description_template,
            fallback_title_template=req.fallback_title_template,
            fallback_description_template=req.fallback_description_template,
            event_timezone=req.event_timezone,
            output_timezone=req.output_timezone,
            program_duration=req.program_duration,
            categories=req.categories,
            channel_logo_url_template=req.channel_logo_url_template,
            program_poster_url_template=req.program_poster_url_template,
            tvg_id_template=req.tvg_id_template,
            include_date_tag=req.include_date_tag,
            include_live_tag=req.include_live_tag,
            include_new_tag=req.include_new_tag,
            pattern_builder_examples=req.pattern_builder_examples,
        )
        if req.substitution_pairs:
            profile.set_substitution_pairs([p.model_dump() for p in req.substitution_pairs])
        if req.pattern_variants:
            profile.set_pattern_variants([v.model_dump() for v in req.pattern_variants])
        if req.channel_group_ids is not None:
            profile.set_channel_group_ids(req.channel_group_ids)

        db.add(profile)
        db.commit()
        db.refresh(profile)

        cache.invalidate_prefix("dummy_epg_xmltv")
        logger.info("[DUMMY-EPG] Created profile id=%s name=%s", profile.id, profile.name)
        return profile.to_dict()
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise _route_failure("Failed to create the dummy EPG profile.", e)
    finally:
        db.close()


@router.get("/profiles/{profile_id}")
async def get_profile(profile_id: int, db: Session = Depends(get_session)):
    """Get a single profile with its assignments."""
    logger.debug("[DUMMY-EPG] GET /profiles/%s", profile_id)
    try:
        from models import DummyEPGProfile
        profile = db.query(DummyEPGProfile).filter(
            DummyEPGProfile.id == profile_id
        ).first()
        if not profile:
            logger.warning("[DUMMY-EPG] Profile not found: %s", profile_id)
            raise HTTPException(status_code=404, detail="Profile not found")
        return profile.to_dict()
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(f"Failed to read dummy EPG profile {profile_id}.", e)
    finally:
        db.close()


@router.patch("/profiles/{profile_id}")
async def update_profile(
    profile_id: int,
    req: ProfileUpdateRequest,
    db: Session = Depends(get_session),
    _admin=RequireAdminIfEnabled,
):
    """Update a profile (partial)."""
    logger.debug("[DUMMY-EPG] PATCH /profiles/%s", profile_id)
    try:
        from models import DummyEPGProfile
        # Lint regex patterns on the update (bd-eio04.7). Only fields
        # actually present in the PATCH are linted — an operator renaming
        # a profile shouldn't hit a 422 for a pattern they didn't edit.
        _lint_dummy_epg_profile_request(req)
        profile = db.query(DummyEPGProfile).filter(
            DummyEPGProfile.id == profile_id
        ).first()
        if not profile:
            logger.warning("[DUMMY-EPG] Profile not found: %s", profile_id)
            raise HTTPException(status_code=404, detail="Profile not found")

        # Check for name conflict if name is being changed
        if req.name is not None and req.name != profile.name:
            existing = db.query(DummyEPGProfile).filter(
                DummyEPGProfile.name == req.name,
                DummyEPGProfile.id != profile_id,
            ).first()
            if existing:
                logger.warning("[DUMMY-EPG] Profile name already exists: %s", req.name)
                raise HTTPException(status_code=409, detail=f"Profile with name '{req.name}' already exists")

        update_data = req.model_dump(exclude_unset=True)
        sub_pairs = update_data.pop("substitution_pairs", None)
        pattern_variants = update_data.pop("pattern_variants", None)
        channel_group_ids = update_data.pop("channel_group_ids", None)

        for field, value in update_data.items():
            setattr(profile, field, value)

        if sub_pairs is not None:
            profile.set_substitution_pairs([p.model_dump() if hasattr(p, "model_dump") else p for p in sub_pairs])
        if pattern_variants is not None:
            profile.set_pattern_variants([v.model_dump() if hasattr(v, "model_dump") else v for v in pattern_variants])
        if channel_group_ids is not None:
            profile.set_channel_group_ids(channel_group_ids)

        db.commit()
        db.refresh(profile)

        cache.invalidate_prefix("dummy_epg_xmltv")
        logger.info("[DUMMY-EPG] Updated profile id=%s", profile_id)
        return profile.to_dict()
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise _route_failure(f"Failed to update dummy EPG profile {profile_id}.", e)
    finally:
        db.close()


@router.delete("/profiles/{profile_id}", status_code=204)
async def delete_profile(
    profile_id: int,
    db: Session = Depends(get_session),
    _admin=RequireAdminIfEnabled,
):
    """Delete a profile and its assignments (cascade)."""
    logger.debug("[DUMMY-EPG] DELETE /profiles/%s", profile_id)
    try:
        from models import DummyEPGProfile
        profile = db.query(DummyEPGProfile).filter(
            DummyEPGProfile.id == profile_id
        ).first()
        if not profile:
            logger.warning("[DUMMY-EPG] Profile not found: %s", profile_id)
            raise HTTPException(status_code=404, detail="Profile not found")

        # Best-effort: clean up matching Dispatcharr EPG source(s)
        try:
            client = get_client()
            epg_sources = await client.get_epg_sources()
            suffix = f"/dummy-epg/xmltv/{profile_id}"
            for src in epg_sources:
                if (src.get("url") or "").endswith(suffix):
                    await client.delete_epg_source(src["id"])
                    logger.info("[DUMMY-EPG] Deleted Dispatcharr EPG source id=%s for profile %s", src["id"], profile_id)
        except Exception as e:
            logger.warning(
                "[DUMMY-EPG] Could not clean up Dispatcharr EPG source for profile %s: %s",
                profile_id, redact_log_diagnostic(str(e)),
            )

        db.delete(profile)
        db.commit()

        cache.invalidate_prefix("dummy_epg_xmltv")
        logger.info("[DUMMY-EPG] Deleted profile id=%s", profile_id)
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise _route_failure(f"Failed to delete dummy EPG profile {profile_id}.", e)
    finally:
        db.close()


# =============================================================================
# Preview & Output
# =============================================================================


@router.post("/preview")
async def preview_epg(req: PreviewRequest):
    """Test the EPG pipeline with sample data. Zero-write and zero-read — the
    request carries everything the engine needs. When include_trace=true the
    response carries a `traces` dict with per-field step-by-step rendering
    (placeholders, pipes, conditionals)."""
    logger.debug("[DUMMY-EPG] POST /preview sample_name=%s trace=%s", req.sample_name, req.include_trace)
    try:
        from dummy_epg_engine import preview_pipeline
        config = _build_preview_config(req)
        # Offload template/regex rendering off event loop (bd-w3z4h)
        result = await run_cpu_bound(
            preview_pipeline,
            config, req.sample_name,
            include_trace=req.include_trace,
        )
        return result
    except Exception as e:
        _raise_for_unknown_timezone(e)
        raise _route_failure("Dummy EPG preview failed.", e)


@router.post("/preview/batch")
async def preview_epg_batch(req: BatchPreviewRequest):
    """Test the EPG pipeline with multiple sample names. Zero-write and
    zero-read — the request carries everything the engine needs."""
    logger.debug("[DUMMY-EPG] POST /preview/batch count=%s", len(req.sample_names))
    try:
        from dummy_epg_engine import preview_pipeline_batch
        config = _build_preview_config(req)
        # Offload batch template/regex rendering off event loop (bd-w3z4h)
        results = await run_cpu_bound(
            preview_pipeline_batch, config, req.sample_names[:100],  # Cap at 100
        )
        _annotate_event_sync_start_validity(results, config)
        return results
    except Exception as e:
        _raise_for_unknown_timezone(e)
        raise _route_failure("Dummy EPG batch preview failed.", e)


def _raise_for_unknown_timezone(error: BaseException) -> None:
    """Answer an operator's unknown ``event_timezone`` with a 400 naming it.

    The one local validation failure a preview raises: ``compute_event_times``
    builds ``pytz.timezone(event_timezone)`` from the request. Its text is the
    zone the operator typed, scrubbed like any diagnostic.
    """
    import pytz

    if isinstance(error, pytz.UnknownTimeZoneError):
        raise HTTPException(
            status_code=400,
            detail=f"Unknown timezone: {redact_log_diagnostic(str(error))}",
        )


def _annotate_event_sync_start_validity(results: list, config: dict) -> None:
    """Stamp ``event_sync_start_valid`` onto each batch-preview result.

    bead hirm6: the Event Sync Test Patterns panel drives this endpoint, and
    its 'Parsed' verdict must mean "the Event Sync matcher would actually
    build a start time from these groups" — group PRESENCE alone lets
    'A vs B @ 45 Jul 06:00 PM ET' (day 45) or a garbage month show as
    parsed while being unmatchable at preview/run time. The flag delegates
    to ``services.event_sync_matcher.groups_would_build_start`` (the exact
    ``_groups_have_complete_time`` + ``_build_start`` semantics — valid
    month name, hour <= 23, a real calendar date, never guessed).

    Read-only annotation of an already-computed response — the endpoint
    stays zero-write. One shared ``now`` anchors year inference across the
    batch so rows are judged consistently. Imported lazily: the matcher
    module (rapidfuzz) stays off this router's import path for every other
    endpoint.
    """
    from datetime import datetime

    import pytz

    from services.event_sync_matcher import (
        DEFAULT_EVENT_TIMEZONE,
        groups_would_build_start,
    )

    event_timezone = config.get("event_timezone") or DEFAULT_EVENT_TIMEZONE
    try:
        now = datetime.now(pytz.timezone(event_timezone))
    except pytz.UnknownTimeZoneError:
        event_timezone = DEFAULT_EVENT_TIMEZONE
        now = datetime.now(pytz.timezone(event_timezone))
    for result in results:
        result["event_sync_start_valid"] = (
            bool(result.get("matched"))
            and groups_would_build_start(
                result.get("groups"),
                event_timezone=event_timezone,
                now=now,
            )
        )


def _build_preview_config(req) -> dict:
    """Build a config dict from a preview request for the engine."""
    config = {
        "substitution_pairs": [p.model_dump() for p in req.substitution_pairs],
        "title_pattern": req.title_pattern,
        "time_pattern": req.time_pattern,
        "date_pattern": req.date_pattern,
        "title_template": req.title_template,
        "description_template": req.description_template,
        "upcoming_title_template": req.upcoming_title_template,
        "upcoming_description_template": req.upcoming_description_template,
        "ended_title_template": req.ended_title_template,
        "ended_description_template": req.ended_description_template,
        "fallback_title_template": req.fallback_title_template,
        "fallback_description_template": req.fallback_description_template,
        "event_timezone": req.event_timezone,
        "output_timezone": req.output_timezone,
        "program_duration": req.program_duration,
        "channel_logo_url_template": req.channel_logo_url_template,
        "program_poster_url_template": req.program_poster_url_template,
    }
    if req.pattern_variants:
        config["pattern_variants"] = [v.model_dump() for v in req.pattern_variants]
    return config


def _resolve_group_assignments(channel_group_ids: list, channel_map: dict) -> list:
    """Resolve group IDs to channel assignment dicts from channel_map."""
    group_ids = set(channel_group_ids)
    assignments = []
    for ch_id, ch in channel_map.items():
        if ch.get("channel_group_id") in group_ids:
            assignments.append({"channel_id": ch_id, "channel_name": ch.get("name", "")})
    return assignments


async def _fetch_all_channels() -> dict:
    """Fetch all channels from Dispatcharr (paginated) and return {id: channel_dict}.

    Stream IDs (ints) in each channel's 'streams' field are resolved to
    full stream dicts so that generate_channel_xml can access stream names.
    """
    client = get_client()
    all_channels = []
    page = 1
    while True:
        resp = await client.get_channels(page=page, page_size=500)
        results = resp.get("results", [])
        all_channels.extend(results)
        if not resp.get("next"):
            break
        page += 1

    channel_map = {ch["id"]: ch for ch in all_channels}

    # Resolve stream IDs to stream dicts (API returns ints)
    all_stream_ids = set()
    for ch in all_channels:
        for s in ch.get("streams", []):
            if isinstance(s, int):
                all_stream_ids.add(s)
    if all_stream_ids:
        try:
            stream_details = await client.get_streams_by_ids(list(all_stream_ids))
            stream_by_id = {s["id"]: s for s in stream_details}
            for ch in channel_map.values():
                raw = ch.get("streams", [])
                if raw and isinstance(raw[0], int):
                    ch["streams"] = [
                        stream_by_id.get(sid, {"id": sid, "name": f"Stream {sid}"})
                        for sid in raw
                    ]
        except Exception as e:
            logger.warning("[DUMMY-EPG] Failed to resolve stream names: %s", redact_log_diagnostic(str(e)))

    return channel_map


@router.get("/xmltv")
async def get_xmltv_all(db: Session = Depends(get_session)):
    """Combined XMLTV output for all enabled profiles."""
    logger.debug("[DUMMY-EPG] GET /xmltv")
    try:
        # Check cache first
        cached = cache.get("dummy_epg_xmltv_all", ttl=300)
        if cached is not None:
            logger.debug("[DUMMY-EPG] Returning cached XMLTV (all profiles)")
            return Response(content=cached, media_type="application/xml")

        from models import DummyEPGProfile
        from dummy_epg_engine import generate_xmltv

        profiles = db.query(DummyEPGProfile).filter(
            DummyEPGProfile.enabled == True  # noqa: E712
        ).all()

        channel_map = await _fetch_all_channels()

        # Build profile data — resolve group IDs to channel assignments
        profile_data = []
        for profile in profiles:
            p_dict = profile.to_dict()
            p_dict["channel_assignments"] = _resolve_group_assignments(
                p_dict.get("channel_group_ids", []), channel_map
            )
            p_dict["channel_map"] = channel_map
            profile_data.append(p_dict)

        # Offload XML generation off event loop (bd-w3z4h)
        xml_string = await run_cpu_bound(generate_xmltv, profile_data, channel_map)
        cache.set("dummy_epg_xmltv_all", xml_string)

        logger.info("[DUMMY-EPG] Generated XMLTV for %s enabled profiles", len(profiles))
        return Response(content=xml_string, media_type="application/xml")
    except Exception as e:
        raise _route_failure("Failed to generate the dummy EPG XMLTV.", e)
    finally:
        db.close()


@router.get("/xmltv/{profile_id}")
async def get_xmltv_profile(profile_id: int, db: Session = Depends(get_session)):
    """XMLTV output for a single profile."""
    logger.debug("[DUMMY-EPG] GET /xmltv/%s", profile_id)
    try:
        cache_key = f"dummy_epg_xmltv_{profile_id}"
        cached = cache.get(cache_key, ttl=300)
        if cached is not None:
            logger.debug("[DUMMY-EPG] Returning cached XMLTV for profile %s", profile_id)
            return Response(content=cached, media_type="application/xml")

        from models import DummyEPGProfile
        from dummy_epg_engine import generate_xmltv

        profile = db.query(DummyEPGProfile).filter(
            DummyEPGProfile.id == profile_id
        ).first()
        if not profile:
            logger.warning("[DUMMY-EPG] Profile not found: %s", profile_id)
            raise HTTPException(status_code=404, detail="Profile not found")

        channel_map = await _fetch_all_channels()

        p_dict = profile.to_dict()
        p_dict["channel_assignments"] = _resolve_group_assignments(
            p_dict.get("channel_group_ids", []), channel_map
        )
        p_dict["channel_map"] = channel_map
        profile_data = [p_dict]

        # Offload XML generation off event loop (bd-w3z4h)
        xml_string = await run_cpu_bound(generate_xmltv, profile_data, channel_map)
        cache.set(cache_key, xml_string)

        logger.info("[DUMMY-EPG] Generated XMLTV for profile %s", profile_id)
        return Response(content=xml_string, media_type="application/xml")
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(
            f"Failed to generate the dummy EPG XMLTV for profile {profile_id}.", e
        )
    finally:
        db.close()


class GenerateProfilesRequest(BaseModel):
    profile_ids: list[int] = Field(default_factory=list, max_length=499)


@router.post("/generate")
async def force_regenerate(
    body: GenerateProfilesRequest | None = None,
    db: Session = Depends(get_session),
    _admin=RequireAdminIfEnabled,
):
    """Force regeneration of all XMLTV cache."""
    logger.debug("[DUMMY-EPG] POST /generate")
    try:
        from models import DummyEPGProfile
        from dummy_epg_engine import generate_xmltv

        # Invalidate all XMLTV cache
        cache.invalidate_prefix("dummy_epg_xmltv")

        query = db.query(DummyEPGProfile).filter(
            DummyEPGProfile.enabled == True  # noqa: E712
        )
        if body is not None:
            query = query.filter(DummyEPGProfile.id.in_(body.profile_ids))
        profiles = query.all()

        channel_map = await _fetch_all_channels()

        # Build profile data — resolve group IDs to channel assignments
        profile_data = []
        for profile in profiles:
            p_dict = profile.to_dict()
            p_dict["channel_assignments"] = _resolve_group_assignments(
                p_dict.get("channel_group_ids", []), channel_map
            )
            p_dict["channel_map"] = channel_map
            profile_data.append(p_dict)

        # Offload XML generation off event loop (bd-w3z4h)
        xml_string = await run_cpu_bound(generate_xmltv, profile_data, channel_map)
        cache.set("dummy_epg_xmltv_all", xml_string)

        # Also cache per-profile (each offloaded)
        for profile in profiles:
            p_dict = profile.to_dict()
            p_dict["channel_assignments"] = _resolve_group_assignments(
                p_dict.get("channel_group_ids", []), channel_map
            )
            p_dict["channel_map"] = channel_map
            per_xml = await run_cpu_bound(generate_xmltv, [p_dict], channel_map)
            cache.set(f"dummy_epg_xmltv_{profile.id}", per_xml)

        logger.info("[DUMMY-EPG] Force-regenerated XMLTV for %s enabled profiles", len(profiles))
        return {"status": "ok", "profiles_generated": len(profiles)}
    except Exception as e:
        raise _route_failure("Failed to regenerate the dummy EPG XMLTV.", e)
    finally:
        db.close()


@router.get("/profiles/export/yaml")
async def export_dummy_epg_profiles_yaml():
    """Export all Dummy EPG profiles as YAML.

    Includes portable channel_group_names alongside numeric IDs
    so profiles can be shared between ECM instances.
    """
    import yaml
    from datetime import datetime as dt
    from fastapi.responses import PlainTextResponse
    from models import DummyEPGProfile

    logger.debug("[DUMMY-EPG] GET /profiles/export/yaml")
    db = get_session()
    try:
        profiles = db.query(DummyEPGProfile).order_by(DummyEPGProfile.name).all()

        # Build group id→name lookup for portable export
        client = get_client()
        group_id_to_name = {}
        try:
            groups = await client.get_channel_groups()
            group_id_to_name = {g["id"]: g["name"] for g in groups}
        except Exception as e:
            logger.warning(
                "[DUMMY-EPG] Could not fetch channel groups for YAML export: %s",
                redact_log_diagnostic(str(e)),
            )

        # Fields to exclude from export (runtime/internal only)
        exclude_keys = {"id", "created_at", "updated_at", "last_generated_at"}

        export_profiles = []
        for profile in profiles:
            d = profile.to_dict()
            # Remove runtime fields
            profile_dict = {k: v for k, v in d.items() if k not in exclude_keys}
            # Add portable group names
            group_ids = d.get("channel_group_ids", []) or []
            profile_dict["channel_group_names"] = [
                group_id_to_name[gid] for gid in group_ids if gid in group_id_to_name
            ]
            export_profiles.append(profile_dict)

        export_data = {
            "version": 1,
            "exported_at": dt.utcnow().isoformat() + "Z",
            "profiles": export_profiles,
        }

        # safe_dump: the import reads with the bounded safe loader, which refuses
        # any !!python tag the full dumper could write (bead …-zmcuc).
        yaml_str = yaml.safe_dump(export_data, default_flow_style=False, sort_keys=False, allow_unicode=True)
        return PlainTextResponse(
            content=yaml_str,
            media_type="text/yaml",
            headers={"Content-Disposition": "attachment; filename=dummy_epg_profiles.yaml"},
        )
    except Exception as e:
        # Type only, and a fixed detail like the tag and normalization exports:
        # str(e) can carry profile content (a RepresenterError embeds the value).
        logger.error("[DUMMY-EPG] Failed to export profiles as YAML (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        db.close()


@router.post("/profiles/import/yaml")
async def import_dummy_epg_profiles_yaml(
    request: ImportYAMLRequest, _admin=RequireAdminIfEnabled,
):
    """Import Dummy EPG profiles from YAML.

    Resolves portable channel_group_names to local channel_group_ids.
    """
    import yaml

    logger.debug("[DUMMY-EPG] POST /profiles/import/yaml - overwrite=%s", request.overwrite)
    try:
        # Parse YAML
        try:
            # Off the event loop (bead yx2pn): the bounded parser is pure Python.
            data = await asyncio.to_thread(
                safe_load_bounded, request.yaml_content, max_nodes=IMPORT_MAX_NODES
            )
        except YamlSafetyError as e:
            logger.warning("[DUMMY-EPG] Import refused: %s", redact_log_diagnostic(str(e)))
            raise HTTPException(
                status_code=400, detail=limit_message("Dummy EPG import", "import", e)
            )
        except yaml.YAMLError as e:
            # The operator's own parse error: the problem and its position
            # only. The quoted snippet can hold a credential that PyYAML's
            # " ... " cut hides from the URL rules (f88y3.5).
            raise HTTPException(status_code=400, detail=yaml_error_detail(e))

        # Accept both {"profiles": [...]} and a bare list
        if isinstance(data, list):
            data = {"profiles": data}

        if not isinstance(data, dict) or "profiles" not in data:
            raise HTTPException(status_code=400, detail="YAML must contain a 'profiles' array or be a list of profiles")
        if not isinstance(data["profiles"], list) or not all(
            isinstance(profile, dict) for profile in data["profiles"]
        ):
            raise HTTPException(status_code=400, detail="'profiles' must be a list of profile mappings")

        # Build group name→id lookup (case-insensitive)
        client = get_client()
        group_name_to_id = {}
        try:
            groups = await client.get_channel_groups()
            group_name_to_id = {g["name"].lower(): g["id"] for g in groups}
        except Exception as e:
            logger.warning(
                "[DUMMY-EPG] Could not fetch channel groups for YAML import: %s",
                redact_log_diagnostic(str(e)),
            )

        from models import DummyEPGProfile

        db = get_session()
        try:
            imported = []
            errors = []

            for i, profile_data in enumerate(data["profiles"]):
                profile_name = profile_data.get("name", f"Profile {i}")

                # Resolve channel_group_names → channel_group_ids
                if profile_data.get("channel_group_names") and not profile_data.get("channel_group_ids"):
                    resolved_ids = []
                    for gname in profile_data["channel_group_names"]:
                        gid = group_name_to_id.get(gname.lower())
                        if gid:
                            resolved_ids.append(gid)
                    if resolved_ids:
                        profile_data["channel_group_ids"] = resolved_ids

                # Strip portable-only fields
                profile_data.pop("channel_group_names", None)

                # Validate: name is required
                if not profile_data.get("name"):
                    errors.append({
                        "profile_index": i,
                        "profile_name": profile_name,
                        "errors": ["Profile name is required"],
                    })
                    continue

                # Check for duplicate
                existing = db.query(DummyEPGProfile).filter(
                    DummyEPGProfile.name == profile_data["name"]
                ).first()

                if existing:
                    if request.overwrite:
                        _apply_profile_fields(existing, profile_data)
                        imported.append({"name": existing.name, "action": "updated"})
                    else:
                        errors.append({
                            "profile_index": i,
                            "profile_name": profile_name,
                            "errors": ["Profile with this name already exists"],
                        })
                        continue
                else:
                    profile = DummyEPGProfile(name=profile_data["name"])
                    _apply_profile_fields(profile, profile_data)
                    db.add(profile)
                    imported.append({"name": profile.name, "action": "created"})

            db.commit()
            cache.invalidate_prefix("dummy_epg_xmltv")

            logger.info("[DUMMY-EPG] Imported %s profiles from YAML", len(imported))
            return {
                "success": True,
                "imported": imported,
                "errors": errors,
            }
        finally:
            db.close()
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure("Failed to import dummy EPG profiles.", e)


def _apply_profile_fields(profile, data: dict):
    """Apply profile fields from a dict to a DummyEPGProfile model instance."""
    simple_fields = [
        "name", "enabled", "name_source", "stream_index",
        "title_pattern", "time_pattern", "date_pattern",
        "title_template", "description_template",
        "upcoming_title_template", "upcoming_description_template",
        "ended_title_template", "ended_description_template",
        "fallback_title_template", "fallback_description_template",
        "event_timezone", "output_timezone", "program_duration",
        "categories", "channel_logo_url_template", "program_poster_url_template",
        "tvg_id_template", "include_date_tag", "include_live_tag", "include_new_tag",
        "pattern_builder_examples",
    ]
    for field in simple_fields:
        if field in data:
            setattr(profile, field, data[field])

    if "substitution_pairs" in data and data["substitution_pairs"]:
        profile.set_substitution_pairs(data["substitution_pairs"])
    if "pattern_variants" in data and data["pattern_variants"]:
        profile.set_pattern_variants(data["pattern_variants"])
    if "channel_group_ids" in data and data["channel_group_ids"] is not None:
        profile.set_channel_group_ids(data["channel_group_ids"])


# =============================================================================
# Lint findings (bd-eio04.7) — read-only view of the startup migration scan.
# =============================================================================


@router.get("/lint-findings")
async def get_dummy_epg_lint_findings(db: Session = Depends(get_session)):
    """Return the cached lint findings for dummy-EPG profiles.

    See ``routers/normalization.py::get_normalization_lint_findings`` for
    semantics. Findings are scoped to ``rule_type='dummy_epg'``.
    """
    logger.debug("[DUMMY-EPG] GET /lint-findings")
    try:
        from models import RuleLintFinding
        from tasks.rule_lint_scan import RULE_TYPE_DUMMY_EPG

        findings = db.query(RuleLintFinding).filter(
            RuleLintFinding.rule_type == RULE_TYPE_DUMMY_EPG
        ).order_by(RuleLintFinding.rule_id, RuleLintFinding.id).all()
        return {"findings": [f.to_dict() for f in findings]}
    except Exception as e:
        raise _route_failure("Failed to read dummy EPG lint findings.", e)

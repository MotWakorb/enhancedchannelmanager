"""Decode a new-format DBAS backup artifact into a restore :class:`ImportPlan`.

Bead ``enhancedchannelmanager-o8tbv`` — the "round-trip gap" glue. Every
backend restore primitive existed before this module
(``validate_artifact_manifest`` .17, ``run_restore`` / ``run_dry_run`` .18/.16,
every importer .10-.15) but NOTHING turned an on-disk
:func:`routers.backup.build_backup_artifact` ZIP into the
:class:`~dbas.preflight.ImportPlan` the orchestrator consumes. This module is
that decode step, and it is the SINGLE place an untrusted uploaded artifact is
unpacked into structured records.

Decode pipeline (validate-before-decode, never the reverse)
-----------------------------------------------------------
1. :func:`routers.backup.validate_artifact_manifest` runs FIRST (version gate +
   per-member SHA-256) and passes its parsed manifest to
   :func:`decode_artifact_to_plan`; decode never reads it a second time. The
   orchestrator then re-checks the
   schema-version a SECOND time in pre-flight (defence in depth — .17 + .18).

2. Per-category YAML (``categories/<section>.yaml``) is parsed and the entity
   list extracted from its ``dispatcharr.<section>`` / ``database.<section>``
   slice. Each artifact section maps to exactly one :class:`EntityType`. A
   member that is present but does not parse, exceeds the structure budget,
   or parses to the wrong shape refuses the whole restore
   (:class:`ArtifactCategoryRefused`).

3. The binary subtree (``binary/logos/<rel>`` + ``binary/metadata.json``) is
   decoded into metadata-only per-logo records. :func:`logo_content_provider`
   reads and base64-encodes one member only when the importer reaches that logo,
   so the plan never retains aggregate logo payloads.

ZIP-SLIP / PATH-TRAVERSAL SAFETY (the untrusted-upload surface)
---------------------------------------------------------------
This module NEVER extracts a member to the filesystem. It reads named metadata
members and streams only logo members it chose from the enumerated binary
subtree. Every member name pulled from the artifact's own listing is screened by
:func:`_is_safe_member` (reject absolute paths, ``..`` segments, and backslash
separators) before it is read, so a crafted archive entry can never widen the
read surface. The logos importer (.15) independently re-validates each filename
basename before any upload — defence in depth.

Conventions (``docs/style_guide.md``): ``snake_case``; Google-style docstrings;
lazy ``%``-formatted logging; no secrets in any log line.
"""

from __future__ import annotations

import base64
import logging
import posixpath
import zipfile
from collections.abc import Awaitable, Callable

import yaml

from dbas.preflight import ImportPlan, PlanCategory
from dbas.restore_contracts import EntityType
from yaml_safety import BACKUP_MAX_NODES, YamlSafetyError, limit_message, safe_load_bounded

logger = logging.getLogger(__name__)


class CategoryShapeError(ValueError):
    """A category member parsed, but not to the shape its decoder reads.

    Internal to this module: :func:`_shape_refusal` turns it into
    :class:`ArtifactCategoryRefused`. Its text names Python TYPES only, never
    archive content, and goes only to the server log.
    """


class ArtifactCategoryRefused(Exception):
    """A category member is present but cannot be decoded, so the restore stops.

    Three causes, told apart by ``reason``:

    * ``"limit"``: a well-formed member exceeds the backup structure budget.
    * ``"malformed"``: the member does not parse as safe YAML, or is not UTF-8
      (bead ``enhancedchannelmanager-zmcuc``). It used to decode as an EMPTY
      category, so a preview reported zero rows for a category the archive
      carried and Apply quietly skipped it.
    * ``"wrong_shape"``: the member parses, but not to the shape its decoder
      reads: a list where a mapping belongs, a mapping where the row list
      belongs, or a row that is not a record (bead ``…-4h9af``). That decoded
      as an EMPTY category too, the same silent loss zmcuc closed for parse
      errors.

    Either way the whole restore stops before any destination call: an operator
    must not get a silently partial restore of a category that was really
    there. A member that is absent, or present and empty, is not refused, and
    neither is the producer's own degraded stub (see :func:`_section_value`).
    The message is fixed text naming the category; parser detail, which can
    quote archive content, goes only to the server log as an exception type.

    Attributes:
        category: The artifact section name, e.g. ``"channels"``.
        reason: ``"limit"``, ``"malformed"`` or ``"wrong_shape"``.
    """

    def __init__(self, category: str, exc: Exception):
        self.category = category
        subject = "Backup category '%s'" % category
        if isinstance(exc, YamlSafetyError):
            self.reason = "limit"
            message = limit_message(subject, "backup", exc)
        elif isinstance(exc, CategoryShapeError):
            self.reason = "wrong_shape"
            message = (
                "%s is not in the shape a restore expects; the restore was "
                "refused rather than treating the category as empty" % subject
            )
        else:
            self.reason = "malformed"
            message = (
                "%s could not be read as YAML; the restore was refused rather "
                "than treating the category as empty" % subject
            )
        super().__init__(message)


def _load_category_member(zf: zipfile.ZipFile, member: str, section_key: str) -> object:
    """Parse one category member within the backup structure budget.

    Raises:
        ArtifactCategoryRefused: The member exceeds a structure budget, or is
            not valid UTF-8 safe YAML.
    """
    try:
        return safe_load_bounded(zf.read(member).decode("utf-8"), max_nodes=BACKUP_MAX_NODES)
    except YamlSafetyError as exc:
        logger.warning("[DBAS-RESTORE] Category %s refused: %s", section_key, exc)
        raise ArtifactCategoryRefused(section_key, exc) from exc
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        logger.warning(
            "[DBAS-RESTORE] Category %s refused: unreadable YAML (%s)",
            section_key, type(exc).__name__,
        )
        raise ArtifactCategoryRefused(section_key, exc) from exc

# Artifact layout constants mirror routers.backup (the builder). Kept here as a
# local copy so the decoder does not import the heavy backup router module at
# import time; a drift between the two is caught by the round-trip test.
_CATEGORY_DIR = "categories"
_LOGO_DIR = "binary/logos"
_BINARY_METADATA = "binary/metadata.json"
_LOGO_READ_CHUNK_BYTES = (64 * 1024) - 1  # divisible by 3 for base64 chunking

# Artifact category-file (section) -> the EntityType it restores. The section
# key is the YAML leaf the builder wrote under ``dispatcharr`` / ``database``.
# Sections with no restorable EntityType (settings, scheduled_tasks, …) are not
# listed and are ignored by the decode — they are restored by the legacy YAML
# path, not the Phase-2 importers.
_SECTION_TO_ENTITY: dict[str, EntityType] = {
    "m3u_accounts": EntityType.M3U_ACCOUNT,
    "epg_sources": EntityType.EPG_SOURCE,
    "channel_groups": EntityType.CHANNEL_GROUP,
    "channel_profiles": EntityType.CHANNEL_PROFILE,
    "stream_profiles": EntityType.STREAM_PROFILE,
    # 7i8rf — the producer now emits these categories, so the decoder maps them
    # to the EntityTypes the WIRED apply importers consume (channels: 4vouz,
    # dispatcharr_users: l1p4p). Without these two rows the producer's bytes
    # decoded to nothing and restore was a silent no-op.
    "channels": EntityType.CHANNEL,
    "dispatcharr_users": EntityType.USER,
    # lc6zu — the settings/agents entity categories (importers:
    # dbas/importers/settings_agents.py). The core_settings/comskip SETTINGS
    # blobs are NOT listed here: they are key/value mappings, not entity lists,
    # and decode through their own seam (_decode_settings_category).
    "user_agents": EntityType.USER_AGENT,
    "dvr_rules": EntityType.DVR_RULE,
    # tyrg1 — the Dispatcharr ServerGroup an M3U account's ``server_group`` FK
    # points at. Its category is ordered BEFORE M3U_ACCOUNT in all three
    # registries so the account's FK has a populated namespace to remap
    # through; without this row the account could only drop the FK (g8tyd) and
    # the replica lost its provider connection-limit grouping.
    "server_groups": EntityType.SERVER_GROUP,
    # …-ciabe — the DVR category's instance half. The producer has already done
    # the upcoming/completed split, so every row in this section is one the
    # importer may schedule; it re-checks staleness against the clock at apply
    # time, because the interval between the backup and the restore is exactly
    # when "upcoming" stops being true.
    "upcoming_recordings": EntityType.UPCOMING_RECORDING,
}

# The SETTINGS-blob artifact sections (key/value mappings, not entity lists).
# Both decode into the SINGLE ``EntityType.SETTINGS`` plan category as
# self-describing records ``{"section": <name>, "values": {...}}`` — the
# contract the orchestrator's settings step consumes
# (restore_orchestrator._settings -> settings_agents.import_core_settings /
# import_comskip). Order here is the fixed apply order.
_SETTINGS_BLOB_SECTIONS: tuple[str, ...] = ("core_settings", "comskip")

# ECM's OWN settings blob (…-dfkbn item 4). It lives at the TOP LEVEL of
# ``categories/settings.yaml`` — not under ``dispatcharr`` / ``database`` — and
# decodes into its own :data:`EntityType.ECM_SETTINGS` category, distinct from
# the Dispatcharr core-settings blobs above. The builder has emitted this member
# since the artifact format existed; there was simply no decoder row for it, so
# ECM's settings silently reverted to defaults on every restore.
_ECM_SETTINGS_SECTION = "settings"

# ECM's own alert methods (#1027 review finding 3), ``database.alert_methods``
# in ``categories/alert_methods.yaml``; decodes into EntityType.ALERT_METHOD.
_ALERT_METHODS_SECTION = "alert_methods"

# The Dispatcharr LOGO INVENTORY section (…-dfkbn item 1). Deliberately absent
# from :data:`_SECTION_TO_ENTITY`: its rows are MERGED into the single
# ``EntityType.LOGO`` category alongside the binary subtree's byte-bearing
# records (see :func:`_merge_logo_records`), because two plan categories of the
# same EntityType would leave one of them permanently shadowed by
# ``ImportPlan.category``.
_LOGO_INVENTORY_SECTION = "logos"

# Where in the parsed category YAML each section's entity list lives. The
# Dispatcharr-managed sections sit under ``dispatcharr``; ECM DB sections under
# ``database``. We probe both so the decode is robust to either.
_YAML_CONTAINERS = ("dispatcharr", "database")


def _is_safe_member(name: str) -> bool:
    """True when an artifact member name is safe to ``zf.read()`` (no traversal).

    Rejects absolute paths, any ``..`` path segment, and backslash separators
    (a Windows-style traversal). This is a screen on the member NAME only — the
    decoder never writes a member to disk — but it keeps a crafted listing from
    widening the read surface beyond the well-formed subtree we expect.
    """
    if not name or name.startswith("/") or name.startswith("\\"):
        return False
    if "\\" in name:
        return False
    # Reject ANY parent-ref segment in the RAW name (before normalisation): a
    # ``binary/logos/../../x`` collapses to a harmless ``x`` under normpath, which
    # would mask the traversal intent. Screening the raw segments refuses the
    # crafted entry outright rather than silently relocating its read target.
    if ".." in name.split("/"):
        return False
    # Belt-and-braces: the normalised form must not escape upward either.
    normalized = posixpath.normpath(name)
    return not (normalized.startswith("..") or normalized.startswith("/"))


def _shape_refusal(section_key: str, detail: str) -> ArtifactCategoryRefused:
    """Log a wrong-shape category (types only) and build its refusal (…-4h9af)."""
    logger.warning(
        "[DBAS-RESTORE] Category %s refused: wrong shape (%s)", section_key, detail
    )
    return ArtifactCategoryRefused(section_key, CategoryShapeError(detail))


def _is_degraded_stub(value: object) -> bool:
    """The producer's ``{"_warning": ...}`` stub for a fetch that failed.

    ``routers/backup.py`` writes it in place of a section's rows when that
    section's fetch failed, and as the whole ``dispatcharr`` block when
    Dispatcharr was not connected. The backup reported it as degraded when it
    was taken; it is a known empty, not a wrong shape.
    """
    return isinstance(value, dict) and "_warning" in value


def _section_value(parsed: object, section_key: str) -> object:
    """The value stored under ``section_key``, or ``None`` when there is none.

    Probes the ``dispatcharr`` then ``database`` container. An empty member
    (``None``), an absent container and an absent key are all "no value". A
    document or container that is present but not a mapping is refused
    (bead ``…-4h9af``): it used to decode as an empty category.

    Raises:
        ArtifactCategoryRefused: ``reason="wrong_shape"``.
    """
    if parsed is None:
        return None
    if not isinstance(parsed, dict):
        raise _shape_refusal(
            section_key, "document is %s, not a mapping" % type(parsed).__name__
        )
    for container in _YAML_CONTAINERS:
        block = parsed.get(container)
        if block is None:
            continue
        if not isinstance(block, dict):
            raise _shape_refusal(
                section_key,
                "%s is %s, not a mapping" % (container, type(block).__name__),
            )
        if section_key in block:
            return block[section_key]
    return None


def _extract_section_entities(parsed: object, section_key: str) -> list[dict]:
    """Pull the entity list for ``section_key`` from a parsed category YAML.

    Returns the list of dict records (the raw archive rows). Empty when the
    member, container or key is absent, the value is ``null``, or it is the
    producer's degraded stub. Any other shape refuses the restore (bead
    ``…-4h9af``): a mapping where the row list belongs, a scalar, or a row
    that is not a record, all of which used to decode as empty or drop rows.

    Raises:
        ArtifactCategoryRefused: ``reason="wrong_shape"``.
    """
    rows = _section_value(parsed, section_key)
    if rows is None or _is_degraded_stub(rows):
        return []
    if not isinstance(rows, list):
        raise _shape_refusal(
            section_key, "rows are %s, not a list" % type(rows).__name__
        )
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise _shape_refusal(
                section_key,
                "row %d is %s, not a mapping" % (index, type(row).__name__),
            )
    return list(rows)


def _decode_categories(zf: zipfile.ZipFile) -> list[PlanCategory]:
    """Decode every ``categories/<section>.yaml`` member into PlanCategories.

    Only sections present in :data:`_SECTION_TO_ENTITY` produce a category; a
    section file that is missing, empty, or carries no rows yields an empty
    category (still listed so the operator sees "0" rather than a gap). A
    section file that does not parse refuses the restore
    (:class:`ArtifactCategoryRefused`, raised by :func:`_load_category_member`),
    and so does one that parses to the wrong shape
    (:func:`_extract_section_entities`, bead ``…-4h9af``).
    """
    categories: list[PlanCategory] = []
    names = set(zf.namelist())
    for section_key, entity_type in _SECTION_TO_ENTITY.items():
        member = "%s/%s.yaml" % (_CATEGORY_DIR, section_key)
        entities: list[dict] = []
        if member in names and _is_safe_member(member):
            parsed = _load_category_member(zf, member, section_key)
            entities = _extract_section_entities(parsed, section_key)
        categories.append(PlanCategory(entity_type=entity_type, entities=entities))
    return categories


def _extract_section_blob(parsed: object, section_key: str) -> dict:
    """Pull a SETTINGS-blob mapping for ``section_key`` from a parsed category YAML.

    Mirrors :func:`_extract_section_entities` but for the key/value blob shape
    (core_settings / comskip). Returns ``{}`` when the member, container or key
    is absent, the value is ``null``, or it is the producer's degraded stub
    (:func:`_is_degraded_stub`). A blob that is not a mapping refuses
    the restore (bead ``…-4h9af``); it used to decode to nothing.

    Raises:
        ArtifactCategoryRefused: ``reason="wrong_shape"``.
    """
    blob = _section_value(parsed, section_key)
    # The producer's degraded stub is a mapping too, but it carries no settings:
    # decoded as data, its ``_warning`` key reached the importer and aborted the
    # restore of a backup that only lost this one category (review S2).
    if blob is None or _is_degraded_stub(blob):
        return {}
    if not isinstance(blob, dict):
        raise _shape_refusal(
            section_key, "settings are %s, not a mapping" % type(blob).__name__
        )
    return blob


def _decode_settings_category(zf: zipfile.ZipFile) -> PlanCategory:
    """Decode the core_settings/comskip blobs into the SETTINGS plan category.

    Each present, non-empty blob becomes one self-describing record
    ``{"section": <name>, "values": {...}}`` (see
    :data:`_SETTINGS_BLOB_SECTIONS`). The category is always returned — empty
    when neither section carries values — so the operator sees "0" rather than
    a gap, consistent with :func:`_decode_categories`.
    """
    entities: list[dict] = []
    names = set(zf.namelist())
    for section_key in _SETTINGS_BLOB_SECTIONS:
        member = "%s/%s.yaml" % (_CATEGORY_DIR, section_key)
        if member not in names or not _is_safe_member(member):
            continue
        parsed = _load_category_member(zf, member, section_key)
        blob = _extract_section_blob(parsed, section_key)
        if blob:
            entities.append({"section": section_key, "values": blob})
    return PlanCategory(entity_type=EntityType.SETTINGS, entities=entities)


def _read_category_yaml(zf: zipfile.ZipFile, section_key: str) -> object:
    """Parse ``categories/<section>.yaml``, or ``None`` when it is absent.

    A member that is present but does not parse refuses the restore
    (:class:`ArtifactCategoryRefused`), the same rule :func:`_decode_categories`
    applies per category.
    """
    member = "%s/%s.yaml" % (_CATEGORY_DIR, section_key)
    if member not in set(zf.namelist()) or not _is_safe_member(member):
        return None
    return _load_category_member(zf, member, section_key)


def _decode_ecm_settings_category(zf: zipfile.ZipFile) -> PlanCategory:
    """Decode ECM's own ``settings`` blob into the ECM_SETTINGS plan category.

    The blob sits at the TOP LEVEL of ``categories/settings.yaml`` (it is neither
    Dispatcharr-managed nor an ECM DB table), and becomes ONE record
    ``{"values": {...}}`` — the contract the orchestrator's ECM-settings step
    consumes. The category is always returned, empty when the member is absent,
    so the operator sees "0" rather than a gap. A document or blob that is not
    a mapping refuses the restore (bead ``…-4h9af``).

    Raises:
        ArtifactCategoryRefused: ``reason="wrong_shape"``.
    """
    parsed = _read_category_yaml(zf, _ECM_SETTINGS_SECTION)
    if parsed is not None and not isinstance(parsed, dict):
        raise _shape_refusal(
            _ECM_SETTINGS_SECTION,
            "document is %s, not a mapping" % type(parsed).__name__,
        )
    values = parsed.get(_ECM_SETTINGS_SECTION) if isinstance(parsed, dict) else None
    if values is not None and not isinstance(values, dict):
        raise _shape_refusal(
            _ECM_SETTINGS_SECTION,
            "settings are %s, not a mapping" % type(values).__name__,
        )
    # Whether this artifact was produced with the alert-methods category (its
    # member is written even when the table is empty). Without it, a redacted
    # shared Discord / Telegram setting is the backup's only trace of those
    # destinations (security review F6).
    has_alert_methods = "%s/%s.yaml" % (_CATEGORY_DIR, _ALERT_METHODS_SECTION) in set(zf.namelist())
    entities = (
        [{"values": values, "alert_methods_in_artifact": has_alert_methods}]
        if isinstance(values, dict) and values else []
    )
    return PlanCategory(entity_type=EntityType.ECM_SETTINGS, entities=entities)


def _decode_alert_methods_category(zf: zipfile.ZipFile) -> PlanCategory:
    """Decode ``categories/alert_methods.yaml`` into the ALERT_METHOD category.

    ECM's own rows (``database.alert_methods``), one record per alert method.
    A dedicated seam rather than a :data:`_SECTION_TO_ENTITY` row, like the
    ECM-settings decoder: that table is the Dispatcharr producer/importer
    mapping. Always returned; empty for an artifact produced before the
    category existed, so an old backup leaves alert methods untouched.
    """
    parsed = _read_category_yaml(zf, _ALERT_METHODS_SECTION)
    return PlanCategory(
        entity_type=EntityType.ALERT_METHOD,
        entities=_extract_section_entities(parsed, _ALERT_METHODS_SECTION),
    )


def _decode_logo_inventory(zf: zipfile.ZipFile) -> list[dict]:
    """Decode ``categories/logos.yaml`` into the Dispatcharr logo inventory rows.

    Each row is ``{"id", "name", "url"}`` as Dispatcharr's ``LogoSerializer``
    emits it. These carry NO bytes — the URL is the restorable identity.
    """
    parsed = _read_category_yaml(zf, _LOGO_INVENTORY_SECTION)
    return _extract_section_entities(parsed, _LOGO_INVENTORY_SECTION)


def _merge_logo_records(binary_records: list[dict], inventory: list[dict]) -> list[dict]:
    """Merge the byte-bearing binary records with the URL-bearing inventory rows.

    Both describe the SAME logos from different angles, joined on the source
    Dispatcharr logo id (the builder correlates each archived file to its logo
    record, only on unambiguous evidence (bead …-v74pe), and carries the id in
    ``binary/metadata.json``):

    * a logo present in BOTH is emitted ONCE — the binary record wins (it has the
      actual image) and gains the inventory's ``url`` so the importer's match and
      the URL-recreate fallback both have everything they need;
    * a logo present only in the inventory is emitted as a URL-only record — the
      case that covers every remotely-hosted logo, which the binary subtree could
      never carry;
    * a byte-bearing record the builder could not correlate to an id is emitted
      unchanged (it still matches by name/basename).

    Order is deterministic: binary records first, in their decoded order, then
    the inventory-only rows in archive order.
    """
    merged = list(binary_records)
    by_source_id: dict[int, dict] = {}
    for record in merged:
        source_id = record.get("id")
        if isinstance(source_id, int) and not isinstance(source_id, bool):
            by_source_id.setdefault(source_id, record)

    for row in inventory:
        source_id = row.get("id")
        url = row.get("url")
        existing = (
            by_source_id.get(source_id)
            if isinstance(source_id, int) and not isinstance(source_id, bool)
            else None
        )
        if existing is not None:
            if isinstance(url, str) and url and "url" not in existing:
                existing["url"] = url
            continue
        merged.append(dict(row))
    return merged


def _parse_logo_metadata_index(zf: zipfile.ZipFile) -> dict[str, dict]:
    """Parse ``binary/metadata.json`` into a filename -> entry index.

    PR #743 review item 1 (cm9bi): the builder joins each archived logo file to
    its SOURCE Dispatcharr logo record (``id`` + display ``name``) and carries
    the correlation in the binary metadata. This index lets
    :func:`_decode_logo_records` attach that id to each logo record — the key
    the logos importer's affected-channel lookup (archive channels' ``logo_id``
    FKs) resolves against. Best-effort: a missing/malformed metadata member
    yields an empty index (records then decode id-less, as before).
    """
    import json

    if _BINARY_METADATA not in zf.namelist():
        return {}
    try:
        metadata = json.loads(zf.read(_BINARY_METADATA))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        logger.warning("[DBAS-RESTORE] Binary metadata unreadable during decode: %s", exc)
        return {}
    if not isinstance(metadata, dict):
        return {}
    index: dict[str, dict] = {}
    for entry in metadata.get("logos") or []:
        if isinstance(entry, dict) and isinstance(entry.get("filename"), str):
            index[entry["filename"]] = entry
    return index


def _decode_logo_records(zf: zipfile.ZipFile) -> list[dict]:
    """Decode the binary logo subtree into per-logo importer records.

    Each ``binary/logos/<rel>`` member becomes a record the logos importer (.15)
    consumes::

        {"name": <display name or basename-stem>, "filename": <basename>,
         "archive_member": <validated ZIP member>, "size": <byte length>,
         "id": <source Dispatcharr logo id, when correlated>}

    ``id`` + display ``name`` come from the builder's source-logo correlation in
    ``binary/metadata.json`` (PR #743 item 1). The id is what makes the logo-miss
    affected-channel drill-down work on GENUINE artifacts (archive channels
    reference logos by ``logo_id``), and lets a matched/uploaded logo register
    in the LOGO remap namespace. A file the builder could not correlate decodes
    id-less with the basename-stem name fallback — exactly the pre-correlation
    shape; the importer's tier-2 (name) / tier-3 (file) match still applies.

    Member names are screened by :func:`_is_safe_member` before read; an unsafe
    name is skipped (logged), never read.
    """
    records: list[dict] = []
    metadata_index = _parse_logo_metadata_index(zf)
    prefix = _LOGO_DIR + "/"
    for name in zf.namelist():
        if not name.startswith(prefix) or name == prefix:
            continue
        if not _is_safe_member(name):
            logger.warning("[DBAS-RESTORE] Skipping unsafe logo member %r", name)
            continue
        info = zf.getinfo(name)
        if info.is_dir():
            continue
        basename = posixpath.basename(name)
        if not basename:
            continue
        stem = basename.rsplit(".", 1)[0]
        record = {
            "name": stem,
            "filename": basename,
            "archive_member": name,
            "size": info.file_size,
        }
        # Metadata is keyed by the file's logos-dir-relative path (== the member
        # name minus the binary/logos/ prefix).
        meta = metadata_index.get(name[len(prefix):])
        if meta is not None:
            source_id = meta.get("id")
            if isinstance(source_id, int) and not isinstance(source_id, bool):
                record["id"] = source_id
            display_name = meta.get("name")
            if isinstance(display_name, str) and display_name.strip():
                record["name"] = display_name
        records.append(record)
    return records


def _read_logo_content_b64(zf: zipfile.ZipFile, member: str) -> str:
    """Base64-encode one logo member without materializing its raw bytes."""
    encoded = bytearray()
    with zf.open(member, "r") as source:
        while chunk := source.read(_LOGO_READ_CHUNK_BYTES):
            encoded.extend(base64.b64encode(chunk))
    return encoded.decode("ascii")


def logo_content_provider(
    zf: zipfile.ZipFile,
) -> Callable[[dict], Awaitable[str | None]]:
    """Return an async, bounded loader for metadata-only archive logo records.

    The caller must keep ``zf`` open until orchestration finishes. Records are
    accepted only when they still point inside the screened logo subtree and the
    ZIP metadata remains within the importer's existing per-logo limit.
    """
    from dbas.importers.logos import MAX_LOGO_BYTES

    async def load(record: dict) -> str | None:
        member = record.get("archive_member")
        prefix = _LOGO_DIR + "/"
        if (
            not isinstance(member, str)
            or not member.startswith(prefix)
            or not _is_safe_member(member)
        ):
            return None
        try:
            info = zf.getinfo(member)
        except KeyError:
            return None
        if info.is_dir() or info.file_size > MAX_LOGO_BYTES:
            return None
        return _read_logo_content_b64(zf, member)

    return load


def decode_artifact_to_plan(zf: zipfile.ZipFile, *, manifest: dict) -> ImportPlan:
    """Decode a validated DBAS artifact into an :class:`ImportPlan`.

    PRECONDITION: the caller has already run
    :func:`routers.backup.validate_artifact_manifest` on ``zf`` (version gate +
    per-member integrity) — this function does NOT re-run integrity. It builds
    the plan the orchestrator (.18) / dry-run engine (.16) consume:

    * the parsed manifest (for pre-flight's independent schema-version gate),
    * one :class:`~dbas.preflight.PlanCategory` per artifact section
      (M3U / EPG / channel groups / channel profiles / stream profiles), and
    * a :class:`~dbas.restore_contracts.EntityType.LOGO` category decoded from
      the binary subtree.

    Args:
        zf: An OPEN, already-validated artifact ``ZipFile`` (read mode).
        manifest: The parsed object returned by ``validate_artifact_manifest``.

    Returns:
        The :class:`ImportPlan` — categories default to ``selected=True`` so the
        whole archive is in scope; a caller may deselect categories before
        handing the plan to the orchestrator.
    """
    # D2 zip-bomb guard at the START of decode too — defence in depth. The
    # caller (DbasRestoreTask) runs validate_artifact_manifest first, which
    # already guards, but decode is a separately-callable read site, so re-assert
    # the cap before any zf.read() here. Imported lazily to keep the heavy backup
    # router off this module's import path (see module docstring).
    from routers.backup import guard_artifact_against_zip_bomb

    guard_artifact_against_zip_bomb(zf)

    categories = _decode_categories(zf)

    # lc6zu — the SETTINGS category (core_settings + comskip blobs) decodes
    # through its own seam: the sections are key/value mappings, not entity
    # lists, and both land in ONE EntityType.SETTINGS category as
    # {"section", "values"} records (the orchestrator settings-step contract).
    categories.append(_decode_settings_category(zf))

    # dfkbn item 4 — ECM's OWN settings.json blob, which had no decoder row at
    # all and so was silently dropped on every restore.
    categories.append(_decode_ecm_settings_category(zf))

    # #1027 review finding 3 — ECM's own alert methods.
    categories.append(_decode_alert_methods_category(zf))

    # dfkbn item 1 — ONE LOGO category built from BOTH sources: the binary
    # subtree (bytes, ECM's own uploads dir only) and the Dispatcharr logo
    # inventory (id + name + URL, every logo the source instance had). Merged
    # rather than appended as two categories, because ``ImportPlan.category``
    # returns the first match and the second would be permanently shadowed.
    logo_records = _merge_logo_records(
        _decode_logo_records(zf), _decode_logo_inventory(zf)
    )
    categories.append(
        PlanCategory(entity_type=EntityType.LOGO, entities=logo_records)
    )

    logger.info(
        "[DBAS-RESTORE] Decoded artifact: %s",
        ", ".join(
            "%s=%d" % (c.entity_type.value, len(c.entities)) for c in categories
        ),
    )
    return ImportPlan(manifest=manifest, categories=categories)

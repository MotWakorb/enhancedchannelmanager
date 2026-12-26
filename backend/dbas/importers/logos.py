"""The logos restore importer — streaming upload + unambiguous match + hardened validation.

Bead ``enhancedchannelmanager-0i2vt.15``. Logos are the LAST entity in the hard
Phase-2 ordering (``M3U → EPG → Channels → Logos``; ADR-012) and carry both the
largest memory/bandwidth profile AND the only untrusted-file-upload surface in
the restore. This module restores the LOGO entity category from a Dispatcharr
export archive.

It mirrors the established Phase-2 importer pattern (``importers/channels.py`` /
``importers/m3u_accounts.py``): opt-in, consumes the shared restore contracts
(:class:`~dbas.restore_contracts.IdRemapTable`,
:class:`~dbas.restore_contracts.RollbackLedger`,
:class:`~dbas.restore_contracts.RestoreReport`, the Skip/Failure taxonomy),
per-entity results, dry-run support, and credential-clean logging.

----------------------------------------------------------------------------
STREAMING UPLOAD (ADR-008 D8 — the OOM-avoidance headline requirement)
----------------------------------------------------------------------------

A 50MB-per-logo cap × 2000 logos is a 100GB policy ceiling. The container is a
single process; it CANNOT hold that in memory. So this importer processes ONE
logo at a time: read its base64 string → decode to bytes → validate → upload →
let the bytes go out of scope BEFORE the next logo is read. There is never more
than a single decoded logo payload live at once — NOT a CumulativeMemoryTracker
port (rejected by D8). The decode is isolated in :func:`_decode_logo_bytes` so a
test can prove the read/upload interleave (one decode, one upload, repeat).

----------------------------------------------------------------------------
MATCH WITHOUT GUESSING (pure resolver :func:`plan_logo_matches`)
----------------------------------------------------------------------------

An archived logo is reconciled against the destination instance's logos by
ordered rules (bead …-5j4sd; the table is on the function): ``src`` id remap,
identical http(s) ``url``, identical non-web ``path`` with a compatible name,
``earlier_upload`` (same name on the ``/data/logos/<stem>-<tag>[-<n>].<ext>``
file an earlier run uploaded; several copies bind the lowest id), ``name_file``, then ``name`` (or ``file`` where one side
has no name). The first rule with any candidate decides; past the first two, a
match must be unique on both sides.

Anything with candidates but no unique one is AMBIGUOUS: never bound, counted
in :attr:`RestoreReport.logos_ambiguous_match`, and handled as a miss. Until
this bead the name, then the basename, matched with the LOWEST destination id
winning, so an archived ``logo.png`` bound to an unrelated destination logo.

A match means the logo already exists on the destination: it is NOT re-uploaded
(``ALREADY_EXISTS_IDENTICAL``), its ``source->dest`` id is recorded in the remap
so channel ``logo_id`` references can resolve, and nothing is ledgered (nothing
to roll back). A MISS uploads the logo (streaming), ledgers it and remaps it, and
increments the INTERNAL :attr:`LogoImportResult.misses` counter.

----------------------------------------------------------------------------
WHAT COUNTS AS A LOGO MISS (the operator-facing loss report)
----------------------------------------------------------------------------

``LogoImportResult.misses`` above and :attr:`RestoreReport.logo_misses` are NOT
the same counter and must never be wired to each other:

* ``LogoImportResult.misses`` answers "did the destination already have this
  logo?". Internal bookkeeping. Never rendered to an operator.
* :attr:`RestoreReport.logo_misses` answers "did the operator LOSE this logo?".
  It gates the D9 red banner and the restore summary line.

The canonical definition, the rule for all three producers, and the history that
produced it live in ONE place: :meth:`RestoreReport.record_logo_miss`. Read it
before touching any miss-recording site. The short form for this module: record
a miss ONLY where a logo failed to come back (unreadable bytes, failed
validation, failed upload, failed URL re-create), NEVER on a path that restored
it, and record it through ``report.record_logo_miss()`` rather than by
incrementing the field.

----------------------------------------------------------------------------
SECURITY VALIDATION (untrusted file upload — the security-review surface)
----------------------------------------------------------------------------

Every logo passes FOUR validations BEFORE any upload; a failure is a per-entity
``VALIDATION_ERROR`` (sanitized message, no raw bytes/path), never a crash, and
never writes/uploads anything:

1. **Filename basename** — strip every directory component (POSIX ``/`` AND
   Windows ``\\``); reject empty / ``.`` / ``..`` / control-char names. The
   stripped basename is also a path-traversal guard: a ``../`` or absolute path
   collapses to nothing usable and is rejected (see :func:`_safe_basename`).
2. **Declared-size cap** — if the archive declares a ``size`` over 50MB, reject
   BEFORE decoding (don't buffer a blob we already know is over cap).
3. **Decoded-size cap** — after decode, the actual byte length is hard-capped at
   50MB (the declared size is advisory; the decoded length is authoritative).
4. **MIME magic-byte validation** — the decoded bytes' leading magic number must
   match a known image type (PNG/JPEG/GIF/WebP/BMP). A ``.png`` file whose bytes
   are ELF/PE/script is a disguised binary and is REJECTED — the extension and
   the declared content-type are NEVER trusted. Magic checks are byte
   comparisons / membership tests (no regex on dynamic input — Semgrep clean).
   BMP is validated more strictly than a 2-byte prefix: it must carry the "BM"
   signature AND a little-endian file-size dword (offset 2) that equals the
   decoded byte length (LOW-1 hardening — a bare "BM…" blob is rejected). SVG is
   NOT an allowed type: it is XML/script-bearing, has no raster magic number, and
   does not match the allowlist, so it is rejected.

----------------------------------------------------------------------------
BULK-DELETE PRE-STEP (destructive — opt-in, never silent, never in dry-run)
----------------------------------------------------------------------------

When ``clear_existing=True`` AND not a dry-run, the importer clears the
destination's existing logos via ``client.bulk_delete_logos`` before uploading
the archive's logos. This is destructive, so it is OFF by default and never runs
in dry-run (grooming guard: a mid-delete failure must not leave Dispatcharr with
no logos and no replacements — so the delete is best-effort-logged and the upload
proceeds regardless; the operator opts into this explicitly).

----------------------------------------------------------------------------
CREDENTIAL / PATH HYGIENE (the .8 / .13 clear-text-logging lesson)
----------------------------------------------------------------------------

Logo bytes, raw filenames/paths, and upstream SDK exception bodies (which can
echo a logo url/path) NEVER reach a log line, a report label/message, or a
ledger entry. We log/report ONLY safe fields: the logo's display name, the match
tier, counts, and a failure-reason enum. :func:`_sanitize_failure` scrubs any
upstream message that smells like a URL/path before it lands in the report.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import re
import unicodedata
from typing import Awaitable, Callable, Optional
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, Field

from dbas.restore_contracts import (
    EntityType,
    FailureDetail,
    FailureReason,
    IdRemapTable,
    LogoMissChannel,
    RestoreReport,
    RollbackLedger,
    SkipDetail,
    SkipReason,
)
from dispatcharr_client import DispatcharrClient, LogoFileExistsError, logo_was_reused
from log_utils import redact_exception_text, redact_log_diagnostic, stored_exception_text

logger = logging.getLogger(__name__)

# Hard per-logo size cap: 50MB (ADR-008 D8 / STRIDE). The decoded byte length is
# authoritative; a declared size over this is rejected before decode.
MAX_LOGO_BYTES = 50 * 1024 * 1024

# Allowed image magic-byte signatures. Each entry is a (prefix_bytes, offset)
# pair the decoded payload must start with at the given offset. These are plain
# byte comparisons — NO regex on dynamic input (Semgrep-clean magic check).
# WebP and (some) AVIF carry their tag at offset 8 inside a RIFF/ISO-BMFF box.
#
# BMP is NOT in this table: a 2-byte "BM" prefix is too weakly discriminating
# (LOW-1 from the .15 security review — any non-image "BM…" blob would pass). It
# is validated separately in :func:`_bmp_ok`, which also checks the BMP header's
# little-endian file-size dword, so a real BMP (size dword == byte length) is
# accepted while a "BM"-prefixed junk blob is rejected.
_MAGIC_PREFIXES: tuple[tuple[bytes, int], ...] = (
    (b"\x89PNG\r\n\x1a\n", 0),   # PNG
    (b"\xff\xd8\xff", 0),         # JPEG (JFIF/EXIF)
    (b"GIF87a", 0),              # GIF87a
    (b"GIF89a", 0),              # GIF89a
    (b"WEBP", 8),               # WebP (RIFF....WEBP)
)

# The BMP header is: 2-byte "BM" signature + a 4-byte little-endian file-size
# dword at offset 2 that equals the TOTAL file length. A genuine BMP writer fills
# this in; a non-image blob that merely starts with "BM" almost never has a size
# dword that matches its own length, so this is a far stronger discriminator than
# the 2-byte prefix alone (LOW-1). 14 bytes is the smallest valid BMP file
# header (BITMAPFILEHEADER), so anything shorter cannot be a BMP.
_BMP_SIGNATURE = b"BM"
_BMP_MIN_HEADER_LEN = 14
_BMP_SIZE_DWORD_OFFSET = 2

# The smallest leading slice we must inspect to decide every magic above. Kept
# small so we never read more than necessary to classify.
_MAGIC_INSPECT_LEN = 16

# Control bytes (NUL + C0 controls + DEL) are never valid in a logo filename.
_CONTROL_BYTES = frozenset(range(0x00, 0x20)) | {0x7F}

# Markers that, if present in an upstream message, mean it may carry a url/path —
# we replace the whole message rather than risk leaking it into the report.
_PATH_LEAK_MARKERS = ("http", "://", "/", "\\", "url", "token", "passw")
_UPLOAD_FAILURE_MESSAGE = "Upstream rejected the logo upload request."
# The ``(HTTP <status>)`` every ``upstream_error_detail`` carries (bead
# rd8k1): fixed text, so it is not a path leak.
_UPSTREAM_STATUS_TOKEN_RE = re.compile(r"\(HTTP \d{3}\)")
# Dispatcharr 0.30+ refused every name tried because those files already exist.
_NAME_IN_USE_MESSAGE = (
    "Dispatcharr already holds logo files under every name tried for this logo."
)
# Upload attempts per logo when Dispatcharr answers 409 (the first name plus
# disambiguated retries). Bounded so one logo cannot loop.
_MAX_NAME_IN_USE_ATTEMPTS = 4


class LogoImportResult(BaseModel):
    """The logos importer's return value.

    Carries safe aggregate counters for the orchestrator/UX. No per-logo bytes,
    paths, or upstream error bodies — only counts and the logo-miss aggregate
    (which is also reflected into :attr:`RestoreReport.logo_misses`).
    """

    uploaded: int = Field(default=0)
    matched: int = Field(default=0)
    misses: int = Field(default=0)
    rejected: int = Field(default=0)
    deleted_existing: int = Field(default=0)
    # SOURCE (archive) ids of the logos a DRY RUN determined it would create —
    # by upload or by URL re-create (bead …-dgnms). Empty on an apply, where a
    # created logo has a real destination id in the LOGO remap instead.
    #
    # A source id, never a fabricated destination id: this importer deliberately
    # registers NO dry-run remap entry for a would-create (the id an apply mints
    # is not knowable, and inventing one would corrupt every FK resolved through
    # it). But ``channel_reattach.reattach_channel_logos`` still needs to know
    # the logo WILL exist, or its preview split reads 0 for a restore that
    # reattaches N — drill run 4 measured preview 0 against apply 11 on a fresh
    # target, because a fresh target matches nothing and every logo is a
    # would-create. This set is the missing fact, carried without faking an id.
    would_create_source_ids: set[int] = Field(default_factory=set)


def _logo_label(archive_logo: dict) -> str:
    """Operator-facing identifier for a logo — its display name, never a path."""
    name = archive_logo.get("name")
    return str(name) if name else "<unknown>"


def _norm_name(value) -> str | None:
    """Case-insensitive, trimmed key for a logo name; None when absent/blank."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip().lower()
    return trimmed or None


def _safe_basename(raw) -> str | None:
    """Return a validated filename BASENAME, or ``None`` if the name is unsafe.

    The single chokepoint for the filename-basename + path-traversal (Zip-Slip)
    guards. This is intentionally STRICT — it REJECTS (does not silently strip) a
    name that carries any directory structure, so a crafted archive entry never
    has a chance to resolve outside the upload target:

    * rejects any control byte (NUL-injection / log-forging);
    * rejects a leading ``/`` (absolute POSIX path) or a Windows drive letter
      (``C:``) / leading backslash (absolute / UNC path);
    * rejects ANY embedded path separator (``/`` or ``\\``) — a legitimate logo
      basename has none; a name with one is a path, not a basename, and we refuse
      it rather than strip-and-trust;
    * rejects a ``..`` traversal component anywhere;
    * rejects empty / ``.`` / ``..`` (no usable basename).

    A name that survives is a bare, separator-free basename safe to hand to the
    multipart upload. Returns it on success, or ``None`` (caller ->
    VALIDATION_ERROR — never logs the raw name).
    """
    if not isinstance(raw, str) or not raw:
        return None
    # Reject control characters outright (NUL-injection / log-forging).
    if any(ord(ch) in _CONTROL_BYTES for ch in raw):
        return None
    # Reject a Windows drive-letter prefix (e.g. ``C:\\...`` or ``C:rel``).
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        return None
    # Reject ANY embedded separator — a valid basename has none. This catches a
    # leading ``/`` (absolute), a leading ``\\`` (UNC/absolute), and every
    # ``../`` / ``..\\`` traversal in one rule.
    if "/" in raw or "\\" in raw:
        return None
    name = raw.strip()
    if not name or name in (".", ".."):
        return None
    # Belt-and-braces: the value must equal its own basename on this platform.
    if os.path.basename(name) != name:
        return None
    return name


def _basename_key(value) -> str | None:
    """Lowercased LITERAL basename of a destination logo's url/filename.

    Upload-name bookkeeping only (the names already taken on the destination,
    and whether a row sits directly in its upload folder): those questions are
    about the name Dispatcharr stored, character for character. Matching an
    archived logo to a destination logo by filename uses :func:`logo_file_key`.
    """
    if not isinstance(value, str) or not value:
        return None
    last = value.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    last = last.strip().lower()
    return last or None


def decode_logo_path_segment(segment: str) -> str:
    """Percent-decode ONE url path segment for matching, or return it unchanged.

    Bead …-8if3b L3. Only for the url shapes a WEB server decodes: an absolute
    ``http(s)`` url and a relative provider path (see :func:`logo_file_key`).
    NEVER for a Dispatcharr ``/data`` url or a literal filename: Dispatcharr
    opens a ``/data`` url as a literal filesystem path (``os.path.exists`` /
    ``open`` on the url text), so ``/data/logos/My%20Logo.png`` names a file
    literally called ``My%20Logo.png``.

    Decoding is a matching aid and nothing else, so it is applied ONLY when the
    decoded text is still one plain path component. The raw segment is kept,
    unchanged, when decoding would produce:

    * a separator (``%2F`` / ``%5C``): one segment must never become two;
    * a dot segment (``%2E%2E``, ``%2E``): a key must never climb a level;
    * a control or format character, C0 and C1 controls and bidi overrides
      alike (Unicode categories ``Cc`` / ``Cf``: ``%00``, ``%C2%85``,
      ``%E2%80%AE``): never part of a key;
    * invalid UTF-8.

    Decoded exactly once (``%252F`` becomes the literal ``%2F``, not a slash),
    and never trimmed afterwards: whitespace the decode produced is part of the
    name. A kept raw segment can only ever equal the identical raw text, so no
    path structure can be introduced by a crafted url.
    """
    if "%" not in segment:
        return segment
    try:
        decoded = unquote(segment, errors="strict")
    except UnicodeDecodeError:
        return segment
    if (
        "/" in decoded
        or "\\" in decoded
        or decoded.strip() in (".", "..")
        or any(unicodedata.category(ch) in ("Cc", "Cf") for ch in decoded)
    ):
        return segment
    return decoded


def _url_is_web_decoded(text: str) -> bool:
    """Whether a (trimmed) logo url is a shape a web server percent-decodes.

    An absolute ``http(s)`` url, or a relative provider path (no leading ``/``
    or ``\\``, no scheme, no drive letter). NOT a Dispatcharr ``/data`` url,
    nor any other absolute filesystem-style path, which Dispatcharr opens
    literally (bead …-8if3b review M1).
    """
    lowered = text.lower()
    if lowered.startswith(_REMOTE_URL_SCHEMES):
        return True
    if text.startswith(("/", "\\")) or "://" in text:
        return False
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        return False
    return True


def logo_file_key(value, *, is_url: bool) -> str | None:
    """The lowercased filename a logo url or filename names, for matching.

    THE one "same file" key (bead …-8if3b L2). The backup producer's
    uploads-folder correlation (``routers.backup._SourceLogoIndex``) and this
    importer's filename match (:func:`plan_logo_matches`) both call it, so the
    two cannot drift apart again.

    Args:
        value: A url, a url path, or a filename.
        is_url: ``True`` for a url: the whole value is trimmed (as
            :func:`logo_source_kind` trims it), its query string and fragment
            are dropped, and, for an absolute ``http(s)`` url or a relative
            provider path ONLY, the last segment is percent-decoded by
            :func:`decode_logo_path_segment`. A ``/data`` url is a literal
            filesystem path on Dispatcharr and is never decoded. ``False`` for
            a LITERAL filename (an on-disk relative path, an archived filename):
            no trimming, no query stripping, no decoding.

    Then: the last ``/``- or ``\\``-separated segment, lowercased. ``None``
    when nothing usable remains or the segment is a dot segment.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value
    decode = False
    if is_url:
        text = value.strip()
        decode = _url_is_web_decoded(text)
        if "://" in text:
            try:
                text = urlsplit(text).path
            except ValueError:
                return None
        else:
            text = text.split("?", 1)[0].split("#", 1)[0]
    last = text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if decode:
        last = decode_logo_path_segment(last)
    last = last.lower()
    if not last.strip() or last.strip() in (".", ".."):
        return None
    return last


def _int_id(value) -> int | None:
    """An entity id as an int, or ``None`` when it is absent or not integral."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _exact_url(value) -> str | None:
    """A logo url trimmed for EXACT comparison; ``None`` when unusable."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    if not trimmed or any(ord(ch) in _CONTROL_BYTES for ch in trimmed):
        return None
    return trimmed


# Where Dispatcharr writes every upload (flat, by the client's filename).
_UPLOAD_DIR_PREFIX = "/data/logos/"
# The prefix of the tag an id-less record's upload name carries (see _upload_tag).
_UNLINKED_TAG_PREFIX = "r"
_UNLINKED_TAG_DIGEST_LEN = 8
_LEGACY_UNLINKED_TAG = "restored"
_ARCHIVE_LOGO_MEMBER_PREFIX = "binary/logos/"
_SYNC_LOGO_REL_KEY = "_ecm_logo_rel"


def _upload_tag(archive_logo: dict) -> str:
    """The tag that makes this logo's collision-free upload name its own.

    The source logo id when there is one. A record with no id (an ECM-local
    file the backup could link to no source logo, bead …-v74pe) gets ``r`` plus
    a short digest of its path inside ECM's upload folder instead, read from the
    archive member (restore) or the sync record (``_ecm_logo_rel``), so restore
    and sync tag the same file alike and two files that share a filename get
    different tags. ``restored`` when neither is known. Lowercase hex digits
    only, so the name stays a safe basename. A digest, not the path, so no path
    reaches the destination.
    """
    source_id = _int_id(archive_logo.get("id"))
    if source_id is not None:
        return str(source_id)
    rel = None
    member = archive_logo.get("archive_member")
    if isinstance(member, str) and member.startswith(_ARCHIVE_LOGO_MEMBER_PREFIX):
        rel = member[len(_ARCHIVE_LOGO_MEMBER_PREFIX):]
    elif isinstance(archive_logo.get(_SYNC_LOGO_REL_KEY), str):
        rel = archive_logo[_SYNC_LOGO_REL_KEY]
    if rel:
        digest = hashlib.sha256(rel.encode("utf-8")).hexdigest()
        return _UNLINKED_TAG_PREFIX + digest[:_UNLINKED_TAG_DIGEST_LEN]
    return _LEGACY_UNLINKED_TAG


def _disambiguated_filename(basename: str, tag) -> str:
    """``<stem>-<tag>.<ext>``: the upload name used on a filename collision.

    ``tag`` is :func:`_upload_tag`'s (an int source id is accepted too).
    Deterministic, so a later restore or sync cycle recognises the logo an
    earlier one uploaded under it (see :func:`plan_logo_matches`). Built from an
    already-safe basename plus digits or hex, so it is still a safe basename.
    """
    if isinstance(tag, str) and tag:
        tag = tag.lower()
    elif _int_id(tag) is not None:
        tag = str(_int_id(tag))
    else:
        tag = _LEGACY_UNLINKED_TAG
    stem, dot, ext = basename.rpartition(".")
    if not dot or not stem:
        return "%s-%s" % (basename, tag)
    return "%s-%s.%s" % (stem, tag, ext)


def _collision_free_upload_name(basename: str, tag, taken: set[str]) -> str:
    """An upload filename the destination does not already hold (bead …-5j4sd).

    Dispatcharr stores an upload under ``/data/logos/<filename>``. Uploading a
    name the destination already holds could replace that unrelated logo's file
    or be folded into its row, so a colliding name gets the logo's
    :func:`_upload_tag` appended, then a counter if even that is taken.
    ``taken`` holds lowercased names.
    """
    if basename.lower() not in taken:
        return basename
    first = _disambiguated_filename(basename, tag)
    stem, dot, ext = first.rpartition(".")
    candidate, counter = first, 1
    while candidate.lower() in taken:
        counter += 1
        candidate = (
            "%s-%d.%s" % (stem, counter, ext) if dot and stem else "%s-%d" % (first, counter)
        )
    return candidate


async def _upload_under_free_name(
    client, label, basename: str, upload_name: str, archive_logo: dict,
    data: bytes, content_type: str, taken: set[str],
):
    """Upload, moving to the next free name when Dispatcharr answers 409.

    Dispatcharr 0.30+ refuses a name whose file already exists on disk
    (bead …-c69c5). The listed destination names are already avoided, so a
    refusal means a file ECM cannot see. Replacing it could change another
    logo's image and reusing it could bind channels to the wrong image, so
    the upload moves to the next name :func:`_collision_free_upload_name`
    gives. ``overwrite`` is never sent. Raises the last
    :class:`LogoFileExistsError` after ``_MAX_NAME_IN_USE_ATTEMPTS``.
    """
    tag = _upload_tag(archive_logo)
    for _ in range(_MAX_NAME_IN_USE_ATTEMPTS - 1):
        try:
            return await client.upload_logo_file(label, upload_name, data, content_type)
        except LogoFileExistsError:
            # ``taken`` already holds ``upload_name``; the next call skips it.
            upload_name = _collision_free_upload_name(basename, tag, taken)
            taken.add(upload_name.lower())
            logger.info(
                "[DBAS-LOGOS] Logo '%s': file name already in use upstream; "
                "retrying under a disambiguated name.", label,
            )
    return await client.upload_logo_file(label, upload_name, data, content_type)


def _dest_basename(row: dict) -> str | None:
    """A destination logo's lowercased filename, from its url or filename."""
    return _basename_key(row.get("url")) or _basename_key(row.get("filename"))


class _DestLogo:
    """One destination logo's match keys."""

    __slots__ = ("id", "name", "base", "file", "url", "in_upload_dir")

    def __init__(self, logo_id: int, row: dict):
        self.id = logo_id
        self.name = _norm_name(row.get("name"))
        # Literal stored name: upload-folder and earlier-upload bookkeeping.
        self.base = _dest_basename(row)
        # Matching key, shared with the backup producer (bead …-8if3b).
        self.file = (
            logo_file_key(row.get("url"), is_url=True)
            or logo_file_key(row.get("filename"), is_url=False)
        )
        self.url = _exact_url(row.get("url"))
        # Directly in the folder Dispatcharr uploads to: the only place an
        # earlier run's upload can be (rule 4 of plan_logo_matches).
        self.in_upload_dir = (
            self.url is not None and self.base is not None
            and self.url.lower() == _UPLOAD_DIR_PREFIX + self.base
        )


def _archived_match_keys(archive_logo: dict) -> dict:
    """An archived logo's match keys (see :func:`plan_logo_matches`)."""
    remote = _remote_logo_url(archive_logo)
    path = None if remote is not None else _exact_url(archive_logo.get("url"))
    safe = _safe_basename(archive_logo.get("filename"))
    return {
        "remote": remote,
        "path": path,
        "name": _norm_name(archive_logo.get("name")),
        "file": logo_file_key(archive_logo.get("filename"), is_url=False),
        # (stem, ".ext" or "", tag) of the names an earlier run may have
        # uploaded this logo under; None when it has no safe filename.
        "upload": _upload_name_parts(safe, _upload_tag(archive_logo)),
    }


def _upload_name_parts(safe_basename: str | None, tag: str):
    """Lowercased ``(stem, ext, tag)`` for :func:`_is_earlier_upload_name`."""
    if safe_basename is None:
        return None
    stem, dot, ext = safe_basename.lower().rpartition(".")
    if not dot or not stem:
        return (safe_basename.lower(), "", tag.lower())
    return (stem, "." + ext, tag.lower())


def _is_earlier_upload_name(dest_base: str | None, parts) -> bool:
    """True if ``dest_base`` is a name :func:`_collision_free_upload_name` gives.

    That is ``<stem>-<tag><ext>`` or ``<stem>-<tag>-<n><ext>`` (``n`` digits),
    compared lowercased, where the tag is :func:`_upload_tag`'s. Plain string
    slicing: no regex on destination-supplied input.
    """
    if dest_base is None or parts is None:
        return False
    stem, ext, tag = parts
    head = "%s-%s" % (stem, tag)
    if not dest_base.startswith(head) or (ext and not dest_base.endswith(ext)):
        return False
    middle = dest_base[len(head):len(dest_base) - len(ext)]
    counter = middle[1:]
    return middle == "" or (
        middle.startswith("-") and counter.isascii() and counter.isdigit()
    )


def plan_logo_matches(
    archive_logos: list[dict],
    *,
    dest_logos: list[dict],
    remap: IdRemapTable,
) -> list[tuple[int | None, str]]:
    """Resolve EVERY archived logo against the destination, without guessing.

    Bead …-5j4sd, the restore-side twin of the backup's
    ``routers.backup._SourceLogoIndex`` (bead …-v74pe). A match means "the
    destination already has this image": the logo is not uploaded and its
    channels are bound to the matched row. A wrong match therefore gives
    channels the wrong picture, silently. Previously the name, then the
    basename, matched with the LOWEST destination id winning, so an archived
    ``logo.png`` bound to whichever unrelated destination logo also ended in
    ``logo.png``.

    Rules, strongest first. Each rule runs over the whole archive and only sees
    destination logos no earlier rule bound. For each archived logo, the FIRST
    rule that finds any candidate decides: one candidate binds (unless another
    archived logo picked the same one under that rule, which makes both
    ambiguous), several make it ambiguous. Only no candidate at all falls
    through to the next rule, so a weaker rival can never cancel a stronger
    match.

    ==  ================  =====================================================
    #   tier              candidate destination logos
    ==  ================  =====================================================
    1   ``src``           the archived id resolves through the ``LOGO`` remap
                          (binds on its own)
    2   ``url``           identical absolute http(s) url (binds on its own;
                          several archived logos may share one address)
    3   ``path``          identical non-web url (``/data/logos/...``) and a
                          compatible name
    4   ``earlier_upload`` same name, at exactly ``/data/logos/<stem>-<tag><ext>``
                          or ``/data/logos/<stem>-<tag>-<n><ext>``: what
                          :func:`_collision_free_upload_name` gave an earlier
                          run's upload of this logo (tag: :func:`_upload_tag`).
                          Several such rows are all copies of it, so the
                          LOWEST id binds instead of a further upload
    5   ``name_file``     same name AND same filename
    6   ``name``/``file`` same name; or same filename where one side has no
                          name. A filename shared by two logos with DIFFERENT
                          names is not evidence at all.
    ==  ================  =====================================================

    "Compatible name": equal, or absent on either side. From rule 3 on, an
    archived logo with an absolute http(s) url never matches a destination
    logo that has a DIFFERENT http(s) url: it is re-created from its own
    address instead, and rule 2 finds it on the next run.

    Anything else is ``(None, "ambiguous")`` when a rule found several
    candidates and ``(None, "miss")`` when none found any. Both take the normal
    miss path in :func:`import_logos`; an ambiguous one is also counted
    (:attr:`RestoreReport.logos_ambiguous_match`).

    Returns:
        One ``(destination_id, tier)`` per archived logo, in input order.
    """
    # Index the destination once by each key (a real instance holds thousands
    # of logos; a scan per archived logo per level would be quadratic).
    dests: dict[int, _DestLogo] = {}
    by_url: dict[str, set[int]] = {}
    by_name: dict[str, set[int]] = {}
    by_base: dict[str, set[int]] = {}
    for row in dest_logos:
        if not isinstance(row, dict):
            continue
        logo_id = _int_id(row.get("id"))
        if logo_id is None:
            continue
        dest = _DestLogo(logo_id, row)
        dests[logo_id] = dest
        for index, key in ((by_url, dest.url), (by_name, dest.name), (by_base, dest.file)):
            if key is not None:
                index.setdefault(key, set()).add(logo_id)
    unnamed = {logo_id for logo_id, d in dests.items() if d.name is None}
    remote_dests = {
        logo_id for logo_id, d in dests.items()
        if d.url is not None and d.url.lower().startswith(_REMOTE_URL_SCHEMES)
    }

    def lookup(index: dict[str, set[int]], key: str | None) -> set[int]:
        return index.get(key, set()) if key is not None else set()

    def compatible_name(k: dict) -> set[int] | None:
        """Destination ids whose name agrees with k's; None = any (k unnamed)."""
        if k["name"] is None:
            return None
        return lookup(by_name, k["name"]) | unnamed

    def path_rule(k: dict) -> set[int]:
        hits = lookup(by_url, k["path"])
        names = compatible_name(k)
        return hits if names is None else hits & names

    def earlier_upload_rule(k: dict) -> set[int]:
        return {
            logo_id for logo_id in lookup(by_name, k["name"])
            if dests[logo_id].in_upload_dir
            and _is_earlier_upload_name(dests[logo_id].base, k["upload"])
        }

    def name_file_rule(k: dict) -> set[int]:
        return lookup(by_name, k["name"]) & lookup(by_base, k["file"])

    def single_key_rule(k: dict) -> set[int]:
        same_file = lookup(by_base, k["file"])
        if k["name"] is not None:
            # A filename alone counts only where the destination logo has no
            # name: two different names on one filename are two logos.
            same_file = same_file & unnamed
        return lookup(by_name, k["name"]) | same_file

    keys = [_archived_match_keys(a) for a in archive_logos]
    results: list[tuple[int | None, str] | None] = [None] * len(archive_logos)
    claimed: set[int] = set()

    # Rules 1 and 2 — strong: they bind on their own.
    for i, archive_logo in enumerate(archive_logos):
        source_id = _int_id(archive_logo.get("id"))
        if source_id is not None:
            mapped = remap.resolve(EntityType.LOGO, source_id)
            if mapped is not None:
                results[i] = (mapped, "src")
                claimed.add(int(mapped))
                continue
        hits = lookup(by_url, keys[i]["remote"])
        if len(hits) == 1:
            dest_id = next(iter(hits))
            results[i] = (dest_id, "url")
            claimed.add(dest_id)
        elif hits:
            results[i] = (None, "ambiguous")

    # Rules 3-6 — each binds only when unique on both sides.
    for tier, rule in (
        ("path", path_rule),
        ("earlier_upload", earlier_upload_rule),
        ("name_file", name_file_rule),
        ("single", single_key_rule),
    ):
        proposals: dict[int, tuple[int, str]] = {}
        for i in range(len(archive_logos)):
            if results[i] is not None:
                continue
            k = keys[i]
            hits = rule(k) - claimed
            if k["remote"] is not None:
                # Its own address is the evidence; another address is not it.
                hits -= remote_dests
            if tier == "earlier_upload" and len(hits) > 1:
                # Every candidate has this logo's name, sits in the upload
                # folder and carries this logo's own tag: all are copies of
                # it, uploaded by earlier runs. Reuse the lowest id rather
                # than upload yet another copy every cycle.
                hits = {min(hits)}
            if len(hits) == 1:
                dest_id = next(iter(hits))
                if tier == "single":
                    named = dest_id in lookup(by_name, k["name"])
                    proposals[i] = (dest_id, "name" if named else "file")
                else:
                    proposals[i] = (dest_id, tier)
            elif hits:
                results[i] = (None, "ambiguous")
        claimed |= _settle(proposals, results)

    return [r if r is not None else (None, "miss") for r in results]


def _settle(
    proposals: dict[int, tuple[int, str]],
    results: list,
) -> set[int]:
    """Bind each proposal whose destination logo no other archived logo proposed.

    Two archived logos picking the same destination logo at the same level is
    the archive side of "unique on both sides": neither binds (both become
    ambiguous). Returns the destination ids bound.
    """
    per_dest: dict[int, int] = {}
    for dest_id, _tier in proposals.values():
        per_dest[dest_id] = per_dest.get(dest_id, 0) + 1
    bound: set[int] = set()
    for i, (dest_id, tier) in proposals.items():
        if per_dest[dest_id] == 1:
            results[i] = (dest_id, tier)
            bound.add(dest_id)
        else:
            results[i] = (None, "ambiguous")
    return bound


def resolve_logo_match(
    archive_logo: dict,
    *,
    dest_logos: list[dict],
    remap: IdRemapTable,
    archive_logos: list[dict] | None = None,
) -> tuple[int | None, str]:
    """Resolve ONE archived logo to a destination logo id.

    A convenience over :func:`plan_logo_matches`, which holds the rules. The
    archive side of "unique on both sides" needs the other archived logos:
    pass them as ``archive_logos`` (which must contain ``archive_logo``); when
    omitted, ``archive_logo`` is judged alone.

    Returns:
        ``(destination_id, tier)``: tier ``src`` / ``url`` / ``path`` /
        ``earlier_upload`` / ``name_file`` / ``name`` / ``file`` on a hit, ``(None, "ambiguous")``
        when candidates existed but none was unambiguous, ``(None, "miss")``
        when there were none.
    """
    population = archive_logos if archive_logos is not None else [archive_logo]
    plan = plan_logo_matches(population, dest_logos=dest_logos, remap=remap)
    for record, outcome in zip(population, plan):
        if record is archive_logo:
            return outcome
    raise ValueError("archive_logos must contain archive_logo")


def _decode_logo_bytes(archive_logo: dict) -> bytes:
    """Decode ONE logo's base64 payload to bytes (the streaming-read seam).

    Isolated so the streaming pattern is observable in tests (one decode, one
    upload, repeat — never decode-all-then-upload). Raises ``ValueError`` on a
    non-decodable payload; the caller turns that into a VALIDATION_ERROR.
    """
    payload = archive_logo.get("content_b64")
    if not isinstance(payload, str) or not payload:
        raise ValueError("missing logo content")
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("undecodable logo content") from exc


def _bmp_ok(data: bytes) -> bool:
    """True if ``data`` is a plausible BMP: "BM" signature AND a little-endian
    file-size dword (offset 2) that equals the total byte length (LOW-1).

    The 2-byte "BM" prefix on its own is too weak — a non-image blob can start
    with it. A genuine BMP also stores its total file size as a 4-byte
    little-endian dword at offset 2, so we require that dword to match the actual
    decoded length. Pure byte/int comparison — no regex on dynamic input.
    """
    if len(data) < _BMP_MIN_HEADER_LEN or data[:2] != _BMP_SIGNATURE:
        return False
    declared_size = int.from_bytes(
        data[_BMP_SIZE_DWORD_OFFSET:_BMP_SIZE_DWORD_OFFSET + 4], "little"
    )
    return declared_size == len(data)


def _magic_ok(data: bytes) -> bool:
    """True if the decoded bytes start with a known IMAGE magic number.

    Pure byte-prefix membership test (no regex). Rejects disguised binaries
    (ELF/PE/script) whose extension or declared content-type claims an image.
    BMP is validated by :func:`_bmp_ok` (signature + size dword), not by the
    prefix table, because a bare "BM" prefix is too weakly discriminating.
    """
    head = data[:_MAGIC_INSPECT_LEN]
    for prefix, offset in _MAGIC_PREFIXES:
        if head[offset:offset + len(prefix)] == prefix:
            return True
    return _bmp_ok(data)


def _sanitize_failure(exc: Exception) -> str:
    """Sanitized, operator-facing failure message — NO url/path/byte leak.

    The text lands in the restore REPORT (a ``FailureDetail``), which is
    stored and shown in the UI. An upstream upload error body can echo the
    logo url/cache path or a secret, and the old marker check passed any text
    without a path marker through raw, registered secrets included
    (enhancedchannelmanager-f88y3.14). So only two things are kept: the
    ``upstream_error_detail`` mapping (status plus scrubbed body fields) and,
    for anything else, a fixed message. A ``DestinationReadError`` is ECM's
    own classified text; it is still swept for registered secrets.
    """
    from dbas.destination_read import DestinationReadError

    if isinstance(exc, DestinationReadError):
        return redact_exception_text(exc)
    text = stored_exception_text(exc, fallback=_UPLOAD_FAILURE_MESSAGE)
    if not text:
        return _UPLOAD_FAILURE_MESSAGE
    checked = _UPSTREAM_STATUS_TOKEN_RE.sub("", text).lower()
    if any(m in checked for m in _PATH_LEAK_MARKERS):
        return _UPLOAD_FAILURE_MESSAGE
    return text


def _upstream_reason_for(exc: Exception) -> FailureReason:
    """Classify an upload failure: timeout vs. generic upstream API error."""
    text = str(exc).lower()  # local-exception-text: classification only; the text is never stored
    if "timeout" in text or "timed out" in text:
        return FailureReason.UPSTREAM_TIMEOUT
    return FailureReason.UPSTREAM_API_ERROR


def _validate_logo(archive_logo: dict) -> tuple[bytes | None, str | None, str | None]:
    """Run all four validations + decode for ONE logo (the security chokepoint).

    Order is cheapest-first and decode-late so an over-declared-size or bad-name
    logo is rejected BEFORE we decode/buffer it:

    1. filename basename + path-traversal guard (:func:`_safe_basename`);
    2. declared-size cap (pre-decode);
    3. decode (base64 -> bytes);
    4. decoded-size cap;
    5. MIME magic-byte validation.

    Returns ``(decoded_bytes, safe_basename, None)`` when the logo is safe to
    upload, or ``(None, None, reason)`` with a SHORT, path-free reason string when
    it must be rejected. The reason never contains the raw filename or bytes.
    """
    # 1. Filename basename + traversal guard.
    basename = _safe_basename(archive_logo.get("filename"))
    if basename is None:
        return None, None, "unsafe or empty logo filename"

    # 2. Declared-size cap — reject before decoding a blob we know is over cap.
    declared = archive_logo.get("size")
    if isinstance(declared, int) and declared > MAX_LOGO_BYTES:
        return None, None, "declared logo size exceeds the 50MB cap"

    # 3. Decode (base64 -> bytes).
    try:
        data = _decode_logo_bytes(archive_logo)
    except ValueError:
        return None, None, "logo content could not be decoded"

    # 4. Decoded-size cap (authoritative).
    if len(data) > MAX_LOGO_BYTES:
        return None, None, "logo exceeds the 50MB cap"

    # 5. MIME magic-byte validation (disguised-binary rejection).
    if not _magic_ok(data):
        return None, None, "logo bytes are not a recognised image type"

    return data, basename, None


# Schemes a logo URL may carry for the re-create-by-URL path. Anything else (a
# Dispatcharr-local ``/data/logos/...`` path, a ``file:`` URI, a bare basename)
# names a location only the SOURCE instance could read, so it must not be turned
# into a dangling destination row. Those logos are restored from their ARCHIVED
# BYTES instead (the backup fetches them from Dispatcharr at gather time, bead
# …-xb58a); when an older artifact carries no bytes for one, an honest miss is
# the correct outcome.
_REMOTE_URL_SCHEMES = ("http://", "https://")


def hydratable_bytes(archive_logo: dict, content_provider) -> bool:
    """True when this record can supply image BYTES for an upload.

    Either the record already carries its base64 payload (the archive-restore
    path) or a lazy ``content_provider`` is wired that can fetch it (the
    cross-instance sync path). When neither holds, the only way to restore the
    logo is by URL.

    A LAZY PROVIDER IS ONLY CREDITED FOR A RECORD THAT NAMES A FILE (bead
    …-sgrez). ``filename`` is not decoration here: the upload path below cannot
    run without it — the hydration pre-check gates on
    :func:`_safe_basename`, :func:`_validate_logo` rejects a record without one
    outright, and ``client.upload_logo_file`` needs a basename to write under.
    So a byte-less record carrying no filename can NEVER be restored by upload
    however capable the provider is, and answering "hydratable" for it would
    send it down a path whose only possible outcome is a VALIDATION_ERROR while
    denying it the URL path that would have restored it. That is exactly what
    happened to the cross-instance sync gather: it wired a provider for every
    record, so every REMOTE-url logo — 59 of 60 on a real XC-sourced instance —
    was locked out of the re-create-by-URL branch. The archive-restore path
    (``content_provider is None``) is unchanged.
    """
    if archive_logo.get("content_b64"):
        return True
    if content_provider is None:
        return False
    return bool(archive_logo.get("filename"))


def _remote_logo_url(archive_logo: dict) -> str | None:
    """The archived logo's REMOTE url, or ``None`` when it has no usable one.

    Only absolute ``http(s)`` URLs qualify — see the call site for why a
    Dispatcharr-local path is deliberately excluded. Control characters are
    rejected outright (log-forging / header-injection hygiene, mirroring
    :func:`_safe_basename`).
    """
    url = archive_logo.get("url")
    if not isinstance(url, str):
        return None
    trimmed = url.strip()
    if not trimmed or any(ord(ch) in _CONTROL_BYTES for ch in trimmed):
        return None
    lowered = trimmed.lower()
    if not lowered.startswith(_REMOTE_URL_SCHEMES):
        return None
    return trimmed


# The three storage shapes a Dispatcharr logo ``url`` can take, from the point of
# view of "can the SOURCE instance serve this image?" (bead …-v4bh6, GH #1061).
LOGO_SOURCE_REMOTE = "remote"
LOGO_SOURCE_HOSTED = "hosted"
LOGO_SOURCE_UNSERVEABLE = "unserveable"

# Dispatcharr's own predicate for "a file on my volume" in ``LogoViewSet.cache``
# (``serve_local_or_remote_image`` on 0.33.0) is ``url.startswith("/data")``.
_DISPATCHARR_HOSTED_PREFIX = "/data"


def logo_source_kind(logo: dict) -> str:
    """Classify a logo by whether, and how, the SOURCE Dispatcharr can serve it.

    THE ONE RULE the backup producer (:mod:`routers.backup`), this importer and
    the cross-instance sync gather (:mod:`tasks.dbas_sync_engine`) all consult,
    so the three surfaces cannot disagree about the same logo.

    Dispatcharr's logo cache endpoint serves exactly two URL shapes: a path
    starting with ``/data`` (a file on its own volume) and an absolute
    ``http(s)`` address (a remote it proxies). Anything else raises ``Http404``.
    ``apply_logos_from_epg_icon_url`` copies an EPG ``icon_url`` verbatim, so a
    real instance can hold hundreds of logos whose url is a RELATIVE provider
    path (GH #1061: 298 of 298).

    Returns:
        * :data:`LOGO_SOURCE_REMOTE` — :func:`remote_logo_url` accepts it. The
          artifact carries the address and a restore re-creates the row from it.
        * :data:`LOGO_SOURCE_UNSERVEABLE` — a non-empty, control-character-free
          url that is neither absolute ``http(s)`` nor ``/data``-prefixed: a
          relative provider path, a bare basename, ``/media/...``, a
          protocol-relative ``//host/...`` or a ``file:`` URI. The source cannot
          serve it either, so there are no bytes to fetch and nothing a restore
          could point at. Reported as "source unavailable": INFORMATIONAL, never
          a logo miss, never re-created (policy decision of 2026-12-02).
        * :data:`LOGO_SOURCE_HOSTED` — everything else: bytes only Dispatcharr can
          supply, so a fetch is attempted and a failure is a COUNTED miss.

    Deliberately biased toward HOSTED, because under-reporting a loss is the
    defect class this subsystem keeps re-learning (beads ``…-posm1``,
    ``…-v7d37``). The ``/data`` test is the prefix Dispatcharr itself uses (so
    ``/datastore/x.png`` is hosted), is applied after trimming, and ignores case
    (a ``/DATA/...`` url Dispatcharr would 404 is over-reported as a miss rather
    than risk the reverse). A missing, blank or control-character url is NOT a
    relative path and keeps the pre-existing hosted treatment: this rule
    reclassifies only the one shape there is evidence about.
    """
    if _remote_logo_url(logo) is not None:
        return LOGO_SOURCE_REMOTE
    url = logo.get("url")
    if not isinstance(url, str):
        return LOGO_SOURCE_HOSTED
    trimmed = url.strip()
    if not trimmed or any(ord(ch) in _CONTROL_BYTES for ch in trimmed):
        return LOGO_SOURCE_HOSTED
    if trimmed.lower().startswith(_DISPATCHARR_HOSTED_PREFIX):
        return LOGO_SOURCE_HOSTED
    if trimmed.lower().startswith(_REMOTE_URL_SCHEMES):
        # An http(s) url remote_logo_url refused (it cannot today, but this
        # must never become "unserveable" if that function grows a new check).
        return LOGO_SOURCE_HOSTED
    return LOGO_SOURCE_UNSERVEABLE


# Public aliases for the PRODUCER side (``routers.backup``). The backup builder
# has to make the SAME two judgements this importer makes, and it must make them
# identically or the artifact it writes is one the restore cannot consume:
#
#   * which logos are remotely hosted (those restore from their archived URL and
#     their bytes are deliberately NOT archived), which are Dispatcharr-hosted
#     and which the source cannot serve at all (:func:`logo_source_kind`), and
#   * whether a filename is safe (a record whose ``filename`` this validator
#     rejects is a guaranteed VALIDATION_ERROR on the way back in).
#
# The producer therefore calls THESE functions rather than re-implementing them.
# The drill (bead …-dgnms) is the cautionary tale: the producer emitted logo
# records with no ``filename`` key at all, and every one of them failed the
# consumer's first check.
remote_logo_url = _remote_logo_url
safe_logo_basename = _safe_basename


async def _create_logo_from_url(
    *,
    archive_logo: dict,
    remote_url: str,
    label: str,
    source_id,
    client: DispatcharrClient,
    cat,
    report: RestoreReport,
    ledger: RollbackLedger,
    remap: IdRemapTable,
    result: "LogoImportResult",
    channels_by_logo: dict[int, list[dict]],
) -> None:
    """Re-create a byte-less, remotely-hosted logo from its archived URL.

    Mirrors the upload path's bookkeeping exactly — ledger, remap, per-category
    counts — so a URL-restored logo is indistinguishable downstream from an
    uploaded one and the channel-logo reattach
    (:func:`dbas.channel_reattach.reattach_channel_logos`) can resolve it.

    A failure is a per-entity ``UPSTREAM_API_ERROR`` plus a COUNTED logo miss:
    the operator must be told which logos did not come back, which is the whole
    point of the bead. A SUCCESS records no miss, because the logo came back.
    """
    try:
        created = await client.create_logo({"name": label, "url": remote_url})
    except Exception as exc:  # noqa: BLE001 - per-entity failure, never a crash
        reason_enum = _upstream_reason_for(exc)
        cat.failed += 1
        result.rejected += 1
        cat.failure_details.append(
            FailureDetail(
                reason=reason_enum,
                label=label,
                message=_sanitize_failure(exc),
                source_export_id=source_id,
            )
        )
        _record_logo_loss(
            report=report, label=label, source_id=source_id,
            channels_by_logo=channels_by_logo, remap=remap,
            is_dry_run=False, result=result,
        )
        logger.warning(
            "[DBAS-LOGOS] Failed to re-create remote logo '%s': %s",
            label, reason_enum.value,
        )
        return

    new_id = created.get("id") if isinstance(created, dict) else None
    if logo_was_reused(created):
        # The destination already had a row with this URL (PR #1014 review
        # item 1). Its id populates the FK remap so channel reattach resolves
        # it, but this restore did NOT create it: no compensating-delete
        # ownership in the ledger, no ``created`` count. Rolling back would
        # otherwise delete a logo that pre-dates the restore.
        cat.skipped += 1
        cat.skip_details.append(
            SkipDetail(
                reason=SkipReason.ALREADY_EXISTS_IDENTICAL,
                label=label,
                source_export_id=source_id,
            )
        )
        result.matched += 1
        if new_id is not None and source_id is not None:
            remap.add(EntityType.LOGO, int(source_id), int(new_id))
        logger.info(
            "[DBAS-LOGOS] Remotely-hosted logo '%s' already exists on the "
            "destination (id=%s); reused without taking ownership.",
            label, new_id,
        )
        return
    cat.created += 1
    result.uploaded += 1
    if new_id is not None:
        new_id = int(new_id)
        if source_id is not None:
            remap.add(EntityType.LOGO, int(source_id), new_id)
        ledger.record_created(EntityType.LOGO, new_id, label)
    logger.info(
        "[DBAS-LOGOS] Re-created remotely-hosted logo '%s' from its archived URL "
        "(id=%s).",
        label, new_id,
    )


def _simulate_create_logo_from_url(
    *,
    label: str,
    source_id,
    cat,
    result: "LogoImportResult",
) -> None:
    """Dry-run twin of :func:`_create_logo_from_url` (bead …-dgnms).

    The preview must predict what the apply will DO, so it simulates the same
    decision: a byte-less logo with a usable absolute ``http(s)`` URL is a
    ``would_create``, not a failure. Before this existed the URL branch was
    gated on ``not is_dry_run``, so every byte-less record fell through to
    :func:`_validate_logo`, which needs a ``filename`` a URL-only record does
    not carry. The drill's preview reported 11 of 11 logos as
    ``validation_error`` for an artifact whose apply then restored 10 of them,
    burying the ONE genuinely unrestorable logo in invented noise.

    Nothing is written: no ledger entry, no remap registration (a dry-run remap
    id would be a fabrication), and no logo miss (the apply's URL path does not
    record one either, because the logo does come back). The SOURCE id is
    recorded on the result instead, so the logo-reattach pass can count a channel
    whose logo this preview knows will exist without inventing its id.
    """
    cat.would_create += 1
    result.uploaded += 1
    _note_would_create(result, source_id)
    logger.info(
        "[DBAS-LOGOS] Dry run: logo '%s' would be re-created from its archived "
        "URL (source id=%s).",
        label, source_id,
    )


def _note_would_create(result: "LogoImportResult", source_id) -> None:
    """Record that a DRY RUN would create the logo with this SOURCE id.

    The one place :attr:`LogoImportResult.would_create_source_ids` is written, so
    the two dry-run create branches (URL re-create and validated upload) cannot
    diverge. A record with no usable integer id is skipped rather than guessed —
    the reattach pass keys on the archived ``logo_id`` FK, which is an int or
    nothing.
    """
    if isinstance(source_id, int) and not isinstance(source_id, bool):
        result.would_create_source_ids.add(source_id)


def _channels_by_logo_id(archive_channels: list[dict] | None) -> dict[int, list[dict]]:
    """Index the archive channels by their ``logo_id`` FK (bead cm9bi).

    The logo-miss drill-down lists the AFFECTED CHANNELS per missed logo. The
    channel context lives in the archive's channel records (``logo_id`` points at
    the SOURCE logo id); this index makes the per-miss lookup O(1) instead of a
    rescan per miss.
    """
    index: dict[int, list[dict]] = {}
    for channel in archive_channels or []:
        logo_ref = channel.get("logo_id")
        if isinstance(logo_ref, int) and not isinstance(logo_ref, bool):
            index.setdefault(logo_ref, []).append(channel)
    return index


def _affected_channels(
    source_logo_id: object,
    channels_by_logo: dict[int, list[dict]],
    remap: IdRemapTable,
    is_dry_run: bool,
) -> list[LogoMissChannel]:
    """The affected-channel rows for ONE missed logo (bead cm9bi).

    ``channel_id`` is the DESTINATION id resolved through the CHANNEL remap
    namespace — the channels importer runs before this one, so on apply the
    mapping is already populated. On dry-run the CHANNEL remap holds PROVISIONAL
    ids (source id reused as a stand-in for would-creates, indistinguishable
    from real matches), so dry-run NEVER emits a channel id — name only.
    """
    if not isinstance(source_logo_id, int) or isinstance(source_logo_id, bool):
        return []
    affected: list[LogoMissChannel] = []
    for channel in channels_by_logo.get(source_logo_id, []):
        name = channel.get("name")
        dest_id = None
        source_channel_id = channel.get("id")
        if not is_dry_run and isinstance(source_channel_id, int):
            dest_id = remap.resolve(EntityType.CHANNEL, source_channel_id)
        affected.append(
            LogoMissChannel(
                channel_id=dest_id,
                name=str(name) if name else "<unknown>",
            )
        )
    return affected


def _record_logo_loss(
    *,
    report: RestoreReport,
    label: str,
    source_id,
    channels_by_logo: dict[int, list[dict]],
    remap: IdRemapTable,
    is_dry_run: bool,
    result: "LogoImportResult",
) -> None:
    """Report ONE logo this importer could not bring back (the D9 loss signal).

    The single call site pattern for every failure path in :func:`import_logos`.
    See :meth:`RestoreReport.record_logo_miss` for the invariant this enforces:
    a miss is a logo the operator LOST, so this is called only after a path has
    already decided the logo is not coming back, and never on a success path.

    Also attaches the AFFECTED CHANNELS (bead cm9bi) so the drill-down behind
    the aggregate names which channels lost their artwork, and bumps the
    importer's own ``misses`` counter, which tracks the same events for the
    caller's summary.
    """
    report.record_logo_miss(
        label=label,
        source_export_id=source_id,
        channels=_affected_channels(source_id, channels_by_logo, remap, is_dry_run),
    )
    result.misses += 1


async def import_logos(
    *,
    archive_logos: list[dict],
    client: DispatcharrClient,
    selected: bool,
    report: RestoreReport,
    ledger: RollbackLedger,
    remap: IdRemapTable,
    is_dry_run: bool = False,
    clear_existing: bool = False,
    archive_channels: list[dict] | None = None,
    content_provider: Optional[Callable[[dict], Awaitable[Optional[str]]]] = None,
) -> LogoImportResult:
    """Restore the LOGO category: unambiguous match + streaming upload of the misses.

    Args:
        archive_logos: The logo records from the export archive. Each carries the
            source ``id``, display ``name``, ``filename``, ``content_type``, and
            base64 ``content_b64`` (the D1 binary subtree decoded into records).
        client: The Dispatcharr API client.
        selected: The per-category opt-in flag. ``False`` -> the whole category is
            skipped (no deletes, no uploads); each logo recorded
            EXCLUDED_BY_OPERATOR.
        report: The shared :class:`RestoreReport`; results land in the
            ``EntityType.LOGO`` category and feed :attr:`RestoreReport.logo_misses`.
        ledger: The shared :class:`RollbackLedger`; each UPLOADED logo is recorded
            for compensating deletes (a matched existing logo is NOT ledgered).
        remap: The shared :class:`IdRemapTable`. WRITTEN with each matched/uploaded
            logo's ``source->dest`` id under ``EntityType.LOGO`` so channel
            ``logo_id`` references resolve.
        is_dry_run: ``True`` -> nothing is deleted or uploaded; the importer only
            reports ``would_create`` / ``would_skip``.
        clear_existing: ``True`` -> run the DESTRUCTIVE bulk-delete pre-step
            (clear all destination logos before upload). OFF by default; NEVER
            runs in dry-run.
        archive_channels: The CHANNEL records from the export archive (bead
            cm9bi). Read-only channel context for the logo-miss drill-down:
            each miss lists the channels whose ``logo_id`` referenced it, with
            the destination channel id resolved through the CHANNEL remap
            namespace (populated by the channels importer, which runs earlier).
            ``None``/empty -> misses carry an empty channel list.
        content_provider: OPTIONAL lazy per-logo payload loader (bead
            ``7ipq2.1`` — the cross-instance sync path). When set, a MISSED
            logo whose record carries no ``content_b64`` is hydrated by
            awaiting ``content_provider(record)`` (must return the base64
            string, or ``None`` on failure) IMMEDIATELY before validation +
            upload — one logo at a time, so the D8 streaming guarantee holds
            for plans that are assembled METADATA-ONLY (holding every logo's
            base64 in the plan at once would defeat D8). The hydrated payload
            lives on a per-iteration COPY; the caller's record is never
            mutated (no accumulation). Cheap pre-checks (safe basename,
            declared-size cap) run BEFORE hydration so a logo that is already
            rejectable is never read. A provider failure (``None`` / raise) is
            a per-logo ``VALIDATION_ERROR`` with a path-free message, never a
            crash. Archive restore supplies this loader from its still-open,
            already-validated ZIP; legacy in-memory records still work with the
            default ``None`` because they carry ``content_b64`` directly.

    Returns:
        A :class:`LogoImportResult` with safe aggregate counters.
    """
    cat = report.category(EntityType.LOGO)
    result = LogoImportResult()

    # OPT-IN. Off unless the operator selected the logos category.
    if not selected:
        logger.info("[DBAS-LOGOS] Category not selected; skipping logos.")
        for archive_logo in archive_logos:
            _skip(
                cat,
                SkipReason.EXCLUDED_BY_OPERATOR,
                _logo_label(archive_logo),
                archive_logo.get("id"),
                is_dry_run,
            )
        return result

    logger.info(
        "[DBAS-LOGOS] Restoring logos (dry_run=%s, clear_existing=%s); %d archived logo(s).",
        is_dry_run,
        clear_existing,
        len(archive_logos),
    )

    # Index the archive channels by logo_id ONCE (bead cm9bi) so each miss can
    # list its affected channels without rescanning the channel records.
    channels_by_logo = _channels_by_logo_id(archive_channels)

    # Enumerate destination logos ONCE for the match (safe: id/name/url).
    try:
        dest_logos = await client.get_all_logos_paginated()
    except Exception as exc:  # noqa: BLE001 - best-effort; match degrades to misses
        logger.warning("[DBAS-LOGOS] Could not list destination logos: %s", _safe_failure_log(exc))
        dest_logos = []

    # Filenames the destination already holds (lowercased), so an upload never
    # reuses one (bead …-5j4sd). Grows with each upload in this run.
    taken_upload_names = {
        key for key in (_dest_basename(d) for d in dest_logos if isinstance(d, dict))
        if key is not None
    }

    # DESTRUCTIVE bulk-delete pre-step — opt-in, never in dry-run.
    if clear_existing and not is_dry_run:
        existing_ids = [d.get("id") for d in dest_logos if isinstance(d.get("id"), int)]
        if existing_ids:
            try:
                await client.bulk_delete_logos(existing_ids)
                result.deleted_existing = len(existing_ids)
                # Their files went with them, so the names are free again.
                taken_upload_names = set()
                logger.info(
                    "[DBAS-LOGOS] Bulk-delete pre-step cleared %d existing logo(s).",
                    len(existing_ids),
                )
            except Exception as exc:  # noqa: BLE001 - log + proceed (don't leave no logos)
                logger.warning(
                    "[DBAS-LOGOS] Bulk-delete pre-step failed (%s); proceeding with upload.",
                    _safe_failure_log(exc),
                )
        # After a clear, nothing remains to match against.
        dest_logos = []

    # Match every archived logo up front: "unique on both sides" needs the whole
    # archive, not one record at a time (bead …-5j4sd; see plan_logo_matches).
    match_plan = plan_logo_matches(archive_logos, dest_logos=dest_logos, remap=remap)

    # STREAMING loop — process ONE logo at a time: match, validate+decode, upload,
    # release. Never holds more than a single decoded payload in memory (D8).
    for archive_logo, (dest_id, tier) in zip(archive_logos, match_plan):
        label = _logo_label(archive_logo)
        source_id = archive_logo.get("id")

        # A matched logo already exists; never re-uploaded. An AMBIGUOUS one
        # (several destination logos, or several archived ones, share its name
        # or filename) is not bound to a guess: it is counted and takes the
        # normal miss path below, the same in a dry run and an apply.
        if tier == "ambiguous":
            report.record_logo_ambiguous_match()
            logger.warning(
                "[DBAS-LOGOS] Logo '%s' (source id=%s) has no single unambiguous "
                "match on the destination; treated as new rather than guessed.",
                label, source_id,
            )
        if dest_id is not None:
            _skip(cat, SkipReason.ALREADY_EXISTS_IDENTICAL, label, source_id, is_dry_run)
            if source_id is not None:
                remap.add(EntityType.LOGO, int(source_id), int(dest_id))
            result.matched += 1
            logger.info(
                "[DBAS-LOGOS] Logo '%s' matched existing (tier=%s, dest id=%s); skipped.",
                label,
                tier,
                dest_id,
            )
            continue

        # MISS with a REMOTE URL and no bytes: re-create it BY URL rather than
        # by upload (bead …-dfkbn item 1). A logo whose image lives on a CDN has
        # an archived URL and no bytes, because the backup does not fetch what
        # it does not host. The drill lost 12 such logos: their URLs WERE in the
        # archive and nothing re-resolved them. Dispatcharr's Logo model is
        # exactly ``{name, url}`` (0.28.2 apps/channels/models.py), so
        # re-creating the row from the archived URL restores it byte-identically.
        # The image was never ours to hold.
        #
        # ONLY an absolute http(s) URL qualifies. A Dispatcharr-LOCAL path
        # (``/data/logos/x.png``) names bytes on the SOURCE instance's volume,
        # not a fetchable location; re-creating that row would give the operator
        # a channel whose logo silently 404s, which is strictly worse than an
        # honest miss. Those logos are archived WITH their bytes at backup time
        # (bead …-xb58a, ``routers.backup._gather_dispatcharr_logo_payloads``),
        # so on a current artifact they arrive here hydratable and take the
        # upload path below. An OLDER artifact built before that fix carries no
        # bytes for them, and they still fall through to the validate/upload
        # path and are reported as an honest miss.
        #
        # The dry run takes the SAME branch (bead …-dgnms) so the preview's
        # counts match the apply's.
        if not hydratable_bytes(archive_logo, content_provider):
            remote_url = _remote_logo_url(archive_logo)
            if remote_url is not None:
                if is_dry_run:
                    _simulate_create_logo_from_url(
                        label=label,
                        source_id=source_id,
                        cat=cat,
                        result=result,
                    )
                else:
                    await _create_logo_from_url(
                        archive_logo=archive_logo,
                        remote_url=remote_url,
                        label=label,
                        source_id=source_id,
                        client=client,
                        cat=cat,
                        report=report,
                        ledger=ledger,
                        remap=remap,
                        result=result,
                        channels_by_logo=channels_by_logo,
                    )
                continue

            # SOURCE UNAVAILABLE (bead …-v4bh6, GH #1061; policy decision
            # 2026-12-02). A byte-less record whose url is neither absolute
            # http(s) nor a Dispatcharr ``/data`` path names an image the SOURCE
            # instance could not serve either — its own cache endpoint 404s on
            # it. Re-creating the row would hand the operator a logo that
            # silently 404s, so it is not re-created; and the replica lacking an
            # image the source never had is not a loss, so it is not a miss.
            # Recorded as an informational skip, identically in dry-run and
            # apply. A ``/data`` record without bytes does NOT come here: it
            # falls through to the validate path below and is an honest miss.
            if logo_source_kind(archive_logo) == LOGO_SOURCE_UNSERVEABLE:
                report.record_logo_source_unavailable(
                    label=label, source_export_id=source_id, is_dry_run=is_dry_run,
                    channels=_affected_channels(
                        source_id, channels_by_logo, remap, is_dry_run
                    ),
                )
                logger.info(
                    "[DBAS-LOGOS] Logo '%s' (source id=%s) has a source path "
                    "Dispatcharr cannot serve; reported as source unavailable, "
                    "not re-created.",
                    label, source_id,
                )
                continue

        # MISS — this logo must be uploaded. Hydrate lazily when the record is
        # metadata-only (sync path), then validate+decode BEFORE upload. The
        # cheap pre-checks (basename, declared-size cap) run FIRST so a logo
        # that is already rejectable is never read from the source; when they
        # fail, hydration is skipped and _validate_logo below produces the
        # canonical rejection reason for the un-hydrated record.
        hydrated = archive_logo
        if content_provider is not None and not archive_logo.get("content_b64"):
            declared_size = archive_logo.get("size")
            precheck_ok = _safe_basename(archive_logo.get("filename")) is not None and not (
                isinstance(declared_size, int) and declared_size > MAX_LOGO_BYTES
            )
            if precheck_ok:
                try:
                    payload_b64 = await content_provider(archive_logo)
                except Exception:  # noqa: BLE001 - per-logo containment, path-free
                    payload_b64 = None
                if not payload_b64:
                    cat.failed += 1
                    result.rejected += 1
                    cat.failure_details.append(
                        FailureDetail(
                            reason=FailureReason.VALIDATION_ERROR,
                            label=label,
                            # Path-free by construction — never the provider's
                            # exception text (it can echo a filesystem path).
                            message="logo content could not be read from the source",
                            source_export_id=source_id,
                        )
                    )
                    # The bytes could not be read, so this logo does NOT come
                    # back: an operator-facing loss.
                    _record_logo_loss(
                        report=report, label=label, source_id=source_id,
                        channels_by_logo=channels_by_logo, remap=remap,
                        is_dry_run=is_dry_run, result=result,
                    )
                    logger.warning(
                        "[DBAS-LOGOS] Rejected logo '%s': source content unavailable.",
                        label,
                    )
                    continue
                # Per-iteration COPY: the caller's plan record stays
                # metadata-only (no accumulation across the loop — D8).
                hydrated = {**archive_logo, "content_b64": payload_b64}

        data, basename, reason = _validate_logo(hydrated)
        if reason is not None:
            cat.failed += 1
            result.rejected += 1
            cat.failure_details.append(
                FailureDetail(
                    reason=FailureReason.VALIDATION_ERROR,
                    label=label,
                    message=reason,
                    source_export_id=source_id,
                )
            )
            # A record we refuse does not come back: an operator-facing loss.
            _record_logo_loss(
                report=report, label=label, source_id=source_id,
                channels_by_logo=channels_by_logo, remap=remap,
                is_dry_run=is_dry_run, result=result,
            )
            # Log only the reason enum-style string + label — never the filename.
            logger.warning(
                "[DBAS-LOGOS] Rejected logo '%s': %s.", label, reason
            )
            continue

        # From here the logo is VALIDATED and will be uploaded. It is NOT a logo
        # miss: a miss is a logo the operator lost, and this one is coming back.
        # It was one until bead …-xb58a made archived bytes the normal case for a
        # Dispatcharr-hosted logo, at which point the pre-upload increment here
        # started reporting every successfully restored logo as lost. See
        # :meth:`RestoreReport.record_logo_miss` for the invariant.
        if is_dry_run:
            cat.would_create += 1
            # The apply WILL upload this logo, so a channel pointing at it will
            # get its logo back. Record the source id for the reattach pass's
            # preview split (bead …-dgnms) — see would_create_source_ids.
            _note_would_create(result, source_id)
            # Release the decoded bytes promptly (no upload in dry-run).
            del data
            continue

        content_type = _safe_content_type(archive_logo, data)
        upload_name = _collision_free_upload_name(
            basename, _upload_tag(archive_logo), taken_upload_names
        )
        taken_upload_names.add(upload_name.lower())
        try:
            created = await _upload_under_free_name(
                client, label, basename, upload_name, archive_logo, data,
                content_type, taken_upload_names,
            )
        except Exception as exc:  # noqa: BLE001 - per-entity failure, never a crash
            if isinstance(exc, LogoFileExistsError):
                reason_enum = FailureReason.UPSTREAM_API_ERROR
                message = _NAME_IN_USE_MESSAGE
            else:
                reason_enum = _upstream_reason_for(exc)
                message = _sanitize_failure(exc)
            cat.failed += 1
            cat.failure_details.append(
                FailureDetail(
                    reason=reason_enum,
                    label=label,
                    message=message,
                    source_export_id=source_id,
                )
            )
            # The upload failed, so this logo does NOT come back: an
            # operator-facing loss. This is the residual case bead …-d0agi is
            # the safety net for (an upstream 5xx on a logo the backup DID
            # archive), and it must reach the D9 banner.
            _record_logo_loss(
                report=report, label=label, source_id=source_id,
                channels_by_logo=channels_by_logo, remap=remap,
                is_dry_run=is_dry_run, result=result,
            )
            logger.warning(
                "[DBAS-LOGOS] Failed to upload logo '%s': %s", label, reason_enum.value
            )
            # Release the decoded bytes on the failure path too.
            del data
            continue
        finally:
            # Drop the decoded payload reference ASAP so it is collectable before
            # the next logo is read (the D8 release-before-next guarantee).
            data = None  # noqa: F841 - intentional release of the decoded payload

        new_id = created.get("id") if isinstance(created, dict) else None
        cat.created += 1
        result.uploaded += 1
        if new_id is not None:
            new_id = int(new_id)
            if source_id is not None:
                remap.add(EntityType.LOGO, int(source_id), new_id)
            ledger.record_created(EntityType.LOGO, new_id, label)
        logger.info("[DBAS-LOGOS] Uploaded logo '%s' (id=%s).", label, new_id)

    return result


# Validated-magic -> content-type map for _safe_content_type's fallback. Keyed
# by the SAME signatures _MAGIC_PREFIXES accepts (plus the BMP path), so the
# derived type can only ever describe bytes the magic gate already validated.
_MAGIC_CONTENT_TYPES: tuple[tuple[bytes, int, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", 0, "image/png"),
    (b"\xff\xd8\xff", 0, "image/jpeg"),
    (b"GIF87a", 0, "image/gif"),
    (b"GIF89a", 0, "image/gif"),
    (b"WEBP", 8, "image/webp"),
)


def _content_type_from_magic(data: bytes) -> Optional[str]:
    """Derive the image content-type from ALREADY-VALIDATED magic bytes.

    Called only after :func:`_validate_logo` accepted ``data``, so this is a
    classification of known-image bytes, not a validation step. Returns ``None``
    for a magic outside the map (BMP falls back to its own type below).
    """
    head = data[:_MAGIC_INSPECT_LEN]
    for prefix, offset, content_type in _MAGIC_CONTENT_TYPES:
        if head[offset:offset + len(prefix)] == prefix:
            return content_type
    if _bmp_ok(data):
        return "image/bmp"
    return None


def _safe_content_type(archive_logo: dict, data: bytes = b"") -> str:
    """Return a SAFE content-type for the multipart upload.

    The archive's declared content-type is advisory only (the magic-byte check
    is the real gate). We pass it through when it looks like an image
    content-type. When the record declares no usable type — the sync
    live-gather records are METADATA-ONLY and carry none (bead 7ipq2.2) — the
    type is derived from the already-validated magic bytes: a real Dispatcharr
    0.28.2 upload endpoint REJECTS ``application/octet-stream`` outright
    ("Unsupported file type"), so the octet-stream fallback is a last resort
    only when even the magic is outside the map.
    """
    declared = archive_logo.get("content_type")
    if isinstance(declared, str) and declared.lower().startswith("image/"):
        # Strip any parameters / control chars defensively.
        clean = declared.split(";", 1)[0].strip().lower()
        if clean and all(ord(c) >= 0x20 for c in clean):
            return clean
    derived = _content_type_from_magic(data) if data else None
    if derived:
        return derived
    return "application/octet-stream"


def _safe_failure_log(exc: Exception) -> str:
    """A path-free, scrubbed string for a best-effort WARN log (list/delete failures).

    ``_sanitize_failure`` only drops text that carries a path/url marker, and
    returns a ``DestinationReadError`` as-is; neither sweeps registered secrets,
    so an upstream body such as ``{"detail":"bad api key <key>"}`` reached the
    log (enhancedchannelmanager-f88y3.13, review item S7-1). Never raises: an
    exception whose ``__str__`` raises falls back to its type name.
    """
    try:
        text = _sanitize_failure(exc)
    except Exception:  # noqa: BLE001 - an unprintable exception must not abort the log line
        return "%s (message unavailable)" % type(exc).__name__
    return redact_log_diagnostic(text)


def _skip(
    cat,
    reason: SkipReason,
    label: str,
    source_export_id,
    is_dry_run: bool,
) -> None:
    """Record a skip in both the count and the reasoned detail list."""
    if is_dry_run:
        cat.would_skip += 1
    else:
        cat.skipped += 1
    cat.skip_details.append(
        SkipDetail(reason=reason, label=label, source_export_id=source_export_id)
    )

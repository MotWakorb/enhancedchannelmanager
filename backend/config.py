from contextlib import contextmanager
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import errno
import fcntl
import json
import math
import os
import logging
import secrets
import stat
import threading
import time
from typing import Literal

# Single source of truth for the dedup confidence floor per ADR-008 §D2.
# Imported from the ``confidence_constants`` leaf module (NOT from
# services.dedup_matcher) so this validator (layer 2) cannot drift from the
# matcher's clamp (layer 1) — both read the same constant — while keeping
# ``config`` out of the dedup_matcher import cycle (bd-0nabr).
from confidence_constants import CONFIDENCE_FLOOR
# ``credential_sentinel`` is a leaf module (no ECM imports) so this stays out of
# any cycle. It makes ``is_configured`` immune to the backup pipeline's own
# ``***REDACTED***`` placeholder — a truthiness check reports a placeholder as a
# configured credential (bead …-6pilh).
from credential_sentinel import (
    ADMIN_ONLY_READ_REDACTED_FIELDS,
    credential_is_present,
)
# ``log_utils`` imports only the leaf ``credential_sentinel`` at module level.
from log_utils import redact_exception, redact_exception_text
from security.ssrf import register_settings_reader
from pathlib import Path
from smart_sort_evaluator import (
    CODEC_RANK,
    DEFAULT_FAILED_STREAM_SORT_ORDER,
    PointRule,
    append_health_categories,
)
from stream_user_agent import StreamUserAgent

# Set up logging
logger = logging.getLogger(__name__)

# Config file location
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
CONFIG_FILE = CONFIG_DIR / "settings.json"
# Sidecar credential projection (enhancedchannelmanager-04c0u.8). The AI-facing
# MCP process mounts only this directory, never the full ``/config`` volume, so
# it can reach MCP credential material and nothing else — no settings.json, no
# auth_settings.json, no journal, no TLS keys, no backups.
#
# The fallback is ``CONFIG_DIR``, NOT "no projection". That is deliberate: a
# 0.18.1+ backend running under an older compose file (no ``MCP_SECRETS_DIR``,
# sidecar still mounting ``/config``) has to keep publishing the credentials
# the sidecar reads, or upgrading the backend alone would break MCP. The
# consequence is that EVERY deployment writes ``<CONFIG_DIR>/api-key`` and
# ``<CONFIG_DIR>/mcp-service.json``, overlay or not — both 0600 and owned by
# ECM. Operators who bind-mount a host directory at ``/config`` should know
# that ``api-key`` is a credential file sitting at its top level; see
# docs/user_guide/integrations/mcp.md § "Where the MCP credentials live".
#
# ``or`` rather than a ``get`` default so an explicitly empty ``MCP_SECRETS_DIR=``
# in an ``.env`` resolves to CONFIG_DIR instead of ``Path("")`` → the process
# CWD; mcp-server/config.py resolves the same variable the same way.
MCP_SECRETS_DIR = Path(os.environ.get("MCP_SECRETS_DIR") or CONFIG_DIR)
# The bare filenames are kept as their own constants, separate from the resolved
# paths, so log lines can name the file an operator has to repair without
# interpolating anything derived from the ``MCP_SECRETS_DIR`` environment read.
# CodeQL treats that read as a sensitive source (the identifier matches its
# heuristic), so a resolved path reaching a logger is a
# ``py/clear-text-logging-sensitive-data`` finding on every scan — see
# ``backend/tests/test_04c0u8_projection_paths_are_not_logged.py``, and
# ``mcp-server/config.py`` for the sidecar's copy of the same rule.
MCP_KEY_FILENAME = "api-key"
# A transient owner-only WAL record. It is staged as inert before ``api-key``
# is replaced and made recovery-active only after that replacement succeeds.
MCP_KEY_RECOVERY_FILENAME = ".api-key.recovery"
_MCP_RECOVERY_PREPARED = "prepared"
_MCP_RECOVERY_ACTIVE = "recovery-active"
MCP_SERVICE_FILENAME = "mcp-service.json"
# Public client credential the operator hands to MCP clients.
MCP_KEY_FILE = MCP_SECRETS_DIR / MCP_KEY_FILENAME
# Private sidecar-to-backend credentials (enhancedchannelmanager-04c0u.7): a
# distinct backend principal key plus a distinct destructive-confirmation
# signing key. Never derived from, and never merged with, the public key above.
MCP_SERVICE_FILE = MCP_SECRETS_DIR / MCP_SERVICE_FILENAME

# Writer serialization for settings.json (bead enhancedchannelmanager-04c0u.10),
# mirroring the auth_settings.json pattern in ``auth/settings.py``.
#
# The FLOCK serializes the complete credential lifecycle across backend
# processes: read authority, publish a transition or preserve it, write the
# compatibility mirror, then update the cache.
# Without it the writer that replaced the file FIRST could assign the cache
# LAST, leaving ECM reporting an MCP API key that is not the one the sidecar
# reads off disk. It is also the only mechanism here that reaches across
# processes: the atomic replace stops readers seeing a torn document, it does
# not stop two writers racing, and TLS mode really does run a second
# ``main:app`` process against the same /config volume.
#
# What the in-process RLOCK actually defends is narrower than the comment that
# used to sit here claimed. That comment said "sync routes run in Starlette's
# threadpool, so two saves can interleave"; that is not evidence-backed — no
# sync route calls ``save_settings``, and ``task_engine`` dispatches
# exclusively through ``asyncio.create_task``, so every caller today runs on
# the asyncio event loop and the critical section contains no ``await``. The
# RLock earns its place for two other reasons. First, the flock below is taken
# with ``LOCK_NB`` on a bounded retry budget, so two savers in ONE process
# would burn that budget against each other and one could time out on an
# otherwise idle host; the RLock turns intra-process contention into an
# ordered wait instead. Second, it keeps the sequence indivisible the moment a
# caller does move onto a worker thread — which is where this blocking write
# belongs (see the bounded-acquisition note on
# ``_durable_settings_write_lock``).
_settings_write_lock = threading.RLock()
_SETTINGS_LOCK_NAME = ".settings.lock"

# Bounded flock acquisition (50 x 100ms = 5s ceiling). Every ``save_settings``
# caller runs on the asyncio event loop, so an unbounded ``LOCK_EX`` here does
# not merely stall the save: it stalls the whole loop, ``/api/health``
# included, for as long as some peer holds the lock. An indefinite holder
# would be an indefinite total outage. Failing closed and loudly in bounded
# time is the lesser harm.
_SETTINGS_LOCK_ATTEMPTS = 50
_SETTINGS_LOCK_RETRY_SECONDS = 0.1


class SettingsWriteTimeout(TimeoutError):
    """The settings write lock could not be acquired within the retry budget.

    Surfaced by ``main.py`` as ``503`` with a ``Retry-After`` header: the save
    did not happen, nothing was written, and retrying shortly is the right
    client behaviour.
    """


class MCPApiKeyDurabilityIndeterminate(RuntimeError):
    """Authority changed, but its crash-recovery state could not be persisted."""

    def __init__(self, active_key: str):
        super().__init__(
            "MCP API key authority changed, but crash durability is indeterminate"
        )
        self.active_key = active_key
        self.is_revocation = active_key == ""


class MCPApiKeyStorageError(RuntimeError):
    """An explicit MCP credential write cannot trust its authority storage."""


MCP_API_KEY_STORAGE_UNAVAILABLE_MESSAGE = (
    "MCP credential storage is unavailable or untrusted. Repair api-key and "
    ".api-key.recovery under MCP_SECRETS_DIR as owner-only regular files "
    "(mode 0600, correct PUID/PGID, no links), then retry. Preserve malformed "
    "recovery content; do not guess, rewrite, or delete it."
)


def mcp_api_key_storage_error_detail(operation: str) -> dict[str, object]:
    """Return the stable public payload for a failed credential write."""
    return {
        "code": "mcp_api_key_storage_unavailable",
        "message": MCP_API_KEY_STORAGE_UNAVAILABLE_MESSAGE,
        "operation": operation,
        "retry_after_storage_repair": True,
    }


def _acquire_settings_flock(lock_fd: int) -> None:
    """Take the exclusive flock, or raise ``SettingsWriteTimeout``."""
    for _attempt in range(_SETTINGS_LOCK_ATTEMPTS):
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            time.sleep(_SETTINGS_LOCK_RETRY_SECONDS)
    raise SettingsWriteTimeout(
        f"Could not acquire {_SETTINGS_LOCK_NAME} within "
        f"{_SETTINGS_LOCK_ATTEMPTS * _SETTINGS_LOCK_RETRY_SECONDS:.1f}s"
    )


@contextmanager
def _durable_settings_write_lock(settings_file: Path | None = None):
    """Serialize settings.json writes across every process on the host.

    NOT re-entrant, despite ``_settings_write_lock`` being an ``RLock``. An
    flock belongs to the open file description, and this opens a FRESH
    descriptor on every entry, so nesting two of these in one thread blocks
    against itself. Worse, the RLock is taken first and held while the flock
    blocks, so one nesting caller would wedge every settings save in the
    process. Do not nest it. A caller that needs to save while already holding
    it should get a ``_save_settings_locked`` split, the way
    ``auth/settings.py`` exposes ``_save_auth_settings_locked``.
    """
    target_file = settings_file or CONFIG_FILE
    lock_fd = None
    try:
        target_file.parent.mkdir(parents=True, exist_ok=True)
        # O_NOFOLLOW: without it a symlink planted at .settings.lock is
        # followed and the fchmod below becomes an arbitrary-chmod primitive
        # for anything the ECM uid can reach. With it the open fails loudly
        # (ELOOP) instead.
        lock_fd = os.open(
            target_file.parent / _SETTINGS_LOCK_NAME,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        # Best effort, and deliberately so. The chmod matters because O_CREAT's
        # mode is narrowed by the caller's umask: under ``umask 0200`` the lock
        # file would be created 0400 and every later acquisition would fail
        # with EACCES — a permanent wedge (``auth/settings.py``'s
        # .auth-settings.lock still has it). But when the lock file belongs to
        # another uid on a shared /config mount, fchmod returns EPERM, and
        # letting that propagate would fail every settings save permanently for
        # the opposite reason. Log and continue: the flock still works.
        try:
            os.fchmod(lock_fd, 0o600)
        except PermissionError:
            logger.warning(
                "[CONFIG] Could not tighten %s to 0600 (not owned by this user); "
                "continuing with the existing mode",
                _SETTINGS_LOCK_NAME,
            )
        _acquire_settings_flock(lock_fd)
        yield
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                logger.error("[CONFIG] Failed to release settings lock")
            finally:
                try:
                    os.close(lock_fd)
                except OSError:
                    logger.error("[CONFIG] Failed to close settings lock")


def _fsync_parent_directory(settings_file: Path | None = None) -> None:
    """Make the rename that just committed the save crash-durable.

    ``os.replace`` is atomic but not durable: without this the rename can be
    lost on a crash even though the file contents were fsynced, resurrecting
    the previous credentials.

    Deliberately best effort. This runs AFTER the commit point — the new
    settings are already the ones any reader (including the MCP sidecar) will
    see. Letting an ``OSError`` out of here would show the operator a 500 for a
    save that in fact landed, and would skip the cache assignment that keeps
    ECM's in-memory view consistent with the file, manufacturing the exact
    divergence this bead exists to close. Directory fsync is rejected outright
    on some filesystems (``EINVAL``); SQLite and Git both catch and log rather
    than fail the operation on it.
    """
    target_file = settings_file or CONFIG_FILE
    directory_fd = None
    try:
        directory_fd = os.open(target_file.parent, os.O_RDONLY | os.O_DIRECTORY)
        os.fsync(directory_fd)
    except OSError as error:
        logger.warning(
            "[CONFIG] Could not fsync %s after saving settings (%s); the save "
            "committed but the rename may not survive a host crash",
            target_file.parent,
            redact_exception_text(error),
        )
    finally:
        if directory_fd is not None:
            try:
                os.close(directory_fd)
            except OSError:
                logger.error("[CONFIG] Failed to close settings directory handle")


def sweep_orphaned_settings_temporaries() -> int:
    """Delete ``.settings.json.*.tmp`` files a killed writer left behind.

    ``save_settings`` unlinks its temporary in a ``finally``, but SIGKILL, an
    OOM kill or power loss between ``os.open`` and that ``finally`` leaves a
    complete, readable credential snapshot at 0600 with nothing to remove it.
    After a rotation that replaced a compromised key, the orphan preserves the
    compromised key on disk indefinitely.

    Runs under the write lock, which is what makes it safe: no other ECM writer
    can be mid-save while it is held, so every temporary visible here is an
    orphan rather than a file in use. Returns the number removed. Best effort
    throughout — a sweep failure must never keep ECM from starting.
    """
    removed = 0
    try:
        with _settings_write_lock, _durable_settings_write_lock():
            for orphan in CONFIG_FILE.parent.glob(f".{CONFIG_FILE.name}.*.tmp"):
                try:
                    orphan.unlink()
                except FileNotFoundError:
                    continue
                except OSError:
                    logger.warning("[CONFIG] Could not remove orphaned %s", orphan.name)
                    continue
                removed += 1
                logger.warning(
                    "[CONFIG] Removed orphaned settings temporary %s left by an "
                    "interrupted save; it held a full credential snapshot",
                    orphan.name,
                )
    except Exception as exc:
        logger.error(
            "[CONFIG] Orphaned settings temporary sweep failed: %s", redact_exception(exc)
        )
    return removed


ALLOWED_URL_SCHEMES = {"http", "https"}

# GH #473 OOM cluster — named, settings-overridable safety-valve defaults.
#
# MAX_AUTO_CREATION_LOG_ENTRIES (bd-sjdsq): hard cap on the number of
# per-stream execution_log entries RETAINED in memory (and therefore
# serialized to the auto_creation_executions.execution_log TEXT column) for a
# single non-dry-run pipeline run. The dominant accumulator on a runaway run is
# this log — it holds the full per-stream rule/condition trace — so bounding it
# incrementally during the run is what keeps peak RSS flat regardless of how
# many streams match. Dry-run is exempt (it mutates nothing and the operator
# wants the full trace for debugging). Default 500.
#
# MAX_AUTO_CREATED_CHANNELS_PER_RUN (bd-h2xnl, shared with bd-exo4j as the
# run-size lever): hard cap on the number of channels a single run will
# CREATE. When a run reaches it the engine soft-aborts — it stops creating
# further channels, leaves the already-created channels consistent, marks the
# execution status='capped', and alerts. This is the systemic safety valve for
# the PPV/event expansion blast radius (186 -> 2400+); it is NOT the root-cause
# fix. Default 500.
DEFAULT_MAX_AUTO_CREATION_LOG_ENTRIES = 500
DEFAULT_MAX_AUTO_CREATED_CHANNELS_PER_RUN = 500

# bd-p8fx9 (W4): batch-size caps for the destructive MCP bulk tools. Surfaced on
# GET /api/settings so the MCP guardrails (mcp-server/tools/_guardrails.py) can
# read them; conservative defaults mirror the mcp-server module defaults. SOFT
# cap forces the confirm-token; HARD cap refuses outright. Raisable here for a
# deliberate large migration.
DEFAULT_MCP_BULK_DELETE_SOFT_CAP = 25
DEFAULT_MCP_BULK_DELETE_HARD_CAP = 500
DEFAULT_MCP_CLEAR_AUTO_CREATED_GROUP_SOFT_CAP = 10
DEFAULT_MCP_BULK_MERGE_SOFT_CAP = 20
DEFAULT_MCP_BULK_MERGE_HARD_CAP = 200
BACKEND_LOG_FILE_MIN_BYTES = 1 * 1024 * 1024
BACKEND_LOG_FILE_MAX_BYTES = 100 * 1024 * 1024
DEFAULT_BACKEND_LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
BACKEND_LOG_FILE_MIN_BACKUPS = 1
BACKEND_LOG_FILE_MAX_BACKUPS = 9
DEFAULT_BACKEND_LOG_FILE_BACKUP_COUNT = 4
# Database Cleanup age windows held in the global settings (bead zbnw7). The
# floor is one day: 0 or a negative would put the cutoff at or after now and
# empty the table. The ceiling (about ten years) matches the other long
# retention inputs. routers/settings.py rejects a value outside these bounds;
# a value read from settings.json is clamped instead, so one bad hand edit
# cannot make the whole settings file invalid.
CLEANUP_RETENTION_MIN_DAYS = 1
CLEANUP_RETENTION_MAX_DAYS = 3650
DEFAULT_M3U_SNAPSHOT_DAYS = 30
DEFAULT_M3U_CHANGE_LOG_DAYS = 90
DEFAULT_UNIQUE_CLIENT_CONNECTION_DAYS = 90

# CANONICAL: the :class:`DispatcharrSettings` fields holding the legacy shared
# Discord webhook and Telegram bot (bead …-9ej7f). Outbound notification
# credentials — a Discord webhook URL is a bearer capability to post into a
# server, and a Telegram bot token plus chat id is a bearer capability to post
# into a chat.
#
# GH #1026 moved Discord / Telegram into Alert Methods rows, so GET
# /api/settings no longer returns these at all (9ej7f's read redaction of them
# went with them). The fields stay on the model only as restore inputs for
# ``notification_migration``, and this partition stays because old settings
# files and old backups still carry the values: ``routers.backup`` must keep
# redacting them out of every artifact (bead …-9kwzp.9: GET
# /api/backup/create, /export and /saved/{filename} ADMIT the MCP service
# principal), and the persistent-log credential harvester must keep
# recognising them.
#
# The partition is defined in ``credential_sentinel``, the leaf shared by
# backup redaction and the persistent-log credential harvester. ``config``
# re-exports it because these names partition this module's model.


def normalize_public_base_url(raw_url: str) -> tuple[str, str | None]:
    """Validate + normalize ECM's canonical public base URL (bead ...-qsqfv).

    This is the ONE place the shape of ``public_base_url`` is decided, so the
    save path (``routers.settings``, which turns an error into a 400) and the
    read path (:func:`get_public_base_url`, which treats an error as "unset")
    can never disagree about what a usable value looks like.

    A valid value is an ORIGIN and nothing else: ``scheme://host[:port]``.

    * Scheme is required and must be http or https. Requiring it is what makes
      the value unambiguous; a bare ``ecm.example.com`` would parse as a path.
    * A trailing slash is accepted and stripped, because every caller appends
      its own leading-slash path (``{base}/reset-password?...``) and a stored
      slash would emit a double slash into a link an operator has to trust.
    * A path is REJECTED rather than stripped. ECM's frontend is built with
      Vite's default ``base`` of ``/`` and its router serves ``/reset-password``
      from the origin root, so a sub-path origin cannot produce a working link;
      silently stripping it would hide the operator's mistake instead of
      reporting it.
    * Query string, fragment and userinfo (``user:pass@``) are rejected: none
      of them can be meaningful in an origin, and userinfo in particular is a
      classic way to make a link's real destination hard to read.
    * Whitespace anywhere is rejected, which also keeps stray newlines out of a
      value that gets interpolated into outbound email bodies.

    Host is lower-cased (host names are case-insensitive) and an IPv6 literal
    keeps its brackets. Returns ``(normalized, error)``; ``("", None)`` means
    the operator has not configured a value, which is a legitimate state and
    NOT an error.
    """
    if not raw_url:
        return "", None
    candidate = raw_url.strip()
    if not candidate:
        return "", None
    if any(char.isspace() for char in candidate):
        return "", "must not contain whitespace"

    try:
        parsed = urlparse(candidate)
    except ValueError as exc:
        return "", f"could not be parsed as a URL ({exc})"

    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_URL_SCHEMES:
        return "", "must start with http:// or https://"

    try:
        # Both raise ValueError on a malformed netloc (bad IPv6 literal, a
        # non-numeric port), so they are read before anything else touches it.
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        return "", f"has an invalid host or port ({exc})"

    if parsed.username or parsed.password:
        return "", "must not contain credentials (user:password@host)"
    if parsed.query:
        return "", "must not contain a query string"
    if parsed.fragment:
        return "", "must not contain a fragment"
    if parsed.path not in ("", "/"):
        return "", (
            "must not contain a path (ECM is served from the root of its "
            "origin, so only scheme://host[:port] can produce a working link)"
        )
    if not hostname:
        return "", "must include a host"

    host = hostname.lower()
    if ":" in host:
        # ``parsed.hostname`` unwraps an IPv6 literal; put the brackets back.
        host = f"[{host}]"
    if port is not None:
        host = f"{host}:{port}"
    return f"{scheme}://{host}", None


def url_scheme_refusal(url: object) -> str | None:
    """Why ``url`` fails the http/https scheme rule, or ``None`` when it passes.

    The one predicate behind :func:`validate_url_scheme` (Save) and the EPG
    source restores (bead nnvl1), so a restore refuses exactly what Save
    refuses. A value that is not text is refused rather than coerced. The
    reason never contains the URL.
    """
    if not isinstance(url, str):
        return "it is not text"
    try:
        scheme = urlparse(url).scheme
    except ValueError:
        return "it is not a valid URL"
    if scheme.lower() not in ALLOWED_URL_SCHEMES:
        return "only http and https URLs are allowed"
    return None


def validate_url_scheme(url: str, field_name: str = "URL") -> None:
    """Validate that a URL uses an allowed scheme (http/https only).

    Raises HTTPException 400 if the scheme is not allowed.
    """
    from fastapi import HTTPException
    if url_scheme_refusal(url) is not None:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name}: only http and https URLs are allowed",
        )


_STREAM_SORT_NUMERIC_CRITERIA = frozenset(
    {"resolution", "bitrate", "framerate", "m3u_priority", "audio_channels"}
)
_STREAM_SORT_BOOLEAN_CRITERIA = frozenset(
    {"custom_streams", "catchup", "failed", "black_screen", "low_fps", "low_bitrate", "unstable", "stalled"}
)
_STREAM_SORT_ORDERED_OPERATORS = frozenset({"eq", "ne", "gt", "gte", "lt", "lte"})
StreamSortStrategy = Literal["priority", "points"]
# How Smart Sort orders streams that tie on every chosen criterion (bead
# ghevq, GH #1065). Values mirror smart_sort_evaluator.TIE_ORDERS.
StreamSortTieOrder = Literal["current_order", "stream_id"]


class StreamSortPointRule(BaseModel):
    """One persisted points-mode rule at the strict settings boundary."""

    model_config = ConfigDict(extra="forbid")

    criterion: str
    operator: str
    value: object
    points: int

    @model_validator(mode="before")
    @classmethod
    def validate_public_contract(cls, data):
        if not isinstance(data, dict):
            return data

        criterion = data.get("criterion")
        operator = data.get("operator")
        value = data.get("value")
        points = data.get("points")

        valid_criteria = (
            _STREAM_SORT_NUMERIC_CRITERIA
            | _STREAM_SORT_BOOLEAN_CRITERIA
            | {"video_codec"}
        )
        if criterion not in valid_criteria:
            raise ValueError(
                "criterion must be one of: " + ", ".join(sorted(valid_criteria))
            )

        allowed_operators = (
            {"eq"}
            if criterion in _STREAM_SORT_BOOLEAN_CRITERIA
            else _STREAM_SORT_ORDERED_OPERATORS
        )
        if operator not in allowed_operators:
            raise ValueError(
                f"operator for {criterion!r} must be one of: "
                + ", ".join(sorted(allowed_operators))
            )

        if criterion in _STREAM_SORT_NUMERIC_CRITERIA:
            if type(value) not in {int, float} or (
                isinstance(value, float) and not math.isfinite(value)
            ):
                raise ValueError(f"value for {criterion!r} must be a finite JSON number")
        elif criterion == "video_codec":
            if type(value) is not str or value.lower() not in CODEC_RANK:
                raise ValueError(
                    "value for 'video_codec' must be a recognized codec name or alias"
                )
        elif type(value) is not bool:
            raise ValueError(f"value for {criterion!r} must be a JSON boolean")

        if type(points) is not int:
            raise ValueError("points must be a signed JSON integer")

        return data


class DispatcharrSettings(BaseModel):
    """User-configurable Dispatcharr connection settings."""
    url: str = ""
    # Outbound auth method for service-to-service calls:
    #   "password" — legacy flow: username + password → JWT token (subject to
    #                Dispatcharr 0.23.0+ 3/min IP-shared login throttle).
    #   "api_key"  — X-API-Key header on every request, no token refresh.
    auth_method: str = "password"
    username: str = ""
    password: str = ""
    # Personal API key generated in Dispatcharr (Account → API Keys). Stored
    # plaintext at rest, same as password. ``api_key`` is the legacy alias
    # retained for one release of back-compat (bd-jmi1c, GH #273); new code
    # MUST read ``dispatcharr_api_key`` — it is the canonical field. The
    # ``load_settings()`` migration copies the legacy value into the canonical
    # field on first read, so callers reading ``dispatcharr_api_key`` always
    # see the value regardless of which field is populated on disk.
    dispatcharr_api_key: str = ""
    # Back-compat: legacy 'api_key' field. Remove in v0.19.0 (bd-ewm4h).
    api_key: str = ""
    # Channel naming defaults
    auto_rename_channel_number: bool = False
    include_channel_number_in_name: bool = False
    channel_number_separator: str = "-"  # "-", ":", or "|"
    remove_country_prefix: bool = False
    include_country_in_name: bool = False  # Keep country prefix normalized in channel name
    country_separator: str = "|"  # Separator for country prefix: "-", ":", or "|"
    # Timezone preference: "east", "west", or "both"
    timezone_preference: str = "both"
    # Appearance settings
    show_stream_urls: bool = True  # Show stream URLs in the UI (can hide for screenshots)
    hide_auto_sync_groups: bool = False  # Hide auto-sync channel groups by default
    # bd-dgs64 (GH #591): Dispatcharr channel groups are global entities — a
    # group with the same name on two M3U providers shares one channel_group
    # ID. The M3UGroupsModal frontend guard (commit 030c1ef8) therefore locks
    # a group's Auto-Sync toggle/Start#/Settings to a single "owning" account
    # once any OTHER account has auto_channel_sync enabled for that group ID,
    # to prevent two providers silently double-creating channels for the same
    # group. This flag lets an operator opt OUT of that guard so the same
    # group CAN be auto-synced from multiple providers at once, as Dispatcharr
    # itself allows. Admin-gated (routers/settings.py
    # _ADMIN_ONLY_SETTINGS_FIELDS) because enabling it is an install-wide
    # duplicate-channel risk, not a per-user display preference. Default False
    # preserves today's single-owner lock.
    allow_multi_provider_auto_sync: bool = False
    hide_ungrouped_streams: bool = True  # Hide ungrouped streams in the streams pane
    hide_epg_urls: bool = False  # Hide EPG URLs in EPG Manager tab
    hide_m3u_urls: bool = False  # Hide M3U URLs in M3U Manager tab
    gracenote_conflict_mode: str = "ask"  # Gracenote ID conflict handling: "ask", "skip", or "overwrite"
    theme: str = "dark"  # Theme: "dark", "light", or "high-contrast"
    # Global date-format preference for the UI (bd-8j47e). Applies to all
    # users since settings are instance-wide. "auto" defers to each viewer's
    # browser locale; "mdy"/"dmy"/"iso" pin the date ordering app-wide.
    date_format: str = "auto"  # Date format: "auto", "mdy", "dmy", or "iso"
    # Internal bookkeeping (not a user setting): records that the one-time league
    # strip require_delimiter heal (bd-0emgo.2) has run. Gates the startup heal so
    # it applies once for upgrading operators and NEVER re-flips a value the user
    # later changed (GH #484). A persistent marker is required because the heal
    # cannot be an Alembic data migration — ECM's smart-bootstrap stamps forward
    # past data-only migrations when the schema already matches (bd-5w6jz).
    league_delimiter_heal_applied: bool = False
    # Default channel profiles for new channels (empty list means no defaults)
    default_channel_profile_ids: list[int] = []
    # Linked M3U accounts - groups of account IDs that should sync group settings
    # Each inner list is a group of linked account IDs, e.g. [[1, 2], [3, 4, 5]]
    linked_m3u_accounts: list[list[int]] = []
    # EPG auto-match confidence threshold (0-100)
    # Matches with confidence >= this value are considered "auto-matched"
    # Set to 0 to disable auto-matching (all matches need review)
    # Set to 100 to require perfect confidence for auto-match
    epg_auto_match_threshold: int = 80
    # Custom network prefixes to strip during bulk channel creation
    # These are merged with the built-in list (CHAMP, PPV, NFL, etc.)
    custom_network_prefixes: list[str] = []
    # Custom network suffixes to strip during bulk channel creation
    # These are merged with the built-in list (ENGLISH, LIVE, BACKUP, etc.)
    custom_network_suffixes: list[str] = []
    # Stats polling interval in seconds (how often to check Dispatcharr for channel stats)
    stats_poll_interval: int = 10
    # ADR-013 §D2 (bead 312nk.3): steady-state ``session_telemetry`` write
    # cadence in seconds. Observation freshness (byte-delta bandwidth,
    # ChannelBandwidth/BandwidthDaily, in-memory active-channel/client tracking)
    # is decoupled from this — it updates on EVERY observation (~2s under the WS
    # driver). The heavy write path (provider resolution, system-events ingest,
    # media-server attribution, session_telemetry insert) only runs once per
    # this interval. Edge-triggered writes on session start/stop (a channel
    # becomes newly active, or a client appears/leaves) still fire IMMEDIATELY
    # even mid-interval, so session boundaries are captured at WS latency.
    # PO-LOCKED DEFAULT 10s — preserves today's session_telemetry row cadence
    # (matches the default stats_poll_interval). No migration (settings.json).
    telemetry_write_interval: int = 10
    # ADR-013: WebSocket channel_stats subscriber (bead 312nk.2). Master enable
    # for the WS driver that feeds Dispatcharr's channel_stats broadcast into
    # the bandwidth tracker as a drop-in for the /proxy/ts/status poll. Default
    # OFF — the poll remains the permanent fallback. The settings-restart path
    # (_restart_background_services) reconstructs the tracker, so toggling this
    # re-reads it on the next start.
    use_ws_channel_stats: bool = False
    # ADR-013 §D5 / policy decision #3. When the WS is healthy: if True, the poll
    # skips its get_channel_stats() fetch entirely (WS is the sole driver); if
    # False (the soak default), the poll STILL fetches but cross-validates
    # against the last WS snapshot instead of double-processing telemetry. Flip
    # to True once the feature defaults ON.
    ws_suppress_poll_when_healthy: bool = False
    # ADR-013 §D3 (bead 312nk.4): coarse safety TTL (seconds) for the
    # process-lived stream_id -> (m3u_account_id, provider_name) cache. The
    # cache is event-invalidated by the WS stream_rehash / channels_created
    # broadcasts while the WS is healthy; this TTL bounds staleness if an
    # invalidation event is missed during a WS gap, and is the ONLY invalidation
    # on the poll-fallback path (degraded mode). Default 300s matches the
    # bd-1qmn0 M3U-accounts snapshot cache. Operator-driven via settings.json
    # (not surfaced in the UI). No migration.
    stream_provider_cache_ttl: int = 300
    # ADR-013 §D4 (bead 312nk.4): TTL (seconds) for the user_id -> username
    # cache that replaces the per-write get_users() fetch. Dispatcharr usernames
    # change rarely, so minutes of staleness on a display name is harmless.
    # Default 300s. Operator-driven via settings.json (not surfaced in the UI).
    # No migration.
    user_username_cache_ttl: int = 300
    # User timezone for stats display (IANA timezone name, e.g. "America/Los_Angeles")
    # Empty string means use UTC
    user_timezone: str = ""
    # Backend log level: DEBUG, INFO, WARNING, ERROR, CRITICAL
    backend_log_level: str = "INFO"
    # Restart-scoped persistent JSON rotation policy. The 10 MiB active file
    # plus four backups nominally retains 50 MiB across process/container restarts.
    backend_log_file_max_bytes: int = DEFAULT_BACKEND_LOG_FILE_MAX_BYTES
    backend_log_file_backup_count: int = DEFAULT_BACKEND_LOG_FILE_BACKUP_COUNT
    # Frontend log level: DEBUG, INFO, WARN, ERROR
    frontend_log_level: str = "INFO"
    # VLC open behavior: "protocol_only", "m3u_fallback", or "m3u_only"
    # protocol_only: Try vlc:// protocol, show helper modal if it fails
    # m3u_fallback: Try vlc:// protocol, download M3U if it fails (current default)
    # m3u_only: Always download M3U file without trying protocol
    vlc_open_behavior: str = "m3u_fallback"
    # Stream probe settings - uses ffprobe to gather stream metadata
    # Note: Scheduled probing is now controlled by the Task Engine (StreamProbeTask)
    stream_probe_timeout: int = 30  # Timeout in seconds for each probe
    # Opt in to resdet's source-resolution estimate; ffprobe remains the metadata source.
    use_resdet_for_resolution: bool = False
    stream_probe_schedule_time: str = "03:00"  # Time of day to run probes (HH:MM, 24h format, user's local time)
    bitrate_sample_duration: int = 10  # Duration in seconds to sample stream for bitrate measurement (10, 20, or 30)
    # Parallel probing - probe streams from different M3U accounts simultaneously
    parallel_probing_enabled: bool = True
    # Max simultaneous probes when parallel probing is enabled (1-16)
    max_concurrent_probes: int = 8
    probe_capacity_wait_timeout: int = Field(default=300, ge=0, le=3600)
    # How to distribute probes across M3U profiles: fill_first, round_robin, least_loaded
    profile_distribution_strategy: str = "fill_first"
    # Skip streams that were successfully probed within the last N hours (0 = always probe)
    skip_recently_probed_hours: int = 0
    # Refresh all M3U accounts before starting probe
    refresh_m3us_before_probe: bool = True
    # Automatically reorder streams in channels after probe completes
    auto_reorder_after_probe: bool = False
    # Reflect probe stats back to Dispatcharr via PATCH /api/channels/streams/{id}/
    # so Dispatcharr's UI shows resolution/codec/fps without requiring playback.
    # Uses GET-then-merge-then-PATCH to avoid clobbering keys Dispatcharr wrote itself.
    push_stream_stats_to_dispatcharr: bool = False
    # Probe retry settings for transient ffprobe failures
    probe_retry_count: int = 1  # Number of retries when ffprobe fails but HTTP returns 200 (0 = no retry)
    probe_retry_delay: int = 2  # Seconds to wait between retries
    # Maximum pages to fetch when retrieving streams from Dispatcharr (page_size=500)
    # 200 pages = 100,000 streams max. Increase if you have more than 100K streams.
    stream_fetch_page_limit: int = 200
    # Stream sort priority order for "Smart Sort" feature
    # Order determines priority: first element is primary sort key, subsequent elements are tie-breakers
    # Valid values: "resolution", "bitrate", "framerate", "video_codec", "m3u_priority", "audio_channels", "custom_streams", "catchup"
    stream_sort_priority: list[str] = ["resolution", "bitrate", "framerate", "video_codec", "m3u_priority", "audio_channels", "custom_streams", "catchup"]
    stream_sort_strategy: StreamSortStrategy = "priority"
    stream_sort_point_rules: list[StreamSortPointRule] = []
    # How streams that tie on every chosen criterion are ordered, in every
    # Smart Sort caller (bead ghevq, GH #1065): "current_order" keeps the
    # channel's current order (default; a manual reorder survives a re-sort),
    # "stream_id" orders them by ascending stream ID (the rule before build
    # 0.18.2-0147). Settings files without the key resolve to the default.
    stream_sort_tie_order: StreamSortTieOrder = "current_order"
    # Which sort criteria are enabled (users can disable criteria they don't want to use)
    # Only enabled criteria appear in sort dropdown and are used by Smart Sort
    stream_sort_enabled: dict[str, bool] = {"resolution": True, "bitrate": True, "framerate": True, "video_codec": False, "m3u_priority": False, "audio_channels": False, "custom_streams": False, "catchup": False}
    # M3U account priorities for sorting - maps M3U account ID (as string) to priority value
    # Higher priority value = preferred (sorted first). Accounts not in this map get priority 0.
    # Example: {"1": 100, "2": 50} means M3U account 1 is preferred over account 2
    # Special key "custom": a vestigial defensive fallback applied by the m3u_priority
    # criterion to streams that carry NO M3U account (m3u_account_id is None). Operator-added
    # custom streams belong to the real Dispatcharr "custom" M3U account and are now ranked
    # by the dedicated "custom_streams" Smart Sort criterion (bead ap1ud / GH #244), not by
    # this key. Example: {"1": 100, "custom": 200} only affects account-less streams.
    m3u_account_priorities: dict[str, int] = {}
    # Deprioritize failed streams - when enabled, failed/timeout/pending streams sort to bottom
    # Black screen detection - run ffmpeg blackdetect after successful probe
    black_screen_detection_enabled: bool = False
    black_screen_sample_duration: int = 5  # Seconds to sample for black screen detection (3-30)
    low_fps_threshold: int = 20  # FPS below this value is considered "low FPS" (5, 10, 15, or 20)
    low_bitrate_threshold: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    deprioritize_low_bitrate: bool = False
    # In-place reconnects per played hour at or above which Playback Probe marks a stream unstable.
    playback_reconnect_threshold: float = Field(default=4.0, gt=0, allow_inf_nan=False)
    # Consecutive failed playback starts that mark a stream unstable regardless of exposure.
    playback_start_failure_threshold: int = Field(default=2, ge=1)
    deprioritize_unstable: bool = False
    deprioritize_failed_streams: bool = True
    # Per-category deprioritization overrides.  When False the category's
    # streams are sorted by their actual quality stats instead of being
    # pushed to the bottom.  Only relevant when deprioritize_failed_streams
    # is True (if the master toggle is False, nothing is deprioritized).
    deprioritize_black_screen: bool = True
    deprioritize_low_fps: bool = True
    # GH-1056: streams whose probe bitrate sample stalled (a burst, then
    # silence a player would have frozen on). Off by default. Since bead
    # q8gcm the rule needs 3 s of silence, so slow delivery and a blocked
    # event loop no longer trip it, but a dropout on ECM's own link still
    # looks like provider silence, and "stalled" sits last in the default
    # order, below failed streams.
    deprioritize_stalled: bool = False
    # Order of deprioritized stream categories (first = sorted higher among deprioritized)
    # Valid values: "failed", "black_screen", "low_fps", "low_bitrate", "unstable", "stalled"
    failed_stream_sort_order: list[str] = list(DEFAULT_FAILED_STREAM_SORT_ORDER)

    @field_validator("failed_stream_sort_order")
    @classmethod
    def append_health_categories(cls, value: list[str]) -> list[str]:
        return append_health_categories(value)

    # Strike rule - flag streams with consecutive probe failures (0 = disabled)
    strike_threshold: int = 3
    # Normalization settings - user-configurable tags for stream name normalization
    # disabled_builtin_tags: Tags to exclude from normalization (format: "group:value", e.g., "country:US")
    disabled_builtin_tags: list[str] = []
    # custom_normalization_tags: User-added custom tags
    # Each dict has "value" (str) and "mode" (prefix/suffix/both)
    custom_normalization_tags: list[dict] = []
    # normalize_on_channel_create: Default state for normalization toggle when creating channels
    # When true, the "Apply normalization" checkbox will be checked by default
    normalize_on_channel_create: bool = False
    # public_base_url: the canonical origin (scheme://host[:port]) operators
    # reach ECM at, used VERBATIM to build links ECM sends OUT of the process,
    # today the password-reset link in the forgot-password email.
    #
    # Bead ...-qsqfv (P1): that link used to be built from X-Forwarded-Host /
    # X-Forwarded-Proto, falling back to the request's own Host header. All
    # three are supplied by whoever sent the request, so an unauthenticated
    # caller who knew a victim's email address could make ECM mail that victim
    # a genuine reset email, from ECM's own SMTP, whose link pointed at the
    # attacker's host and carried a live reset token.
    #
    # Empty (the default) preserves the old header-derived behaviour so no
    # existing install's reset email stops working on upgrade; that install
    # stays exposed, which is why get_public_base_url() warns when it is unset.
    # Shape is decided in exactly one place, normalize_public_base_url().
    public_base_url: str = ""
    # Shared SMTP settings for email features (M3U Digest, etc.)
    # These provide a centralized email configuration that can be used by various features
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from_email: str = ""
    smtp_from_name: str = "ECM Alerts"
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    # DEPRECATED (GH #1026): the pre-#1026 shared Discord webhook and Telegram
    # bot. Discord / Telegram destinations are Alert Methods rows now. These
    # stay only as restore inputs: notification_migration moves any value
    # found here (at startup or after a restore) into a row and clears it.
    discord_webhook_url: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # Stream preview mode: how to handle audio codecs in browser preview
    # "passthrough" - Direct playback, may fail on AC-3/E-AC-3/DTS codecs
    # "transcode" - FFmpeg transcodes unsupported audio to AAC (CPU intensive)
    # "video_only" - Strip audio for quick preview (fast, no audio)
    stream_preview_mode: str = "passthrough"
    stream_user_agent: StreamUserAgent = "dispatcharr"
    # Auto-creation pipeline exclusion settings
    auto_creation_excluded_terms: list[str] = []  # Terms that exclude streams by name (case-insensitive substring)
    auto_creation_excluded_groups: list[str] = []  # M3U group names to exclude (case-insensitive exact match)
    auto_creation_exclude_auto_sync_groups: bool = False  # Exclude streams in Dispatcharr auto-sync groups
    # Event Sync operator team-alias dictionary (bead ti939.4.2). Each entry
    # is {"terms": [str, ...], "note": str|None} — one group of KNOWN-
    # equivalent team spellings ("Man Utd" == "Manchester United" == "MUFC")
    # consulted by the event matcher's team-token layer
    # (services/event_sync_matcher.py). Written ONLY through the dedicated
    # PUT /api/event-sync/team-aliases endpoint (routers/event_sync_aliases.py
    # — validated + journaled there), never by the general settings form.
    # Ships EMPTY by design: aliases are corpus-gated (docs/event_sync.md).
    event_sync_team_aliases: list[dict] = []
    # Channel groups the Channels pane's "channels without streams" warning
    # skips (bead r8wd3). Each is {"id": int, "name": str}; an entry applies
    # only while Dispatcharr's group with that id still has that name, and is
    # re-bound by name or dropped otherwise (stream_warning_exclusions.py).
    # Written ONLY through PUT /api/channel-groups/stream-warning-exclusions;
    # the settings form never sends it and the save carries it over.
    stream_warning_excluded_groups: list[dict] = []
    # Entries ECM dropped because they no longer resolve, each with a
    # "reason", shown until an admin dismisses them.
    stream_warning_exclusions_dropped: list[dict] = []
    # Auto-hide channels whose streams all fail probes (bead vw2e3, GH #1269;
    # channel_health_visibility.py). OFF by default: off, a probe run changes
    # nothing it did not change before. Written ONLY through PATCH
    # /api/channel-health-visibility/settings; the settings form never sends
    # them and the save carries them over. ``auto_hide_broken_flags`` names the
    # probe flags that count a stream that answered as broken (a failed or
    # timed-out probe always does); ``auto_hide_outage_guard_percent`` is the
    # largest share of the channels a run checked that it may hide at once.
    auto_hide_broken_channels_enabled: bool = False
    auto_hide_broken_flags: list[str] = ["black_screen", "low_fps"]
    auto_hide_outage_guard_percent: int = 25
    # Auto-creation pre-run snapshot retention (ADR-010 §D7 / uc51o.3). Two
    # bounds, whichever fires first, pruned by CleanupTask BEFORE the VACUUM
    # step. Without these, a per-run ~570-channel snapshot captured on every
    # execute (incl. hourly run_on_refresh) is an unbounded SQLite-growth bomb.
    # Naming + 30-day default match the auto_creation_blob_days retention
    # cadence already in tasks/cleanup.py; the count cap is modeled on the
    # M3USnapshot newest-N precedent (ADR-010 §D7).
    auto_creation_snapshot_days: int = 30  # Age window — prune snapshots older than this many days (by snapshot_time).
    auto_creation_snapshot_max: int = 50  # Count cap — keep at most this many newest snapshots; older ones pruned regardless of age.
    # GH #473 OOM cluster safety valves (settings-overridable; module defaults
    # in DEFAULT_MAX_* above). See those constants for the full rationale.
    # bd-sjdsq: max per-stream execution_log entries retained in memory per
    # non-dry-run run. Dry-run keeps the full trace. <= 0 disables the cap.
    max_auto_creation_log_entries: int = DEFAULT_MAX_AUTO_CREATION_LOG_ENTRIES
    # bd-h2xnl / bd-exo4j: max channels a single run will create before
    # soft-aborting (status='capped'). <= 0 disables the cap.
    max_auto_created_channels_per_run: int = DEFAULT_MAX_AUTO_CREATED_CHANNELS_PER_RUN
    # bd-p8fx9 (W4): MCP destructive-bulk batch-size caps (read by the MCP
    # guardrails over GET /api/settings). SOFT forces the confirm-token; HARD
    # refuses outright. Raise deliberately for a large planned migration.
    mcp_bulk_delete_soft_cap: int = DEFAULT_MCP_BULK_DELETE_SOFT_CAP
    mcp_bulk_delete_hard_cap: int = DEFAULT_MCP_BULK_DELETE_HARD_CAP
    mcp_clear_auto_created_group_soft_cap: int = DEFAULT_MCP_CLEAR_AUTO_CREATED_GROUP_SOFT_CAP
    mcp_bulk_merge_soft_cap: int = DEFAULT_MCP_BULK_MERGE_SOFT_CAP
    mcp_bulk_merge_hard_cap: int = DEFAULT_MCP_BULK_MERGE_HARD_CAP
    # bd-exo4j circuit breaker (THE breaker, persisted across restarts): when
    # the startup crash-sentinel abandons a run left 'running' by an OOM
    # SIGKILL, it sets this flag True. While True, run_auto_creation_after_refresh
    # SKIPS the auto-fire chain (manual "Run Now" is NOT gated). NEVER
    # auto-reset — the operator must deliberately clear it via
    # POST /api/auto-creation/reset-circuit-breaker. Internal bookkeeping, not a
    # user-facing preference.
    auto_creation_run_on_refresh_disabled: bool = False
    # ADR-011 (bd-ka7j9): refresh watermark decoupling M3U refresh from
    # auto-creation. M3U refresh no longer hard-chains auto-creation as a
    # side-effect; instead it advances ``last_m3u_refresh_completed_at`` on
    # EVERY successful refresh (Q1: NOT change-gated — preserves today's
    # "runs after every refresh" behavior). The interval-scheduled
    # ChannelPipelineTask auto-fires only when the refresh watermark is newer than
    # ``last_auto_creation_consumed_refresh_at`` (which it advances to the
    # consumed value when it runs). Both are ISO-8601 UTC strings (matching the
    # other timestamp fields); empty string == "never" (sorts before any real
    # timestamp, so a fresh install with at least one refresh fires once).
    last_m3u_refresh_completed_at: str = ""
    last_auto_creation_consumed_refresh_at: str = ""
    # M3U change-tracking retention (bd-wehek / bd-f9gd8 DBA spike). Both tables
    # grow with every Dispatcharr upstream change (every 5-min poll if upstream
    # churns). An m3u_snapshots row holds the account's whole groups_data JSON,
    # so its size scales with the provider's group and stream count: the
    # original estimate here was 1-10 kB, but GH #1254 measured ~650 KB per row
    # on a large provider (743 rows in 14 days = 469 MiB, so ~3 GB at 90 days).
    # m3u_change_logs stores ~500 B per detected change. Prune both by age,
    # BEFORE the VACUUM step, mirroring the established age-window pattern.
    # Snapshots default to 30 days because of their size (bead zbnw7); the
    # change log keeps the 90-day journal hot-retention window (bd-dmu8w).
    # All three windows are editable in the Database Cleanup task's Retention
    # Settings and bounded by CLEANUP_RETENTION_MIN_DAYS..MAX_DAYS.
    m3u_snapshot_days: int = DEFAULT_M3U_SNAPSHOT_DAYS  # Delete m3u_snapshots rows older than this many days (by snapshot_time).
    m3u_change_log_days: int = DEFAULT_M3U_CHANGE_LOG_DAYS  # Delete m3u_change_logs rows older than this many days (by change_time).
    # unique_client_connections retention (bd-1wi3y / bd-f9gd8 DBA spike). High
    # write rate (one row per (channel, IP) connection start) + 6 indexes makes
    # this table grow quickly.  Currently no retention beyond manual stats reset.
    # Prune by age, BEFORE the VACUUM step, mirroring the established
    # age-window pattern.  90-day default mirrors the M3U change-log window above.
    unique_client_connection_days: int = DEFAULT_UNIQUE_CLIENT_CONNECTION_DAYS  # Delete unique_client_connections rows older than this many days (by connected_at).
    # DBAS outbound SSRF mode (bead 0i2vt.5, threat model §9.4 item 7 / ADR-012
    # D4). The SINGLE wizard knob governing the outbound-destination policy for
    # cloud upload (S3/WebDAV/OneDrive/Dropbox/GDrive). "lan_friendly" (DEFAULT)
    # allows RFC1918 private, RFC 6598 shared, and 127/8 loopback destinations
    # (operators backing up to a LAN/VPN peer); "public_only" blocks those. The
    # ALWAYS-ON denylist (metadata/link-local/IPv6-special/non-http(s)) is enforced
    # unconditionally in code (security/ssrf.py) regardless of this value — this
    # key can ONLY move the RFC1918/RFC6598/loopback band, never the always-on denylist
    # (threat model B6). The first-run wizard that records this choice is a
    # separate frontend bead; this field is the persistence seam.
    ssrf_outbound_mode: str = "lan_friendly"
    # MCP server API key for Claude integration (empty = not configured)
    mcp_api_key: str = ""
    # Frontend error telemetry toggle (ADR-006 §10, bd-i6a1m).
    # Default ON — Phase 1 data never leaves the container. When False,
    # the backend /api/client-errors endpoint returns 204 without logging
    # or incrementing counters, and the frontend reporter short-circuits
    # before building the payload.
    telemetry_client_errors_enabled: bool = True
    # Stream dedup settings (ADR-008 §D2, bd-0b6xj / BD-B).
    # dedup_threshold: operator-configurable confidence threshold (0.0–1.0).
    # Default 0.80; clamped to CONFIDENCE_FLOOR (0.60) at the Pydantic validator
    # (layer 2 of three-layer enforcement per ADR-008 §D2 — the matcher service
    # BD-A clamps at the same floor as the load-bearing enforcement; this validator
    # is the settings-persistence boundary guard).
    # Settings UI (BD-K) constrains the input control to the same range; this
    # validator is the source of truth so API-direct or settings.json-edited
    # bypasses also land at the floor.
    dedup_threshold: float = 0.80
    # dedup_m3u_toast_suppressed: when True, the "N pending merges queued" toast
    # after M3U refresh is not shown to the operator.
    # Default False — the toast is shown by default.
    dedup_m3u_toast_suppressed: bool = False
    # Emby integration settings (bd-8wc6q, epic bd-2cenq). When ``emby_enabled``
    # is True and ``emby_base_url`` + ``emby_api_key`` are configured, the
    # Stats v2 / BandwidthTracker pipeline cross-references active streams
    # against the operator's Emby /Sessions feed to attribute real Emby
    # usernames instead of collapsing every Emby-mediated pull to the proxy
    # IP. ``emby_api_key`` is stored PLAINTEXT at rest — same approach as
    # ``dispatcharr_api_key`` (no encryption-at-rest in this release).
    emby_enabled: bool = False
    # Base URL of the operator's Emby server, e.g. ``http://emby.local:8096``
    # or ``http://proxy/emby`` for reverse-proxy setups. No validation —
    # operator's responsibility to enter a reachable URL; the bd-8wc6q
    # Settings UI 'Test Connection' button surfaces unreachable URLs.
    emby_base_url: str = ""
    # Emby API key (X-Emby-Token header value). Plaintext at rest, same
    # approach as ``dispatcharr_api_key``.
    emby_api_key: str = ""
    # Jellyfin integration settings (bd-r5f0c.3, epic bd-r5f0c). When
    # ``jellyfin_enabled`` is True and ``jellyfin_base_url`` +
    # ``jellyfin_api_key`` are configured, the Stats v2 / BandwidthTracker
    # pipeline cross-references active streams against the operator's Jellyfin
    # /Sessions feed to attribute real Jellyfin usernames. W4 wires the
    # Settings UI 'Test Connection' button and the stats endpoint.
    # ``jellyfin_api_key`` is stored PLAINTEXT at rest — same approach as
    # ``emby_api_key`` (no encryption-at-rest in this release).
    # Auth uses ``Authorization: MediaBrowser Token="<key>"`` (Jellyfin's
    # header format — differs from Emby's X-Emby-Token).
    jellyfin_enabled: bool = False
    # Base URL of the operator's Jellyfin server, e.g.
    # ``http://jellyfin.local:8096``. No validation — operator's
    # responsibility to enter a reachable URL; W4's Settings UI 'Test
    # Connection' button surfaces unreachable URLs.
    jellyfin_base_url: str = ""
    # Jellyfin API key. Server-issued via Dashboard > API Keys. Plaintext
    # at rest, same approach as ``emby_api_key``.
    jellyfin_api_key: str = ""
    # Plex integration settings (bd-r5f0c.4, epic bd-r5f0c). When
    # ``plex_enabled`` is True and ``plex_base_url`` + ``plex_token`` are
    # configured, the Stats v2 / BandwidthTracker pipeline
    # cross-references active streams against the operator's Plex
    # ``/status/sessions`` feed to attribute real Plex usernames. Auth
    # uses ``X-Plex-Token: <token>`` — issued via Plex Web (Account >
    # Authorized Devices > Get Token). Plaintext at rest, same approach
    # as ``emby_api_key`` / ``jellyfin_api_key`` (no encryption-at-rest
    # in this release). The field is named ``plex_token`` rather than
    # ``plex_api_key`` to match the Plex ecosystem nomenclature operators
    # are used to.
    plex_enabled: bool = False
    # Base URL of the operator's Plex server, e.g.
    # ``http://plex.local:32400``. No validation — operator's
    # responsibility to enter a reachable URL; W4's Settings UI 'Test
    # Connection' button surfaces unreachable URLs.
    plex_base_url: str = ""
    # Plex auth token (``X-Plex-Token`` header value). Plaintext at rest,
    # same approach as ``emby_api_key``.
    plex_token: str = ""
    # bd-mlcla: operator-configured trusted media/proxy networks used ONLY
    # to RANK media-server attribution candidates, never to gate. Each entry
    # is a CIDR (``"172.16.0.0/24"``) or a bare IP (``"172.16.0.19"``,
    # treated as a host). Connections whose source IP falls inside any entry
    # sort first when pairing media-server users to Dispatcharr connections
    # (most-likely media-mediated). Getting this list wrong can only change
    # tie-break ORDER, never which users attribute — attribution is a
    # per-channel set reconciliation, not an IP join. Default empty: pure
    # ``connected_at`` ordering, still safe (the reconciler does the
    # anti-collapse work; IP only breaks ties). See
    # ``services.attribution_reconciler``.
    trusted_media_networks: list[str] = []

    @field_validator("dedup_threshold")
    @classmethod
    def clamp_dedup_threshold(cls, v: float) -> float:
        """Clamp dedup_threshold to [CONFIDENCE_FLOOR, 1.00] per ADR-008 §D2.

        CONFIDENCE_FLOOR (imported from the confidence_constants leaf module,
        the single source of truth shared with the matcher) is the
        defense-in-depth integrity constraint (Security Engineer veto-class per
        ADR-008 §D2). A below-floor value triggers a one-time-per-process WARN
        so operators are informed of the clamp; the upper-bound clamp (> 1.00)
        is silent. Negative values hit the lower-bound branch and are clamped
        to the floor with the same WARN.

        The matcher service (BD-A) ALSO clamps to CONFIDENCE_FLOOR — this
        validator is layer 2 of three-layer enforcement. Changing the floor
        value requires an ADR addendum (not a runtime config change).
        """
        global _dedup_threshold_floor_warned

        # Upper-bound clamp (silent)
        if v > 1.00:
            v = 1.00

        # Lower-bound clamp (one-time WARN per process)
        if v < CONFIDENCE_FLOOR:
            if not _dedup_threshold_floor_warned:
                logger.warning(
                    "[CONFIG] dedup_threshold=%s is below the integrity floor (%s); "
                    "clamping to %s. See ADR-008 §D2.",
                    v, CONFIDENCE_FLOOR, CONFIDENCE_FLOOR,
                )
                _dedup_threshold_floor_warned = True
            v = CONFIDENCE_FLOOR

        return v

    @field_validator(
        "max_auto_created_channels_per_run",
        "max_auto_creation_log_entries",
    )
    @classmethod
    def normalize_auto_creation_cap(cls, v: int) -> int:
        """Normalize the GH #473 auto-creation safety-valve caps (skg35).

        Both caps share the same ``<= 0`` disable sentinel, surfaced to
        operators via the settings API/UI. Any value at or below zero means
        "disabled" (no cap). A negative is just another way of saying disabled,
        so we normalize it to ``0`` for a single canonical disabled value —
        keeping the stored settings.json tidy and the GET response unambiguous.

        Deliberately permissive on the upper bound: an operator running a large
        deliberate expansion may raise the cap arbitrarily high, and the engine
        already treats the cap as a soft-abort threshold (no allocation tied to
        the value). No upper clamp here would only invite a footgun without a
        real failure mode, so we leave positive values untouched.
        """
        if v < 0:
            return 0
        return v

    @field_validator(
        "m3u_snapshot_days",
        "m3u_change_log_days",
        "unique_client_connection_days",
        mode="before",
    )
    @classmethod
    def normalize_cleanup_retention_days(cls, value, info) -> int:
        """Recover manual/persisted input without invalidating all settings.

        Out of range is clamped to 1..3650 days; a value that is not a whole
        number falls back to the field's default (bead zbnw7).
        """
        try:
            if isinstance(value, bool) or (
                isinstance(value, float) and not value.is_integer()
            ):
                raise ValueError
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            return cls.model_fields[info.field_name].default
        return max(CLEANUP_RETENTION_MIN_DAYS, min(CLEANUP_RETENTION_MAX_DAYS, parsed))

    @field_validator("backend_log_file_max_bytes", mode="before")
    @classmethod
    def normalize_backend_log_file_max_bytes(cls, value) -> int:
        """Recover manual/persisted input without invalidating all settings."""
        try:
            if isinstance(value, bool) or (
                isinstance(value, float) and not value.is_integer()
            ):
                raise ValueError
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_BACKEND_LOG_FILE_MAX_BYTES
        return max(BACKEND_LOG_FILE_MIN_BYTES, min(BACKEND_LOG_FILE_MAX_BYTES, parsed))

    @field_validator("backend_log_file_backup_count", mode="before")
    @classmethod
    def normalize_backend_log_file_backup_count(cls, value) -> int:
        """Recover manual/persisted input without invalidating all settings."""
        try:
            if isinstance(value, bool) or (
                isinstance(value, float) and not value.is_integer()
            ):
                raise ValueError
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_BACKEND_LOG_FILE_BACKUP_COUNT
        return max(
            BACKEND_LOG_FILE_MIN_BACKUPS,
            min(BACKEND_LOG_FILE_MAX_BACKUPS, parsed),
        )

    def is_configured(self) -> bool:
        if not self.url:
            return False
        if self.auth_method == "api_key":
            # Prefer the canonical ``dispatcharr_api_key`` field; fall back to
            # the legacy ``api_key`` for callers that constructed the model
            # directly without going through ``load_settings()`` (bd-jmi1c).
            # As of 2026-05-16 grep, production code never constructs
            # ``DispatcharrSettings(api_key=...)`` without ``dispatcharr_api_key=``
            # — every site reads from ``load_settings()`` first (which migrates
            # legacy → canonical) or writes via the settings router (which
            # always passes canonical). The fallback is kept defensively only
            # because the legacy field exists on the model until v0.19.0 per
            # bd-ewm4h; remove with that bead.
            return credential_is_present(self.dispatcharr_api_key) or credential_is_present(self.api_key)
        return credential_is_present(self.username) and credential_is_present(self.password)

    def is_smtp_configured(self) -> bool:
        """Check if shared SMTP settings are configured."""
        return bool(self.smtp_host and self.smtp_from_email)


def stream_sort_point_rules_for_evaluator(
    settings: DispatcharrSettings,
) -> tuple[PointRule, ...]:
    """Convert validated settings rules to evaluator units."""
    converted_rules = []
    for rule in settings.stream_sort_point_rules:
        value = rule.value
        if rule.criterion == "bitrate":
            if type(value) is int:
                value *= 1000
            else:
                numerator, denominator = value.as_integer_ratio()
                scaled_numerator = numerator * 1000
                quotient, remainder = divmod(scaled_numerator, denominator)
                value = quotient if remainder == 0 else value * 1000

        converted_rules.append(
            PointRule(
                criterion=rule.criterion,
                operator=rule.operator,
                value=value,
                points=rule.points,
            )
        )
    return tuple(converted_rules)


# In-memory cache of settings
_cached_settings: DispatcharrSettings | None = None
_cached_mcp_authority_signature: tuple[int, ...] | None = None
_cached_mcp_files_signature: tuple | None = None
_mcp_settings_mirror_dirty = False

# One-shot flag so the legacy ``api_key`` deprecation WARN only fires once
# per process startup, not on every settings reload (bd-jmi1c). Cleared by
# ``clear_settings_cache()`` so test isolation works.
_legacy_api_key_warned: bool = False

# One-shot flag so the "both fields populated and differ" WARN only fires
# once per process startup (bd-jmi1c P1-1). Cleared by
# ``clear_settings_cache()`` alongside ``_legacy_api_key_warned``.
_legacy_api_key_conflict_warned: bool = False

# One-shot flag so the dedup_threshold below-floor WARN only fires once per
# process startup, not on every settings reload (bd-0b6xj / BD-B, ADR-008 §D2).
# Cleared by ``clear_settings_cache()`` so test isolation works.
_dedup_threshold_floor_warned: bool = False

# One-shot flags for the two ``public_base_url`` WARNs (bead ...-qsqfv), same
# convention as the three above: fire once per process, cleared by
# ``clear_settings_cache()`` so a settings save re-arms them and so tests can
# assert on each warning. get_public_base_url() runs on every forgot-password
# request, so an unguarded WARN there would be per-request log spam.
_public_base_url_unset_warned: bool = False
_public_base_url_invalid_warned: bool = False
_session_cookie_transport_warned: bool = False


def ensure_config_dir():
    """Ensure config directory exists."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    logger.info("[CONFIG] Ensured config directory exists: %s", CONFIG_DIR)


def _migrate_normalization_settings(data: dict) -> dict:
    """Migrate old custom_network_prefixes/suffixes to new normalization format.

    If custom_network_prefixes or custom_network_suffixes exist but
    custom_normalization_tags is empty, convert them to the new format.
    """
    # Only migrate if we have old settings but no new ones
    old_prefixes = data.get("custom_network_prefixes", [])
    old_suffixes = data.get("custom_network_suffixes", [])
    new_tags = data.get("custom_normalization_tags", [])

    if (old_prefixes or old_suffixes) and not new_tags:
        logger.info("[CONFIG] Migrating %s prefixes and %s suffixes to normalization_tags", len(old_prefixes), len(old_suffixes))
        migrated_tags = []

        # Convert prefixes to new format
        for prefix in old_prefixes:
            if prefix and isinstance(prefix, str):
                migrated_tags.append({"value": prefix.strip().upper(), "mode": "prefix"})

        # Convert suffixes to new format
        for suffix in old_suffixes:
            if suffix and isinstance(suffix, str):
                migrated_tags.append({"value": suffix.strip().upper(), "mode": "suffix"})

        if migrated_tags:
            data["custom_normalization_tags"] = migrated_tags
            logger.info("[CONFIG] Migrated %s tags to custom_normalization_tags", len(migrated_tags))

    return data


# Back-compat: legacy 'api_key' field migration helper. Remove in v0.19.0 (bd-ewm4h).
def _migrate_dispatcharr_api_key(data: dict) -> dict:
    """Migrate legacy ``api_key`` field to ``dispatcharr_api_key`` (bd-jmi1c, GH #273).

    Until v0.17.1, the Dispatcharr REST API token was stored in
    ``settings.json:api_key``. That field name collides lexically with the
    MCP integration's ``mcp_api_key`` field; operators rotating the MCP key
    were copying the new MCP key into ``api_key`` (since the UI labels the
    Dispatcharr token "API Key"), which caused ECM to send the MCP key to
    Dispatcharr and break every channel/stream operation with 401.

    The canonical field is now ``dispatcharr_api_key``. This migration runs
    on every settings load so existing operators don't have to touch their
    config files:

      - If ``dispatcharr_api_key`` is already populated → no-op (idempotent).
      - If only legacy ``api_key`` is populated → copy into
        ``dispatcharr_api_key`` and emit ONE WARN per process startup
        pointing the operator at the rename.
      - If both are populated and disagree → ``dispatcharr_api_key`` wins
        (the legacy field is treated as stale).

    The legacy ``api_key`` field is *not* deleted from the in-memory dict
    or from settings.json — external tools that read the file directly
    (the workaround in GH #273's issue body, ad-hoc operator scripts) keep
    working. ``save_settings()`` also mirrors the canonical value back into
    the legacy field on write so the two stay in sync until the legacy
    field is removed in a future release.
    """
    global _legacy_api_key_warned, _legacy_api_key_conflict_warned

    new_key = (data.get("dispatcharr_api_key") or "").strip()
    legacy_key = (data.get("api_key") or "").strip()

    if new_key:
        # Canonical field wins — operator likely rotated the Dispatcharr token
        # via the UI and the legacy field never got updated by an external
        # script. When the two are populated AND differ we emit one WARN per
        # process so operators editing the file directly can see they're about
        # to lose the legacy value on next save (the canonical wins and
        # save_settings() mirrors canonical → legacy, silently overwriting any
        # divergent legacy value). bd-jmi1c P1-1.
        if legacy_key and legacy_key != new_key:
            if not _legacy_api_key_conflict_warned:
                logger.warning(
                    "[CONFIG] Both 'dispatcharr_api_key' and 'api_key' are populated "
                    "with differing values in settings.json; using canonical "
                    "'dispatcharr_api_key' and overwriting 'api_key' on next save. "
                    "If you intend to update the Dispatcharr token via direct file "
                    "edits, write to 'dispatcharr_api_key'. (bd-jmi1c, GH #273)"
                )
                _legacy_api_key_conflict_warned = True
        return data

    if legacy_key:
        # One-time deprecation WARN per process. The flag is cleared by
        # ``clear_settings_cache()`` so tests that exercise the load path
        # multiple times can observe the warning each time.
        if not _legacy_api_key_warned:
            logger.warning(
                "[CONFIG] Reading deprecated 'api_key' field as Dispatcharr token "
                "— please rename to 'dispatcharr_api_key' in settings.json. "
                "The legacy field will continue to be read for v0.17.x and removed "
                "in a future release. (bd-jmi1c, GH #273)"
            )
            _legacy_api_key_warned = True
        data["dispatcharr_api_key"] = legacy_key

    return data


def _sanitize_settings_data(data: dict) -> dict:
    """Replace null values with field defaults to prevent Pydantic validation failures.

    When settings.json contains null for non-Optional fields (e.g., from manual edits,
    older versions, or corrupted backups), Pydantic v2 raises ValidationError, causing
    a silent fallback to empty defaults — effectively "clearing" user settings on restart.
    """
    defaults = DispatcharrSettings()
    for field_name, field_info in DispatcharrSettings.model_fields.items():
        if field_name in data and data[field_name] is None:
            default_val = getattr(defaults, field_name)
            logger.warning("[CONFIG] Field '%s' is null in settings file, using default: %s", field_name, default_val)
            data[field_name] = default_val
    return data


def prepare_settings_data(data: dict) -> dict:
    """Apply the compatibility migrations used by the settings-file loader."""
    prepared = dict(data)
    prepared = _migrate_normalization_settings(prepared)
    prepared = _migrate_dispatcharr_api_key(prepared)
    return _sanitize_settings_data(prepared)


def settings_file_allows_startup_writes() -> bool:
    """Return false only when valid JSON cannot represent ECM settings."""
    if not CONFIG_FILE.exists():
        return True
    try:
        persisted = json.loads(CONFIG_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return True
    return isinstance(persisted, dict)


def _authority_signature(metadata: os.stat_result) -> tuple[int, ...]:
    """Identity, content, and trust metadata for one validated descriptor."""
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
        metadata.st_mode,
        metadata.st_uid,
        metadata.st_gid,
        metadata.st_nlink,
    )


_MCP_FILE_VALID = "valid"
_MCP_FILE_ABSENT = "absent"
_MCP_FILE_UNTRUSTED = "untrusted"


def _path_cache_signature(path: Path) -> tuple:
    """Cheap non-following fingerprint used only to validate cached state."""
    try:
        metadata = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return (_MCP_FILE_ABSENT,)
    return (_MCP_FILE_VALID, *_authority_signature(metadata))


def _mcp_files_cache_signature() -> tuple:
    recovery = MCP_KEY_FILE.with_name(MCP_KEY_RECOVERY_FILENAME)
    return (
        _path_cache_signature(MCP_KEY_FILE),
        _path_cache_signature(recovery),
        _path_cache_signature(CONFIG_FILE),
    )


def _validate_mcp_file_metadata(metadata: os.stat_result, filename: str) -> None:
    if not stat.S_ISREG(metadata.st_mode):
        raise OSError(errno.EINVAL, f"{filename} is not a regular file")
    if stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_uid != os.geteuid():
        raise PermissionError(f"{filename} does not have the required owner and mode")
    if metadata.st_nlink != 1:
        raise PermissionError(f"{filename} has an unsafe link count")


def _open_validated_mcp_file(path: Path, filename: str) -> tuple[int, os.stat_result]:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    descriptor = os.open(path, flags)
    try:
        metadata = os.fstat(descriptor)
        _validate_mcp_file_metadata(metadata, filename)
        return descriptor, metadata
    except Exception:
        os.close(descriptor)
        raise


def _read_private_mcp_file_locked(path: Path, filename: str) -> tuple[str, tuple[int, ...]]:
    descriptor, before = _open_validated_mcp_file(path, filename)
    try:
        with os.fdopen(descriptor, "r", closefd=True) as handle:
            descriptor = -1
            raw = handle.read()
            after = os.fstat(handle.fileno())
        if _authority_signature(before) != _authority_signature(after):
            raise OSError(errno.EIO, f"{filename} changed while it was being read")
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                logger.error("[CONFIG] Failed to close MCP credential handle")
    lines = raw.splitlines()
    if len(lines) > 1:
        raise ValueError(f"{filename} contains multiple lines")
    return lines[0] if lines else "", _authority_signature(after)


def _read_mcp_api_key_locked() -> tuple[str, str, tuple[int, ...] | None, Exception | None]:
    """Classify authority without letting an untrusted artifact escape a load."""
    try:
        key, signature = _read_private_mcp_file_locked(MCP_KEY_FILE, MCP_KEY_FILENAME)
    except FileNotFoundError:
        return _MCP_FILE_ABSENT, "", None, None
    except (OSError, ValueError, UnicodeError) as error:
        return _MCP_FILE_UNTRUSTED, "", None, error
    return _MCP_FILE_VALID, key, signature, None


def _fsync_mcp_parent_directory() -> bool:
    directory_fd = None
    try:
        directory_fd = os.open(
            MCP_KEY_FILE.parent,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
        )
        os.fsync(directory_fd)
        return True
    except OSError as error:
        logger.warning(
            "[CONFIG] Could not fsync the MCP credential directory after replacing %s "
            "(%s: %s); the directory update may not survive a host crash",
            MCP_KEY_FILENAME,
            type(error).__name__,
            error.strerror or "no error detail",
        )
        return False
    finally:
        if directory_fd is not None:
            try:
                os.close(directory_fd)
            except OSError:
                logger.error("[CONFIG] Failed to close MCP credential directory handle")


def _sweep_orphaned_mcp_temporaries_locked() -> int:
    removed = 0
    patterns = (
        f".{MCP_KEY_FILE.name}.*.tmp",
        f".{MCP_KEY_RECOVERY_FILENAME}.*.tmp",
    )
    for pattern in patterns:
        for orphan in MCP_KEY_FILE.parent.glob(pattern):
            try:
                # A peer may finish cleanup after globbing; disappearance is
                # success, and unlink removes a symlink rather than its target.
                orphan.unlink()
            except FileNotFoundError:
                continue
            removed += 1
    return removed


def _prepare_private_mcp_file_locked(path: Path, value: str) -> tuple[Path, tuple[int, ...]]:
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        with os.fdopen(descriptor, "w", closefd=True) as handle:
            descriptor = -1
            handle.write(f"{value}\n")
            handle.flush()
            os.fchmod(handle.fileno(), 0o600)
            os.fsync(handle.fileno())
            metadata = os.fstat(handle.fileno())
            _validate_mcp_file_metadata(metadata, path.name)
            path_metadata = os.stat(temporary, follow_symlinks=False)
            if (path_metadata.st_dev, path_metadata.st_ino) != (
                metadata.st_dev,
                metadata.st_ino,
            ):
                raise OSError(errno.EIO, f"{path.name} temporary identity changed")
        return temporary, _authority_signature(metadata)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            logger.error("[CONFIG] Failed to remove rejected MCP credential temporary")
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _mcp_recovery_document(key: str, state: str) -> str:
    return json.dumps(
        {"key": key, "state": state},
        separators=(",", ":"),
        sort_keys=True,
    )


def _write_mcp_recovery_document_locked(
    recovery: Path,
    key: str,
    state: str,
) -> None:
    descriptor = None
    try:
        descriptor = os.open(
            recovery,
            os.O_WRONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        before = os.fstat(descriptor)
        _validate_mcp_file_metadata(before, MCP_KEY_RECOVERY_FILENAME)
        with os.fdopen(descriptor, "w", closefd=True) as handle:
            descriptor = None
            handle.seek(0)
            handle.write(f"{_mcp_recovery_document(key, state)}\n")
            handle.truncate()
            handle.flush()
            os.fsync(handle.fileno())
            after = os.fstat(handle.fileno())
            _validate_mcp_file_metadata(after, MCP_KEY_RECOVERY_FILENAME)
            path_metadata = os.stat(recovery, follow_symlinks=False)
            if (path_metadata.st_dev, path_metadata.st_ino) != (
                after.st_dev,
                after.st_ino,
            ):
                raise OSError(
                    errno.EIO,
                    "MCP credential recovery identity changed during state update",
                )
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                logger.error("[CONFIG] Failed to close MCP recovery record handle")


def _mark_mcp_recovery_active_locked(key: str) -> bool:
    recovery = MCP_KEY_FILE.with_name(MCP_KEY_RECOVERY_FILENAME)
    try:
        _write_mcp_recovery_document_locked(recovery, key, _MCP_RECOVERY_ACTIVE)
        return True
    except OSError as error:
        logger.error(
            "[CONFIG] MCP authority is active but its recovery record could not "
            "be made durable (%s); the transition may roll back after a host crash",
            type(error).__name__,
        )
        return False


def _remove_mcp_recovery_locked() -> bool:
    recovery = MCP_KEY_FILE.with_name(MCP_KEY_RECOVERY_FILENAME)
    try:
        recovery.unlink()
    except FileNotFoundError:
        return True
    except OSError as error:
        logger.error(
            "[CONFIG] Failed to remove MCP credential recovery record (%s)",
            type(error).__name__,
        )
        return False
    return _fsync_mcp_parent_directory()


def _stage_mcp_recovery_locked(key: str) -> None:
    recovery = MCP_KEY_FILE.with_name(MCP_KEY_RECOVERY_FILENAME)
    temporary, _signature = _prepare_private_mcp_file_locked(
        recovery, _mcp_recovery_document(key, _MCP_RECOVERY_PREPARED)
    )
    try:
        os.replace(temporary, recovery)
        if not _fsync_mcp_parent_directory():
            # Keep the prepared record inert. Removing it here could also
            # remove a predecessor redo whose directory entry may return after
            # a crash; startup never activates prepared records.
            raise OSError(errno.EIO, "MCP recovery record is not crash-durable")
    finally:
        try:
            # Atomic replacement consumes the temporary; absence is the normal
            # committed path, not a cleanup failure.
            temporary.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.error("[CONFIG] Failed to remove MCP recovery temporary")


def _replace_mcp_authority_locked(key: str) -> tuple[tuple[int, ...], bool]:
    """Replace authority and report whether its directory entry is durable."""
    temporary, signature = _prepare_private_mcp_file_locked(MCP_KEY_FILE, key)
    durable = False
    try:
        os.replace(temporary, MCP_KEY_FILE)
        durable = _fsync_mcp_parent_directory()
    finally:
        try:
            # A successful replace consumes this name. FileNotFound therefore
            # confirms cleanup and must not turn a committed transition into an
            # apparent failure.
            temporary.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.error("[CONFIG] Failed to remove MCP credential temporary")
    return signature, durable


def _read_mcp_recovery_locked() -> tuple[str, dict | None, Exception | None]:
    recovery = MCP_KEY_FILE.with_name(MCP_KEY_RECOVERY_FILENAME)
    try:
        raw, _signature = _read_private_mcp_file_locked(
            recovery, MCP_KEY_RECOVERY_FILENAME
        )
    except FileNotFoundError:
        return _MCP_FILE_ABSENT, None, None
    except (OSError, ValueError, UnicodeError) as error:
        return _MCP_FILE_UNTRUSTED, None, error
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as error:
        return (
            _MCP_FILE_UNTRUSTED,
            None,
            ValueError("MCP credential recovery record is not valid JSON"),
        )
    if (
        not isinstance(document, dict)
        or set(document) != {"key", "state"}
        or not isinstance(document["key"], str)
        or not (
            document["key"] == ""
            or document["key"].splitlines() == [document["key"]]
        )
        or not isinstance(document["state"], str)
        or document["state"] not in {
            _MCP_RECOVERY_PREPARED,
            _MCP_RECOVERY_ACTIVE,
        }
    ):
        return (
            _MCP_FILE_UNTRUSTED,
            None,
            ValueError("MCP credential recovery record has an invalid shape"),
        )
    return _MCP_FILE_VALID, document, None


def _raise_untrusted_mcp_storage(filename: str, error: Exception | None) -> None:
    raise MCPApiKeyStorageError(
        f"{filename} is present but untrusted; repair it before retrying"
    ) from error


def _resolve_mcp_predecessor_locked(
    recovery_state: str,
    recovery_document: dict | None,
    recovery_error: Exception | None,
) -> None:
    """Make an active predecessor authoritative before staging a successor."""
    if recovery_state == _MCP_FILE_UNTRUSTED:
        _raise_untrusted_mcp_storage(MCP_KEY_RECOVERY_FILENAME, recovery_error)
    if recovery_state != _MCP_FILE_VALID or recovery_document is None:
        return
    if recovery_document["state"] == _MCP_RECOVERY_PREPARED:
        return

    authority_state, _key, _signature, authority_error = _read_mcp_api_key_locked()
    if authority_state == _MCP_FILE_UNTRUSTED:
        _raise_untrusted_mcp_storage(MCP_KEY_FILENAME, authority_error)
    _signature, durable = _replace_mcp_authority_locked(recovery_document["key"])
    if not durable:
        raise MCPApiKeyStorageError(
            "The predecessor MCP recovery authority could not be made durable; "
            "the predecessor record was preserved"
        )


def _publish_mcp_api_key_locked(key: str) -> tuple[tuple[int, ...], bool]:
    """Atomically replace authority with a durable crash-repair record."""
    parent = MCP_KEY_FILE.parent
    if not parent.is_dir():
        raise MCPApiKeyStorageError("MCP credential directory is unavailable")
    try:
        _sweep_orphaned_mcp_temporaries_locked()
        recovery_state, recovery_document, recovery_error = _read_mcp_recovery_locked()
        _resolve_mcp_predecessor_locked(
            recovery_state, recovery_document, recovery_error
        )
        authority_state, _current_key, _current_signature, authority_error = (
            _read_mcp_api_key_locked()
        )
        if authority_state == _MCP_FILE_UNTRUSTED:
            _raise_untrusted_mcp_storage(MCP_KEY_FILENAME, authority_error)
        if (
            recovery_state == _MCP_FILE_VALID
            and recovery_document is not None
            and recovery_document["state"] == _MCP_RECOVERY_PREPARED
            and authority_state == _MCP_FILE_ABSENT
        ):
            raise MCPApiKeyStorageError(
                "MCP authority is absent while an inert prepared recovery record exists"
            )
        temporary, signature = _prepare_private_mcp_file_locked(MCP_KEY_FILE, key)
    except MCPApiKeyStorageError:
        raise
    except (OSError, ValueError, UnicodeError) as error:
        raise MCPApiKeyStorageError(
            "MCP credential transition preflight failed"
        ) from error
    durability_indeterminate = False
    try:
        try:
            _stage_mcp_recovery_locked(key)
        except MCPApiKeyStorageError:
            raise
        except (OSError, ValueError, UnicodeError) as error:
            raise MCPApiKeyStorageError(
                "MCP credential recovery staging failed"
            ) from error
        try:
            os.replace(temporary, MCP_KEY_FILE)
        except (OSError, ValueError, UnicodeError) as error:
            raise MCPApiKeyStorageError(
                "MCP credential authority replacement was refused"
            ) from error
        if _fsync_mcp_parent_directory():
            _remove_mcp_recovery_locked()
        else:
            durability_indeterminate = not _mark_mcp_recovery_active_locked(key)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.error("[CONFIG] Failed to remove MCP credential temporary")
    return signature, durability_indeterminate


def _read_settings_model_locked() -> tuple[str, dict | None, DispatcharrSettings | None]:
    if not CONFIG_FILE.exists():
        return "absent", None, DispatcharrSettings()
    try:
        raw = json.loads(CONFIG_FILE.read_text())
    except json.JSONDecodeError as error:
        logger.error("[CONFIG] Settings file is not valid JSON: %s", redact_exception_text(error))
        return "invalid", None, None
    except OSError as error:
        logger.error("[CONFIG] Settings file could not be read: %s", redact_exception_text(error))
        return "invalid", None, None
    if not isinstance(raw, dict):
        logger.error("[CONFIG] Settings file must contain a JSON object")
        return "invalid", None, None
    try:
        return "valid", raw, DispatcharrSettings(**prepare_settings_data(raw))
    except Exception as error:
        logger.error("[CONFIG] Settings file could not be validated: %s", type(error).__name__)
        return "invalid", raw, None


def _write_settings_document_locked(
    document: dict,
    settings_file: Path | None = None,
) -> None:
    target_file = settings_file or CONFIG_FILE
    settings_json = json.dumps(document, indent=2)
    temporary = target_file.with_name(f".{target_file.name}.{secrets.token_hex(8)}.tmp")
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
    )
    try:
        with os.fdopen(descriptor, "w") as output:
            output.write(settings_json)
            output.flush()
            os.fchmod(output.fileno(), 0o600)
            os.fsync(output.fileno())
        os.replace(temporary, target_file)
        _fsync_parent_directory(target_file)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.error("[CONFIG] Failed to remove temporary settings file %s", temporary)


def _write_settings_locked(
    settings: DispatcharrSettings,
    settings_file: Path | None = None,
) -> DispatcharrSettings:
    """Write a complete settings model while holding both lifecycle locks."""
    stored = settings.model_copy(deep=True)
    if stored.dispatcharr_api_key:
        stored.api_key = stored.dispatcharr_api_key
    _write_settings_document_locked(stored.model_dump(), settings_file)
    return stored


def _initialize_authority_locked(
    settings_state: str,
    raw_settings: dict | None,
    settings: DispatcharrSettings | None,
) -> tuple[bool, str, tuple[int, ...] | None]:
    if settings_state == "invalid":
        return False, "", None
    if settings_state == "valid" and raw_settings is not None and "mcp_api_key" in raw_settings:
        key = settings.mcp_api_key if settings is not None else ""
    else:
        key = secrets.token_urlsafe(32)
    if not MCP_KEY_FILE.parent.is_dir():
        raise FileNotFoundError(errno.ENOENT, "MCP credential directory is unavailable")
    # Initialization has no predecessor to protect and no disclosed transition
    # to recover. Publishing authority directly lets first install and legacy
    # migration start even when this filesystem refuses directory fsync; the
    # compatibility mirror below retains the same key for restart convergence.
    signature, _durable = _replace_mcp_authority_locked(key)
    return True, key, signature


def _repair_settings_mirror_locked(
    settings_state: str,
    raw_settings: dict | None,
    settings: DispatcharrSettings | None,
    key: str,
) -> tuple[DispatcharrSettings, bool]:
    mirrored = (settings or DispatcharrSettings()).model_copy(deep=True)
    mirrored.mcp_api_key = key
    if settings_state == "invalid":
        # Stable degraded state: retry only after the settings path changes,
        # rather than reparsing and taking the cross-process lock per request.
        return mirrored, False
    dirty = False
    if settings_state == "absent":
        try:
            mirrored = _write_settings_locked(mirrored)
        except Exception as error:
            dirty = True
            logger.error(
                "[CONFIG] MCP credential authority is active but its settings mirror "
                "could not be repaired (%s)",
                type(error).__name__,
            )
    elif raw_settings is not None and raw_settings.get("mcp_api_key") != key:
        try:
            repaired_document = dict(raw_settings)
            repaired_document["mcp_api_key"] = key
            _write_settings_document_locked(repaired_document)
        except Exception as error:
            dirty = True
            logger.error(
                "[CONFIG] MCP credential authority is active but its settings mirror "
                "could not be repaired (%s)",
                type(error).__name__,
            )
    return mirrored, dirty


def load_settings() -> DispatcharrSettings:
    """Load settings and reconcile the compatibility mirror from authority."""
    global _cached_settings, _cached_mcp_authority_signature
    global _cached_mcp_files_signature
    global _mcp_settings_mirror_dirty

    if _cached_settings is not None and not _mcp_settings_mirror_dirty:
        try:
            if _mcp_files_cache_signature() == _cached_mcp_files_signature:
                return _cached_settings
        except OSError:
            # Fast-path probing is advisory. Fall through to the locked,
            # descriptor-validated path so a transient stat failure cannot
            # either expose stale credentials or turn every request into 500.
            pass

    ensure_config_dir()
    with _settings_write_lock, _durable_settings_write_lock():
        try:
            _sweep_orphaned_mcp_temporaries_locked()
        except OSError as error:
            logger.warning(
                "[CONFIG] Ordinary MCP credential temporary sweep was refused "
                "(%s); preserving the refused temporary and continuing validation",
                type(error).__name__,
            )
        authority_state, key, signature, authority_error = _read_mcp_api_key_locked()
        recovery_state, recovery_document, recovery_error = _read_mcp_recovery_locked()

        if authority_state == _MCP_FILE_UNTRUSTED:
            logger.error(
                "[CONFIG] MCP credential authority %s is present but untrusted "
                "(%s); preserving it and exposing no MCP key",
                MCP_KEY_FILENAME,
                type(authority_error).__name__,
            )
        if recovery_state == _MCP_FILE_UNTRUSTED:
            logger.error(
                "[CONFIG] MCP credential recovery %s is present but untrusted "
                "(%s); preserving it and using only independently validated authority",
                MCP_KEY_RECOVERY_FILENAME,
                type(recovery_error).__name__,
            )

        recovery_blocks_authority = False
        if (
            recovery_state == _MCP_FILE_VALID
            and recovery_document is not None
            and recovery_document["state"] == _MCP_RECOVERY_ACTIVE
        ):
            if authority_state == _MCP_FILE_UNTRUSTED:
                recovery_blocks_authority = True
            else:
                try:
                    signature, durable = _replace_mcp_authority_locked(
                        recovery_document["key"]
                    )
                except (OSError, ValueError, UnicodeError) as error:
                    logger.error(
                        "[CONFIG] MCP recovery-active authority could not be reapplied "
                        "(%s); preserving recovery and exposing no MCP key",
                        type(error).__name__,
                    )
                    recovery_blocks_authority = True
                else:
                    authority_state = _MCP_FILE_VALID
                    key = recovery_document["key"]
                    if durable:
                        _remove_mcp_recovery_locked()

        if recovery_blocks_authority:
            authority_state, key, signature = _MCP_FILE_UNTRUSTED, "", None

        settings_state, raw_settings, settings = _read_settings_model_locked()
        if (
            authority_state == _MCP_FILE_ABSENT
            and recovery_state == _MCP_FILE_ABSENT
        ):
            initialized, key, signature = _initialize_authority_locked(
                settings_state, raw_settings, settings
            )
            if initialized:
                authority_state = _MCP_FILE_VALID
        if authority_state == _MCP_FILE_VALID:
            settings, _mcp_settings_mirror_dirty = _repair_settings_mirror_locked(
                settings_state, raw_settings, settings, key
            )
        elif settings is None:
            settings = DispatcharrSettings()
            _mcp_settings_mirror_dirty = False
        settings.mcp_api_key = key if authority_state == _MCP_FILE_VALID else ""
        _cached_settings = settings
        _cached_mcp_authority_signature = signature
        _cached_mcp_files_signature = _mcp_files_cache_signature()
        return _cached_settings


def _is_live_settings_file(path: Path) -> bool:
    """True when ``path`` names the live ``CONFIG_FILE``, however it is spelled."""
    if path == CONFIG_FILE:
        return True
    try:
        return Path(path).resolve() == Path(CONFIG_FILE).resolve()
    except (OSError, RuntimeError):
        return False


def save_settings(
    settings: DispatcharrSettings,
    *,
    settings_file: Path | None = None,
) -> None:
    """Save unrelated settings while preserving credential authority.

    The caller's ``mcp_api_key`` is ignored. Dedicated rotation and revocation
    functions are the only post-initialization authority writers.

    The in-process cache is replaced only when ``settings_file`` is the live
    ``CONFIG_FILE`` (or omitted). Saving to any other file leaves the cache,
    and so every later ``get_settings()``, on the live settings (bead
    enhancedchannelmanager-rd8id).
    """
    global _cached_settings, _cached_mcp_authority_signature
    global _cached_mcp_files_signature
    global _mcp_settings_mirror_dirty

    target_file = settings_file or CONFIG_FILE
    is_live_file = _is_live_settings_file(target_file)
    target_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _settings_write_lock, _durable_settings_write_lock(target_file):
            try:
                _sweep_orphaned_mcp_temporaries_locked()
                recovery_state, recovery_document, recovery_error = (
                    _read_mcp_recovery_locked()
                )
                _resolve_mcp_predecessor_locked(
                    recovery_state, recovery_document, recovery_error
                )
                authority_state, key, signature, authority_error = (
                    _read_mcp_api_key_locked()
                )
            except MCPApiKeyStorageError:
                raise
            except (OSError, ValueError, UnicodeError) as error:
                raise MCPApiKeyStorageError(
                    "MCP credential authority preflight failed"
                ) from error
            if authority_state == _MCP_FILE_UNTRUSTED:
                _raise_untrusted_mcp_storage(MCP_KEY_FILENAME, authority_error)
            if authority_state == _MCP_FILE_ABSENT:
                if recovery_state != _MCP_FILE_ABSENT:
                    raise MCPApiKeyStorageError(
                        "MCP authority is absent while a recovery record exists"
                    )
                state, raw, current = _read_settings_model_locked()
                try:
                    initialized, key, signature = _initialize_authority_locked(
                        state, raw, current
                    )
                except (OSError, ValueError, UnicodeError) as error:
                    raise MCPApiKeyStorageError(
                        "MCP credential authority initialization failed"
                    ) from error
                if not initialized:
                    raise MCPApiKeyStorageError(
                        "MCP credential authority is absent and settings are not valid"
                    )
            stored = settings.model_copy(deep=True)
            stored.mcp_api_key = key
            stored = _write_settings_locked(stored, target_file)
            if is_live_file:
                _cached_settings = stored
                _cached_mcp_authority_signature = signature
                _cached_mcp_files_signature = _mcp_files_cache_signature()
                _mcp_settings_mirror_dirty = False
            logger.info("[CONFIG] Settings saved successfully to %s", target_file)
    except Exception as error:
        # MCP storage failures can carry the MCP_SECRETS_DIR-derived path in
        # their exception text. Log only the class here; callers still receive
        # the original exception for precise handling without path disclosure.
        logger.error(
            "[CONFIG] Failed to save settings to %s (%s)",
            target_file,
            type(error).__name__,
        )
        raise


def _transition_mcp_api_key(key: str) -> str:
    global _cached_settings, _cached_mcp_authority_signature
    global _cached_mcp_files_signature
    global _mcp_settings_mirror_dirty

    ensure_config_dir()
    with _settings_write_lock, _durable_settings_write_lock():
        signature, durability_indeterminate = _publish_mcp_api_key_locked(key)
        try:
            state, raw, settings = _read_settings_model_locked()
            mirrored, _mcp_settings_mirror_dirty = _repair_settings_mirror_locked(
                state, raw, settings, key
            )
        except Exception as error:
            mirrored = (_cached_settings or DispatcharrSettings()).model_copy(deep=True)
            _mcp_settings_mirror_dirty = True
            logger.error(
                "[CONFIG] MCP credential authority changed but its settings mirror "
                "could not be reconciled (%s)",
                type(error).__name__,
            )
        mirrored.mcp_api_key = key
        _cached_settings = mirrored
        _cached_mcp_authority_signature = signature
        _cached_mcp_files_signature = _mcp_files_cache_signature()
    if durability_indeterminate:
        raise MCPApiKeyDurabilityIndeterminate(key)
    return key


def rotate_mcp_api_key() -> str:
    """Generate and atomically activate a new public MCP client key."""
    return _transition_mcp_api_key(secrets.token_urlsafe(32))


def revoke_mcp_api_key() -> None:
    """Atomically install the durable empty revocation tombstone."""
    _transition_mcp_api_key("")


def superseded_mcp_service_projection() -> Path | None:
    """Return the pre-…-04c0u.8 private projection if it was left behind.

    Deployments that ran …-04c0u.7 have a live-format ``mcp-service.json``
    (backend principal key + destructive-confirmation signing key) at
    ``CONFIG_DIR``. Moving the projection to ``MCP_SECRETS_DIR`` does not
    remove it, so it becomes stale secret material sitting in the config
    volume, where host-side sweep-everything backup tools will capture it.

    It is inert — this backend accepts only the projection at
    ``MCP_SERVICE_FILE``, so the superseded pair authenticates nothing — but
    inert is not gone. ECM deliberately does NOT delete it: removing
    credential material on an operator's behalf is destructive and
    irreversible, and ``CONFIG_DIR`` is a path ECM shares rather than owns.
    The caller reports it instead, on every start, until the operator removes
    it. See docs/user_guide/integrations/mcp.md § "Where the MCP credentials
    live".
    """
    if MCP_SECRETS_DIR == CONFIG_DIR:
        return None
    # ``CONFIG_DIR / MCP_SERVICE_FILENAME``, never ``MCP_SERVICE_FILE.name``:
    # the returned path is a CONFIG_DIR path with a constant filename and never
    # depended on ``MCP_SECRETS_DIR``, but taking the name off the resolved
    # path made it MCP_SECRETS_DIR-derived anyway — which put the caller's
    # startup warning on the clear-text-logging alert list for a value that is
    # not sensitive. The caller needs to name the exact file to delete, so the
    # value is de-tainted at the source rather than dropped from the message.
    superseded = CONFIG_DIR / MCP_SERVICE_FILENAME
    return superseded if superseded.is_file() else None


def clear_settings_cache() -> None:
    """Clear the cached settings (forces reload).

    Also resets the legacy ``api_key`` deprecation WARN flag, the
    legacy/canonical conflict WARN flag (bd-jmi1c), and the dedup_threshold
    below-floor WARN flag (bd-0b6xj) so subsequent calls surface all warnings
    again. Without this, tests that exercise the load/validation path multiple
    times in one process would see each WARN fire once and then be silent —
    making it impossible to assert on the warnings per test.
    """
    global _cached_settings, _cached_mcp_authority_signature
    global _cached_mcp_files_signature
    global _mcp_settings_mirror_dirty
    global _legacy_api_key_warned, _legacy_api_key_conflict_warned, _dedup_threshold_floor_warned
    global _public_base_url_unset_warned, _public_base_url_invalid_warned
    global _session_cookie_transport_warned
    _cached_settings = None
    _cached_mcp_authority_signature = None
    _cached_mcp_files_signature = None
    _mcp_settings_mirror_dirty = False
    _legacy_api_key_warned = False
    _legacy_api_key_conflict_warned = False
    _dedup_threshold_floor_warned = False
    _public_base_url_unset_warned = False
    _public_base_url_invalid_warned = False
    _session_cookie_transport_warned = False
    logger.info("[CONFIG] Settings cache cleared")


def get_settings() -> DispatcharrSettings:
    """Get the current Dispatcharr settings."""
    return load_settings()


def _session_cookies_travel_in_cleartext() -> bool:
    """True when auth is on and no transport signal protects session cookies.

    Imported lazily: ``auth.settings`` and ``tls.settings`` are higher layers
    than ``config``, and only this runtime check needs them. Any failure here
    degrades to "say nothing" — a diagnostic must never break configuration
    loading.
    """
    try:
        from auth.settings import get_auth_settings
        from tls.settings import get_tls_settings, TLS_DIR
        from tls.storage import CertificateStorage

        if not get_auth_settings().require_auth:
            return False
        tls_settings = get_tls_settings()
        return not (
            tls_settings.enabled and CertificateStorage(TLS_DIR).has_certificate()
        )
    except Exception:
        return False


def get_public_base_url() -> str:
    """Canonical public origin for links ECM sends out, or "" when unset.

    Callers that build a user-visible URL should use this and fall back only
    deliberately: a falsy return means the operator has configured nothing, so
    the caller is on its own with request-derived (caller-controlled) data.

    The stored value is re-validated here rather than trusted, because
    settings.json is also written by hand and by backup restores; an invalid
    stored value degrades to "unset" instead of emitting a malformed link.

    WARN cadence (bead ...-qsqfv): once per process for each condition, re-armed
    by ``clear_settings_cache()`` (so a settings save warns again). ECM also
    calls this during startup, so an operator who never configures it finds the
    warning at the top of the log rather than only after someone happens to
    request a password reset.
    """
    global _public_base_url_unset_warned, _public_base_url_invalid_warned
    global _session_cookie_transport_warned

    raw = get_settings().public_base_url
    normalized, err = normalize_public_base_url(raw)
    if err is not None:
        if not _public_base_url_invalid_warned:
            # The value is operator-entered configuration, not a credential,
            # and the operator needs to see what was rejected to fix it.
            logger.warning(
                "[CONFIG] Stored public_base_url %r is not usable (%s); "
                "treating it as unset. Outbound links will fall back to "
                "caller-supplied request headers until it is corrected in "
                "Settings > Email.",
                raw, err,
            )
            _public_base_url_invalid_warned = True
        normalized = ""

    if not normalized and not _public_base_url_unset_warned:
        logger.warning(
            "[CONFIG] public_base_url is not set, so password-reset links are "
            "built from the caller-supplied Host / X-Forwarded-Host header. An "
            "unauthenticated caller who knows a user's email address can make "
            "that link point at a host they control (bead qsqfv). Set the "
            "public base URL under Settings > Email to close this."
        )
        _public_base_url_unset_warned = True

    if (
        not normalized
        and not _session_cookie_transport_warned
        and _session_cookies_travel_in_cleartext()
    ):
        # Second, separate WARN on purpose (bead 04c0u.9 remediation). The one
        # above is about password-reset links, and an operator reading it has
        # no reason to connect it to session-cookie policy — but it is the SAME
        # unset value that leaves both open. Naming the consequence is what
        # turns the known residual into an operator-visible signal.
        logger.warning(
            "[CONFIG] Session cookies are UNPROTECTED: no public base URL is "
            "configured and ECM is not terminating TLS, so browser session "
            "cookies are issued without Secure and anyone who can observe this "
            "network can capture a live session (bead 04c0u.9). Set the public "
            "base URL to your https:// origin under Settings > Email if a "
            "reverse proxy terminates TLS, or enable TLS under Settings > TLS."
        )
        _session_cookie_transport_warned = True

    return normalized


def get_http_port() -> int:
    """Get the HTTP port from environment variable (ECM_PORT).
    
    This is an app-level runtime configuration and is not persisted to settings.json.
    Default: 6100
    """
    try:
        return int(os.environ.get("ECM_PORT", 6100))
    except ValueError:
        logger.warning("[CONFIG] Invalid ECM_PORT '%s', using default 6100", os.environ.get("ECM_PORT"))
        return 6100


def get_request_timeout_seconds() -> float:
    """The per-request budget of ``main.request_timeout_middleware`` (bd-w3z4h).

    Read from ``ECM_REQUEST_TIMEOUT_SECONDS`` (default 30), an app-level
    runtime setting that is not persisted to settings.json. A handler that
    runs past it gets a 504 for its caller while it keeps running, so a
    handler that bounds its own work (the single-stream probe, bead qllls)
    reads the same value here to finish inside it.
    """
    return float(os.environ.get("ECM_REQUEST_TIMEOUT_SECONDS", "30"))


def detect_local_bridge_gateways() -> list[str]:
    """Best-effort auto-detect local Docker bridge-gateway IPs (bd-mlcla).

    When ECM runs inside a container, browser-direct media-server traffic
    is frequently NAT'd through the media box's Docker bridge gateway, so
    ECM observes the gateway IP (e.g. ``172.18.0.1``) instead of the
    configured media-server IP. Including those gateway IPs in the
    attribution RANKING (never the gate) lets such connections sort first
    as most-likely media-mediated.

    This reads ``/proc/net/route`` to find the default-gateway IP(s) for
    every interface. It is intentionally a HINT only: getting detection
    wrong can change tie-break order but never which users attribute
    (asserted by ``test_attribution_reconciler`` /
    ``test_bandwidth_tracker_*attribution*``). Never raises — any parse or
    I/O failure returns an empty list so the hot path degrades to
    ``connected_at`` ordering.

    Returns a list of IPv4 dotted-quad strings (deduplicated, order
    preserved). Empty when no gateways could be read.
    """
    gateways: list[str] = []
    seen: set[str] = set()
    route_path = Path("/proc/net/route")
    try:
        if not route_path.exists():
            return []
        for line in route_path.read_text().splitlines()[1:]:
            fields = line.split()
            if len(fields) < 3:
                continue
            # /proc/net/route gateway is a little-endian hex IPv4. A
            # non-zero gateway with the default-route destination
            # (0.0.0.0) is the interface's default gateway.
            destination_hex = fields[1]
            gateway_hex = fields[2]
            if gateway_hex == "00000000":
                continue
            if destination_hex != "00000000":
                # Only default routes give us the egress gateway; per-subnet
                # routes are not what we want for the NAT-source hint.
                continue
            try:
                gw_int = int(gateway_hex, 16)
            except ValueError:
                continue
            # Little-endian: reverse the four bytes.
            octets = [
                (gw_int >> 0) & 0xFF,
                (gw_int >> 8) & 0xFF,
                (gw_int >> 16) & 0xFF,
                (gw_int >> 24) & 0xFF,
            ]
            ip = ".".join(str(o) for o in octets)
            if ip != "0.0.0.0" and ip not in seen:
                seen.add(ip)
                gateways.append(ip)
    except Exception as exc:  # noqa: BLE001 — hint-only, must never raise
        logger.debug(
            "[CONFIG] Bridge-gateway auto-detect failed (hint only): %s",
            redact_exception_text(exc),
        )
        return []
    return gateways


def get_log_level_from_env() -> str:
    """Get log level from environment variable or default to INFO."""
    return os.environ.get("LOG_LEVEL", "INFO").upper()


def set_log_level(level: str) -> None:
    """Set the logging level for all loggers dynamically."""
    level_upper = level.upper()

    # Validate log level
    valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    if level_upper not in valid_levels:
        logger.warning("[CONFIG] Invalid log level '%s', using INFO", level)
        level_upper = "INFO"

    # Get numeric level
    numeric_level = getattr(logging, level_upper)

    # Set root logger level
    logging.getLogger().setLevel(numeric_level)

    # Set level for all existing loggers, but keep noisy third-party
    # loggers (e.g. sqlalchemy.engine) at WARNING to avoid flooding
    # the console and ring buffer with SQL dumps.
    _NOISY_LOGGERS = {"sqlalchemy", "httpcore", "httpx"}
    for logger_name in logging.root.manager.loggerDict:
        if any(logger_name.startswith(prefix) for prefix in _NOISY_LOGGERS):
            continue
        logger_obj = logging.getLogger(logger_name)
        logger_obj.setLevel(numeric_level)

    logger.info("[CONFIG] Log level set to %s", level_upper)


def _current_settings():
    """The settings the SSRF chokepoint reads the outbound mode from.

    A named function, not ``get_settings`` itself, so the name is looked up
    on every call and a patched ``config.get_settings`` is seen. Registered
    from here because the chokepoint imports nothing from ECM (no import
    cycle through it; bead 8mpbh).
    """
    return get_settings()


register_settings_reader(_current_settings)

"""
Stream Prober service.
Uses ffprobe to extract stream metadata and stores results in SQLite.
Supports both scheduled and on-demand probing.
"""
import asyncio
import json
import logging
import math
import shutil
import tempfile
import time
from collections import deque
from datetime import datetime, timedelta
from fractions import Fraction
from numbers import Real
from typing import Any, Awaitable, Callable, Optional
from pathlib import Path
import os
import re

import journal
import journal_residue
from dispatcharr_client import classify_live_status_failure
from log_utils import redact_exception, redact_exception_text, stored_exception_text
from operator_names import (
    UNNAMED_CHANNEL, UNNAMED_M3U_ACCOUNT, UNNAMED_STREAM, UNREAD_M3U_ACCOUNT, UNREAD_STREAM,
    display_name, name_phrase,
)
import safe_regex

import httpx
from security.ssrf import (
    DNSResolutionError,
    SchemeDowngrade,
    SSRFError,
)
from security.stream_outbound import (
    DIRECT_FORMAT_WHITELIST,
    RELAY_FORMAT_WHITELIST,
    RETRYABLE_STREAM_HTTP_STATUSES,
    M3UAccountSource,
    input_io_timeout,
    is_retryable_stream_failure,
    served_from_public_address,
    stream_media_source,
    stream_request,
    validated_subprocess_input,
)

from database import get_session
import hls_playlist
from media_bitrate import BitrateSample, TsMediaBitrateEstimator
from models import StreamStats
from resdet_lock import RESDET_PIPELINE_LOCK_PATH, ResdetLockError, ResdetPipelineLock
from stream_user_agent import StreamUserAgentError, StreamUserAgentResolver
import safe_detail as _safe_detail
from smart_sort_evaluator import (
    DEFAULT_FAILED_STREAM_SORT_ORDER,
    TIE_ORDER_CURRENT,
    PointRule,
    StreamFacts,
    append_health_categories,
    health_deprioritization_category,
    health_deprioritization_label,
    health_deprioritization_reason,
    sort_streams,
    stream_metadata_criteria,
)

logger = logging.getLogger(__name__)

# The operator-safe exception list, its probe exception classes and the two
# detail helpers were defined here before they moved to the leaf module
# safe_detail. This module uses them, and callers and tests still read them
# from stream_prober, so they are bound here as the same objects.
OPERATOR_SAFE_EXCEPTION_TYPES = _safe_detail.OPERATOR_SAFE_EXCEPTION_TYPES
SSRF_REFUSAL_OPERATOR_TEXT = _safe_detail.SSRF_REFUSAL_OPERATOR_TEXT
ProbeNetworkRouteError = _safe_detail.ProbeNetworkRouteError
ProbeRelayPolicyError = _safe_detail.ProbeRelayPolicyError
ProbeStreamContentError = _safe_detail.ProbeStreamContentError
ResolutionDetectionError = _safe_detail.ResolutionDetectionError
log_safe_detail = _safe_detail.log_safe_detail
operator_safe_detail = _safe_detail.operator_safe_detail

PROBE_NETWORK_ROUTE_GUIDANCE = (
    "Provider connection failed from the ECM container. Raw stream probes do "
    "not use Dispatcharr's proxy; give ECM the same VPN or network route."
)


NETWORK_FAILURE_MARKERS = (
    "timed out", "timeout", "connection refused", "connection to",
    "network is unreachable", "no route to host", "name or service not known",
)


class _TransientProbeError(RuntimeError):
    """A retryable subprocess diagnostic, without provider text."""


PROBE_RETRYABLE_HTTP_STATUSES = RETRYABLE_STREAM_HTTP_STATUSES


PROBE_PROTOCOL_REFUSED = (
    "FFmpeg refused a stream resource protocol (protocol not on whitelist)"
)
PROBE_SEGMENT_TYPE_REFUSED = (
    "FFmpeg refused an HLS segment type (segment extension not allowed)"
)
PROBE_SEGMENT_NOT_MEDIA = (
    "Provider served a segment that is not the expected media type"
)
PROBE_FORMAT_REFUSED = (
    "Stream format not probed: ECM probes HLS, MPEG-TS and common media containers"
)
# FFmpeg's message when an input's format is not on RELAY_FORMAT_WHITELIST /
# DIRECT_FORMAT_WHITELIST (bead 043iy). Also read by the playback probe.
FFMPEG_FORMAT_REFUSED_RE = re.compile(r"^(?:\[[^\]\n]*\] )?Format not on whitelist '", re.M)
# (FFmpeg's own message shape, fixed ECM message, exception type). Matched per
# line, after the context-pointer noise below is removed, so provider text
# elsewhere in a line cannot select a category. Deterministic: never retried.
_FFPROBE_DIAGNOSTIC_CATEGORIES = (
    (
        re.compile(r"^(?:\[[^\]\n]*\] )?Protocol '[a-z0-9+.-]+' not on whitelist '", re.M),
        PROBE_PROTOCOL_REFUSED,
        ProbeRelayPolicyError,
    ),
    (
        # The relay URL itself has already been replaced by whitespace.
        re.compile(r"^\[hls \] URL \s*(?:\S+\s+)?is not in allowed_segment_extensions\b", re.M),
        PROBE_SEGMENT_TYPE_REFUSED,
        ProbeRelayPolicyError,
    ),
    (
        re.compile(
            r"^\[hls \] detected format \S+ extension \S+ mismatches allowed extensions in url ",
            re.M,
        ),
        PROBE_SEGMENT_NOT_MEDIA,
        ProbeStreamContentError,
    ),
    (
        FFMPEG_FORMAT_REFUSED_RE,
        PROBE_FORMAT_REFUSED,
        ProbeRelayPolicyError,
    ),
)
# Digits in relay tokens and FFmpeg's "[hls @ 0x...]" context pointers are
# random; removed before status-code matching so they cannot read as a 502.
_PROBE_DIAGNOSTIC_NOISE_RE = re.compile(
    r"http://127\.0\.0\.1:\d+/resource/[0-9a-f]+(?:\.[0-9a-z]+)?| @ 0x[0-9a-f]+"
)


# GH-1062: probe failures that say nothing about the stream itself: ECM's own
# outbound URL policy (SSRFError, including its DNSResolutionError subclass), a
# failed or malformed Dispatcharr settings/UA/stream read
# (StreamUserAgentError), resdet failing after ffprobe already succeeded
# (ResolutionDetectionError), and FFmpeg refusing input under ECM's
# protocol/segment/format policy (ProbeRelayPolicyError, GH #1151). Matched by
# isinstance, through is_probe_stream_evidence (a permanent DNS failure is
# evidence). They are saved as PROBE_ECM_ERROR_STATUS, never as "failed": the
# strike count is left exactly as it was (bead enhancedchannelmanager-q7yir),
# so struck-stream cleanup, the struck filters and Smart Sort's failed category
# never act on them, and they never become ``alive: false`` in Dispatcharr.
PROBE_NON_STREAM_EVIDENCE_ERRORS: tuple = (
    SSRFError, StreamUserAgentError, ResolutionDetectionError, ProbeRelayPolicyError,
)

# probe_status for a probe that ECM could not complete for an ECM-side or
# Dispatcharr-side reason (PROBE_NON_STREAM_EVIDENCE_ERRORS). Distinct from
# "failed"/"timeout", which are evidence about the stream and count as strikes.
PROBE_ECM_ERROR_STATUS = "error"


def is_probe_stream_evidence(exc: BaseException) -> bool:
    """Whether a probe failure says something about the stream itself.

    False for PROBE_NON_STREAM_EVIDENCE_ERRORS, with one exception: a
    PERMANENT DNS failure (``DNSResolutionError.transient`` False: NXDOMAIN or
    no records, e.g. an expired or rotated provider domain) is a stream
    failure like a refused connection, so it strikes and may push
    ``alive: false``. A transient one (EAI_AGAIN after the outbound retries)
    is resolver trouble and stays ECM-side.
    """
    if isinstance(exc, DNSResolutionError):
        return not exc.transient
    return not isinstance(exc, PROBE_NON_STREAM_EVIDENCE_ERRORS)


class ProbeScopeError(ValueError):
    """The requested channel-group scope cannot be resolved safely.

    Fixed text plus the operator's own group name, so a failed run's stored
    error keeps it (enhancedchannelmanager-f88y3.14); every other run failure
    stores only ``stored_exception_text``.
    """


class ProbeRunStopped(RuntimeError):
    """A probe run stopped early on a cause that affects every stream.

    The message is fixed text (``PROBE_LIVE_STATUS_STOPPED_PREFIX`` plus a
    ``dispatcharr_client.LIVE_STATUS_DETAILS`` entry), so a failed run stores it.
    """


def _stored_probe_failure(error: BaseException) -> str:
    """The text a failed probe run stores in its history and result."""
    if isinstance(error, ProbeScopeError):
        return str(error)  # stored-exception-text: ProbeScopeError is fixed text plus the operator's own group name
    if isinstance(error, ProbeRunStopped):
        return str(error)  # stored-exception-text: ProbeRunStopped is fixed text
    return stored_exception_text(error)


# Leads the one reason a run gives every stream it did not probe after
# Dispatcharr's live status page turned ECM away (enhancedchannelmanager-f2pw9).
PROBE_LIVE_STATUS_STOPPED_PREFIX = "Stream probing stopped: "


def probe_run_summary(total: int, ok: int, failed: int, skipped: int) -> str:
    """Counts for a probe run that always add up to ``total``.

    Streams the run never reached (it was cancelled or stopped before starting
    them) are named as "not started" instead of silently dropping out.

    Args:
        total: Streams the run was asked to probe.
        ok: Streams probed successfully.
        failed: Streams probed and failed.
        skipped: Streams skipped without a measurement.

    Returns:
        ``"<total> stream(s): <ok> ok, <failed> failed, <skipped> skipped"``,
        plus ``", <n> not started"`` when the counts fall short of ``total``.
    """
    summary = f"{total} stream(s): {ok} ok, {failed} failed, {skipped} skipped"
    not_started = total - ok - failed - skipped
    if not_started > 0:
        summary += f", {not_started} not started"
    return summary


class ProbeCapacityError(RuntimeError):
    """Admission refused; messages are fixed text, not upstream diagnostics."""

    def __init__(self, message: str, *, retryable: bool = False, provider_scoped: bool = False,
                 wait_expired: bool = False, pacing: bool = False,
                 live_status_blocked: bool = False):
        super().__init__(message)
        self.retryable = retryable
        # Dispatcharr's live status page turned ECM away in a way retrying
        # cannot fix (redirect to a login page, 401, 403, 404). Never retryable.
        self.live_status_blocked = live_status_blocked
        # The provider account itself is busy (connections held by others,
        # rate-limit backoff, ramp), not an ECM-local limit or a failed read.
        self.provider_scoped = provider_scoped
        # Provider-scoped, but from ECM's own per-provider pacing (probe ramp,
        # overload backoff) rather than viewers: a shortened provider wait
        # never cuts it off (see _wait_for_probe_capacity).
        self.pacing = pacing
        # True when the wait ran out while the provider account was busy.
        self.wait_expired = wait_expired


PROBE_DEFERRED_REASON = "Probe deferred: provider capacity was unavailable or could not be verified; see skipped stream reasons"


# Provider portals can redirect onto HTTP media edges. Four probe paths use this
# explicit waiver; direct previews have their own policy (GH995). Other SSRF
# checks remain enforced by tests/security/test_probe_scheme_downgrade.py.
PROBE_SCHEME_DOWNGRADE = SchemeDowngrade.ALLOW_STREAM_PROBE



def _served_url(response, requested: str) -> str:
    """The URL a response was served from after redirects (relative URIs resolve against it)."""
    extensions = getattr(response, "extensions", None) or {}
    return str(extensions.get("ssrf_logical_url", requested))


def _keep_playlist_bytes(kept: bytearray | None, chunk: bytes) -> bytearray | None:
    """Keep a bitrate-sample body while it may still be an HLS playlist.

    None once the body cannot be one (it does not start ``#EXTM3U``, which a
    TS stream rules out on its first chunk) or is larger than
    ``hls_playlist.MAX_PLAYLIST_BYTES``.
    """
    if kept is None:
        return None
    kept += chunk
    if len(kept) > hls_playlist.MAX_PLAYLIST_BYTES:
        return None
    head = bytes(kept[:64]).removeprefix(b"\xef\xbb\xbf").lstrip()
    if len(head) >= len(b"#EXTM3U") and not head.startswith(b"#EXTM3U"):
        return None
    return kept


def _log_hls_request_failure(what: str, exc: BaseException) -> None:
    """Log an HLS request failure without the URL (only ECM's own guard text)."""
    detail = log_safe_detail(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        detail = f"HTTP {exc.response.status_code}"
    if detail is not None:
        logger.warning("[STREAM-PROBE] HLS %s request failed (%s): %s", what, type(exc).__name__, detail)
    else:
        logger.warning("[STREAM-PROBE] HLS %s request failed (%s)", what, type(exc).__name__)


# Default configuration
DEFAULT_PROBE_TIMEOUT = 30  # seconds
BITRATE_SAMPLE_DURATION = 8  # seconds to sample stream for bitrate measurement
# GH-1029: a media-time bitrate needs at least this much media (or the whole
# configured sample, if shorter). The reporter found 3 s of media within 8% of
# truth on 9 of 10 streams but -51% on the tenth.
MIN_BITRATE_MEDIA_SECONDS = 5.0
# Bead 0m06f.6.4: the sample stops once its whole-GOP span (keyframe to
# keyframe, as TsMediaBitrateEstimator.window_seconds measures it) covers the
# sample duration, the issue's ">= 10 s of complete GOPs". A live join lands
# mid-GOP, so stopping at the raw span measured less than that. At most
# this much media beyond the duration is read to get there (a long GOP), and
# the wall-clock deadline still applies.
BITRATE_ALIGN_EXTRA_SECONDS = 5.0

# GH-1056, bead q8gcm: a TS bitrate sample is "stalled" when, for at least
# STALL_SILENCE_SECONDS, no bytes arrived AND a player that started at the
# first video data would have had nothing left to show (it had played every
# second of video received; see TsMediaBitrateEstimator.playback_seconds).
# That is the reporter's "burst, then nothing". It is a silence rule, not a
# throughput rule (the 0.18.2-0152 rule was "3 s behind and under 50% of real
# time"), so ECM-side slowness does not trip it:
#
# * Slow but continuous delivery (overlapping parallel probes, 4K over a
#   constrained line or VPN) never goes silent, however far behind it falls.
# * Reads are unbuffered (BITRATE_READ_SIZE), so a low-bitrate stream is not
#   held back until a 64 KiB buffer fills: at 130 kbps that took 4 s.
# * Time the event loop was blocked (LoopLagWatch) is not counted as silence:
#   the bytes were in the socket buffer, ECM just was not reading. A
#   settings save may block the loop for up to 5 s (config.py), longer than
#   the threshold.
# * A provider that bursts and then sends large chunks several seconds apart
#   keeps a player ahead of each gap, so it is never flagged.
#
# Silence means no VIDEO bytes (review M3): null packets, repeated PAT/PMT
# or audio alone keep a connection busy without giving a player anything to
# show, as from a restreamer whose upstream died or an encoder whose picture
# froze while its audio runs on. Video on any PID counts (a PMT change or
# a remux can move it mid-sample); after such a move the sample is never
# judged slow, since the measured PID's playback time stops advancing.
#
# The approximations all err toward not flagging, on purpose while
# Deprioritize Stalled Streams is off by default: a frame is held up to
# 10 s (PLAYBACK_HOLD_TICKS), the last frame is credited one more frame
# step, all loop lag since the last video counts against the silence, and
# a stream that sends one frame and then nothing is never judged.
#
# Why 3 s: a player freezes for the whole dry part of the silence, and 3 s
# also covers a player that buffers less than 3 s before it starts (VLC's
# default network cache is 1 s), the start-up allowance the 0152 rule used. The
# reporter's stream B (3 s of media in a burst 1.6 s after connecting, then
# nothing) is dry for about 5.4 s of the shortest sample setting (10 s), so it
# is still caught with room for a slower connect. Only measured while the
# sample runs; never for HLS, a body without MPEG-TS timestamps, or after the
# timestamps fragment (TsMediaBitrateEstimator.timed).
STALL_SILENCE_SECONDS = 3.0
# Bead q8gcm review M1: a short TS sample whose video, by the end of the
# sample, covers under SLOW_REALTIME_FRACTION of the wall seconds since the
# first video data, at least SLOW_DEFICIT_SECONDS behind, is "slow". It is
# the 0152 stall test, kept for one job only: a short sample from such a
# provider stores no bitrate (it ranks unmeasured, as it did in 0157). It
# never sets the stall flag; that needs silence.
SLOW_DEFICIT_SECONDS = 3.0
SLOW_REALTIME_FRACTION = 0.5
# Unbuffered reads for the bitrate sample: httpx's ``aiter_bytes(None)``
# yields each network read as it arrives (httpcore reads at most 64 KiB),
# where a chunk size makes it wait until that many bytes have arrived.
BITRATE_READ_SIZE = None
# How often LoopLagWatch checks that the event loop is running.
LOOP_WATCH_INTERVAL_SECONDS = 0.1
# GH-1056 review L2: "burst evidence" in a bitrate sample. At some point the
# media received was at least BURST_REALTIME_FACTOR times the wall seconds
# since the first video data, once at least BURST_MIN_MEDIA_SECONDS of media
# had arrived: the provider delivered faster than real time, so ffprobe,
# reading the same start of the stream, read a burst. A stream delivering at
# real time (a healthy slow connect) never shows it.
BURST_REALTIME_FACTOR = 2.0
BURST_MIN_MEDIA_SECONDS = 1.0
# Shortest first-byte-to-end window for which download throughput is reported.
MIN_THROUGHPUT_WINDOW_SECONDS = 0.5
# Bead 0m06f.6.8: HLS segment sampling stops between chunks at the same
# deadline as a TS sample (bitrate_sample_duration after the request started).
# A server that stalls mid-chunk is cut off this long after that deadline, in
# real time, matching the TS read-timeout slack.
HLS_DEADLINE_GRACE_SECONDS = 5.0


def _sample_has_enough_media(estimator: TsMediaBitrateEstimator, target: float) -> bool:
    """True once a bitrate sample may stop reading: ``target`` seconds of whole
    GOPs, or ``BITRATE_ALIGN_EXTRA_SECONDS`` more media than that (bead 0m06f.6.4)."""
    media_seconds = estimator.media_seconds
    if media_seconds < target:
        return False
    return (
        media_seconds >= target + BITRATE_ALIGN_EXTRA_SECONDS
        or estimator.window_seconds >= target
    )


# Restrict ffprobe/ffmpeg to safe network protocols only — blocks file://, data://,
# concat:, subfile:, etc. URLs fed to these invocations come from Dispatcharr stream
# rows, which an attacker who can write a stream URL could otherwise weaponise for
# local-file exfiltration or DoS on the ECM host. Matches the whitelist used in
# backend/routers/stream_preview.py.
#
# FFPROBE_PROTOCOL_WHITELIST is for direct inputs only, which are UDP, RTP and
# RTMP (validate_stream_subprocess_url rejects every other direct scheme): RTMP
# runs over tcp, RTP over udp. HTTP(S) inputs always use the loopback relay and
# RELAY_PROTOCOL_WHITELIST, where ECM terminates TLS (GH-106) and crypto
# decrypts AES-128 HLS segments (bead enhancedchannelmanager-043iy).
FFPROBE_PROTOCOL_WHITELIST = "tcp,udp,rtp,rtmp"
RELAY_PROTOCOL_WHITELIST = "http,tcp,crypto"
RESDET_MAX_WIDTH = 4096
RESDET_MAX_HEIGHT = 2160
RESDET_MAX_PIXELS = 8_847_360
RESDET_FRAME_MAX_BYTES = RESDET_MAX_PIXELS * 3 // 2 + 8192
RESDET_OUTPUT_MAX_BYTES = 64

# Most streams one probe run lets inside probe admission at once, across all
# M3U accounts (capacity wait plus media): probe-all, bulk probe-by-IDs and
# Black Screen Scan. Each stream inside admission makes at most one Dispatcharr
# request at a time, so 10 is half the shared Dispatcharr client's 20
# connections and leaves the rest of ECM room (GH #1074). When several
# accounts have work, one account gets at most half of it; see
# StreamProber.account_worker_limit. It also caps media concurrency in those
# runs: a max_concurrent_probes above 10 gives at most 10 there.
PROBE_MAX_IN_FLIGHT = 10

# Provider-scoped refusals that come from ECM's own per-provider pacing (the
# probe-all ramp and its failure backoff), not from viewers holding the
# provider's connections. A wait that runs out on one of these never marks an
# account saturated (see StreamProber.wait_expired_on_viewers).
PROBE_BACKOFF_REASON = "Probe skipped: provider is in rate-limit backoff"
PROBE_RAMP_FULL_REASON = "Probe skipped: provider probe ramp capacity is full"

# GH #1304, bead qllls: the single-stream probe (POST /api/stream-stats/probe/
# {id}, MCP probe_single_stream) answers inside the HTTP request, so it is
# bounded by ECM's request budget (ECM_REQUEST_TIMEOUT_SECONDS). Past that
# budget the caller got a 504 while the probe ran on and kept its capacity
# slot, so the NEXT single probe waited behind it and 504'd in turn: with
# Max Concurrent 1 that is roughly every other call. The bulk probe runs in
# the background and has no such budget, which is why it succeeded on the
# same streams.
#
# The single probe's own limit is the time its configured phases may take
# (probe timeout, bitrate sample, and the optional resolution and black
# screen passes) plus SINGLE_PROBE_MARGIN_SECONDS, and never more than the
# request budget less SINGLE_PROBE_REQUEST_HEADROOM_SECONDS, which leaves time
# to cancel the probe, join its media cleanup and answer.
SINGLE_PROBE_MARGIN_SECONDS = 5.0
SINGLE_PROBE_REQUEST_HEADROOM_SECONDS = 3.0
# Shortest limit: one chance to be admitted and read the stream.
SINGLE_PROBE_MIN_SECONDS = 1.0
# After the limit, how long the answer waits for the cancelled probe's media
# cleanup; inside SINGLE_PROBE_REQUEST_HEADROOM_SECONDS.
SINGLE_PROBE_CLEANUP_WAIT_SECONDS = 2.0
# How long a single probe waits for a probe slot, at most (the configured
# capacity wait, default 300 s, is for background runs). Busy past this, it
# returns its named capacity skip at once instead of holding the request.
SINGLE_PROBE_CAPACITY_WAIT_SECONDS = 5


def _retrieve_probe_outcome(task: asyncio.Task) -> None:
    """Consume a cancelled single probe's outcome so none goes unretrieved."""
    if not task.cancelled():
        task.exception()


def single_probe_timeout_reason(seconds: float) -> str:
    """The fixed text a single-stream probe returns when it runs out of time."""
    return (
        f"Probe timed out: not finished within the {seconds:g}-second "
        "single-stream probe limit. The earlier result for this stream is "
        "kept; the bulk probe has no such limit."
    )

# Per-account ramp-up configuration
RAMP_INITIAL_LIMIT = 1         # Start each account at 1 concurrent probe
RAMP_INCREMENT = 1             # Increase allowed concurrency by 1 after each successful window
RAMP_SUCCESS_WINDOW = 3        # Consecutive successes at current level before ramping up
RAMP_FAILURE_HOLD_SECONDS = 10 # Seconds to hold an account after a probe failure
RAMP_FAILURE_REDUCTION = 1     # Reduce current_limit by this on failure (min 1)
RAMP_UNLIMITED_CAP = 4         # For accounts with max_streams=0 (unlimited), cap ramp here

# Probe history persistence
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
PROBE_HISTORY_FILE = CONFIG_DIR / "probe_history.json"


def check_ffprobe_available() -> bool:
    """Check if ffprobe is available on the system."""
    return shutil.which("ffprobe") is not None


def extract_m3u_account_id(m3u_account):
    """Extract M3U account ID from stream data.

    Handles both formats:
    - Direct ID: m3u_account = 3
    - Nested object: m3u_account = {"id": 3, "name": "..."}

    Args:
        m3u_account: The m3u_account field from stream data

    Returns:
        The M3U account ID (int) or None
    """
    logger.debug("[STREAM-PROBE-M3U] Raw m3u_account value: %r (type: %s)", m3u_account, type(m3u_account).__name__)
    if m3u_account is None:
        return None
    if isinstance(m3u_account, dict):
        extracted_id = m3u_account.get("id")
        logger.debug("[STREAM-PROBE-M3U] Extracted ID from dict: %s", extracted_id)
        return extracted_id
    logger.debug("[STREAM-PROBE-M3U] Returning direct value: %s", m3u_account)
    return m3u_account


def _normalized_number(value, *, parse_string: bool = False) -> int | float | None:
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


# Stored FPS precision. Three places keep 24000/1001 distinct from 24 and from
# 23.98 while staying inside StreamStats.fps (String(20)).
FPS_DECIMAL_PLACES = 3
# Log (debug) when r_frame_rate and avg_frame_rate differ by more than this
# fraction of the average, so odd streams can be diagnosed (GH-1028).
FPS_DIVERGENCE_LOG_RATIO = 0.01
# A rate above this is treated as unusable, like 0/0 (review L-1).
MAX_PLAUSIBLE_FPS = 300
_FRAME_RATE_PATTERN = re.compile(r"(\d{1,12})/(\d{1,12})")


def _parse_frame_rate(value) -> Fraction | None:
    """Parse an ffprobe ``N/D`` rate exactly; None when missing, zero or malformed.

    ffprobe writes rates as non-negative integer rationals and uses ``0/0`` for
    "unknown". Anything else (text, a bare number, a zero or negative value, a
    zero denominator) is unusable rather than an error.
    """
    if not isinstance(value, str):
        return None
    match = _FRAME_RATE_PATTERN.fullmatch(value.strip())
    if match is None:
        return None
    numerator, denominator = int(match.group(1)), int(match.group(2))
    if numerator <= 0 or denominator <= 0:
        return None
    rate = Fraction(numerator, denominator)
    if rate > MAX_PLAUSIBLE_FPS:
        return None  # e.g. 90000/1, a timebase misread as a rate
    return rate


def _resolution_height(resolution) -> int | None:
    if not isinstance(resolution, str):
        return None
    try:
        parts = resolution.split("x")
        return int(parts[1]) if len(parts) == 2 else None
    except (ValueError, IndexError) as exc:
        logger.debug(
            "[STREAM-PROBE] Suppressed resolution parse error: %s", redact_exception_text(exc)
        )
        return None


def _prober_stream_facts(
    stream_id: int,
    stat,
    stream_m3u_map: dict[int, int],
    m3u_account_priorities: dict[str, int],
    custom_stream_ids: set[int],
    catchup_stream_ids: set[int],
    stream_metadata_known_ids: set[int] | None = None,
) -> StreamFacts:
    stats_available = stat is not None
    m3u_account_id = stream_m3u_map.get(stream_id)
    metadata_known = (
        stream_metadata_known_ids is None
        or stream_id in stream_metadata_known_ids
    )
    m3u_known = stream_id in stream_m3u_map or metadata_known
    priority_key = str(m3u_account_id) if m3u_account_id is not None else "custom"
    status = getattr(stat, "probe_status", None) if stats_available else None
    black_screen = (
        getattr(stat, "is_black_screen", None) if stats_available else None
    )
    low_fps = getattr(stat, "is_low_fps", None) if stats_available else None
    low_bitrate = getattr(stat, "is_low_bitrate", None) if stats_available else None
    unstable = getattr(stat, "is_unstable", None) if stats_available else None
    stalled = getattr(stat, "is_stalled", None) if stats_available else None
    return StreamFacts(
        stream_id=stream_id,
        probe_succeeded=status == "success",
        probe_stats_available=stats_available,
        resolution_height=_resolution_height(getattr(stat, "resolution", None)),
        video_bitrate=_normalized_number(getattr(stat, "video_bitrate", None)),
        bitrate=_normalized_number(getattr(stat, "bitrate", None)),
        bitrate_measured=(
            stats_available and getattr(stat, "bitrate_media_seconds", None) is not None
        ),
        framerate=_normalized_number(getattr(stat, "fps", None), parse_string=True),
        video_codec=getattr(stat, "video_codec", None),
        m3u_priority=(
            _normalized_number(m3u_account_priorities.get(priority_key, 0))
            if m3u_known
            else None
        ),
        audio_channels=_normalized_number(getattr(stat, "audio_channels", None)),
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


def smart_sort_streams(
    stream_ids: list[int],
    stats_map: dict,
    stream_m3u_map: dict[int, int] = None,
    stream_sort_priority: list[str] = None,
    stream_sort_enabled: dict[str, bool] = None,
    m3u_account_priorities: dict[str, int] = None,
    deprioritize_failed_streams: bool = True,
    deprioritize_black_screen: bool = True,
    deprioritize_low_fps: bool = True,
    failed_stream_sort_order: list[str] = None,
    channel_name: str = "unknown",
    custom_stream_ids: set[int] | None = None,
    catchup_stream_ids: set[int] | None = None,
    stream_sort_strategy: str = "priority",
    stream_sort_point_rules: tuple[PointRule, ...] = (),
    stream_metadata_known_ids: set[int] | None = None,
    deprioritize_low_bitrate: bool = False,
    deprioritize_unstable: bool = False,
    deprioritize_stalled: bool = False,
    stream_sort_tie_order: str = TIE_ORDER_CURRENT,
) -> list[int]:
    """
    Pure function — sort stream IDs by quality/priority criteria.

    Args:
        stream_ids: The channel's stream IDs in their current order. With
            ``stream_sort_tie_order="current_order"`` streams that tie on
            every chosen criterion keep this order (GH #1065), so pass the
            channel's list as-is, never a set-derived list.
        stats_map: Map of stream_id -> StreamStats
        stream_m3u_map: Map of stream_id -> m3u_account_id (for M3U priority sorting)
        stream_sort_priority: Priority order for sort criteria
        stream_sort_enabled: Which criteria are enabled
        m3u_account_priorities: M3U account priorities (account_id_str -> priority)
        deprioritize_failed_streams: Whether to push failed streams to bottom
        deprioritize_black_screen: Whether to push black screen streams to bottom
            (only effective when deprioritize_failed_streams is also True)
        deprioritize_low_fps: Whether to push low FPS streams to bottom
            (only effective when deprioritize_failed_streams is also True)
        failed_stream_sort_order: Order of deprioritized categories (first = sorted higher)
        channel_name: Channel name for logging purposes
        custom_stream_ids: Set of stream IDs that are operator-added custom streams
            (Dispatcharr ``is_custom == True``). Drives the ``custom_streams``
            criterion. When None/omitted the criterion is inert (scores 0
            everywhere) so callers that don't supply it degrade gracefully.
        stream_sort_tie_order: How streams that tie on every chosen
            criterion are ordered: ``"current_order"`` (keep ``stream_ids``
            order) or ``"stream_id"`` (ascending ID; bead ghevq).
    """
    if stream_m3u_map is None:
        stream_m3u_map = {}
    if custom_stream_ids is None:
        custom_stream_ids = set()
    if catchup_stream_ids is None:
        catchup_stream_ids = set()
    if stream_sort_priority is None:
        stream_sort_priority = [
            "resolution", "bitrate", "framerate", "video_codec", "m3u_priority",
            "audio_channels", "custom_streams", "catchup",
        ]
    if stream_sort_enabled is None:
        stream_sort_enabled = {
            "resolution": True,
            "bitrate": True,
            "framerate": True,
            "video_codec": False,
            "m3u_priority": False,
            "audio_channels": False,
            "custom_streams": False,
            "catchup": False,
        }
    if m3u_account_priorities is None:
        m3u_account_priorities = {}
    if failed_stream_sort_order is None:
        failed_stream_sort_order = list(DEFAULT_FAILED_STREAM_SORT_ORDER)

    active_criteria = [
        criterion
        for criterion in stream_sort_priority
        if stream_sort_enabled.get(criterion, False)
    ]
    safe_name = str(channel_name).replace("\n", "").replace("\r", "")
    if stream_sort_strategy == "priority" and not active_criteria:
        logger.warning(
            "[STREAM-PROBE-SORT] Channel '%s': no criteria enabled in Settings → Smart Sort; "
            "only health categories can move streams; ties follow the tie order (%s)",
            safe_name, stream_sort_tie_order,
        )
    logger.info("[STREAM-PROBE-SORT] Channel '%s': Sorting %s streams", safe_name, len(stream_ids))
    logger.info("[STREAM-PROBE-SORT] Sort config: priority=%s, enabled=%s", stream_sort_priority, stream_sort_enabled)
    logger.info("[STREAM-PROBE-SORT] Active criteria (in order): %s", active_criteria)
    logger.info("[STREAM-PROBE-SORT] Deprioritize failed streams: %s", deprioritize_failed_streams)
    if deprioritize_failed_streams:
        logger.info("[STREAM-PROBE-SORT] Failed stream sort order: %s", failed_stream_sort_order)

    facts = [
        _prober_stream_facts(
            stream_id,
            stats_map.get(stream_id),
            stream_m3u_map,
            m3u_account_priorities,
            custom_stream_ids,
            catchup_stream_ids,
            stream_metadata_known_ids if stream_sort_strategy == "points" else None,
        )
        for stream_id in stream_ids
    ]
    sorted_ids = sort_streams(
        facts,
        strategy=stream_sort_strategy,
        priority_criteria=active_criteria,
        point_rules=stream_sort_point_rules,
        deprioritize_failed=deprioritize_failed_streams,
        deprioritize_black_screen=deprioritize_black_screen,
        deprioritize_low_fps=deprioritize_low_fps,
        deprioritize_low_bitrate=deprioritize_low_bitrate,
        deprioritize_unstable=deprioritize_unstable,
        deprioritize_stalled=deprioritize_stalled,
        failed_stream_sort_order=failed_stream_sort_order,
        tie_order=stream_sort_tie_order,
    )

    # Log the final sorted order
    logger.info("[STREAM-PROBE-SORT] Channel '%s' sorted order:", channel_name)
    for idx, stream_id in enumerate(sorted_ids):
        stat = stats_map.get(stream_id)
        stream_name = stat.stream_name if stat else f"Stream {stream_id}"
        status = stat.probe_status if stat else "no_stats"
        res = stat.resolution if stat else "?"
        logger.info("[STREAM-PROBE-SORT]   #%s: %s (id=%s, status=%s, res=%s)", idx+1, stream_name, stream_id, status, res)

    return sorted_ids


_PIN_NOTE = " (auto-sync master stream kept first)"


def _stream_identity_from(streams_data) -> dict[int, tuple]:
    """``{stream_id: (m3u_account, channel_group)}`` from by-ids rows."""
    identity: dict[int, tuple] = {}
    for s in streams_data or []:
        sid = s.get("id")
        if sid is None:
            continue
        group = s.get("channel_group")
        if isinstance(group, dict):
            group = group.get("id")
        identity[int(sid)] = (
            extract_m3u_account_id(s.get("m3u_account")),
            group if isinstance(group, int) and not isinstance(group, bool) else None,
        )
    return identity


def _event_sync_pin_split(
    channel: dict,
    stream_ids: list[int],
    pins: dict[int, set[int]],
    stream_identity: dict,
    channel_name: str,
) -> tuple[list[int], list[int]] | None:
    """Split a channel's streams into ``(pinned, sortable)`` (bead q0iva).

    A channel in the master channel group of an Event Sync rule whose
    effective ``pin_master_stream_first`` is on keeps its auto-sync master
    stream first, identified exactly as Channel Pipeline Pass 3.5 does.
    A channel in that group that is clearly NOT a master channel (not
    Dispatcharr auto-created, e.g. a manual channel, or every stream's
    details read and none from the owner account in the master stream
    groups, e.g. channels an override target collects from other source
    groups) is sorted as before. Returns None only when it cannot tell
    (no owner account, ambiguous, or a stream's details could not be
    read): the caller then leaves the channel's order unchanged.
    """
    groups = pins.get(channel.get("channel_group_id"))
    if groups is None:
        return [], list(stream_ids)
    from channel_pipeline_engine import (
        MASTER_FOUND,
        MASTER_NONE,
        MASTER_NOT_AUTO_CREATED,
        _classify_event_sync_master_stream,
    )

    master_sid, code, reason = _classify_event_sync_master_stream(
        channel, stream_ids, groups, stream_identity, {},
    )
    if code in (MASTER_NOT_AUTO_CREATED, MASTER_NONE):
        return [], list(stream_ids)
    if code != MASTER_FOUND:
        logger.info(
            "[STREAM-PROBE-SORT] Channel '%s': auto-reorder skipped, "
            "auto-sync master stream not identifiable (%s); order left "
            "unchanged", channel_name, reason,
        )
        return None
    return [master_sid], [sid for sid in stream_ids if sid != master_sid]


def _priority_deprioritized_streams(
    sorted_stream_ids: list[int],
    stats_map: dict,
    sort_settings: dict,
    stream_m3u_map: dict[int, int],
    custom_stream_ids: set[int],
    catchup_stream_ids: set[int],
    stream_metadata_known_ids: set[int],
) -> list[dict]:
    deprioritized = []
    for stream_id in sorted_stream_ids:
        stat = stats_map.get(stream_id)
        facts = _prober_stream_facts(
            stream_id,
            stat,
            stream_m3u_map,
            sort_settings["m3u_account_priorities"],
            custom_stream_ids,
            catchup_stream_ids,
            (
                stream_metadata_known_ids
                if sort_settings["stream_sort_strategy"] == "points"
                else None
            ),
        )
        category = health_deprioritization_category(
            facts,
            strategy=sort_settings["stream_sort_strategy"],
            deprioritize_failed=sort_settings["deprioritize_failed_streams"],
            deprioritize_black_screen=sort_settings["deprioritize_black_screen"],
            deprioritize_low_fps=sort_settings["deprioritize_low_fps"],
            deprioritize_low_bitrate=sort_settings.get("deprioritize_low_bitrate", False),
            deprioritize_unstable=sort_settings.get("deprioritize_unstable", False),
            deprioritize_stalled=sort_settings.get("deprioritize_stalled", False),
        )
        reason = health_deprioritization_reason(
            facts, category, getattr(stat, "probe_status", None)
        )
        if reason is None:
            continue
        deprioritized.append({
            "id": stream_id,
            "name": stat.stream_name if stat else UNREAD_STREAM,
            "reason": reason,
        })
    return deprioritized


class LoopLagWatch:
    """How long the event loop was blocked while a bitrate sample ran (bead q8gcm).

    A timer asks to run every ``interval`` seconds; however much later than
    that it actually runs, the loop was busy elsewhere and could not have
    read the stream either. ``lagged()`` is the total so far, in the loop's
    own (monotonic) seconds, including a block still in progress. The stall
    check subtracts it from a silence, so ECM's own stalls are not blamed on
    the provider.
    """

    def __init__(self, interval: float = LOOP_WATCH_INTERVAL_SECONDS) -> None:
        self._loop = asyncio.get_running_loop()
        self._interval = interval
        self._lagged = 0.0
        self._last = self._loop.time()
        self._handle = self._loop.call_later(interval, self._tick)

    def _overdue(self, now: float) -> float:
        return max(0.0, now - self._last - self._interval)

    def _tick(self) -> None:
        now = self._loop.time()
        self._lagged += self._overdue(now)
        self._last = now
        self._handle = self._loop.call_later(self._interval, self._tick)

    def lagged(self) -> float:
        return self._lagged + self._overdue(self._loop.time())

    def close(self) -> None:
        self._handle.cancel()


class StreamProber:
    """
    Background service that probes streams using ffprobe.
    Supports scheduled probing and on-demand single/batch probes.
    """

    def __init__(
        self,
        client,
        probe_timeout: int = DEFAULT_PROBE_TIMEOUT,
        user_timezone: str = "",  # IANA timezone name
        bitrate_sample_duration: int = 10,  # Duration in seconds to sample stream for bitrate (10, 20, or 30)
        parallel_probing_enabled: bool = True,  # Probe streams from different M3Us simultaneously
        max_concurrent_probes: int = 8,  # Max simultaneous probes when parallel probing is enabled (1-16)
        profile_distribution_strategy: str = "fill_first",  # How to distribute probes across profiles: fill_first, round_robin, least_loaded
        skip_recently_probed_hours: int = 0,  # Skip streams probed within last N hours (0 = always probe)
        refresh_m3us_before_probe: bool = True,  # Refresh all M3U accounts before starting probe
        auto_reorder_after_probe: bool = False,  # Automatically reorder streams in channels after probe completes
        probe_retry_count: int = 1,   # Retries on transient ffprobe failure (0 = no retry)
        probe_retry_delay: int = 2,   # Seconds between retries
        deprioritize_failed_streams: bool = True,  # Deprioritize failed streams in smart sort
        deprioritize_black_screen: bool = True,  # Deprioritize black screen streams in smart sort
        deprioritize_low_fps: bool = True,  # Deprioritize low FPS streams in smart sort
        black_screen_detection_enabled: bool = False,  # Run ffmpeg blackdetect after successful probe
        black_screen_sample_duration: int = 5,  # Seconds to sample for black screen detection (3-30)
        low_fps_threshold: int = 20,  # FPS below this value is considered "low FPS"
        stream_sort_priority: list[str] = None,  # Priority order for Smart Sort criteria
        stream_sort_enabled: dict[str, bool] = None,  # Which criteria are enabled for Smart Sort
        stream_fetch_page_limit: int = 200,  # Max pages when fetching streams (200 * 500 = 100K streams)
        m3u_account_priorities: dict[str, int] = None,  # M3U account priorities (account_id -> priority)
        failed_stream_sort_order: list[str] = None,  # Order of deprioritized categories (first = sorted higher)
        stream_sort_strategy: str = "priority",
        stream_sort_point_rules: tuple[PointRule, ...] = (),
        use_resdet_for_resolution: bool = False,
        _resdet_lock_path: Path = RESDET_PIPELINE_LOCK_PATH,
        low_bitrate_threshold: float = 1.0,
        deprioritize_low_bitrate: bool = False,
        probe_capacity_wait_timeout: int = 300,
        playback_reconnect_threshold: float = 4.0,
        playback_start_failure_threshold: int = 2,
        deprioritize_unstable: bool = False,
        deprioritize_stalled: bool = False,
        stream_sort_tie_order: str = TIE_ORDER_CURRENT,  # How Smart Sort orders tied streams (bead ghevq)
    ):
        self.client = client
        self.probe_timeout = probe_timeout
        self.use_resdet_for_resolution = use_resdet_for_resolution
        self._resdet_lock_path = _resdet_lock_path
        self.user_timezone = user_timezone
        self.bitrate_sample_duration = bitrate_sample_duration
        # Wall clock for the bitrate sample's time cap and throughput figure.
        # Monotonic so a system clock step cannot stretch or cut a sample.
        self._bitrate_clock: Callable[[], float] = time.monotonic
        # Waits for the next chunk until the sample's wall-clock deadline, so a
        # provider that stops sending is cut off on time (GH-1056). Tests
        # substitute a version that advances their fake clock.
        self._bitrate_wait_for = asyncio.wait_for
        # Measures event-loop blocking during a bitrate sample so it is not
        # read as provider silence (bead q8gcm). Tests substitute a fake.
        self._bitrate_loop_watch: Callable[[], LoopLagWatch] = LoopLagWatch
        self.parallel_probing_enabled = parallel_probing_enabled
        self.max_concurrent_probes = max(1, min(16, max_concurrent_probes))  # Clamp to 1-16
        self.profile_distribution_strategy = profile_distribution_strategy
        self.probe_capacity_wait_timeout = probe_capacity_wait_timeout
        self.skip_recently_probed_hours = skip_recently_probed_hours
        self.refresh_m3us_before_probe = refresh_m3us_before_probe
        self.auto_reorder_after_probe = auto_reorder_after_probe
        self.probe_retry_count = max(0, min(5, probe_retry_count))  # Clamp 0-5
        self.probe_retry_delay = max(1, min(30, probe_retry_delay))  # Clamp 1-30
        self.deprioritize_failed_streams = deprioritize_failed_streams
        self.deprioritize_black_screen = deprioritize_black_screen
        self.deprioritize_low_fps = deprioritize_low_fps
        self.deprioritize_low_bitrate = deprioritize_low_bitrate
        if not math.isfinite(low_bitrate_threshold) or low_bitrate_threshold <= 0:
            raise ValueError("low_bitrate_threshold must be positive and finite")
        self.low_bitrate_threshold = low_bitrate_threshold
        self.deprioritize_unstable = deprioritize_unstable
        self.deprioritize_stalled = deprioritize_stalled
        self.stream_sort_tie_order = stream_sort_tie_order
        if not math.isfinite(playback_reconnect_threshold) or playback_reconnect_threshold <= 0:
            raise ValueError("playback_reconnect_threshold must be positive and finite")
        self.playback_reconnect_threshold = playback_reconnect_threshold
        if playback_start_failure_threshold < 1:
            raise ValueError("playback_start_failure_threshold must be at least 1")
        self.playback_start_failure_threshold = playback_start_failure_threshold
        self.black_screen_detection_enabled = black_screen_detection_enabled
        self.low_fps_threshold = max(1, min(60, low_fps_threshold))  # Clamp 1-60
        self.black_screen_sample_duration = max(3, min(30, black_screen_sample_duration))  # Clamp 3-30
        self.stream_fetch_page_limit = stream_fetch_page_limit
        logger.info("[STREAM-PROBE] auto_reorder_after_probe=%s", auto_reorder_after_probe)
        # Smart Sort configuration
        self.stream_sort_priority = (
            stream_sort_priority
            if stream_sort_priority is not None
            else [
                "resolution", "bitrate", "framerate", "video_codec",
                "m3u_priority", "audio_channels", "custom_streams", "catchup",
            ]
        )
        self.stream_sort_enabled = (
            stream_sort_enabled
            if stream_sort_enabled is not None
            else {"resolution": True, "bitrate": True, "framerate": True, "m3u_priority": False, "audio_channels": False}
        )
        self.m3u_account_priorities = (
            m3u_account_priorities
            if m3u_account_priorities is not None
            else {}
        )
        self.failed_stream_sort_order = (
            failed_stream_sort_order
            if failed_stream_sort_order is not None
            else list(DEFAULT_FAILED_STREAM_SORT_ORDER)
        )
        self.failed_stream_sort_order = append_health_categories(self.failed_stream_sort_order)
        self.stream_sort_strategy = stream_sort_strategy
        self.stream_sort_point_rules = tuple(stream_sort_point_rules)
        self._probe_cancelled = False  # Controls cancellation of in-progress probe
        self._probe_paused = False  # Controls pausing of in-progress probe
        self._probing_in_progress = False
        self._bulk_probe_tasks: set[asyncio.Task] = set()
        # Lifecycle ownership is independent of the batch progress envelope.
        # Register before the first await, including control-plane waiters.
        self._probe_tasks: set[asyncio.Task] = set()
        self._probe_run_task: asyncio.Task | None = None
        self._stopped = False  # Retirement is permanent; start/reset cannot revive it.
        # Progress tracking for probe all streams
        self._probe_progress_total = 0
        self._probe_progress_current = 0
        self._probe_progress_status = "idle"
        self._probe_progress_current_stream = ""
        self._probe_progress_success_count = 0
        self._probe_progress_failed_count = 0
        self._probe_success_streams = []  # List of {id, name, url} for successful probes
        self._probe_failed_streams = []   # List of {id, name, url, error} for failed probes
        self._probe_skipped_streams = []  # List of {id, name, url, reason} for skipped probes (e.g., M3U at max connections)
        self._probe_progress_skipped_count = 0
        # Set when a run stops early because the live status page is blocked:
        # the one reason every remaining stream is skipped with.
        self._probe_live_status_stop: str | None = None
        # The stored error of the last failed run, for its notification.
        self._probe_run_error: str | None = None
        self._probe_black_screen_streams = []  # List of {id, name, url} for black screen probes
        self._probe_progress_black_screen_count = 0
        self._probe_low_fps_streams = []  # List of {id, name, url} for low FPS probes
        self._probe_progress_low_fps_count = 0
        self._probe_low_bitrate_streams = []
        self._probe_progress_low_bitrate_count = 0
        # Smart-sort rows this probe's reorder could not journal (bead ftidn).
        # Reported ONCE per probe, never per row: _report_reorder_residue.
        self._probe_journal_unwritten = 0
        # Probe history - list of last 5 probe runs
        self._probe_history = []  # List of {timestamp, total, success_count, failed_count, status, success_streams, failed_streams}
        # Scope from the last successful scheduled probe (used to scope reprobes).
        # None = no prior probe, "all" = all groups, "scoped" = selected groups.
        self._last_probe_scope_kind: str | None = None
        self._last_probe_channel_stream_ids: set = set()

        # Profile-to-account mapping for connection tracking
        self._profile_to_account_map = {}  # profile_id -> account_id (built during probe_all_streams)
        self._account_profiles = {}      # account_id -> [sorted list of active profile dicts]
        self._profile_max_streams = {}   # profile_id -> max_streams
        self._round_robin_index = {}    # account_id -> last used profile index (for round_robin strategy)

        # Per-account ramp-up state (reset each probe run)
        self._account_ramp_state = {}  # account_id -> ramp state dict
        # account_id -> name, for operator-facing text (ly1ns); refreshed by
        # _load_m3u_account_profiles.
        self._m3u_account_names: dict = {}

        # Shared by single, bulk, pipeline and probe-all on the singleton prober.
        # Unlike ramp/scheduler state these reservations are NOT reset per run.
        self._probe_capacity_lock = asyncio.Lock()
        self._probe_account_connections: dict[int, int] = {}
        self._probe_profile_connections: dict[int, int] = {}
        self._capacity_now = time.monotonic
        self._probe_status_snapshot: tuple[float, dict[int, int], dict[int, int]] | None = None

        # Notification callbacks for progress updates
        self._notification_create_callback = None  # async fn(type, title, message, source, source_id, metadata) -> dict with id
        self._notification_update_callback = None  # async fn(notification_id, type, message, metadata) -> dict
        self._notification_delete_by_source_callback = None  # async fn(source) -> int (deleted count)
        self._probe_notification_id = None  # Current probe notification ID
        self._last_notification_update = 0  # Timestamp of last notification update

        # GH-1062: health keys (alive / blank_detected) this process last read
        # from or wrote to Dispatcharr's stream_stats, per stream, so an
        # unchanged health-only push costs no GET. See _push_health_to_dispatcharr.
        # Never pruned per stream (one small dict per pushed stream id); only
        # cleared wholesale when the setting is seen off or on restart.
        self._dispatcharr_health_seen: dict[int, dict[str, bool]] = {}

        # Load probe history from disk on initialization
        self._load_probe_history()

    def _extract_m3u_account_id(self, m3u_account):
        """Extract M3U account ID from stream data. Delegates to module-level function."""
        return extract_m3u_account_id(m3u_account)

    def _load_probe_history(self):
        """Load probe history from persistent storage."""
        try:
            if PROBE_HISTORY_FILE.exists():
                with open(PROBE_HISTORY_FILE, 'r') as f:
                    self._probe_history = json.load(f)
                logger.info("[STREAM-PROBE] Loaded %s probe history entries from %s", len(self._probe_history), PROBE_HISTORY_FILE)
            else:
                logger.info("[STREAM-PROBE] No probe history file found at %s, starting fresh", PROBE_HISTORY_FILE)
        except Exception as e:
            logger.error(
                "[STREAM-PROBE] Failed to load probe history from %s: %s",
                PROBE_HISTORY_FILE, redact_exception_text(e),
            )
            self._probe_history = []

    def update_probing_settings(self, parallel_probing_enabled: bool, max_concurrent_probes: int,
                                profile_distribution_strategy: str = "fill_first",
                                probe_capacity_wait_timeout: int = 300) -> None:
        """Update the parallel probing settings.

        This allows updating the prober's concurrency settings without restarting the service.
        Called when settings are saved to ensure probes use the latest limits.

        Args:
            parallel_probing_enabled: Whether to enable parallel probing.
            max_concurrent_probes: Max simultaneous probes (clamped to 1-16).
            profile_distribution_strategy: How to distribute probes across profiles.
        """
        old_parallel = self.parallel_probing_enabled
        old_concurrent = self.max_concurrent_probes
        old_strategy = self.profile_distribution_strategy
        self.parallel_probing_enabled = parallel_probing_enabled
        self.max_concurrent_probes = max(1, min(16, max_concurrent_probes))
        self.profile_distribution_strategy = profile_distribution_strategy
        self.probe_capacity_wait_timeout = probe_capacity_wait_timeout
        logger.info("[STREAM-PROBE] Updated probing settings: parallel_probing_enabled=%s->%s, "
                    "max_concurrent_probes=%s->%s, "
                    "profile_distribution_strategy=%s->%s",
                    old_parallel, self.parallel_probing_enabled,
                    old_concurrent, self.max_concurrent_probes,
                    old_strategy, self.profile_distribution_strategy)

    def update_sort_settings(
        self,
        stream_sort_priority: list[str],
        stream_sort_enabled: dict[str, bool],
        m3u_account_priorities: dict[str, int],
        failed_stream_sort_order: list[str] = None,
        deprioritize_black_screen: bool = None,
        deprioritize_low_fps: bool = None,
        stream_sort_strategy: str = None,
        stream_sort_point_rules: tuple[PointRule, ...] = None,
        deprioritize_low_bitrate: bool = None,
        deprioritize_unstable: bool = None,
        deprioritize_stalled: bool = None,
        stream_sort_tie_order: str = None,
    ) -> None:
        """Update the sort settings.

        This allows updating the prober's sort settings without restarting the service.
        Called when settings are saved to ensure smart sort uses the latest config.

        Args:
            stream_sort_priority: Priority order for sort criteria.
            stream_sort_enabled: Which criteria are enabled.
            m3u_account_priorities: M3U account priorities (account_id -> priority value).
            deprioritize_black_screen: Per-category override for black screen streams.
            deprioritize_low_fps: Per-category override for low FPS streams.
            stream_sort_tie_order: How tied streams are ordered; None keeps
                the current value.
        """
        old_priority = self.stream_sort_priority
        old_enabled = self.stream_sort_enabled
        old_m3u_priorities = self.m3u_account_priorities
        old_failed_order = self.failed_stream_sort_order
        old_strategy = self.stream_sort_strategy
        old_tie_order = self.stream_sort_tie_order
        self.stream_sort_priority = stream_sort_priority
        self.stream_sort_enabled = stream_sort_enabled
        self.m3u_account_priorities = m3u_account_priorities
        if failed_stream_sort_order is not None:
            self.failed_stream_sort_order = failed_stream_sort_order
        if deprioritize_black_screen is not None:
            self.deprioritize_black_screen = deprioritize_black_screen
        if deprioritize_low_fps is not None:
            self.deprioritize_low_fps = deprioritize_low_fps
        if deprioritize_low_bitrate is not None:
            self.deprioritize_low_bitrate = deprioritize_low_bitrate
        if deprioritize_unstable is not None:
            self.deprioritize_unstable = deprioritize_unstable
        if deprioritize_stalled is not None:
            self.deprioritize_stalled = deprioritize_stalled
        if stream_sort_tie_order is not None:
            self.stream_sort_tie_order = stream_sort_tie_order
        self.failed_stream_sort_order = append_health_categories(self.failed_stream_sort_order)
        if stream_sort_strategy is not None:
            self.stream_sort_strategy = stream_sort_strategy
        if stream_sort_point_rules is not None:
            self.stream_sort_point_rules = tuple(stream_sort_point_rules)
        logger.info("[STREAM-PROBE] Updated sort settings: priority=%s->%s, "
                    "enabled=%s->%s, "
                    "m3u_priorities=%s->%s, "
                    "failed_order=%s->%s, strategy=%s->%s, tie_order=%s->%s",
                    old_priority, self.stream_sort_priority,
                    old_enabled, self.stream_sort_enabled,
                    old_m3u_priorities, self.m3u_account_priorities,
                    old_failed_order, self.failed_stream_sort_order,
                    old_strategy, self.stream_sort_strategy,
                    old_tie_order, self.stream_sort_tie_order)

    def _stream_metadata_criteria(self) -> frozenset[str]:
        return self._stream_metadata_criteria_for(
            self._sort_settings_snapshot()
        )

    def _sort_settings_snapshot(self) -> dict:
        return {
            "stream_sort_priority": tuple(self.stream_sort_priority),
            "stream_sort_enabled": dict(self.stream_sort_enabled),
            "m3u_account_priorities": dict(self.m3u_account_priorities),
            "deprioritize_failed_streams": self.deprioritize_failed_streams,
            "deprioritize_black_screen": self.deprioritize_black_screen,
            "deprioritize_low_fps": self.deprioritize_low_fps,
            "deprioritize_low_bitrate": self.deprioritize_low_bitrate,
            "deprioritize_unstable": self.deprioritize_unstable,
            "deprioritize_stalled": self.deprioritize_stalled,
            "failed_stream_sort_order": tuple(self.failed_stream_sort_order),
            "stream_sort_strategy": self.stream_sort_strategy,
            "stream_sort_point_rules": tuple(self.stream_sort_point_rules),
            "stream_sort_tie_order": self.stream_sort_tie_order,
        }

    @staticmethod
    def _stream_metadata_criteria_for(sort_settings: dict) -> frozenset[str]:
        active_priority = (
            criterion
            for criterion in sort_settings["stream_sort_priority"]
            if sort_settings["stream_sort_enabled"].get(criterion, False)
        )
        return stream_metadata_criteria(
            sort_settings["stream_sort_strategy"],
            priority_criteria=active_priority,
            point_rules=sort_settings["stream_sort_point_rules"],
        )

    def set_notification_callbacks(self, create_callback, update_callback, delete_by_source_callback=None):
        """Set notification callback functions for probe progress updates.

        Args:
            create_callback: async fn(type, title, message, source, source_id, metadata) -> dict with 'id' key
            update_callback: async fn(notification_id, type, message, metadata) -> dict
            delete_by_source_callback: async fn(source) -> int (deleted count) - optional, used to clean up old notifications
        """
        self._notification_create_callback = create_callback
        self._notification_update_callback = update_callback
        self._notification_delete_by_source_callback = delete_by_source_callback
        logger.info("[STREAM-PROBE] Notification callbacks configured for stream prober")

    async def _create_probe_notification(
        self, total_streams: int, send_alerts: bool = True
    ) -> Optional[int]:
        """Create a notification for probe progress.

        Deletes any existing probe notifications first to ensure only one exists.

        Args:
            total_streams: Total number of streams in this probe run.
            send_alerts: Whether the "probe started" message should dispatch an
                external alert (Telegram/Discord/email). This is an info-level
                notification, so external dispatch must respect the stream-probe
                task's ``alert_on_info`` gate — the caller passes the already-gated
                value (GH #462). The in-app notification is created regardless.

        Returns:
            Notification ID or None if callbacks not configured
        """
        if not self._notification_create_callback:
            return None

        try:
            # Delete any existing probe notifications first (only one probe at a time)
            if self._notification_delete_by_source_callback:
                deleted = await self._notification_delete_by_source_callback("stream_probe")
                if deleted > 0:
                    logger.info("[STREAM-PROBE] Cleaned up %s existing probe notification(s)", deleted)

            metadata = {
                "progress": {
                    "current": 0,
                    "total": total_streams,
                    "success": 0,
                    "failed": 0,
                    "skipped": 0,
                    "status": "running",
                    "current_stream": ""
                }
            }
            result = await self._notification_create_callback(
                notification_type="info",
                title="Stream Probe",
                message=f"Stream probe started (0/{total_streams})",
                source="stream_probe",
                source_id=str(int(time.time())),
                metadata=metadata,
                send_alerts=send_alerts,
                alert_category="probe_failures",
            )
            if result and "id" in result:
                self._probe_notification_id = result["id"]
                self._last_notification_update = time.time()
                logger.debug("[STREAM-PROBE] Created probe notification: %s", self._probe_notification_id)
                return result["id"]
        except Exception as e:
            logger.error(
                "[STREAM-PROBE] Failed to create probe notification: %s", redact_exception_text(e)
            )
        return None

    async def _update_probe_notification(self, force: bool = False) -> None:
        """Update the probe progress notification.

        Only updates every 5 seconds or every 10 streams to avoid excessive updates,
        unless force=True.
        """
        if not self._notification_update_callback or not self._probe_notification_id:
            return

        current_time = time.time()
        streams_since_update = self._probe_progress_current % 10

        # Update every 10 streams or every 5 seconds, or when forced
        if not force and streams_since_update != 0 and (current_time - self._last_notification_update) < 5:
            return

        try:
            metadata = {
                "progress": {
                    "current": self._probe_progress_current,
                    "total": self._probe_progress_total,
                    "success": self._probe_progress_success_count,
                    "failed": self._probe_progress_failed_count,
                    "skipped": self._probe_progress_skipped_count,
                    "black_screen": self._probe_progress_black_screen_count,
                    "low_fps": self._probe_progress_low_fps_count,
                    "low_bitrate": self._probe_progress_low_bitrate_count,
                    "status": self._probe_progress_status,
                    "current_stream": self._probe_progress_current_stream
                }
            }

            message = f"Probing streams... ({self._probe_progress_current}/{self._probe_progress_total})"

            await self._notification_update_callback(
                notification_id=self._probe_notification_id,
                notification_type="info",
                message=message,
                metadata=metadata
            )
            self._last_notification_update = current_time
            logger.debug("[STREAM-PROBE] Updated probe notification: %s/%s", self._probe_progress_current, self._probe_progress_total)
        except Exception as e:
            logger.error(
                "[STREAM-PROBE] Failed to update probe notification: %s", redact_exception_text(e)
            )

    async def _finalize_probe_notification(self, send_alerts: bool = True) -> None:
        """Update the notification with final probe results, or delete if cancelled."""
        if not self._probe_notification_id:
            return

        # Smart-sort rows this probe lost (bead ftidn): carried on THIS one
        # notification and its alert, or raised once if it cannot carry them.
        journal_unwritten = self._probe_journal_unwritten
        self._probe_journal_unwritten = 0
        # EXACTLY ONE report per probe with residue, on every path. Set once
        # the residue has reached the operator, either on the amended
        # notification or as the fallback warning, so the fallback in the
        # outer ``except`` never doubles one that already went out. The
        # callbacks below share the database whose lock is the usual reason
        # the journal rows were lost, so they can fail together.
        residue_reported = not journal_unwritten

        async def raise_residue_once() -> None:
            nonlocal residue_reported
            if residue_reported:
                return
            residue_reported = True
            await journal_residue.alert_unwritten(
                journal_unwritten, context="smart sort after probe",
                log_tag="STREAM-PROBE-SORT", source="stream_probe",
                alert_category="probe_failures",
            )

        try:
            # If cancelled, delete the notification instead of updating it.
            # The residue is raised FIRST: the notification that could have
            # carried it is going away, and the delete may itself fail.
            if self._probe_cancelled:
                await raise_residue_once()
                if self._notification_delete_by_source_callback:
                    await self._notification_delete_by_source_callback("stream_probe")
                    logger.info("[STREAM-PROBE] Deleted probe notification (probe was cancelled)")
                return

            if not self._notification_update_callback:
                await raise_residue_once()
                return

            if self._probe_progress_status == "deferred":
                deferred_type, deferred_message = journal_residue.amend_alert_by(
                    journal_unwritten, "warning", PROBE_DEFERRED_REASON,
                )
                await self._notification_update_callback(
                    notification_id=self._probe_notification_id,
                    notification_type=deferred_type,
                    message=deferred_message,
                    metadata={"deferred_reason": PROBE_DEFERRED_REASON,
                              "progress": {"status": "deferred", "current": self._probe_progress_current,
                                           "total": self._probe_progress_total, "skipped": self._probe_progress_skipped_count}},
                )
                residue_reported = True
                return

            if self._probe_progress_status == "failed":
                # A run that did not finish says why, with counts that add up,
                # instead of reading "complete" (enhancedchannelmanager-f2pw9).
                summary = probe_run_summary(
                    self._probe_progress_total, self._probe_progress_success_count,
                    self._probe_progress_failed_count, self._probe_progress_skipped_count,
                )
                failed_type, failed_message = journal_residue.amend_alert_by(
                    journal_unwritten, "error",
                    f"{self._probe_run_error or 'Stream probe failed.'} ({summary})",
                )
                await self._notification_update_callback(
                    notification_id=self._probe_notification_id,
                    notification_type=failed_type,
                    message=failed_message,
                    metadata={"progress": {"status": "failed", "current": self._probe_progress_current,
                                           "total": self._probe_progress_total,
                                           "success": self._probe_progress_success_count,
                                           "failed": self._probe_progress_failed_count,
                                           "skipped": self._probe_progress_skipped_count}},
                )
                if not send_alerts:
                    residue_reported = True
                    return
                try:
                    from alert_methods import send_alert
                    await send_alert(
                        title="Stream Probe", message=failed_message, notification_type=failed_type,
                        source="stream_probe", alert_category="probe_failures",
                        metadata={"streams_scheduled": self._probe_progress_total,
                                  "streams_ok": self._probe_progress_success_count,
                                  "streams_failed": self._probe_progress_failed_count,
                                  "streams_skipped": self._probe_progress_skipped_count,
                                  "failed_count": self._probe_progress_failed_count},
                    )
                    residue_reported = True
                except Exception as alert_err:
                    logger.error("[STREAM-PROBE] Failed to dispatch probe alert: %s",
                                 redact_exception_text(alert_err))
                    await raise_residue_once()
                return

            # Determine notification type based on results
            if self._probe_progress_failed_count > 0:
                notification_type = "warning"
            elif self._probe_progress_black_screen_count > 0:
                notification_type = "warning"
            elif self._probe_progress_low_fps_count > 0:
                notification_type = "warning"
            elif self._probe_progress_low_bitrate_count > 0:
                notification_type = "warning"
            else:
                notification_type = "success"

            # Build message
            total_streams = self._probe_progress_total
            ok = self._probe_progress_success_count
            failed = self._probe_progress_failed_count
            skipped = self._probe_progress_skipped_count
            black = self._probe_progress_black_screen_count
            low = self._probe_progress_low_fps_count

            message = (
                f"Stream probe complete: {total_streams} stream(s) — {ok} ok, {failed} failed, {skipped} skipped"
            )
            if black or low:
                message += f" ({black} black screen, {low} low FPS)"
            if self._probe_progress_low_bitrate_count:
                message += f" ({self._probe_progress_low_bitrate_count} low bitrate)"

            # Name the dominant failure cause instead of leaving the operator a
            # bare count (bead enhancedchannelmanager-3dn59). Reasons are the
            # operator-safe strings chosen in probe_stream, never subprocess
            # text.
            failure_breakdown = self._failure_breakdown()
            if failed and failure_breakdown:
                top = failure_breakdown[0]
                message += f" — most common failure: {top['reason']} ({top['count']})"

            # One sentence for the whole batch; a success becomes a warning.
            notification_type, message = journal_residue.amend_alert_by(
                journal_unwritten, notification_type, message,
            )

            metadata = {
                "failure_breakdown": failure_breakdown,
                "progress": {
                    "current": self._probe_progress_total,
                    "total": self._probe_progress_total,
                    "success": self._probe_progress_success_count,
                    "failed": self._probe_progress_failed_count,
                    "skipped": self._probe_progress_skipped_count,
                    "black_screen": self._probe_progress_black_screen_count,
                    "low_fps": self._probe_progress_low_fps_count,
                    "low_bitrate": self._probe_progress_low_bitrate_count,
                    "status": "completed",
                    "current_stream": ""
                }
            }

            await self._notification_update_callback(
                notification_id=self._probe_notification_id,
                notification_type=notification_type,
                message=message,
                metadata=metadata
            )
            logger.info("[STREAM-PROBE] Finalized probe notification: %s", message)
            # Without an external alert to send (a scheduled probe: the task
            # engine owns that alert), the amended notification IS the report.
            if not send_alerts:
                residue_reported = True

            if send_alerts:
                # Manual/non-scheduled probes retain their direct completion alert.
                try:
                    from alert_methods import send_alert
                    failed = self._probe_progress_failed_count
                    alert_metadata = {
                        "streams_scheduled": self._probe_progress_total,
                        "streams_ok": self._probe_progress_success_count,
                        "streams_failed": failed,
                        "streams_skipped": self._probe_progress_skipped_count,
                        "black_screen_detections": self._probe_progress_black_screen_count,
                        "low_fps_detections": self._probe_progress_low_fps_count,
                        "low_bitrate_detections": self._probe_progress_low_bitrate_count,
                        # Legacy key — alert_methods probe_failures min_failures threshold reads failed_count
                        "failed_count": failed,
                        "failure_breakdown": failure_breakdown,
                    }
                    await send_alert(
                        title="Stream Probe",
                        message=message,
                        notification_type=notification_type,
                        source="stream_probe",
                        metadata=alert_metadata,
                        alert_category="probe_failures",
                    )
                    residue_reported = True
                except Exception as alert_err:
                    logger.error(
                        "[STREAM-PROBE] Failed to dispatch probe alert: %s",
                        redact_exception_text(alert_err),
                    )
                    # The amended alert did not go out; say it once instead.
                    await raise_residue_once()
        except Exception as e:
            logger.error(
                "[STREAM-PROBE] Failed to finalize probe notification: %s", redact_exception_text(e)
            )
            # A callback failed before the residue reached anyone (the update
            # or delete shares the locked database): report it exactly once.
            await raise_residue_once()
        finally:
            self._probe_notification_id = None

    def _persist_probe_history(self):
        """Persist probe history to disk."""
        try:
            # Ensure config directory exists
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)

            with open(PROBE_HISTORY_FILE, 'w') as f:
                json.dump(self._probe_history, f, indent=2)
            logger.debug("[STREAM-PROBE] Persisted %s probe history entries to %s", len(self._probe_history), PROBE_HISTORY_FILE)
        except Exception as e:
            logger.error(
                "[STREAM-PROBE] Failed to persist probe history to %s: %s",
                PROBE_HISTORY_FILE, redact_exception_text(e),
            )

    def _init_account_ramp(self, account_id: int):
        """Initialize ramp-up state for an account if not already present."""
        if account_id not in self._account_ramp_state:
            self._account_ramp_state[account_id] = {
                "current_limit": RAMP_INITIAL_LIMIT,
                "consecutive_successes": 0,
                "hold_until": 0.0,
                "total_successes": 0,
                "total_failures": 0,
            }

    def _get_account_ramp_limit(self, account_id: int, account_max: int, dispatcharr_active: int) -> int:
        """Get current ramp-limited concurrent probe cap for an account.
        Cap = min(ramp_level, max_streams - dispatcharr_active).
        """
        state = self._account_ramp_state.get(account_id)
        if not state:
            return RAMP_INITIAL_LIMIT
        ramp_limit = state["current_limit"]
        if account_max > 0:
            dynamic_cap = max(0, account_max - dispatcharr_active)
        else:
            dynamic_cap = RAMP_UNLIMITED_CAP
        return min(ramp_limit, dynamic_cap)

    def _is_account_held(self, account_id: int) -> bool:
        """Check if an account is in a failure hold period."""
        state = self._account_ramp_state.get(account_id)
        if not state:
            return False
        return time.time() < state["hold_until"]

    def _get_account_hold_remaining(self, account_id: int) -> float:
        """Get remaining hold time in seconds."""
        state = self._account_ramp_state.get(account_id)
        if not state:
            return 0.0
        return max(0.0, state["hold_until"] - time.time())

    def _record_probe_success(self, account_id: int):
        """Record success. After RAMP_SUCCESS_WINDOW consecutive successes, ramp up by 1."""
        state = self._account_ramp_state.get(account_id)
        if not state:
            return
        state["total_successes"] += 1
        state["consecutive_successes"] += 1
        if state["consecutive_successes"] >= RAMP_SUCCESS_WINDOW:
            state["current_limit"] += RAMP_INCREMENT
            state["consecutive_successes"] = 0
            logger.info("[STREAM-PROBE] Account %s: ramped to %s concurrent probes", account_id, state['current_limit'])

    def _is_overload_error(self, error_message: str) -> bool:
        """Check if an error indicates server overload (should trigger ramp-down).

        Only 429 and 5XX errors suggest the server can't handle the load.
        Dead streams (404, connection timeout, invalid data) should NOT
        cause ramp-down because the server isn't overloaded — the stream
        is simply gone or unreachable.
        """
        overload_patterns = ("429", "Too Many Requests", "5XX", "500", "502", "503", "520")
        return any(p in error_message for p in overload_patterns)

    def _record_probe_failure(self, account_id: int, error_message: str):
        """Record failure. Only ramp-down/hold for overload errors (429/5XX).

        Dead streams (404, connection timeout, invalid data) reset the
        consecutive success counter but do NOT reduce concurrency or hold
        the account, since the server isn't overloaded.
        """
        state = self._account_ramp_state.get(account_id)
        if not state:
            return
        state["total_failures"] += 1
        state["consecutive_successes"] = 0

        if self._is_overload_error(error_message):
            old_limit = state["current_limit"]
            state["current_limit"] = max(1, old_limit - RAMP_FAILURE_REDUCTION)
            state["hold_until"] = time.time() + RAMP_FAILURE_HOLD_SECONDS
            logger.warning("[STREAM-PROBE] Account %s: overload detected, "
                           "limit %s->%s, "
                           "hold %ss — %s",
                           account_id, old_limit, state['current_limit'],
                           RAMP_FAILURE_HOLD_SECONDS, error_message[:100])
        else:
            logger.debug("[STREAM-PROBE] Account %s: non-overload failure, "
                         "no ramp-down — %s",
                         account_id, error_message[:100])

    async def start(self):
        """Initialize the stream prober (check ffprobe availability).

        Note: Scheduled probing is now handled by the task engine (StreamProbeTask).
        This method only validates that ffprobe is available for on-demand probing.
        """
        logger.info("[STREAM-PROBE] StreamProber.start() called")

        # Startup and service restarts both start the prober: re-derive the
        # stored playback verdicts from the current thresholds (best-effort).
        self.reclassify_unstable_best_effort()

        # Check ffprobe availability
        ffprobe_available = check_ffprobe_available()
        logger.info("[STREAM-PROBE] ffprobe availability check: %s", ffprobe_available)

        if not ffprobe_available:
            logger.error("[STREAM-PROBE] ffprobe not found - stream probing will not be available")
            logger.warning("[STREAM-PROBE] Install ffprobe (part of ffmpeg) to enable stream probing")
            return

        logger.info(
            "[STREAM-PROBE] StreamProber initialized (timeout: %ss, max_concurrent: %s)",
            self.probe_timeout, self.max_concurrent_probes
        )

    async def stop(self):
        """Retire admission, then join every old owner before replacement is safe."""
        logger.info("[STREAM-PROBE] StreamProber stopping...")
        self._stopped = True
        self._probe_cancelled = True
        tasks = self._probe_tasks | self._bulk_probe_tasks
        if self._probe_run_task is not None:
            tasks.add(self._probe_run_task)
        await self._cancel_and_join_probe_tasks(tasks)
        logger.info("[STREAM-PROBE] StreamProber stopped")

    def _probe_run_rejection(self, owner: asyncio.Task | None = None) -> str | None:
        """One admission rule for direct calls and synchronously claimed starts."""
        if self._stopped:
            return "cancelled"
        if self._probe_run_task is not None:
            if self._probe_run_task is not owner or self._probe_progress_status != "queued":
                return "already_running"
        elif self._probing_in_progress:
            return "already_running"
        return None

    def schedule_probe(self, *, stream_ids: list[int] | None = None, **kwargs) -> dict:
        """Claim queued batch ownership before an endpoint acknowledges a start.

        The worker may adopt only its own claim. Resetting progress cannot make
        another start available, and retirement/cancellation before the worker's
        first instruction must still release that claim without opening media.
        """
        rejection = self._probe_run_rejection()
        if rejection:
            message = (
                "Stream prober has been stopped" if rejection == "cancelled"
                else "A probe is already in progress; check /probe/progress"
            )
            return {"status": rejection, "message": message}

        async def run():
            # Even an eager task factory must yield until its claim is installed.
            await asyncio.sleep(0)
            if self._probe_cancelled:
                return {"status": "cancelled"}
            if stream_ids is None:
                return await self.probe_all_streams(**kwargs)
            return await self.probe_streams_by_ids(stream_ids, **kwargs)

        operation = run()
        try:
            task = asyncio.create_task(operation)
        except BaseException:
            operation.close()
            raise
        self._probe_run_task = task
        self._probing_in_progress = True
        self._probe_cancelled = False
        self._probe_progress_status = "queued"
        self._probe_progress_current_stream = ""
        task.add_done_callback(self._scheduled_probe_done)
        return {"status": "started"}

    def _scheduled_probe_done(self, task: asyncio.Task) -> None:
        error = None if task.cancelled() else task.exception()
        if error is not None:
            logger.error("[STREAM-PROBE] Background probe failed (%s)", type(error).__name__)
        # An unstarted/cancelled worker never reaches the batch method's finally.
        # A completed old callback must not clear a successor's ownership.
        if self._probe_run_task is task:
            self._probe_run_task = None
            self._probing_in_progress = False
            self._probe_progress_status = "failed" if error is not None else "cancelled"
            self._probe_progress_current_stream = ""

    @staticmethod
    def _cancel_probe_tasks(tasks) -> None:
        """Request cancellation once; another request can abort media cleanup."""
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()

    async def _cancel_and_join_probe_tasks(self, tasks) -> None:
        """Drain cancelled children despite repeated cancellation of the parent.

        Shield the join, not just a subprocess wait: no caller may release a
        capacity permit while a child's media contexts are still unwinding.
        Cancellation of the caller is re-raised after cleanup, never swallowed.
        """
        self._cancel_probe_tasks(tasks)
        joined = asyncio.gather(*tasks, return_exceptions=True)
        cancelled = False
        while not joined.done():
            try:
                await asyncio.shield(joined)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    @staticmethod
    def wait_expired_on_viewers(result: dict) -> bool:
        """True when a probe's capacity wait ran out because the provider was busy.

        Marks an account saturated for the rest of a bounded run, whose
        remaining streams then defer at their first provider refusal instead
        of each holding an overall slot for a full window. ECM-local limits
        and failed reads never set ``capacity_wait_expired``; ECM's own
        per-provider pacing (ramp, failure backoff) is provider-scoped but is
        excluded here, so a healthy account that is ramping up is never
        fast-pathed.
        """
        return (result.get("probe_status") == "skipped"
                and bool(result.get("capacity_wait_expired"))
                and result.get("error_message") not in (PROBE_BACKOFF_REASON, PROBE_RAMP_FULL_REASON))

    @staticmethod
    def account_worker_limit(per_account: int, total: int | None, busy_accounts: int) -> int:
        """Most items of one M3U account inside a bounded run at once (GH #1074).

        ``per_account`` (at least 1), and with an overall cap ``total``: at
        most ``total // 2`` while more than one account has work, so one
        saturated account can never hold every overall slot, and up to
        ``total`` when only one account has work (nobody to starve).
        """
        workers = max(1, per_account)
        if total:
            workers = min(workers, total if busy_accounts <= 1 else max(1, total // 2))
        return workers

    async def run_account_queues(
        self, items, worker: Callable[[Any], Awaitable[Any]], *,
        account_of: Callable[[Any], Any], per_account: int, total: int | None = None,
        stop: Callable[[], bool] = lambda: False, track: bool = False,
        widen_last: bool = False,
    ) -> None:
        """Run ``worker(item)`` for each item with bounded fan-out (GH #1074).

        At most ``per_account`` items of one M3U account, and at most
        ``total`` items overall (None: no overall cap), are inside ``worker``
        at once. The bound covers a probe's shared-admission capacity wait,
        which polls Dispatcharr until a slot frees, not only its media: one
        coroutine per stream exhausted the shared client's connection pool.

        A waiter holds its overall slot for its whole capacity wait. So with
        ``total`` set and more than one account with work, one account gets
        at most ``total // 2`` workers (``account_worker_limit``): a single
        saturated account can never hold every slot. With only one account
        there is nobody to starve, so it gets up to ``total``. The limit is
        chosen at the start; with ``widen_last`` an account left as the only
        one with work grows to the single-account limit once the others
        finish, so a lopsided library does not run its tail at the half-cap.
        Two or more saturated accounts can still hold every slot for as long
        as their waits last, so a caller with an overall cap must stop waiting
        on an account once one of its waits has expired on the provider
        (``wait_expired``; such callers defer the rest of that account at
        its first provider refusal). The gate is a FIFO semaphore, so freed
        slots go to the longest-waiting worker of any account.

        ``stop`` is checked before each item. Workers are tasks, cancelled and
        joined before this returns or raises. ``track`` adds them to
        ``_bulk_probe_tasks`` so ``cancel_probe`` cancels them directly; leave
        it False when each item runs through ``probe_stream_in_run``, whose
        child is tracked instead.
        """
        queues: dict = {}
        for item in items:
            queues.setdefault(self._extract_m3u_account_id(account_of(item)), deque()).append(item)
        gate = asyncio.Semaphore(total) if total else None
        running = dict.fromkeys(queues, 0)
        tasks: set = set()
        closing = False

        async def drain(key):
            rows = queues[key]
            try:
                while rows and not stop():
                    if gate is None:
                        await worker(rows.popleft())
                        continue
                    async with gate:
                        if stop() or not rows:
                            return
                        await worker(rows.popleft())
            finally:
                running[key] -= 1
                if widen_last and not closing and not stop():
                    busy = [k for k in queues if queues[k] or running[k]]
                    if len(busy) == 1:
                        last = busy[0]
                        limit = self.account_worker_limit(per_account, total, 1)
                        spawn(last, min(limit - running[last], len(queues[last])))

        def spawn(key, count):
            for _ in range(max(0, count)):
                running[key] += 1
                task = asyncio.create_task(drain(key))
                tasks.add(task)
                if track:
                    self._bulk_probe_tasks.add(task)

        workers = self.account_worker_limit(per_account, total, len(queues))
        for key, rows in queues.items():
            spawn(key, min(workers, len(rows)))
        try:
            # Like gather(): the first failure or child cancellation raises.
            # A finishing worker may add tasks (widen_last) before it is done.
            while True:
                for task in tuple(tasks):
                    if task.done():
                        if task.cancelled():
                            raise asyncio.CancelledError
                        if task.exception() is not None:
                            raise task.exception()
                live = [task for task in tasks if not task.done()]
                if not live:
                    break
                await asyncio.wait(live, return_when=asyncio.FIRST_COMPLETED)
        finally:
            closing = True
            try:
                await self._cancel_and_join_probe_tasks(tasks)
            finally:
                if track:
                    self._bulk_probe_tasks.difference_update(tasks)

    def claim_probe_run(self, label: str) -> asyncio.Task | None:
        """Claim run ownership for a task-engine holder that opens provider media.

        Black Screen Scan and Playback Probe take the same ownership
        ``probe_all_streams`` takes (``_probe_run_task``), so they are refused
        while any probe run owns the prober, after retirement, and while a
        force-reset owner is still unwinding. The claim sets a non-terminal
        progress status, so ``cancel_probe`` reaches the holder even after a
        previous run left ``completed`` behind, and ``stop()`` cancels and joins
        it. Media runs through ``probe_stream_in_run``. Returns the owner task,
        or None when refused.
        """
        owner = asyncio.current_task()
        if owner is None or self._probe_run_rejection(owner) is not None:
            return None
        self._probe_run_task = owner
        self._probing_in_progress = True
        self._probe_cancelled = False
        self._probe_paused = False
        self._probe_progress_status = "probing"
        self._probe_progress_current = 0
        self._probe_progress_total = 0
        self._probe_progress_current_stream = label
        return owner

    def release_probe_run(self, owner: asyncio.Task | None) -> None:
        """Release a claim; a stale owner (already released) is a no-op."""
        if owner is None or self._probe_run_task is not owner:
            return
        self._probe_run_task = None
        self._probing_in_progress = False
        self._probe_progress_status = "cancelled" if self._probe_cancelled else "completed"
        self._probe_progress_current_stream = ""

    def probe_run_cancelled(self, owner: asyncio.Task | None) -> bool:
        """True when the holder must stop: cancel, reset, retirement or lost ownership."""
        return self._stopped or self._probe_cancelled or owner is None or self._probe_run_task is not owner

    async def probe_stream_in_run(self, stream_id: int, url: Optional[str], name: Optional[str] = None,
                                  **kwargs) -> dict:
        """``probe_stream`` as a cancellable child of a claimed run.

        The child is a bulk probe task, so ``pause_probe`` holds it in
        admission (never while holding a reservation) and ``cancel_probe``
        cancels it; probe_stream joins media cleanup before releasing the
        reservation. A child cancelled by ``cancel_probe`` returns
        ``probe_status == "cancelled"``; cancellation of the holder itself
        (task engine, ``stop()``) propagates after the join.
        """
        child = asyncio.create_task(self.probe_stream(stream_id, url, name, **kwargs))
        self._bulk_probe_tasks.add(child)
        try:
            return await child
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling() or not child.cancelled():
                raise
            return {"stream_id": stream_id, "stream_name": name,
                    "probe_status": "cancelled", "error_message": "Probe cancelled"}
        finally:
            try:
                await self._cancel_and_join_probe_tasks((child,))
            finally:
                self._bulk_probe_tasks.discard(child)

    def single_probe_limit(self, request_budget: float) -> float:
        """Seconds a single-stream probe may run; see SINGLE_PROBE_MARGIN_SECONDS."""
        phases = float(self.probe_timeout + self.bitrate_sample_duration)
        if self.use_resdet_for_resolution:
            phases += self.probe_timeout
        if self.black_screen_detection_enabled:
            phases += self.black_screen_sample_duration
        limit = min(phases + SINGLE_PROBE_MARGIN_SECONDS,
                    request_budget - SINGLE_PROBE_REQUEST_HEADROOM_SECONDS)
        return max(SINGLE_PROBE_MIN_SECONDS, limit)

    async def probe_single_stream(self, stream_id: int, *, request_budget: float) -> dict | None:
        """Probe one stream on demand, finishing inside ``request_budget`` seconds.

        GH #1304, bead qllls. Reads only this stream from Dispatcharr (the old
        route paged through the whole stream list first, one page per 500
        streams, on every call). Admission waits at most
        SINGLE_PROBE_CAPACITY_WAIT_SECONDS for a slot. Past
        ``single_probe_limit`` the probe is cancelled and the result names
        the timeout (``probe_status`` "timeout", ``timed_out`` true) once its
        media cleanup is done or SINGLE_PROBE_CLEANUP_WAIT_SECONDS have
        passed; its capacity is released when the cleanup ends. That result is not
        saved: running out of the request's time is not evidence about the
        stream, and a slow stream the bulk probe would measure keeps its
        earlier result and gets no strike. The media path, admission and
        saving are ``probe_stream``'s, shared with the bulk probe.

        Returns None when Dispatcharr has no such stream. Any other failure
        to read the stream raises.
        """
        started = self._capacity_now()
        limit = self.single_probe_limit(request_budget)

        def remaining() -> float:
            return max(0.0, limit - (self._capacity_now() - started))

        def timed_out(name: str | None) -> dict:
            logger.warning("[STREAM-PROBE] Stream %s: single-stream probe stopped at its %gs limit",
                           stream_id, limit)
            return {"stream_id": stream_id, "stream_name": name, "probe_status": "timeout",
                    "error_message": single_probe_timeout_reason(limit),
                    "timed_out": True, "timeout_seconds": limit}

        try:
            stream = await asyncio.wait_for(self.client.get_stream(stream_id),
                                            timeout=min(10.0, remaining()))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise
        except TimeoutError:
            if remaining() <= 0:
                return timed_out(None)
            raise
        # Identity and route are checked by probe_stream's admission, which
        # reads the stream again and refuses a mismatch by name.
        name = stream.get("name") if isinstance(stream, dict) else None
        url = stream.get("url") if isinstance(stream, dict) else None
        probe = asyncio.create_task(self.probe_stream(
            stream_id, url, name, stream=stream if isinstance(stream, dict) else None,
            _capacity_wait_timeout=min(self.probe_capacity_wait_timeout,
                                       SINGLE_PROBE_CAPACITY_WAIT_SECONDS),
        ))
        try:
            done, _pending = await asyncio.wait({probe}, timeout=remaining())
        except asyncio.CancelledError:
            await self._cancel_and_join_probe_tasks((probe,))
            raise
        if probe in done:
            return probe.result()
        # Cancelled inside admission or media, probe_stream joins its media
        # cleanup (subprocess kill, relay and upstream close) and only then
        # releases its reservation. Answer once that is done, or after
        # SINGLE_PROBE_CLEANUP_WAIT_SECONDS: the probe task stays tracked in
        # _probe_tasks and keeps its slot until its cleanup finishes.
        self._cancel_probe_tasks((probe,))
        probe.add_done_callback(_retrieve_probe_outcome)
        await asyncio.wait({probe}, timeout=SINGLE_PROBE_CLEANUP_WAIT_SECONDS)
        return timed_out(name)

    def cancel_probe(self) -> dict:
        """Cancel an in-progress probe operation.

        Returns:
            Dict with status of the cancellation.
        """
        # History/scope publication is terminal; notification delivery may still
        # be awaiting I/O, but cancellation can no longer change that outcome.
        if not self._probing_in_progress or self._probe_progress_status in ("completed", "failed", "cancelled", "deferred"):
            return {"status": "no_probe_running", "message": "No probe is currently running"}

        logger.info("[STREAM-PROBE] Cancelling in-progress probe...")
        self._probe_cancelled = True
        self._cancel_probe_tasks(tuple(self._bulk_probe_tasks))
        return {"status": "cancelling", "message": "Probe cancellation requested"}

    def pause_probe(self) -> dict:
        """Pause an in-progress probe operation.

        Returns:
            Dict with status of the pause request.
        """
        if not self._probing_in_progress:
            return {"status": "no_probe_running", "message": "No probe is currently running"}

        if self._probe_paused:
            return {"status": "already_paused", "message": "Probe is already paused"}

        logger.info("[STREAM-PROBE] Pausing in-progress probe...")
        self._probe_paused = True
        return {"status": "paused", "message": "Probe paused"}

    def resume_probe(self) -> dict:
        """Resume a paused probe operation.

        Returns:
            Dict with status of the resume request.
        """
        if not self._probing_in_progress:
            return {"status": "no_probe_running", "message": "No probe is currently running"}

        if not self._probe_paused:
            return {"status": "not_paused", "message": "Probe is not paused"}

        logger.info("[STREAM-PROBE] Resuming paused probe...")
        self._probe_paused = False
        return {"status": "resumed", "message": "Probe resumed"}

    def force_reset_probe_state(self) -> dict:
        """Force reset the probe state. Use this if a probe got stuck.

        Returns:
            Dict with status of the reset.
        """
        was_in_progress = self._probing_in_progress
        logger.warning("[STREAM-PROBE] Force resetting probe state (was_in_progress=%s)", was_in_progress)

        self._probing_in_progress = False
        self._probe_cancelled = True  # Signal any running probe to stop
        self._probe_paused = False  # Reset paused state
        self._probe_progress_status = "idle"
        self._probe_progress_current_stream = ""

        return {
            "status": "reset",
            "message": f"Probe state forcibly reset (was_in_progress={was_in_progress})"
        }

    async def probe_stream(
        self, stream_id: int, url: Optional[str], name: Optional[str] = None,
        *, stream: dict | None = None, black_screen_only: bool = False,
        _media_semaphore: asyncio.Semaphore | None = None,
        _cancel_check: Callable[[], bool] | None = None,
        _media_operation: Callable[[int, str, dict], Awaitable[dict]] | None = None,
        _capacity_wait_timeout: float | None = None,
        _provider_wait_timeout: float | None = None,
    ) -> dict:
        """Admit every probe entrypoint before opening direct provider media.

        Reservations coordinate this ECM process, not Dispatcharr viewers. See
        docs/probe-capacity.md for the remaining read/admit race (GH1032).

        ``_media_operation(stream_id, media_url, fresh_stream)`` replaces the
        ffprobe measurement for callers that open other media (Playback
        Probe): it runs on the admitted, freshly validated and rewritten URL
        under the same reservation, cancellation and cleanup join.
        ``_capacity_wait_timeout`` overrides ``probe_capacity_wait_timeout``
        for this call (0 = one immediate admission attempt).
        ``_provider_wait_timeout`` limits only the wait on a busy provider
        account (0 = defer at the first provider-scoped refusal) while ECM's
        own limits still get the full wait; see ``_wait_for_probe_capacity``.
        """
        if self._stopped:
            return {"stream_id": stream_id, "stream_name": name,
                    "probe_status": "skipped", "error_message": "Probe skipped: prober has been stopped"}
        owner = asyncio.current_task()
        self._probe_tasks.add(owner)
        reservation = None
        try:
            if url:
                try:
                    stream, reservation = await self._wait_for_probe_capacity(
                        stream_id, url, stream, media_semaphore=_media_semaphore,
                        cancel_check=_cancel_check, wait_timeout=_capacity_wait_timeout,
                        provider_wait_timeout=_provider_wait_timeout,
                    )
                    url = stream.get("_probe_media_url", url)
                except Exception as exc:  # noqa: BLE001 - unknown upstream failures must refuse admission
                    reason = (
                        str(exc) if type(exc) is ProbeCapacityError  # stored-exception-text: ProbeCapacityError messages are fixed text, not upstream diagnostics
                        else "Probe skipped: account capacity could not be verified"
                    )
                    logger.warning("[STREAM-PROBE] Stream %s: %s (%s)", stream_id, reason, type(exc).__name__)
                    # Capacity is not a measurement of stream health. Preserve
                    # previous successful stats and let batch callers count skips.
                    skipped = {"stream_id": stream_id, "stream_name": name,
                               "probe_status": "skipped", "error_message": reason,
                               "deferred_reason": reason,
                               "capacity_wait_expired": getattr(exc, "wait_expired", False)}
                    if getattr(exc, "live_status_blocked", False):
                        skipped["live_status_blocked"] = True
                    return skipped
            # A control-plane callback can request cancellation without another
            # await before this point. Do not schedule media with a pending
            # cancellation: creating its child first could race that cancellation.
            if owner.cancelling() or (self._probe_cancelled and owner in self._bulk_probe_tasks):
                raise asyncio.CancelledError
            if _cancel_check is not None and _cancel_check():
                return {"stream_id": stream_id, "stream_name": name,
                        "probe_status": "skipped", "error_message": "Probe skipped: scan cancelled"}
            # The owner may receive multiple cancellation requests (API,
            # scheduler, shutdown). Isolate media cleanup from those requests
            # and join it before the reservation's finally block can run.
            if _media_operation is not None:
                if not url or reservation is None:
                    return {"stream_id": stream_id, "stream_name": name, "probe_status": "skipped",
                            "error_message": "Probe skipped: account capacity could not be verified"}
                operation = _media_operation(stream_id, url, stream)
            else:
                operation = self._probe_stream_admitted(stream_id, url, name, stream=stream, black_screen_only=black_screen_only)
            # Bead cwa39: every fetch of this probe (ffprobe, resdet, bitrate,
            # black screen, playback sample) refuses a LAN address when the
            # stream's M3U account's server is public. The task copies the
            # scope at creation. Admission set the source; a stream that was
            # not admitted (no URL) fetches nothing.
            source = stream.get("_m3u_source") if isinstance(stream, dict) else None
            with stream_media_source(source):
                media = asyncio.create_task(operation)
            try:
                return await asyncio.shield(media)
            except asyncio.CancelledError:
                await self._cancel_and_join_probe_tasks((media,))
                raise
        finally:
            # No await: cancellation cannot interrupt bookkeeping, and media
            # context/subprocess cleanup has unwound before this release.
            if reservation is not None:
                if _media_semaphore is not None:
                    _media_semaphore.release()
                account_id, profile_ids = reservation
                for counts, keys in ((self._probe_account_connections, (account_id,)),
                                     (self._probe_profile_connections, profile_ids)):
                    for key in keys:
                        counts[key] -= 1
                        if counts[key] == 0:
                            del counts[key]
            self._probe_tasks.discard(owner)

    async def _wait_for_probe_capacity(
        self, stream_id: int, url: str, cached: dict | None, *,
        media_semaphore: asyncio.Semaphore | None = None,
        cancel_check: Callable[[], bool] | None = None,
        wait_timeout: float | None = None,
        provider_wait_timeout: float | None = None,
    ) -> tuple[dict, tuple[int, tuple[int, ...]]]:
        """Wait without holding a global media slot or a provider reservation.

        Refresh stream identity on each attempt: a queued probe cannot carry a
        reservation across a route reassignment. The deadline includes control
        reads and lock waits, but is separate from the actual media timeout.

        ``provider_wait_timeout`` (None: same as the wait) is a shorter budget
        for provider-scoped refusals only (``ProbeCapacityError.provider_scoped``):
        0 refuses at the first one, while ECM-local limits (global probe
        capacity, a caller's media semaphore, own reservations), ECM's own
        per-provider pacing (``pacing``: probe ramp, overload backoff) and
        failed reads still wait out the full budget. The final refusal carries
        ``wait_expired`` only when the last refusal was provider-scoped.
        """
        wait = self.probe_capacity_wait_timeout if wait_timeout is None else wait_timeout
        deadline = self._capacity_now() + wait
        provider_deadline = (None if provider_wait_timeout is None
                             else self._capacity_now() + provider_wait_timeout)
        reason = "Probe skipped: account capacity could not be verified"
        provider_busy = False
        first = True
        while first or self._capacity_now() < deadline:
            first = False
            if cancel_check is not None and cancel_check():
                raise ProbeCapacityError("Probe skipped: scan cancelled")
            while self._probe_paused and asyncio.current_task() in self._bulk_probe_tasks:
                paused_at = self._capacity_now()
                await asyncio.sleep(0.1)
                deadline += self._capacity_now() - paused_at
                if provider_deadline is not None:
                    provider_deadline += self._capacity_now() - paused_at
            try:
                # A zero wait budget means one immediate admission attempt,
                # still with bounded upstream reads (useful for API clients).
                budget = max(0, deadline - self._capacity_now())
                async with asyncio.timeout(budget if wait else 30):
                    fresh = await asyncio.wait_for(self.client.get_stream(stream_id), timeout=10)
                    stream = self._validated_probe_stream(stream_id, fresh, cached=cached)
                    reservation = await self._reserve_probe_capacity(stream, url=url, media_semaphore=media_semaphore)
                    return stream, reservation
            except ProbeCapacityError as exc:
                # A mismatched/malformed route or unsupported shared-capacity
                # contract cannot be repaired by waiting for a viewer to leave.
                # Only contention and transient control reads consume the wait
                # budget; never poll a permanently unprovable route for minutes.
                if not exc.retryable:
                    raise
                reason = str(exc)  # stored-exception-text: ProbeCapacityError messages are fixed text, not upstream diagnostics
                provider_busy = exc.provider_scoped
                # The shortened provider wait is for viewers; ECM's own pacing
                # (ramp, overload backoff) keeps the full budget (0tse9 M1).
                if (provider_busy and not exc.pacing and provider_deadline is not None
                        and self._capacity_now() >= provider_deadline):
                    raise ProbeCapacityError(reason, provider_scoped=True, wait_expired=True) from None
            except Exception:  # Control-plane errors never authorize media.
                reason = "Probe skipped: account capacity or live status could not be verified"
                provider_busy = False
            remaining = deadline - self._capacity_now()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.5, remaining))
        raise ProbeCapacityError(reason, provider_scoped=provider_busy, wait_expired=provider_busy)

    @staticmethod
    def _validated_probe_stream(stream_id: int, fresh: dict, *, cached: dict | None) -> dict:
        """Validate identity before using account references or scheduler hints.

        A cached row cannot authorize a route after stream reassignment. Only
        the selected profile ID is retained as a hint; its classification and
        rewrite configuration come from the fresh account response.
        """
        unavailable = "Probe skipped: stream route capacity could not be verified"
        if type(stream_id) is not int or stream_id <= 0:
            raise ProbeCapacityError(unavailable)
        for row in (fresh,) if cached is None else (fresh, cached):
            if (not isinstance(row, dict)
                    or type(row.get("id")) is not int or row["id"] != stream_id
                    or not isinstance(row.get("url"), str) or not row["url"]
                    or "m3u_account" not in row):
                raise ProbeCapacityError(unavailable)
            account_id = row["m3u_account"]
            if account_id is not None and (type(account_id) is not int or account_id <= 0):
                raise ProbeCapacityError(unavailable)
        if cached is not None and any(cached[key] != fresh[key] for key in ("id", "url", "m3u_account")):
            raise ProbeCapacityError(unavailable)
        selected = cached.get("_selected_profile") if cached is not None else None
        if selected is not None and (
            fresh["m3u_account"] is None or not isinstance(selected, dict)
            or type(selected.get("id")) is not int or selected["id"] <= 0
        ):
            raise ProbeCapacityError(unavailable)
        stream = dict(fresh)
        stream.pop("_selected_profile", None)
        if selected is not None:
            stream["_selected_profile"] = {"id": selected["id"]}
        return stream

    def _probe_route_profiles(self, stream: dict, url: str, account: dict | None) -> list[dict]:
        """Prove supplied media and reserved capacity describe the same route.

        Validate classifications before branching; accountless and unselected
        calls still require exact URL identity. This helper never reroutes.
        """
        unavailable = "Probe skipped: profile capacity cannot be associated with the media route"
        if not isinstance(url, str) or not url:
            raise ProbeCapacityError(unavailable)
        selected = stream.get("_selected_profile")
        original_url = stream["url"]
        if account is None:
            if selected is not None or url != original_url:
                raise ProbeCapacityError(unavailable)
            return []
        profiles = account["profiles"]
        if type(account.get("max_streams")) is not int or account["max_streams"] < 0:
            raise ProbeCapacityError(unavailable)
        for profile in profiles:
            if (type(profile.get("is_default")) is not bool
                    or type(profile.get("is_active")) is not bool
                    or type(profile.get("max_streams")) is not int or profile["max_streams"] < 0):
                raise ProbeCapacityError(unavailable)
        defaults = [profile for profile in profiles if profile["is_default"]]
        if len(defaults) != 1:
            raise ProbeCapacityError(unavailable)
        default = defaults[0]
        candidates = [p for p in profiles if p["id"] == selected["id"]] if selected is not None else [default]
        if len(candidates) != 1 or not candidates[0]["is_active"]:
            raise ProbeCapacityError(unavailable)
        profile = candidates[0]
        expected_url = original_url
        if selected is not None:
            if not profile["is_default"] and any(not isinstance(profile.get(key), str) for key in ("search_pattern", "replace_pattern")):
                raise ProbeCapacityError(unavailable)
            expected_url = self._rewrite_url_for_profile(original_url, profile, require_match=True)
        if url != expected_url:
            raise ProbeCapacityError(unavailable)
        route_profiles = [profile]
        if not profile["is_default"] and expected_url == original_url:
            if not default["is_active"]:
                raise ProbeCapacityError(unavailable)
            route_profiles.append(default)
        return route_profiles

    async def _probe_live_profile_counts(self, profile_map: dict[int, int]) -> dict[int, int]:
        """Fresh counts, or <=30s last VERIFIED snapshot on a read failure.

        Cached counts never include our direct probes, and are reusable only
        with the same profile attribution. Failed reads never refresh the age.
        """
        unavailable = "Probe skipped: live status unavailable or stale; capacity cannot be verified"
        blocked = None
        try:
            try:
                status = await asyncio.wait_for(self.client.get_channel_stats(), timeout=10)
            except Exception as exc:
                blocked = classify_live_status_failure(exc)
                raise
            if not isinstance(status, dict) or not isinstance(status.get("channels"), list):
                raise ProbeCapacityError(unavailable)
            channels = status["channels"]
            if "count" in status and (type(status["count"]) is not int or status["count"] != len(channels)):
                raise ProbeCapacityError(unavailable)
            counts = {}
            for channel in channels:
                pid = channel.get("m3u_profile_id") if isinstance(channel, dict) else None
                if type(pid) is not int or pid not in profile_map:
                    raise ProbeCapacityError(unavailable)
                counts[pid] = counts.get(pid, 0) + 1
        except Exception:
            if blocked is not None:
                # Waiting cannot clear a login redirect or a refusal, and a
                # snapshot cannot stand in for a page ECM may no longer read.
                logger.error("[STREAM-PROBE] Live status page blocked (HTTP %s, %s); capacity cannot be verified",
                             blocked.status_code, blocked.kind)
                raise ProbeCapacityError(PROBE_LIVE_STATUS_STOPPED_PREFIX + blocked.detail,
                                         live_status_blocked=True) from None
            snapshot = self._probe_status_snapshot
            if (snapshot is None or self._capacity_now() - snapshot[0] > 30
                    or snapshot[2] != profile_map):
                raise ProbeCapacityError(unavailable, retryable=True) from None
            logger.warning("[STREAM-PROBE] Live status unavailable; using validated snapshot (age %.1fs)",
                           self._capacity_now() - snapshot[0])
            return dict(snapshot[1])
        self._probe_status_snapshot = (self._capacity_now(), counts, dict(profile_map))
        return counts

    def _check_local_probe_capacity(self, media_semaphore: asyncio.Semaphore | None) -> None:
        """Refuse on ECM's own limits: global probe capacity, a caller's media semaphore.

        Retryable and never provider-scoped. Reads only local state, so
        admission checks it under the admission lock before the account and
        live-status reads (52lid review L1). Each attempt still refreshes the
        stream (get_stream) first, outside the lock: a waiter's identity read
        is part of the wait, and the lock serializes everything after it.
        """
        limit = self.max_concurrent_probes if self.parallel_probing_enabled else 1
        if sum(self._probe_account_connections.values()) >= limit:
            raise ProbeCapacityError("Probe skipped: global probe capacity is full", retryable=True)
        if media_semaphore is not None and media_semaphore.locked():
            raise ProbeCapacityError("Probe skipped: scan media concurrency capacity is full", retryable=True)

    async def _reserve_probe_capacity(
        self, stream: dict, *, url: str,
        media_semaphore: asyncio.Semaphore | None = None,
    ) -> tuple[int, tuple[int, ...]]:
        """Select/validate the media route and locally reserve its profile(s).

        Dispatcharr copies account.max_streams to the DEFAULT profile; it is
        not a total cap over independent profile logins (upstream connection_pool).
        Shared server-group limits remain unverified and are never guessed.
        This serializes ECM admissions only, not later Dispatcharr viewers.
        """
        unavailable = "Probe skipped: account capacity could not be verified"
        if not isinstance(stream, dict) or "m3u_account" not in stream:
            raise ProbeCapacityError(unavailable)
        account_id = stream["m3u_account"]
        if account_id is None:
            self._probe_route_profiles(stream, url, None)
            raise ProbeCapacityError("Probe skipped: accountless capacity cannot be verified")
        if type(account_id) is not int or account_id <= 0:
            raise ProbeCapacityError(unavailable)

        async with self._probe_capacity_lock:
            # ECM-local limits first: refusing on them needs no Dispatcharr
            # read. Only reservations under this lock take these slots, so the
            # reads below cannot fill them, and acquire() below stays immediate.
            self._check_local_probe_capacity(media_semaphore)
            accounts = await asyncio.wait_for(self.client.get_m3u_accounts(), timeout=10)
            if not isinstance(accounts, list):
                raise ProbeCapacityError(unavailable)
            account_map, profile_map = {}, {}
            for account in accounts:
                if (not isinstance(account, dict) or type(account.get("id")) is not int
                        or account["id"] <= 0):
                    raise ProbeCapacityError(unavailable)
                aid = account["id"]
                if aid in account_map or not isinstance(account.get("profiles"), list):
                    raise ProbeCapacityError(unavailable)
                account_map[aid] = account
                for profile in account["profiles"]:
                    if (not isinstance(profile, dict) or type(profile.get("id")) is not int
                            or profile["id"] <= 0):
                        raise ProbeCapacityError(unavailable)
                    pid = profile["id"]
                    if pid in profile_map:
                        raise ProbeCapacityError(unavailable)
                    profile_map[pid] = aid
            account = account_map.get(account_id)
            if account is None:
                raise ProbeCapacityError(unavailable)
            self._probe_route_profiles(stream, url, account)
            if "server_group" not in account or account["server_group"] is not None:
                raise ProbeCapacityError("Probe skipped: shared server-group capacity cannot be verified")
            profile_active = await self._probe_live_profile_counts(profile_map)
            account_active = sum(count for pid, count in profile_active.items() if profile_map[pid] == account_id)
            local_account = self._probe_account_connections.get(account_id, 0)

            # Keep the tuner's separate physical limit even if metadata says
            # unlimited. Do not silently turn HDHomeRun into an IPTV spare login.
            is_tuner = ':5004/' in url or 'hdhomerun' in url.lower()
            if is_tuner and account_active + local_account >= 2:
                raise ProbeCapacityError("Probe skipped: tuner capacity is full", retryable=True,
                                         provider_scoped=account_active > 0)
            if self._is_account_held(account_id):
                raise ProbeCapacityError(PROBE_BACKOFF_REASON, retryable=True, provider_scoped=True,
                                         pacing=True)
            if (account_id in self._account_ramp_state
                    and local_account >= self._get_account_ramp_limit(account_id, 0, 0)):
                raise ProbeCapacityError(PROBE_RAMP_FULL_REASON, retryable=True, provider_scoped=True,
                                         pacing=True)

            profiles = sorted((p for p in account["profiles"] if p["is_active"]),
                              key=lambda p: (not p["is_default"], p["id"]))
            self._account_profiles[account_id] = profiles
            self._profile_max_streams.update({p["id"]: p["max_streams"] for p in profiles})
            # An explicit selected route must still prove its supplied URL;
            # ordinary callers delegate selection to this common admission path.
            pinned = stream.get("_selected_profile")
            if pinned is not None:
                candidates = [p for p in profiles if p["id"] == pinned["id"]]
            elif is_tuner:
                candidates = [p for p in profiles if p["is_default"]]
            else:
                candidates = profiles
            eligible = []
            route_error = None
            full_profiles = {}
            provider_full = False
            for profile in candidates:
                try:
                    media_url = (self._rewrite_url_for_profile(stream["url"], profile, require_match=True)
                                 if not profile["is_default"] else stream["url"])
                    candidate = {**stream, "_selected_profile": profile}
                    routes = self._probe_route_profiles(candidate, media_url, account)
                except Exception:
                    route_error = ProbeCapacityError("Probe skipped: profile route capacity cannot be verified")
                    continue
                # Identity aliases cannot manufacture independent headroom.
                # Charge the same URL's known sibling profiles as well, even
                # when the default route was selected rather than its alias.
                for sibling in profiles:
                    if any(p["id"] == sibling["id"] for p in routes):
                        continue
                    try:
                        sibling_url = (stream["url"] if sibling["is_default"] else
                                       self._rewrite_url_for_profile(stream["url"], sibling, require_match=True))
                    except Exception:
                        continue
                    if sibling_url == media_url:
                        routes.append(sibling)
                # Account settings mirror the default's cap; if a transient or
                # older response disagrees, honor the narrower declared default
                # allowance, never impose it on a separate rewritten login.
                limits = {
                    p["id"]: min((n for n in (p["max_streams"], account["max_streams"] if p["is_default"] else 0)
                                  if n > 0), default=0)
                    for p in routes
                }
                if all(limits[p["id"]] == 0 or (
                    (account_active + local_account if len(routes) > 1 else
                     profile_active.get(p["id"], 0) + self._probe_profile_connections.get(p["id"], 0))
                    < limits[p["id"]]
                ) for p in routes):
                    eligible.append((profile, media_url, routes))
                else:
                    for p in routes:
                        others = account_active if len(routes) > 1 else profile_active.get(p["id"], 0)
                        used = others + (local_account if len(routes) > 1 else
                                         self._probe_profile_connections.get(p["id"], 0))
                        if limits[p["id"]] > 0 and used >= limits[p["id"]]:
                            full_profiles[p["id"]] = f"{name_phrase(p, 'profile')}: {used}/{limits[p['id']]} connections"
                            # Full only on ECM's own reservations is a local limit.
                            if others > 0:
                                provider_full = True
            if not eligible:
                if route_error and len(candidates) == 1:
                    raise route_error
                reason = "Probe skipped: profile capacity is full"
                if route_error:
                    reason += " or profile routes cannot be verified"
                if full_profiles:
                    reason += " (" + "; ".join(list(full_profiles.values())[:8]) + ")"
                raise ProbeCapacityError(reason, retryable=bool(full_profiles), provider_scoped=provider_full)
            selected = self._select_probe_profile(account_id, profile_active, self._probe_profile_connections, 0,
                                                  account_active + local_account,
                                                  eligible_profile_ids={item[0]["id"] for item in eligible})
            profile, media_url, route_profiles = next(item for item in eligible if item[0]["id"] == selected["id"])
            if media_semaphore is not None:
                # Checked under the shared admission lock. acquire() completes
                # immediately without yielding; waiters never hold this slot.
                await media_semaphore.acquire()
            stream["_selected_profile"] = profile
            stream["_probe_media_url"] = media_url
            # Bead cwa39: the account the media comes from, read with the rest
            # of this admission, for the public-to-LAN rule in probe_stream.
            stream["_m3u_source"] = M3UAccountSource.for_account(account)
            self._probe_account_connections[account_id] = local_account + 1
            profile_ids = tuple(p["id"] for p in route_profiles)
            for pid in profile_ids:
                self._probe_profile_connections[pid] = self._probe_profile_connections.get(pid, 0) + 1
            return account_id, profile_ids

    async def _probe_stream_admitted(
        self, stream_id: int, url: str | None, name: str | None = None,
        *, stream: dict | None = None, black_screen_only: bool = False,
    ) -> dict:
        """
        Probe a single stream using ffprobe.
        Returns the probe result dict.
        """
        logger.debug("[STREAM-PROBE] probe_stream() called for stream_id=%s, name=%s, url=%s", stream_id, name, 'present' if url else 'missing')

        if not url:
            logger.warning("[STREAM-PROBE] Stream %s has no URL, marking as failed", stream_id)
            return await self._save_failed_probe_and_push(
                stream_id, name, "failed", "No URL available"
            )

        if black_screen_only:
            # Standalone scan: same admission/ownership, no full probe or health
            # save. The task retains its existing indeterminate/error contract.
            return {"stream_id": stream_id, "probe_status": "success",
                    "is_black_screen": await self._detect_black_screen(url, stream_id=stream_id)}

        try:
            user_agent = await StreamUserAgentResolver(self.client).resolve(stream, stream_id=stream_id)
            logger.debug("[STREAM-PROBE] Running ffprobe for stream %s", stream_id)
            result = await self._run_ffprobe(url, user_agent=user_agent)
            logger.info("[STREAM-PROBE] Stream %s ffprobe succeeded", stream_id)

            if self.use_resdet_for_resolution:
                width, height = await self._run_resdet(url, user_agent=user_agent)
                for stream in result.get("streams", []):
                    if stream.get("codec_type") == "video":
                        stream["width"] = width
                        stream["height"] = height
                        break

            # Measure actual bitrate by downloading stream data
            logger.debug("[STREAM-PROBE] Measuring bitrate for stream %s", stream_id)
            measured_bitrate = await self._measure_stream_bitrate(url, user_agent=user_agent)

            # Black screen detection (opt-in). `is_black` stays None when
            # detection is disabled OR when it returned indeterminate (timeout
            # / no YAVG data), so _save_probe_result knows not to overwrite
            # any prior is_black_screen value.
            is_black: Optional[bool] = None
            if self.black_screen_detection_enabled:
                logger.debug("[STREAM-PROBE] Running black screen detection for stream %s", stream_id)
                is_black = await self._detect_black_screen(url, user_agent=user_agent)

            # Save probe result with both ffprobe metadata and measured bitrate
            saved = self._save_probe_result(
                stream_id, name, result, "success", None, measured_bitrate, is_black
            )
            # Optionally reflect stats back to Dispatcharr. Fire-and-forget semantics:
            # any failure is logged but never fails the probe.
            await self._push_stats_to_dispatcharr(stream_id, saved, blank_detected=is_black)
            return saved
        except asyncio.TimeoutError:
            logger.warning("[STREAM-PROBE] Stream %s probe timed out after %ss", stream_id, self.probe_timeout)
            return await self._save_failed_probe_and_push(
                stream_id, name, "timeout", PROBE_NETWORK_ROUTE_GUIDANCE
            )
        except Exception as e:
            # FFmpeg/ffprobe diagnostics can contain the provider URL (including
            # embedded credentials) or a redirect target, so subprocess text is
            # never copied into logs or persisted state. An exception ECM's OWN
            # guard raised is a different kind of value: its message is a fixed
            # string we wrote, and it is exactly the one line the operator needs.
            # Classify by ORIGIN (log_safe_detail, operator_safe_detail), not
            # by inspecting the message. Bead enhancedchannelmanager-3dn59. A
            # base SSRFError names its host and address in the log only (sfmql).
            detail = log_safe_detail(e)
            report_detail = operator_safe_detail(e)
            if detail is None and isinstance(e, httpx.HTTPStatusError):
                # The integer status only; httpx's message names the URL (GH #1151).
                detail = report_detail = f"Provider returned HTTP {int(e.response.status_code)}"
            if detail is not None:
                logger.error(
                    "[STREAM-PROBE] Stream %s probe failed (%s): %s",
                    stream_id,
                    type(e).__name__,
                    detail,
                )
            else:
                logger.error(
                    "[STREAM-PROBE] Stream %s probe failed (%s)",
                    stream_id,
                    type(e).__name__,
                )
            if isinstance(e, ProbeNetworkRouteError):
                public_error = PROBE_NETWORK_ROUTE_GUIDANCE
            elif report_detail is not None:
                # Surfaced in the run report's failure breakdown, so a wholesale
                # guard rejection reads as one named cause instead of N nameless
                # failures.
                public_error = report_detail
            else:
                public_error = "Probe failed"
            if not is_probe_stream_evidence(e):
                # Not stream evidence: no strike, no alive:false (q7yir).
                return await self._save_failed_probe_and_push(
                    stream_id, name, PROBE_ECM_ERROR_STATUS, public_error,
                    stream_evidence=False,
                )
            return await self._save_failed_probe_and_push(
                stream_id, name, "failed", public_error,
            )

    async def _save_failed_probe_and_push(
        self, stream_id: int, name: str | None, status: str, error_message: str,
        *, stream_evidence: bool = True,
    ) -> dict:
        """Record an unsuccessful probe, then offer it to the Dispatcharr push.

        The push decides whether the strike threshold makes it ``alive: false``
        (GH-1062); it never raises, so the saved result is always returned.
        ``stream_evidence=False`` (an ECM-side or Dispatcharr-side failure, see
        PROBE_NON_STREAM_EVIDENCE_ERRORS, saved as PROBE_ECM_ERROR_STATUS)
        never tells Dispatcharr anything about the stream.
        """
        saved = self._save_probe_result(stream_id, name, None, status, error_message)
        if stream_evidence:
            await self._push_stats_to_dispatcharr(stream_id, saved)
        return saved

    async def _run_ffprobe(self, url: str, _retry_attempt: int = 0, *, user_agent: str | None = None) -> dict:
        """Share one retry budget between relay startup and subprocess failures."""
        if user_agent is None:
            user_agent = await StreamUserAgentResolver(self.client).resolve()
        for attempt in range(_retry_attempt, self.probe_retry_count + 1):
            try:
                return await self._run_ffprobe_once(url, user_agent=user_agent)
            except (httpx.HTTPStatusError, httpx.ConnectError, httpx.ReadError,
                    httpx.WriteError, httpx.RemoteProtocolError, _TransientProbeError) as exc:
                retryable = isinstance(exc, _TransientProbeError) or is_retryable_stream_failure(exc)
                if not retryable or attempt >= self.probe_retry_count:
                    if isinstance(exc, _TransientProbeError):
                        raise RuntimeError("ffprobe failed: [REDACTED diagnostic]") from None
                    raise
                # The per-attempt relay context has already closed before delay.
                logger.info(
                    "[STREAM-PROBE] Transient provider error (%s) — retry %s/%s in %ss",
                    type(exc).__name__, attempt + 1, self.probe_retry_count, self.probe_retry_delay,
                )
                await asyncio.sleep(self.probe_retry_delay)
        raise RuntimeError("ffprobe retry budget exhausted")

    @staticmethod
    def _subprocess_http_timeout(read_timeout: float) -> httpx.Timeout:
        """Finite inactivity budgets; not a limit on the full media sample."""
        return httpx.Timeout(connect=10.0, read=read_timeout, write=10.0, pool=10.0)

    async def _run_ffprobe_once(self, url: str, *, user_agent: str) -> dict:
        """Acquire a fresh validated relay, run ffprobe and parse JSON output."""
        headers = {"User-Agent": user_agent}
        async with validated_subprocess_input(
            url, headers=headers, scheme_downgrade=PROBE_SCHEME_DOWNGRADE,
            timeout=self._subprocess_http_timeout(self.probe_timeout + 5.0),
            startup_timeout=self.probe_timeout,
        ) as subprocess_input:
            timeout_options, input_argument = input_io_timeout(
                subprocess_input.argument, self.probe_timeout * 1000000
            )
            cmd = [
                "ffprobe",
                "-v",
                "error",  # Show errors in stderr (was "quiet" which suppressed everything)
                "-protocol_whitelist", (
                    RELAY_PROTOCOL_WHITELIST
                    if subprocess_input.is_http_relay
                    else FFPROBE_PROTOCOL_WHITELIST
                ),
                "-format_whitelist", (
                    RELAY_FORMAT_WHITELIST
                    if subprocess_input.is_http_relay
                    else DIRECT_FORMAT_WHITELIST
                ),
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                *timeout_options,
                input_argument,
            ]

            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=self.probe_timeout + 5
                )
            except asyncio.CancelledError:
                process.kill()
                await asyncio.shield(process.wait())
                raise
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                await subprocess_input.raise_for_relay_failure()
                raise

            await subprocess_input.raise_for_relay_failure()

        if process.returncode != 0:
            # Classify the complete diagnostic only after removing the exact
            # input URL. URLs may themselves contain words such as
            # "connection to", and truncating before redaction can both create
            # false network classifications and hide a real marker that comes
            # after a long credential-bearing URL.
            error_text = stderr.decode(errors="replace").strip() if stderr else ""
            # FFmpeg prints the input it was given. For RTP and UDP that carries
            # ECM's ``timeout=`` (and no longer contains the provider URL as typed),
            # which would otherwise read as a network failure.
            if input_argument != subprocess_input.argument:
                error_text = error_text.replace(input_argument, "[REDACTED stream URL]")
            error_text = error_text.replace(url, "[REDACTED stream URL]")
            error_text = _PROBE_DIAGNOSTIC_NOISE_RE.sub(" ", error_text)
            if not error_text:
                error_text = f"Exit code {process.returncode} (no stderr output)"

            # Deterministic FFmpeg refusals get fixed text and no retry. A
            # protocol, segment-extension or format refusal is ECM's input policy; a
            # segment that is not media is the provider's.
            for pattern, message, error_type in _FFPROBE_DIAGNOSTIC_CATEGORIES:
                if pattern.search(error_text):
                    raise error_type(message)

            # Retry only on genuinely transient errors (server errors, connection drops).
            # Do NOT retry 404 (dead stream), connection timeouts (server down), or
            # invalid data (corrupt stream) — these won't succeed on retry and just
            # waste semaphore time.
            transient_patterns = ("5XX", "500", "502", "503", "520", "Input/output error", "Stream ends prematurely", "Connection reset", "Broken pipe")
            if any(p in error_text for p in transient_patterns) and not any(
                status in error_text for status in ("401", "403", "404")
            ):
                raise _TransientProbeError("ffprobe failed: [REDACTED diagnostic]")

            if any(marker in error_text.lower() for marker in NETWORK_FAILURE_MARKERS):
                raise ProbeNetworkRouteError("Provider connection failed")
            raise RuntimeError("ffprobe failed: [REDACTED diagnostic]")

        output = stdout.decode()
        if not output.strip():
            raise RuntimeError("ffprobe returned empty output")

        return json.loads(output)

    async def _run_resdet(self, url: str, *, user_agent: str | None = None) -> tuple[int, int]:
        """Serialize the complete native frame-extract and analysis pipeline."""
        try:
            async with ResdetPipelineLock(self._resdet_lock_path) as pipeline_lock:
                return await self._run_resdet_pipeline(url, pipeline_lock.fileno(), user_agent=user_agent)
        except ResdetLockError:
            raise ResolutionDetectionError("resdet pipeline lock is unavailable") from None

    async def _run_resdet_pipeline(self, url: str, lock_fd: int, *, user_agent: str | None = None) -> tuple[int, int]:
        """Decode one bounded Y4M frame, then analyze that local file with resdet."""

        async def kill_and_reap(process) -> None:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, 9)
                except ProcessLookupError:
                    pass
            await asyncio.shield(process.wait())

        async def read_bounded_output(
            process, limit: int, invalid_message: str
        ) -> bytes:
            async def read_and_wait() -> bytes:
                try:
                    output = await process.stdout.readexactly(limit + 1)
                except asyncio.IncompleteReadError as exc:
                    output = exc.partial
                if len(output) > limit:
                    await kill_and_reap(process)
                    raise ResolutionDetectionError(invalid_message)
                await process.wait()
                return output

            try:
                return await asyncio.wait_for(
                    read_and_wait(), timeout=self.probe_timeout + 7
                )
            except (asyncio.TimeoutError, asyncio.CancelledError):
                await kill_and_reap(process)
                raise

        if user_agent is None:
            user_agent = await StreamUserAgentResolver(self.client).resolve()
        headers = {"User-Agent": user_agent}
        with tempfile.TemporaryDirectory(prefix="ecm-resdet-") as directory:
            frame_path = Path(directory) / "frame.y4m"
            async with validated_subprocess_input(
                url, headers=headers, scheme_downgrade=PROBE_SCHEME_DOWNGRADE,
                timeout=self._subprocess_http_timeout(self.probe_timeout + 5.0),
                startup_timeout=self.probe_timeout,
            ) as subprocess_input:
                timeout_options, input_argument = input_io_timeout(
                    subprocess_input.argument, self.probe_timeout * 1000000
                )
                ffmpeg = await asyncio.create_subprocess_exec(
                    "/usr/bin/timeout",
                    "--signal=KILL",
                    f"{self.probe_timeout + 5}s",
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    (
                        RELAY_PROTOCOL_WHITELIST
                        if subprocess_input.is_http_relay
                        else FFPROBE_PROTOCOL_WHITELIST
                    ),
                    "-format_whitelist",
                    (
                        RELAY_FORMAT_WHITELIST
                        if subprocess_input.is_http_relay
                        else DIRECT_FORMAT_WHITELIST
                    ),
                    *timeout_options,
                    "-i",
                    input_argument,
                    "-frames:v",
                    "1",
                    "-an",
                    "-sn",
                    "-dn",
                    "-pix_fmt",
                    "yuv420p",
                    "-f",
                    "yuv4mpegpipe",
                    "-fs",
                    str(RESDET_FRAME_MAX_BYTES),
                    "-y",
                    "pipe:1",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                    pass_fds=(lock_fd,),
                )
                try:
                    frame_data = await read_bounded_output(
                        ffmpeg,
                        RESDET_FRAME_MAX_BYTES,
                        "resdet returned an invalid frame",
                    )
                except asyncio.TimeoutError:
                    await subprocess_input.raise_for_relay_failure()
                    raise ResolutionDetectionError(
                        "resdet resolution detection timed out"
                    ) from None
                except ResolutionDetectionError:
                    await subprocess_input.raise_for_relay_failure()
                    raise

                await subprocess_input.raise_for_relay_failure()

            if ffmpeg.returncode in (124, 137):
                raise ResolutionDetectionError("resdet resolution detection timed out")
            if ffmpeg.returncode != 0:
                raise ResolutionDetectionError(
                    "resdet frame extraction failed"
                )
            self._validate_resdet_y4m_frame(frame_data)
            try:
                frame_path.write_bytes(frame_data)
            except OSError:
                raise ResolutionDetectionError(
                    "resdet frame extraction failed"
                ) from None
            process = await asyncio.create_subprocess_exec(
                "/usr/bin/timeout",
                "--signal=KILL",
                f"{self.probe_timeout + 5}s",
                "/usr/local/bin/resdet",
                "-R",
                "Y4M",
                "-v",
                "1",
                "-n",
                "1",
                str(frame_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
                pass_fds=(lock_fd,),
            )
            try:
                stdout = await read_bounded_output(
                    process,
                    RESDET_OUTPUT_MAX_BYTES,
                    "resdet returned an invalid resolution",
                )
            except asyncio.TimeoutError:
                raise ResolutionDetectionError(
                    "resdet resolution detection timed out"
                ) from None

            if process.returncode in (124, 137):
                raise ResolutionDetectionError("resdet resolution detection timed out")
            if process.returncode != 0:
                raise ResolutionDetectionError("resdet resolution detection failed")

            parts = stdout.decode(errors="replace").strip().split()
            try:
                width, height = (int(value) for value in parts)
            except ValueError:
                raise ResolutionDetectionError(
                    "resdet returned an invalid resolution"
                ) from None
            if width <= 0 or height <= 0:
                raise ResolutionDetectionError("resdet returned an invalid resolution")
            return width, height

    @staticmethod
    def _validate_resdet_y4m_frame(frame_data: bytes) -> None:
        """Validate FFmpeg's one-frame yuv420p Y4M artifact without allocating from it."""
        if not frame_data or len(frame_data) > RESDET_FRAME_MAX_BYTES:
            raise ResolutionDetectionError("resdet returned an invalid frame")
        header_end = frame_data.find(b"\n")
        if header_end < 0 or header_end > 4096:
            raise ResolutionDetectionError("resdet returned an invalid frame")
        try:
            tokens = frame_data[:header_end].decode("ascii").split(" ")
        except UnicodeDecodeError:
            raise ResolutionDetectionError("resdet returned an invalid frame") from None
        if not tokens or tokens[0] != "YUV4MPEG2" or any(not token for token in tokens):
            raise ResolutionDetectionError("resdet returned an invalid frame")

        dimensions: dict[str, int] = {}
        for axis in ("W", "H"):
            values = [token[1:] for token in tokens[1:] if token.startswith(axis)]
            if len(values) != 1 or re.fullmatch(r"[1-9][0-9]{0,9}", values[0]) is None:
                raise ResolutionDetectionError("resdet returned an invalid frame")
            dimensions[axis] = int(values[0])
        chroma = [token for token in tokens[1:] if token.startswith("C")]
        if len(chroma) != 1 or chroma[0] not in {
            "C420",
            "C420jpeg",
            "C420mpeg2",
            "C420paldv",
        }:
            raise ResolutionDetectionError("resdet returned an invalid frame")

        width, height = dimensions["W"], dimensions["H"]
        pixels = width * height
        if (
            width > RESDET_MAX_WIDTH
            or height > RESDET_MAX_HEIGHT
            or pixels > RESDET_MAX_PIXELS
        ):
            raise ResolutionDetectionError("resdet returned an invalid frame")
        frame_start = header_end + 1
        marker = b"FRAME\n"
        if frame_data[frame_start : frame_start + len(marker)] != marker:
            raise ResolutionDetectionError("resdet returned an invalid frame")
        chroma_pixels = ((width + 1) // 2) * ((height + 1) // 2)
        required_size = frame_start + len(marker) + pixels + 2 * chroma_pixels
        if required_size > RESDET_FRAME_MAX_BYTES or len(frame_data) != required_size:
            raise ResolutionDetectionError("resdet returned an invalid frame")

    async def _measure_stream_bitrate(
        self, url: str, *, user_agent: str | None = None
    ) -> Optional[BitrateSample]:
        """Sample the stream on one connection and measure its media-time bitrate.

        GH-1029: the bitrate is MPEG-TS bytes over the media time (video DTS
        span) they carry, so a provider's connect burst or slow start cannot
        move it (see ``media_bitrate``). The connection closes as soon as
        ``bitrate_sample_duration`` seconds of whole GOPs have arrived
        (``_sample_has_enough_media``), and never
        later than ``bitrate_sample_duration`` wall seconds after the request
        started; a bursting provider is released early, a slow one is cut off
        on time with whatever media arrived. Wall-clock delivery rate is kept
        only as ``download_throughput_bps``.

        GH-1056: the deadline also bounds the wait for each chunk, so a
        provider that bursts and then goes silent is cut off at the deadline
        rather than at the HTTP read timeout. The sample is ``stalled`` when
        no bytes arrived for ``STALL_SILENCE_SECONDS`` while a player would
        have had nothing left to show (bead q8gcm), and
        ``short_media`` when it timed an MPEG-TS stream but carried less than
        ``MIN_BITRATE_MEDIA_SECONDS`` of media.

        An HLS playlist body is measured from its segments instead
        (``_measure_hls_bitrate``, bead 0m06f.6.8), within the same deadline.

        Returns None if the request fails; otherwise a sample whose media
        fields are None when the bytes carried no usable MPEG-TS timestamps.
        """
        watch: LoopLagWatch | None = None
        try:
            logger.debug("[STREAM-PROBE] Starting bitrate measurement for %ss...", self.bitrate_sample_duration)

            estimator = TsMediaBitrateEstimator()
            bytes_received = 0
            clock = self._bitrate_clock
            started = clock()
            deadline = started + self.bitrate_sample_duration
            first_byte_at = None
            # The body, kept only while it may be an HLS playlist (bounded).
            playlist: bytearray | None = bytearray()
            playlist_url = url
            body_complete = False
            # GH-1056 stall evidence (bead q8gcm): when the first video
            # timestamp arrived, when video bytes last arrived, how much loop
            # lag had accrued by then, and whether a silence left a player
            # with nothing to show for STALL_SILENCE_SECONDS.
            timed_at: float | None = None
            lag_at_timed = 0.0
            last_video_at: float | None = None
            lag_at_last_video = 0.0
            video_bytes_seen = 0
            stalled = False
            burst = False
            watch = self._bitrate_loop_watch()

            def note_silence(now: float) -> None:
                """Check the silence since video bytes last arrived, ending at wall time ``now``.

                Runs before the bytes that end it are fed: what a player had
                during the silence is what arrived before it.
                """
                nonlocal stalled
                if timed_at is None or last_video_at is None or not estimator.timed:
                    return
                playback = estimator.playback_seconds
                if playback <= 0:
                    return  # one frame so far: how long it is shown is unknown
                # The player has shown everything received from this moment.
                dry_from = max(last_video_at, timed_at + playback)
                # All loop lag since the last video, even lag before the
                # player ran dry: this errs toward not flagging.
                busy = watch.lagged() - lag_at_last_video
                if now - dry_from - busy >= STALL_SILENCE_SECONDS:
                    stalled = True

            def note_burst(now: float) -> None:
                """Check, after feeding a chunk, whether media arrived far faster than real time."""
                nonlocal burst
                if timed_at is None or not estimator.timed:
                    return
                media_seconds = estimator.media_seconds
                if (
                    media_seconds >= BURST_MIN_MEDIA_SECONDS
                    and media_seconds >= BURST_REALTIME_FACTOR * (now - timed_at)
                ):
                    burst = True

            # Stream download with timeout (all four parameters required by httpx.Timeout)
            timeout = httpx.Timeout(
                connect=10.0,
                read=self.bitrate_sample_duration + 5.0,
                write=10.0,
                pool=10.0
            )

            if user_agent is None:
                user_agent = await StreamUserAgentResolver(self.client).resolve()
            headers = {"User-Agent": user_agent}
            async with self._bitrate_request(url, headers=headers, timeout=timeout) as response:
                response.raise_for_status()
                playlist_url = _served_url(response, url)
                playlist_from_public = served_from_public_address(response)

                chunks = response.aiter_bytes(chunk_size=BITRATE_READ_SIZE).__aiter__()
                while True:
                    remaining = deadline - clock()
                    if remaining <= 0:
                        break
                    try:
                        # Bounded by the deadline, not only the HTTP read
                        # timeout: a provider that stops sending is cut off
                        # on time and its silence counts (GH-1056).
                        chunk = await self._bitrate_wait_for(chunks.__anext__(), remaining)
                    except StopAsyncIteration:
                        body_complete = True
                        break
                    except TimeoutError:
                        break
                    now = clock()
                    if first_byte_at is None:
                        first_byte_at = now
                    note_silence(now)
                    bytes_received += len(chunk)
                    estimator.feed(chunk)
                    if timed_at is None and estimator.timed:
                        timed_at = now
                        lag_at_timed = watch.lagged()
                    if estimator.video_activity_bytes > video_bytes_seen:
                        # Only video ends a silence (review M3), on any PID:
                        # video that moved to a new PID still arrives.
                        video_bytes_seen = estimator.video_activity_bytes
                        last_video_at = now
                        lag_at_last_video = watch.lagged()
                    note_burst(now)
                    playlist = _keep_playlist_bytes(playlist, chunk)
                    if _sample_has_enough_media(estimator, self.bitrate_sample_duration):
                        break

            finished = clock()
            note_silence(finished)
            slow = False
            # After a video PID change the measured PID's playback time
            # stops advancing, so delivery speed is unknown: never slow.
            if timed_at is not None and estimator.timed and not estimator.video_pid_changed:
                # Review M1: delivery rate for the bitrate-storage decision
                # only; ECM's own loop lag is not the provider's slowness.
                elapsed = finished - timed_at - (watch.lagged() - lag_at_timed)
                playback = estimator.playback_seconds
                slow = (
                    elapsed - playback >= SLOW_DEFICIT_SECONDS
                    and playback < SLOW_REALTIME_FRACTION * elapsed
                )
            watch.close()  # the HLS segment reads below are not timed for stalls
            min_media_seconds = min(MIN_BITRATE_MEDIA_SECONDS, self.bitrate_sample_duration)
            media = estimator.result(min_media_seconds=min_media_seconds)
            throughput = None
            if first_byte_at is not None and finished - first_byte_at >= MIN_THROUGHPUT_WINDOW_SECONDS:
                throughput = int(bytes_received * 8 / (finished - first_byte_at))
            sample = BitrateSample(
                video_bps=media.video_bps if media else None,
                total_bps=media.total_bps if media else None,
                download_throughput_bps=throughput,
                media_seconds=media.media_seconds if media else None,
                short_media=(
                    media is None
                    and estimator.timed
                    and estimator.media_seconds < min_media_seconds
                ),
                stalled=stalled,
                burst=burst,
                slow=slow,
            )
            if stalled:
                logger.warning(
                    "[STREAM-PROBE] Bitrate sample stalled: no data for %.1fs or more with "
                    "%.2fs of video received in %.2fs since the first video data",
                    STALL_SILENCE_SECONDS, estimator.playback_seconds, finished - timed_at,
                )
            if (
                media is None
                and body_complete
                and playlist is not None
                and hls_playlist.is_playlist(playlist)
            ):
                return await self._measure_hls_bitrate(
                    bytes(playlist), playlist_url, headers=headers, timeout=timeout,
                    deadline=started + self.bitrate_sample_duration, fallback=sample,
                    served_from_public=playlist_from_public,
                )
            if media:
                logger.info(
                    "[STREAM-PROBE] Measured media bitrate over %.2fs of media "
                    "(%d segment(s), keyframe-aligned=%s): video %d bps, total %d bps; "
                    "download throughput %s bps",
                    media.media_seconds, media.segments, media.keyframe_aligned,
                    media.video_bps, media.total_bps, throughput,
                )
            else:
                logger.info(
                    "[STREAM-PROBE] No media-time bitrate (%d bytes, no usable MPEG-TS "
                    "timestamps over %.2fs of media); download throughput %s bps",
                    bytes_received, estimator.media_seconds, throughput,
                )
            return sample

        except httpx.HTTPStatusError as e:
            logger.warning("[STREAM-PROBE] HTTP error during bitrate measurement: %s", e.response.status_code)
            return None
        except httpx.TimeoutException:
            logger.warning("[STREAM-PROBE] Timeout during bitrate measurement")
            return None
        except Exception as e:
            # Client exceptions can include the requested URL or a redirect
            # target. Keep diagnostics useful without exposing either value --
            # except for ECM's own guard exceptions, whose messages are fixed
            # strings we wrote (bead enhancedchannelmanager-3dn59).
            detail = log_safe_detail(e)
            if detail is not None:
                logger.warning(
                    "[STREAM-PROBE] Failed to measure bitrate (%s): %s",
                    type(e).__name__,
                    detail,
                )
            else:
                logger.warning(
                    "[STREAM-PROBE] Failed to measure bitrate (%s)",
                    type(e).__name__,
                )
            return None
        finally:
            if watch is not None:
                watch.close()

    @staticmethod
    def _bitrate_request(
        url: str, *, headers: dict, timeout: httpx.Timeout,
        listed_by_public_playlist: bool = False,
    ):
        """The bitrate sample's one outbound GET: the stream URL, an HLS
        variant playlist, and each HLS segment all use it, so every request
        gets the same SSRF validation, DNS pinning, redirect cap and probe
        scheme-downgrade policy as the stream URL itself.

        ``listed_by_public_playlist`` (bead 5bjhu): ``url`` is a variant or
        segment a playlist served from a public address listed, so a first
        hop in the LAN band is refused."""
        return stream_request(
            url,
            timeout=timeout,
            headers=headers,
            scheme_downgrade=PROBE_SCHEME_DOWNGRADE,
            listed_by_public_playlist=listed_by_public_playlist,
        )

    async def _read_hls_playlist(
        self, url: str, *, headers: dict, timeout: httpx.Timeout,
        listed_by_public_playlist: bool = False,
    ) -> tuple[bytes, str, bool]:
        """Read one playlist, refusing it past ``hls_playlist.MAX_PLAYLIST_BYTES``.

        Returns the body, the URL it was served from, and whether it was
        served from a public address (``served_from_public_address``).
        """
        async with self._bitrate_request(
            url, headers=headers, timeout=timeout,
            listed_by_public_playlist=listed_by_public_playlist,
        ) as response:
            response.raise_for_status()
            served = _served_url(response, url)
            from_public = served_from_public_address(response)
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                body += chunk
                if len(body) > hls_playlist.MAX_PLAYLIST_BYTES:
                    raise hls_playlist.HlsUnmeasurable("HLS playlist exceeds the size limit")
        return bytes(body), served, from_public

    async def _measure_hls_bitrate(
        self,
        playlist: bytes,
        playlist_url: str,
        *,
        headers: dict,
        timeout: httpx.Timeout,
        deadline: float,
        fallback: BitrateSample,
        served_from_public: bool = True,
    ) -> Optional[BitrateSample]:
        """Measure an HLS stream's media-time bitrate from a bounded run of segments.

        Bead 0m06f.6.8. ``playlist`` is the body already read from the stream
        URL and ``playlist_url`` the URL it was served from after redirects.
        ``served_from_public`` says whether that body came from a public
        address (default True, failing closed): then a variant or segment it
        lists may not be in the LAN band (bead 5bjhu), and the same holds for
        the segments of a variant served from a public address.
        A master playlist is followed once, to its first listed variant. The
        segments ``hls_playlist.choose_segments`` picks are fetched one at a
        time (never two connections at once, so the probe's one-connection
        reservation still holds) and fed to the TS estimator, which measures
        bytes over the video DTS span exactly as for a TS stream.

        Bounds: at most ``hls_playlist.MAX_SAMPLE_SEGMENTS`` segments and
        ``hls_playlist.MAX_SAMPLE_BYTES`` segment bytes; stops between chunks
        once ``bitrate_sample_duration`` seconds of whole GOPs arrived
        (``_sample_has_enough_media``) or at
        ``deadline`` (the TS sample's deadline); a stalled server is cut off
        ``HLS_DEADLINE_GRACE_SECONDS`` after it. Task cancellation propagates
        and closes the open segment.

        Returns the measured sample. Returns ``fallback`` (the playlist-only
        sample, whose media fields are None, so the declared peak stays) when
        the playlist cannot be sampled, the segments carry no usable MPEG-TS
        timestamps, or anything unexpected fails. Returns None when a variant
        or segment request failed before enough media arrived: like a refused
        TS request, that says nothing new about the stream, so a previous
        measurement is kept (review P-2).
        """
        clock = self._bitrate_clock
        target = self.bitrate_sample_duration
        estimator = TsMediaBitrateEstimator()
        segment_bytes = 0
        first_byte_at = None
        request_failed = False
        fetched = 0

        def done(now: float) -> bool:
            return (
                _sample_has_enough_media(estimator, target)
                or now >= deadline
                or segment_bytes >= hls_playlist.MAX_SAMPLE_BYTES
            )

        try:
            remaining = deadline - clock()
            if remaining <= 0:
                raise hls_playlist.HlsUnmeasurable("no time left in the bitrate sample")
            async with asyncio.timeout(remaining + HLS_DEADLINE_GRACE_SECONDS):
                parsed = hls_playlist.parse_playlist(playlist, playlist_url)
                if isinstance(parsed, hls_playlist.MasterPlaylist):
                    body, served, served_from_public = await self._read_hls_playlist(
                        hls_playlist.choose_variant(parsed), headers=headers, timeout=timeout,
                        listed_by_public_playlist=served_from_public,
                    )
                    parsed = hls_playlist.parse_playlist(body, served)
                    if not isinstance(parsed, hls_playlist.MediaPlaylist):
                        raise hls_playlist.HlsUnmeasurable("HLS variant is itself a master playlist")
                segments = hls_playlist.choose_segments(
                    parsed, target_seconds=target, max_segments=hls_playlist.MAX_SAMPLE_SEGMENTS,
                )
                for segment in segments:
                    if done(clock()):
                        break
                    fetched += 1
                    try:
                        async with self._bitrate_request(
                            segment.uri, headers=headers, timeout=timeout,
                            listed_by_public_playlist=served_from_public,
                        ) as response:
                            response.raise_for_status()
                            async for chunk in response.aiter_bytes(chunk_size=65536):
                                now = clock()
                                if first_byte_at is None:
                                    first_byte_at = now
                                segment_bytes += len(chunk)
                                estimator.feed(chunk)
                                if done(now):
                                    break
                    except (httpx.HTTPError, SSRFError) as exc:
                        request_failed = True
                        _log_hls_request_failure("segment", exc)
                        break
        except TimeoutError:
            logger.info("[STREAM-PROBE] HLS segment sample reached its time limit")
        except hls_playlist.HlsUnmeasurable as exc:
            # Fixed text written in hls_playlist, never a URI.
            logger.info("[STREAM-PROBE] HLS bitrate not measured: %s", exc.reason)
            return fallback
        except (httpx.HTTPError, SSRFError) as exc:
            _log_hls_request_failure("variant playlist", exc)
            return None
        except Exception as exc:  # noqa: BLE001 - HLS sampling must never fail the probe
            logger.warning("[STREAM-PROBE] HLS bitrate sampling failed (%s)", type(exc).__name__)
            return fallback

        finished = clock()
        media = estimator.result(min_media_seconds=min(MIN_BITRATE_MEDIA_SECONDS, target))
        if media is None:
            logger.info(
                "[STREAM-PROBE] No media-time bitrate from HLS segments (%d bytes, "
                "%.2fs of media)", segment_bytes, estimator.media_seconds,
            )
            return None if request_failed else fallback
        throughput = None
        if first_byte_at is not None and finished - first_byte_at >= MIN_THROUGHPUT_WINDOW_SECONDS:
            throughput = int(segment_bytes * 8 / (finished - first_byte_at))
        logger.info(
            "[STREAM-PROBE] Measured HLS media bitrate over %.2fs of media "
            "(%d segment(s) fetched, keyframe-aligned=%s): video %d bps, total %d bps; "
            "download throughput %s bps",
            media.media_seconds, fetched, media.keyframe_aligned,
            media.video_bps, media.total_bps, throughput,
        )
        return BitrateSample(
            video_bps=media.video_bps,
            total_bps=media.total_bps,
            download_throughput_bps=throughput,
            media_seconds=media.media_seconds,
        )

    # YAVG brightness threshold for dark/black screen detection.
    # In YUV TV range, 16 = pure black. Real content typically YAVG > 40.
    # Threshold of 20 catches: pure black, dark slates, off-air screens with small logos.
    BLACK_SCREEN_YAVG_THRESHOLD = 20

    async def _detect_black_screen(self, url: str, *, user_agent: str | None = None, stream_id: int | None = None) -> Optional[bool]:
        """Optional sampling: network inability is unknown, not probe failure."""
        if user_agent is None:
            user_agent = await StreamUserAgentResolver(self.client).resolve(stream_id=stream_id)
        try:
            return await self._detect_black_screen_sample(url, user_agent=user_agent)
        except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError,
                httpx.HTTPStatusError, asyncio.TimeoutError, DNSResolutionError) as exc:
            # DNS inability is distinct from SSRF policy refusal. Do not catch
            # SSRFError, cancellation, configuration or process-spawn failures.
            logger.warning(
                "[STREAM-PROBE] Black screen detection unavailable (%s)", type(exc).__name__
            )
            return None

    async def _detect_black_screen_sample(self, url: str, *, user_agent: str) -> Optional[bool]:
        """Detect dark/black screens by measuring average brightness (YAVG) via signalstats.

        Uses ffmpeg signalstats to compute per-frame average luma (YAVG).
        In YUV TV range: 16 = pure black, ~88 = typical content.

        Returns:
            True  — average YAVG across the sample is below threshold (dark/black).
            False — average YAVG is above threshold (clean content).
            None  — detection was indeterminate (ffmpeg timed out, produced no
                    YAVG samples, or exited abnormally). Callers MUST NOT treat
                    None as "clean"; prior is_black_screen state should be
                    preserved so a scan-task timeout cannot silently overwrite
                    a manual probe's finding.

        Why: this method runs both inline from probe_stream() (where ffprobe
        plus bitrate measurement have already warmed the upstream connection)
        and cold from the standalone Black Screen Scan task. Cold starts on
        slow-to-buffer IPTV providers can exceed a tight asyncio budget. We
        add an ffmpeg input I/O timeout for network stall detection and give the
        wait_for a generous grace window so cold-start false-timeouts don't
        flip streams to "clean".
        """
        headers = {"User-Agent": user_agent}
        # Grace window: sample duration + ample headroom for cold-start
        # buffering, connection setup, and ffmpeg startup. The previous 15-s
        # grace was too tight for cold scans and caused every timeout to be
        # silently treated as a clean stream.
        total_timeout = self.black_screen_sample_duration + 30

        async with validated_subprocess_input(
            url, headers=headers, scheme_downgrade=PROBE_SCHEME_DOWNGRADE,
            timeout=self._subprocess_http_timeout(total_timeout),
            startup_timeout=30.0,
        ) as subprocess_input:
            # Network stall guard (microseconds). If the upstream stops
            # delivering data for this long, ffmpeg bails on its own.
            timeout_options, input_argument = input_io_timeout(
                subprocess_input.argument, 15000000
            )
            cmd = [
                "ffmpeg",
                "-protocol_whitelist", (
                    RELAY_PROTOCOL_WHITELIST
                    if subprocess_input.is_http_relay
                    else FFPROBE_PROTOCOL_WHITELIST
                ),
                "-format_whitelist", (
                    RELAY_FORMAT_WHITELIST
                    if subprocess_input.is_http_relay
                    else DIRECT_FORMAT_WHITELIST
                ),
                *timeout_options,
                "-i", input_argument,
                "-t", str(self.black_screen_sample_duration),
                "-vf", "signalstats,metadata=mode=print:key=lavfi.signalstats.YAVG",
                "-an", "-f", "null", "-",
            ]
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=total_timeout
                )
            except asyncio.CancelledError:
                process.kill()
                await asyncio.shield(process.wait())
                raise
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                await subprocess_input.raise_for_relay_failure()
                logger.warning(
                    "[STREAM-PROBE] Black screen detection timed out after %ss",
                    total_timeout,
                )
                return None
            await subprocess_input.raise_for_relay_failure()
        if process.returncode != 0:
            logger.warning(
                "[STREAM-PROBE] Black screen detection exited abnormally (exit=%s)",
                process.returncode,
            )
            return None
        output = stderr.decode()
        yavg_values = re.findall(r'lavfi\.signalstats\.YAVG=([\d.]+)', output)
        if not yavg_values:
            logger.debug("[STREAM-PROBE] No YAVG data from signalstats")
            return None
        avg_brightness = sum(float(v) for v in yavg_values) / len(yavg_values)
        is_dark = avg_brightness < self.BLACK_SCREEN_YAVG_THRESHOLD
        if is_dark:
            logger.warning("[STREAM-PROBE] Dark screen detected (YAVG=%.1f, threshold=%d)",
                           avg_brightness, self.BLACK_SCREEN_YAVG_THRESHOLD)
        else:
            logger.debug("[STREAM-PROBE] Screen brightness OK (YAVG=%.1f)", avg_brightness)
        return is_dark

    def _save_probe_result(
        self,
        stream_id: int,
        stream_name: Optional[str],
        ffprobe_data: Optional[dict],
        status: str,
        error_message: Optional[str],
        measured_bitrate: Optional[BitrateSample] = None,
        is_black_screen: Optional[bool] = None,
    ) -> dict:
        """Parse ffprobe output and save to database.

        On success, ``video_bitrate`` and ``bitrate`` come from this probe:
        the measured media-time sample first, then ffprobe metadata, else
        None, so a re-probe replaces an old wall-clock figure (GH-1029). One
        exception: when ``measured_bitrate`` is None (the bitrate request
        failed) and the row holds a media-time measurement
        (``bitrate_media_seconds`` set), that measurement is kept (review
        P-2). Failed and timed-out probes leave stored measurements untouched.

        GH-1056: ``is_stalled`` follows each bitrate sample and, like a
        media-time measurement, is kept when the bitrate request failed. A
        ``short_media`` sample that also shows a burst or a stall stores no
        bitrate at all, not ffprobe's and not an older measurement; a short
        sample without either (a slow connect) keeps a prior media-time
        measurement, else ffprobe's figure as before (review L2).
        """
        if measured_bitrate is not None and not isinstance(measured_bitrate, BitrateSample):
            raise TypeError("measured_bitrate must be a BitrateSample or None")
        session = get_session()
        try:
            # Get or create stats record
            stats = (
                session.query(StreamStats).filter_by(stream_id=stream_id).first()
            )
            if not stats:
                stats = StreamStats(stream_id=stream_id)
                session.add(stats)

            stats.stream_name = stream_name
            stats.probe_status = status
            stats.error_message = error_message
            stats.last_probed = datetime.utcnow()
            stats.dismissed_at = None  # Clear dismissal when re-probed

            # Track consecutive failures for strike rule. PROBE_ECM_ERROR_STATUS
            # (an ECM-side error) learned nothing about the stream: the strike
            # count, measurements and health flags (black screen, low FPS, low
            # bitrate) are left exactly as they were (q7yir).
            if status in ("failed", "timeout"):
                stats.consecutive_failures = (stats.consecutive_failures or 0) + 1
                stats.is_black_screen = False  # Reset on failure (stream state unknown)
                stats.is_low_fps = False  # Reset on failure (stream state unknown)
            elif status == "success":
                stats.consecutive_failures = 0
                # Only update is_black_screen when detection actually produced
                # a definitive result. is_black_screen=None means detection
                # timed out or returned no YAVG samples — preserve whatever
                # the prior state was so a scan-task cold-start timeout can't
                # silently wipe out a manual probe's finding.
                if self.black_screen_detection_enabled and is_black_screen is not None:
                    stats.is_black_screen = is_black_screen

            # Review P-2: measured_bitrate None on success means the bitrate
            # request itself failed (403/509 from a one-connection provider, a
            # timeout), not that the stream was measured and had no usable
            # timestamps (that is a BitrateSample with empty media fields).
            # A refused request says nothing new about the stream, so a prior
            # media-time measurement is kept. Rows without one (metadata only,
            # or a pre-GH-1029 wall-clock value) are cleared as before.
            kept_measurement = None
            if (
                status == "success"
                and measured_bitrate is None
                and stats.bitrate_media_seconds is not None
            ):
                kept_measurement = (
                    stats.video_bitrate, stats.bitrate,
                    stats.download_throughput_bps, stats.bitrate_media_seconds,
                )
            # GH-1056 review L2: a short sample with no burst, stall or slow
            # delivery (a healthy stream that connected slowly) says nothing
            # new about the bitrate either: keep a prior media-time
            # measurement. The new sample's delivery rate is still recorded.
            # Bead q8gcm review M1: slow delivery (under half real time) is
            # suspect too, so a slow provider stays unmeasured; it does not
            # set is_stalled.
            suspect_short = (
                measured_bitrate is not None
                and measured_bitrate.short_media
                and (measured_bitrate.stalled or measured_bitrate.burst or measured_bitrate.slow)
            )
            kept_after_short_sample = None
            if (
                status == "success"
                and measured_bitrate is not None
                and measured_bitrate.short_media
                and not suspect_short
                and stats.bitrate_media_seconds is not None
            ):
                kept_after_short_sample = (
                    stats.video_bitrate, stats.bitrate, stats.bitrate_media_seconds,
                )

            if status == "success":
                stats.video_bitrate = None
                stats.bitrate = None
                stats.bitrate_media_seconds = None
                stats.download_throughput_bps = (
                    measured_bitrate.download_throughput_bps if measured_bitrate else None
                )

            if ffprobe_data and status == "success":
                self._parse_ffprobe_data(stats, ffprobe_data)

            # Detect low FPS (< 20) from already-parsed fps field
            if status == "success" and stats.fps:
                try:
                    fps_val = float(stats.fps)
                    stats.is_low_fps = fps_val < self.low_fps_threshold
                    if stats.is_low_fps:
                        logger.warning("[STREAM-PROBE] Low FPS detected (%.1f < %d) for stream %s", fps_val, self.low_fps_threshold, stream_id)
                except (ValueError, TypeError):
                    stats.is_low_fps = False
            elif status == "success":
                stats.is_low_fps = False

            measured_video_bps = measured_bitrate.video_bps if measured_bitrate else None
            if status != PROBE_ECM_ERROR_STATUS:
                stats.is_low_bitrate = (
                    status == "success"
                    and self._is_low_bitrate(ffprobe_data, measured_video_bps)
                )

            # A media-time measurement overrides ffprobe's metadata estimate.
            # Download throughput never stands in for either (GH-1029).
            if status == "success" and measured_bitrate is not None:
                stats.is_stalled = measured_bitrate.stalled
                if suspect_short:
                    # GH-1056: the sample timed this MPEG-TS stream, found
                    # less media than a measurement needs, and saw a burst, a
                    # stall or slow delivery. ffprobe read that same start of
                    # the stream, so its metadata figure is not stored, and
                    # neither is an older measurement: the stream is
                    # unmeasured for ranking.
                    stats.video_bitrate = None
                    stats.bitrate = None
                if measured_bitrate.video_bps is not None:
                    stats.video_bitrate = measured_bitrate.video_bps
                if measured_bitrate.total_bps is not None:
                    stats.bitrate = measured_bitrate.total_bps
                stats.bitrate_media_seconds = (
                    measured_bitrate.media_seconds
                    if measured_bitrate.video_bps is not None else None
                )
                logger.debug(
                    "[STREAM-PROBE] Applied measured bitrate: video %s bps, total %s bps",
                    measured_bitrate.video_bps, measured_bitrate.total_bps,
                )

            if kept_measurement is not None:
                (stats.video_bitrate, stats.bitrate,
                 stats.download_throughput_bps, stats.bitrate_media_seconds) = kept_measurement
                logger.info(
                    "[STREAM-PROBE] Bitrate request failed for stream %s; keeping the "
                    "previous media-time measurement", stream_id,
                )
            if kept_after_short_sample is not None:
                (stats.video_bitrate, stats.bitrate,
                 stats.bitrate_media_seconds) = kept_after_short_sample
                logger.info(
                    "[STREAM-PROBE] Bitrate sample for stream %s was too short to measure "
                    "(no burst, stall or slow delivery); keeping the previous media-time measurement",
                    stream_id,
                )

            session.commit()
            result = stats.to_dict()
            logger.debug("[STREAM-PROBE] Saved probe result for stream %s: %s", stream_id, status)
            return result
        except Exception as e:
            logger.error("[STREAM-PROBE] Failed to save probe result: %s", redact_exception_text(e))
            session.rollback()
            raise
        finally:
            session.close()

    PLAYBACK_MIN_EXPOSURE_SECONDS = 600

    def classify_unstable(
        self,
        playback_seconds: int | None,
        playback_reconnects: int | None,
        playback_start_failures: int | None,
    ) -> bool | None:
        """Tri-state verdict: repeated failed starts flag outright, otherwise the window
        reconnect rate decides once the minimum exposure is reached."""
        if (playback_start_failures or 0) >= self.playback_start_failure_threshold:
            return True
        seconds = playback_seconds or 0
        if seconds < self.PLAYBACK_MIN_EXPOSURE_SECONDS:
            return None
        rate = (playback_reconnects or 0) / seconds * 3600
        return rate >= self.playback_reconnect_threshold

    def reclassify_unstable(self) -> int:
        """Re-derive is_unstable for every row after a threshold change. Returns rows changed."""
        changed = 0
        session = get_session()
        try:
            rows = session.query(StreamStats).filter(
                (StreamStats.playback_seconds > 0) | (StreamStats.playback_start_failures > 0)
            ).all()
            for stats in rows:
                verdict = self.classify_unstable(
                    stats.playback_seconds, stats.playback_reconnects, stats.playback_start_failures
                )
                if verdict != stats.is_unstable:
                    stats.is_unstable = verdict
                    changed += 1
            session.commit()
        except Exception as e:
            logger.error("[STREAM-PROBE] Failed to reclassify unstable streams: %s", redact_exception_text(e))
            session.rollback()
            raise
        finally:
            session.close()
        return changed

    def reclassify_unstable_best_effort(self) -> int | None:
        """``reclassify_unstable`` for callers that must not fail on it.

        Used after a threshold change in the settings save and whenever a
        prober starts or is created, so the stored verdict self-repairs after
        a failed pass, a save made while no prober existed, or a restore.
        Returns rows changed, or None when the pass failed (logged, redacted).
        """
        try:
            return self.reclassify_unstable()
        except Exception as e:  # noqa: BLE001 - verdicts self-repair on the next start
            logger.error("[STREAM-PROBE] Failed to reclassify unstable streams: %s", redact_exception_text(e))
            return None

    def _is_low_bitrate(self, data: Optional[dict], measured_bitrate: Optional[int]) -> bool:
        """Classify fresh probe inputs, never retained database quality fields."""
        if not data:
            return False
        video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
        tags = video.get("tags", {})
        candidates = (
            measured_bitrate, video.get("bit_rate"), tags.get("BPS"),
            tags.get("BPS-eng"), data.get("format", {}).get("bit_rate"),
        )
        bitrate = None
        for candidate in candidates:
            value = _normalized_number(candidate, parse_string=True)
            if value is not None and value > 0:
                bitrate = value
                break
        width = _normalized_number(video.get("width"), parse_string=True)
        height = _normalized_number(video.get("height"), parse_string=True)
        if bitrate is None or width is None or height is None or width <= 0 or height <= 0:
            return False
        try:
            floor = width * height * self.low_bitrate_threshold
            return math.isfinite(floor) and bitrate < floor
        except OverflowError:
            return False

    async def _push_stats_to_dispatcharr(
        self, stream_id: int, ecm_stats: dict, *, blank_detected: Optional[bool] = None,
    ) -> None:
        """Reflect ECM probe stats back to Dispatcharr via PATCH.

        Reads the `push_stream_stats_to_dispatcharr` setting at call time so
        toggling it takes effect without restarting the prober. On any failure,
        logs and returns — probing is never blocked by this.

        GET-then-merge-then-PATCH preserves keys Dispatcharr wrote itself
        (e.g. pixel_format, audio_bitrate from playback) that ECM doesn't know.

        GH-1062 health keys, read by Dispatcharr ``stats_metric`` rules and
        Teamarr's ``measured_dead_or_blank``:

        * success: ``alive: true`` rides with the tech stats, plus
          ``blank_detected`` when ``blank_detected`` (this probe's own
          black-screen result) is definitive. ``None`` (detection off or
          indeterminate) leaves Dispatcharr's value alone; the saved row's
          ``is_black_screen`` is never used, because it can be stale.
        * failed / timeout: ``alive: false`` only once ``consecutive_failures``
          reaches ``strike_threshold`` (the strike rule; 0 disables it, and
          then nothing is pushed), so one failure never flaps a stream. It is
          a health-only, change-only write (_push_health_to_dispatcharr).
        * anything else (error, skipped, deferred, cancelled): nothing. An
          ``error`` row is an ECM-side failure (PROBE_ECM_ERROR_STATUS, q7yir)
          and is never offered here in the first place.
        """
        try:
            from config import get_settings
            settings = get_settings()
            if not settings.push_stream_stats_to_dispatcharr:
                self._dispatcharr_health_seen.clear()
                return
            status = ecm_stats.get("probe_status")
            if status in ("failed", "timeout"):
                threshold = settings.strike_threshold
                failures = ecm_stats.get("consecutive_failures")
                if (type(threshold) is int and threshold > 0
                        and type(failures) is int and failures >= threshold):
                    await self._push_health_to_dispatcharr(stream_id, {"alive": False})
                return
            if status != "success":
                return

            health: dict[str, bool] = {"alive": True}
            if type(blank_detected) is bool:
                health["blank_detected"] = blank_detected

            # Build the payload in Dispatcharr's schema. ECM's "fps" is "source_fps"
            # in Dispatcharr. Omit None values so we don't blank out real data on merge.
            mapped: dict = {}
            if ecm_stats.get("resolution") is not None:
                mapped["resolution"] = ecm_stats["resolution"]
                try:
                    w, h = ecm_stats["resolution"].split("x")
                    mapped["width"] = int(w)
                    mapped["height"] = int(h)
                except (ValueError, AttributeError):
                    # Resolution string is malformed (e.g., "unknown"); skip width/height
                    # but keep the raw resolution above so the operator still sees it.
                    pass
            if ecm_stats.get("video_codec") is not None:
                mapped["video_codec"] = ecm_stats["video_codec"]
            if ecm_stats.get("audio_codec") is not None:
                mapped["audio_codec"] = ecm_stats["audio_codec"]
            if ecm_stats.get("audio_channels") is not None:
                _channel_names = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}
                raw_ch = ecm_stats["audio_channels"]
                mapped["audio_channels"] = (
                    _channel_names.get(raw_ch, str(raw_ch)) if isinstance(raw_ch, int) else raw_ch
                )
            if ecm_stats.get("video_bitrate") is not None:
                mapped["ffmpeg_output_bitrate"] = round(ecm_stats["video_bitrate"] / 1000, 1)
            if ecm_stats.get("fps") is not None:
                try:
                    mapped["source_fps"] = float(ecm_stats["fps"])
                except (ValueError, TypeError):
                    # fps was non-numeric (e.g., "30/1" already failed to parse upstream);
                    # omit source_fps so we don't push a bogus value to Dispatcharr.
                    pass
            if ecm_stats.get("stream_type") is not None:
                mapped["stream_type"] = ecm_stats["stream_type"]

            if not mapped:
                # No fresh tech stats: the health keys alone, change-only.
                logger.debug("[STREAM-PROBE] No stats to push for stream %s", stream_id)
                await self._push_health_to_dispatcharr(stream_id, health)
                return

            # Read existing stream_stats so we merge instead of replace.
            try:
                existing = await self.client.get_stream(stream_id)
            except Exception as e:
                logger.warning(
                    "[STREAM-PROBE] Could not fetch stream %s for stats push (skipping): %s",
                    stream_id, redact_exception_text(e),
                )
                return

            merged = dict(existing.get("stream_stats") or {})
            merged.update(mapped)
            merged.update(health)

            await self.client.update_stream(stream_id, {
                "stream_stats": merged,
                "stream_stats_updated_at": datetime.utcnow().isoformat() + "Z",
            })
            self._remember_dispatcharr_health(stream_id, merged)
            logger.info(
                "[STREAM-PROBE] Pushed stream_stats to Dispatcharr for stream %s (keys=%s)",
                stream_id, sorted([*mapped, *health]),
            )
        except Exception as e:
            logger.warning(
                "[STREAM-PROBE] Failed to push stream_stats to Dispatcharr for stream %s: %s",
                stream_id, redact_exception_text(e),
            )

    _DISPATCHARR_HEALTH_KEYS = ("alive", "blank_detected")

    def _remember_dispatcharr_health(self, stream_id: int, stream_stats: dict) -> None:
        self._dispatcharr_health_seen[stream_id] = {
            key: stream_stats[key] for key in self._DISPATCHARR_HEALTH_KEYS
            if type(stream_stats.get(key)) is bool
        }

    async def push_blank_detected_to_dispatcharr(self, stream_id: int, is_black: Optional[bool]) -> None:
        """Push a Black Screen Scan result as ``blank_detected`` (GH-1062).

        Same setting gate as the probe push. An indeterminate result (None)
        is never pushed. Never raises.
        """
        try:
            from config import get_settings
            if not get_settings().push_stream_stats_to_dispatcharr:
                self._dispatcharr_health_seen.clear()
                return
            if type(is_black) is not bool:
                return
            await self._push_health_to_dispatcharr(stream_id, {"blank_detected": is_black})
        except Exception as e:
            logger.warning(
                "[STREAM-PROBE] Failed to push blank_detected to Dispatcharr for stream %s: %s",
                stream_id, redact_exception_text(e),
            )

    async def _push_health_to_dispatcharr(self, stream_id: int, health: dict[str, bool]) -> None:
        """Merge health keys into Dispatcharr's stream_stats, only on change.

        Skips the GET when this process already read or wrote these exact
        values for the stream (``_dispatcharr_health_seen``), and skips the
        PATCH when Dispatcharr already holds them. Other keys are preserved
        (GET-merge-PATCH). ``stream_stats_updated_at`` is left alone: no tech
        stat was measured. A failed PATCH is not remembered, so it is retried
        by the next push. Callers gate on the setting and catch exceptions.

        The memory is per process and cleared when the setting is seen off.
        If something else rewrites the keys in Dispatcharr, ECM rewrites them
        on its next change of state or after a restart.
        """
        seen = self._dispatcharr_health_seen.get(stream_id)
        if seen is not None and all(seen.get(k) is v for k, v in health.items()):
            return
        try:
            existing = await self.client.get_stream(stream_id)
        except Exception as e:
            logger.warning(
                "[STREAM-PROBE] Could not fetch stream %s for health push (skipping): %s",
                stream_id, redact_exception_text(e),
            )
            return
        current = dict(existing.get("stream_stats") or {})
        if all(current.get(k) is v for k, v in health.items()):
            self._remember_dispatcharr_health(stream_id, current)
            return
        current.update(health)
        await self.client.update_stream(stream_id, {"stream_stats": current})
        self._remember_dispatcharr_health(stream_id, current)
        logger.info(
            "[STREAM-PROBE] Pushed health state to Dispatcharr for stream %s (%s)",
            stream_id, health,
        )

    def _parse_ffprobe_data(self, stats: StreamStats, data: dict):
        """Extract relevant fields from ffprobe JSON output."""
        streams = data.get("streams", [])
        format_info = data.get("format", {})

        # Find video stream
        video_stream = next(
            (s for s in streams if s.get("codec_type") == "video"), None
        )
        if video_stream:
            # Debug: Log available bitrate fields
            logger.debug("[STREAM-PROBE] Video stream bitrate fields - bit_rate: %s, "
                        "tags.BPS: %s, "
                        "tags.DURATION: %s, "
                        "format.bit_rate: %s",
                        video_stream.get('bit_rate'),
                        video_stream.get('tags', {}).get('BPS'),
                        video_stream.get('tags', {}).get('DURATION'),
                        format_info.get('bit_rate'))
            width = video_stream.get("width")
            height = video_stream.get("height")
            if width and height:
                stats.resolution = f"{width}x{height}"

            stats.video_codec = video_stream.get("codec_name")

            # Parse FPS from various fields
            fps = self._parse_fps(video_stream)
            if fps:
                stats.fps = str(fps)

            # Extract video bitrate (try multiple sources)
            video_bit_rate = video_stream.get("bit_rate")
            if not video_bit_rate:
                # Try tags.BPS as fallback (common in HLS/MPEG-TS)
                video_bit_rate = video_stream.get("tags", {}).get("BPS")
            if not video_bit_rate:
                # Try tags.BPS-eng (variant-BPS)
                video_bit_rate = video_stream.get("tags", {}).get("BPS-eng")

            if video_bit_rate:
                try:
                    stats.video_bitrate = int(video_bit_rate)
                    logger.debug("[STREAM-PROBE] Extracted video bitrate: %s bps", stats.video_bitrate)
                except (ValueError, TypeError, OverflowError):
                    logger.warning("[STREAM-PROBE] Failed to parse video bitrate: %s", video_bit_rate)

        # Find audio stream
        audio_stream = next(
            (s for s in streams if s.get("codec_type") == "audio"), None
        )
        if audio_stream:
            stats.audio_codec = audio_stream.get("codec_name")
            stats.audio_channels = audio_stream.get("channels")

        # Format info
        format_name = format_info.get("format_name", "")
        stats.stream_type = self._parse_stream_type(format_name)

        # Bitrate
        bit_rate = format_info.get("bit_rate")
        if bit_rate:
            try:
                stats.bitrate = int(bit_rate)
            except (ValueError, TypeError, OverflowError) as e:
                logger.debug(
                    "[STREAM-PROBE] Suppressed bitrate parse error: %s", redact_exception_text(e)
                )

    def _parse_fps(self, video_stream: dict) -> Optional[float]:
        """Return the stream's frame rate, preferring ffprobe's measured average.

        ``avg_frame_rate`` is the mean rate of the frames ffprobe read.
        ``r_frame_rate`` is the lowest rate that represents every timestamp
        exactly; on live IPTV it is often a multiple of the real rate (100 or
        240) or the interlaced field rate (50 for 1080i25), so it is only the
        fallback when the average is missing, zero or malformed (GH-1028).
        The rational is evaluated exactly and rounded once, to
        ``FPS_DECIMAL_PLACES``, so 24000/1001 stays 23.976.
        """
        raw_avg = video_stream.get("avg_frame_rate")
        raw_nominal = video_stream.get("r_frame_rate")
        average = _parse_frame_rate(raw_avg)
        nominal = _parse_frame_rate(raw_nominal)

        if average is not None:
            if nominal is not None and abs(nominal - average) > average * FPS_DIVERGENCE_LOG_RATIO:
                logger.debug(
                    "[STREAM-PROBE] Frame rates diverge (r_frame_rate=%s, avg_frame_rate=%s); "
                    "using the measured average",
                    raw_nominal, raw_avg,
                )
            return round(float(average), FPS_DECIMAL_PLACES)

        if nominal is not None:
            logger.debug(
                "[STREAM-PROBE] avg_frame_rate unusable (%r); falling back to r_frame_rate=%s",
                raw_avg, raw_nominal,
            )
            return round(float(nominal), FPS_DECIMAL_PLACES)

        return None

    def _parse_stream_type(self, format_name: str) -> Optional[str]:
        """Parse stream type from ffprobe format name."""
        format_lower = format_name.lower()
        if "hls" in format_lower or "m3u8" in format_lower or "applehttp" in format_lower:
            return "HLS"
        elif "mpegts" in format_lower:
            return "MPEG-TS"
        elif "mp4" in format_lower or "mov" in format_lower:
            return "MP4"
        elif "flv" in format_lower:
            return "FLV"
        elif "rtmp" in format_lower:
            return "RTMP"
        elif "dash" in format_lower:
            return "DASH"
        elif format_name:
            # Return first part if multiple formats listed (e.g., "hls,applehttp")
            return format_name.split(",")[0].upper()[:10]
        return None

    async def _fetch_all_streams(self) -> list:
        """Fetch all streams from Dispatcharr (paginated)."""
        all_streams = []
        page = 1
        page_limit = self.stream_fetch_page_limit  # Configurable: pages * 500 = max streams
        while True:
            try:
                result = await self.client.get_streams(page=page, page_size=500)
                streams = result.get("results", [])
                all_streams.extend(streams)
                if not result.get("next"):
                    break
                page += 1
                if page > page_limit:
                    logger.warning(
                        "[STREAM-PROBE] Pagination limit reached (%s pages, %s streams). "
                        "Some streams may be missing. Increase 'Stream Fetch Page Limit' in settings if needed.",
                        page_limit, len(all_streams)
                    )
                    break
            except Exception as e:
                # The client error can quote a stream URL with an Xtream pair.
                logger.error(
                    "[STREAM-PROBE] Failed to fetch streams page %s: %s",
                    page, redact_exception_text(e),
                )
                break
        return all_streams

    async def _resolve_channel_group_ids(
        self,
        channel_groups_override: list[str] | None = None,
        channel_group_ids_override: frozenset[int] | None = None,
    ) -> frozenset[int] | None:
        """Resolve one invocation's group scope to stable numeric IDs."""
        if channel_groups_override is not None and channel_group_ids_override is not None:
            raise ProbeScopeError("channel group names and IDs cannot both be provided")
        if channel_groups_override is None and channel_group_ids_override is None:
            return None

        requested_ids = (
            frozenset(channel_group_ids_override)
            if channel_group_ids_override is not None
            else None
        )
        requested_names = (
            list(dict.fromkeys(channel_groups_override))
            if channel_groups_override is not None
            else None
        )
        if requested_ids == frozenset() or requested_names == []:
            return frozenset()

        all_groups = await self.client.get_channel_groups()
        if requested_ids is not None:
            available_ids = {group["id"] for group in all_groups}
            resolved_ids = requested_ids & available_ids
            stale_ids = requested_ids - resolved_ids
            if stale_ids:
                logger.warning(
                    "[STREAM-PROBE] Requested channel group IDs not found: %s",
                    sorted(stale_ids),
                )
            return frozenset(resolved_ids)

        ids_by_name: dict[str, list[int]] = {}
        for group in all_groups:
            ids_by_name.setdefault(group.get("name"), []).append(group["id"])

        resolved_ids: set[int] = set()
        for requested_name in requested_names or []:
            matching_ids = ids_by_name.get(requested_name, [])
            if len(matching_ids) > 1:
                raise ProbeScopeError(
                    f"Ambiguous channel group name {requested_name!r}; use a numeric group ID"
                )
            if matching_ids:
                resolved_ids.add(matching_ids[0])
            else:
                logger.warning(
                    "[STREAM-PROBE] Requested channel group not found: %s",
                    requested_name,
                )
        return frozenset(resolved_ids)

    async def _fetch_channel_stream_ids(
        self,
        channel_groups_override: list[str] | None = None,
        channel_group_ids_override: frozenset[int] | None = None,
    ) -> tuple[set, dict, dict]:
        """
        Fetch all unique stream IDs from channels (paginated).
        Only fetches from selected groups if channel_groups_override is set.
        Returns: (set of stream IDs, dict mapping stream_id -> list of channel names, dict mapping stream_id -> lowest channel number)

        Args:
            channel_groups_override: Optional list of channel group names to resolve.
            channel_group_ids_override: Invocation-local resolved numeric group IDs.
        """
        logger.debug(
            "[STREAM-PROBE] _fetch_channel_stream_ids called with names=%s, ids=%s",
            channel_groups_override,
            channel_group_ids_override,
        )

        channel_stream_ids = set()
        stream_to_channels = {}  # stream_id -> list of channel names
        stream_to_channel_number = {}  # stream_id -> lowest channel number (for sorting)

        selected_group_ids = (
            await self._resolve_channel_group_ids(channel_groups_override)
            if channel_groups_override is not None
            else channel_group_ids_override
        )
        if selected_group_ids == frozenset():
            return channel_stream_ids, stream_to_channels, stream_to_channel_number

        filter_by_group = selected_group_ids is not None

        page = 1
        total_channels_seen = 0
        channels_included = 0
        channels_excluded_wrong_group = 0
        channels_with_no_streams = 0
        excluded_channel_names = []  # Track names for debug logging

        while True:
            try:
                result = await self.client.get_channels(page=page, page_size=500)
            except Exception as e:
                logger.error(
                    "[STREAM-PROBE] Failed to fetch channels page %s: %s", page, redact_exception(e)
                )
                raise
            channels = result.get("results", [])
            for channel in channels:
                total_channels_seen += 1
                channel_name = display_name(channel, UNNAMED_CHANNEL)
                channel_group_id = channel.get("channel_group_id")

                if filter_by_group and channel_group_id not in selected_group_ids:
                    channels_excluded_wrong_group += 1
                    excluded_channel_names.append(channel_name)
                    continue

                channel_number = channel.get("channel_number", 999999)
                stream_ids = channel.get("streams", [])

                if not stream_ids:
                    channels_with_no_streams += 1
                    logger.debug("[STREAM-PROBE] Channel '%s' has no streams, skipping", channel_name)
                    continue

                channels_included += 1
                channel_stream_ids.update(stream_ids)
                logger.debug("[STREAM-PROBE] Including channel '%s' with %s stream(s)", channel_name, len(stream_ids))

                for stream_id in stream_ids:
                    if stream_id not in stream_to_channels:
                        stream_to_channels[stream_id] = []
                    stream_to_channels[stream_id].append(channel_name)
                    if stream_id not in stream_to_channel_number or channel_number < stream_to_channel_number[stream_id]:
                        stream_to_channel_number[stream_id] = channel_number
            if not result.get("next"):
                break
            page += 1
            if page > 50:
                raise RuntimeError("Channel pagination exceeded the 50-page safety limit")

        # Log summary of channel filtering
        logger.debug("[STREAM-PROBE] Channel filtering summary:")
        logger.debug("[STREAM-PROBE]   Total channels seen: %s", total_channels_seen)
        logger.debug("[STREAM-PROBE]   Channels included: %s", channels_included)
        if filter_by_group:
            logger.debug("[STREAM-PROBE]   Channels excluded (wrong group): %s", channels_excluded_wrong_group)
        if channels_with_no_streams > 0:
            logger.debug("[STREAM-PROBE]   Channels with no streams: %s", channels_with_no_streams)
        logger.debug("[STREAM-PROBE]   Unique streams to probe: %s", len(channel_stream_ids))

        # Log excluded channels if there are any (limit to first 20 to avoid log spam)
        if excluded_channel_names:
            sample = excluded_channel_names[:20]
            logger.debug("[STREAM-PROBE] Excluded channels (first 20): %s", sample)
            if len(excluded_channel_names) > 20:
                logger.debug("[STREAM-PROBE] ... and %s more", len(excluded_channel_names) - 20)

        return channel_stream_ids, stream_to_channels, stream_to_channel_number

    async def _get_all_m3u_active_connections(self) -> dict[int, int]:
        """
        Fetch current active connection counts for all M3U accounts.
        Makes a single API call to Dispatcharr to get real-time connection status.

        Channel stats report connections by m3u_profile_id (profile-level),
        so we aggregate them up to account-level using _profile_to_account_map.

        Returns:
            Dict mapping M3U account ID to active connection count.
        """
        try:
            channel_stats = await self.client.get_channel_stats()
            channels = channel_stats.get("channels", [])
            counts = {}
            for ch in channels:
                profile_id = ch.get("m3u_profile_id")
                if profile_id:
                    # Map profile ID back to parent account ID
                    account_id = self._profile_to_account_map.get(profile_id, profile_id)
                    counts[account_id] = counts.get(account_id, 0) + 1
            return counts
        except Exception as e:
            logger.warning(
                "[STREAM-PROBE] Failed to fetch M3U connection counts: %s", redact_exception_text(e)
            )
            # Return empty dict on failure - allows probes to proceed (fail-open)
            return {}

    async def _load_m3u_account_profiles(self) -> tuple[dict, dict]:
        """Rebuild the profile maps that connection-aware probing reads.

        Sets ``_profile_to_account_map``, ``_account_profiles`` and
        ``_profile_max_streams`` from Dispatcharr's M3U accounts.

        Returns:
            ``(m3u_accounts_map, m3u_max_streams)``: account id -> name and
            account id -> account-level max_streams. Both are empty, as are the
            profile maps, when the accounts cannot be fetched.
        """
        logger.info("[STREAM-PROBE] Fetching M3U accounts...")
        m3u_accounts_map = {}  # id -> name
        m3u_max_streams = {}   # id -> max_streams
        self._profile_to_account_map = {}  # profile_id -> account_id
        self._account_profiles = {}  # account_id -> [sorted list of active profile dicts]
        self._profile_max_streams = {}  # profile_id -> max_streams
        try:
            m3u_accounts = await self.client.get_m3u_accounts()
            for account in m3u_accounts:
                account_id = account["id"]
                m3u_accounts_map[account_id] = display_name(account, UNNAMED_M3U_ACCOUNT)
                # Build profile-to-account map and profile lists
                account_profiles = []
                for profile in account.get("profiles", []):
                    self._profile_to_account_map[profile["id"]] = account_id
                    self._profile_max_streams[profile["id"]] = profile.get("max_streams", 0)
                    if profile.get("is_active", True):
                        account_profiles.append(profile)
                # Sort profiles: default first, then by ID
                account_profiles.sort(key=lambda p: (not p.get("is_default", False), p["id"]))
                self._account_profiles[account_id] = account_profiles
                # Use the account-level max_streams as the cap
                m3u_max_streams[account_id] = account.get("max_streams", 0)
            self._m3u_account_names = dict(m3u_accounts_map)
            logger.info("[STREAM-PROBE] Found %s M3U accounts, %s profiles mapped, "
                       "%s active profiles",
                       len(m3u_accounts_map), len(self._profile_to_account_map),
                       sum(len(v) for v in self._account_profiles.values()))
        except Exception as e:
            logger.warning(
                "[STREAM-PROBE] Failed to fetch M3U accounts: %s", redact_exception_text(e)
            )
        return m3u_accounts_map, m3u_max_streams

    async def _get_profile_active_connections(self) -> dict[int, int]:
        """
        Fetch current active connection counts per profile.
        Unlike _get_all_m3u_active_connections which aggregates to account level,
        this returns counts at the profile level for profile-aware probing.

        Uses a 5-second cache to avoid hammering the Dispatcharr API on every
        loop iteration (~660 calls per probe run without caching).

        Returns:
            Dict mapping profile_id to active connection count.
        """
        # Return cached result if fresh (within 5 seconds)
        now = time.time()
        cache_age = now - getattr(self, '_dispatcharr_conns_cache_time', 0.0)
        if cache_age < 5.0 and hasattr(self, '_dispatcharr_conns_cache'):
            return self._dispatcharr_conns_cache

        try:
            channel_stats = await self.client.get_channel_stats()
            channels = channel_stats.get("channels", [])
            counts = {}
            for ch in channels:
                profile_id = ch.get("m3u_profile_id")
                if profile_id:
                    counts[profile_id] = counts.get(profile_id, 0) + 1
            if channels:
                logger.info("[STREAM-PROBE] %s active channels, "
                            "profile connection counts: %s",
                            len(channels), counts)
                # Log channel keys if m3u_profile_id is missing — helps debug
                # data structure mismatches with different Dispatcharr versions
                if not counts:
                    sample_keys = list(channels[0].keys())
                    logger.warning("[STREAM-PROBE] Active channels found but no m3u_profile_id! "
                                   "Channel keys: %s", sample_keys)
            # Cache the result
            self._dispatcharr_conns_cache = counts
            self._dispatcharr_conns_cache_time = now
            return counts
        except Exception as e:
            logger.warning(
                "[STREAM-PROBE] Failed to fetch profile connection counts: %s",
                redact_exception_text(e),
            )
            return getattr(self, '_dispatcharr_conns_cache', {})

    def _profile_has_capacity(self, profile: dict, dispatcharr_profile_conns: dict,
                              our_profile_conns: dict) -> bool:
        """Check if a profile has capacity for another probe connection.

        Args:
            profile: Profile dict with 'id' key
            dispatcharr_profile_conns: {profile_id -> active connection count} from Dispatcharr
            our_profile_conns: {profile_id -> active probe count} from our concurrent probes

        Returns:
            True if the profile has capacity, False if at max
        """
        profile_id = profile["id"]
        profile_max = self._profile_max_streams.get(profile_id, 0)
        if profile_max == 0:
            return True  # Unlimited
        profile_total = dispatcharr_profile_conns.get(profile_id, 0) + our_profile_conns.get(profile_id, 0)
        return profile_total < profile_max

    def _select_probe_profile(self, account_id: int, dispatcharr_profile_conns: dict,
                               our_profile_conns: dict, account_max: int,
                               total_account_conns: int, *,
                               eligible_profile_ids: set[int] | None = None) -> Optional[dict]:
        """Select the best profile to use for probing a stream from this account.

        Distributes probes across profiles using the configured strategy:
        - fill_first: Use profiles in order, filling each to capacity before moving on
        - round_robin: Rotate across profiles evenly, cycling through each in turn
        - least_loaded: Pick the profile with the most available headroom

        Args:
            account_id: The M3U account ID
            dispatcharr_profile_conns: {profile_id -> active connection count} from Dispatcharr
            our_profile_conns: {profile_id -> active probe count} from our concurrent probes
            account_max: Account-level max_streams (0 = unlimited)
            total_account_conns: Total connections across all profiles for this account

        Returns:
            Profile dict if one has capacity, None if all at capacity
        """
        # Check account-level cap first
        if account_max > 0 and total_account_conns >= account_max:
            logger.debug("[STREAM-PROBE] Account %s: at account cap (%s/%s)", account_id, total_account_conns, account_max)
            return None

        profiles = self._account_profiles.get(account_id, [])
        if not profiles:
            return None

        if self.profile_distribution_strategy == "round_robin":
            # Rotate across profiles evenly, starting from the next one after last used
            last_idx = self._round_robin_index.get(account_id, -1)
            for i in range(len(profiles)):
                idx = (last_idx + 1 + i) % len(profiles)
                profile = profiles[idx]
                if ((eligible_profile_ids is None or profile["id"] in eligible_profile_ids)
                        and self._profile_has_capacity(profile, dispatcharr_profile_conns, our_profile_conns)):
                    self._round_robin_index[account_id] = idx
                    logger.debug("[STREAM-PROBE] Account %s: round_robin selected profile %s "
                               "('%s', idx=%s)",
                               account_id, profile['id'], profile.get('name', 'unnamed'), idx)
                    return profile
            logger.debug("[STREAM-PROBE] Account %s: round_robin - all profiles at capacity", account_id)
            return None

        elif self.profile_distribution_strategy == "least_loaded":
            # Pick profile with most available headroom
            best = None
            best_headroom = -1
            for profile in profiles:
                profile_id = profile["id"]
                if eligible_profile_ids is not None and profile_id not in eligible_profile_ids:
                    continue
                profile_max = self._profile_max_streams.get(profile_id, 0)
                if profile_max == 0:
                    # Unlimited = always best
                    logger.debug("[STREAM-PROBE] Account %s: least_loaded selected profile %s "
                               "('%s', unlimited)",
                               account_id, profile_id, profile.get('name', 'unnamed'))
                    return profile
                current = dispatcharr_profile_conns.get(profile_id, 0) + our_profile_conns.get(profile_id, 0)
                headroom = profile_max - current
                if headroom > 0 and headroom > best_headroom:
                    best = profile
                    best_headroom = headroom
            if best:
                logger.debug("[STREAM-PROBE] Account %s: least_loaded selected profile %s "
                           "('%s', headroom=%s)",
                           account_id, best['id'], best.get('name', 'unnamed'), best_headroom)
            else:
                logger.debug("[STREAM-PROBE] Account %s: least_loaded - all profiles at capacity", account_id)
            return best

        else:
            # "fill_first" (default) — iterate in order, pick first with capacity
            for profile in profiles:
                if ((eligible_profile_ids is None or profile["id"] in eligible_profile_ids)
                        and self._profile_has_capacity(profile, dispatcharr_profile_conns, our_profile_conns)):
                    logger.debug("[STREAM-PROBE] Account %s: fill_first selected profile %s "
                               "('%s')",
                               account_id, profile['id'], profile.get('name', 'unnamed'))
                    return profile
            logger.debug("[STREAM-PROBE] Account %s: fill_first - all profiles at capacity", account_id)
            return None

    def _rewrite_url_for_profile(
        self, original_url: str, profile: dict, *, require_match: bool = False,
    ) -> str:
        """Rewrite a stream URL for a specific profile using search/replace patterns.

        Args:
            original_url: The original stream URL
            profile: Profile dict with search_pattern and replace_pattern fields

        Returns:
            Rewritten URL, or original URL if no rewriting needed
        """
        if profile.get("is_default", False):
            return original_url

        search_pattern = profile.get("search_pattern", "")
        replace_pattern = profile.get("replace_pattern", "")
        if isinstance(replace_pattern, str):
            # Dispatcharr transform_url accepts JS-style captures in stored
            # profiles, including the recorded default identity rule "$1".
            replace_pattern = re.sub(r'\$<([^>]+)>', r'\\g<\1>', replace_pattern)
            replace_pattern = re.sub(r'\$(\d+)', r'\\\1', replace_pattern)

        if not search_pattern:
            if require_match:
                raise ProbeCapacityError("Probe skipped: profile capacity cannot be associated with the media route")
            return original_url

        # User-supplied regex — run through safe_regex to cap ReDoS exposure.
        # The legacy helper returns the original URL on errors. Admission opts
        # into match/error evidence: a fallback must not authorize the selected
        # profile when media still uses the default route. Metadata-only logs
        # keep provider credentials out of diagnostics in either mode.
        matched = False
        failures = []

        def replace(match):
            nonlocal matched
            matched = True
            return match.expand(replace_pattern)

        rewritten = safe_regex.sub(
            search_pattern,
            replace if require_match else replace_pattern,
            original_url,
            on_error=failures.append if require_match else None,
            diagnostic_mode="metadata_only",
        )
        if require_match and (failures or not matched):
            raise ProbeCapacityError("Probe skipped: profile capacity cannot be associated with the media route")
        if rewritten != original_url:
            # Rewrite patterns may themselves contain provider credentials.
            logger.debug("[STREAM-PROBE] Profile %s: rewrote URL", profile['id'])
        return rewritten

    async def _auto_reorder_channels(
        self,
        channel_groups_override: list[str] | None = None,
        stream_to_channels: dict = None,
        channel_group_ids_override: frozenset[int] | None = None,
    ) -> list[dict]:
        """
        Auto-reorder streams in all channels from the selected groups using smart sort.
        Returns a list of dicts with {channel_id, channel_name, stream_count} for channels that were reordered.
        """
        reordered = []

        selected_group_ids = (
            await self._resolve_channel_group_ids(channel_groups_override)
            if channel_groups_override is not None
            else channel_group_ids_override
        )
        if selected_group_ids == frozenset():
            return reordered

        sort_settings = self._sort_settings_snapshot()

        try:
            # bead q0iva: Event Sync master channels whose rule pins the
            # auto-sync master stream keep it first here too.
            from channel_pipeline_engine import load_event_sync_master_pins
            pins = await load_event_sync_master_pins(self.client)
            if pins is None:
                logger.warning(
                    "[STREAM-PROBE-SORT] Auto-reorder skipped this cycle: "
                    "Event Sync master channels could not be resolved "
                    "(group settings unavailable)"
                )
                await self._report_reorder_residue()
                return reordered
            filter_by_group = selected_group_ids is not None
            logger.info("[STREAM-PROBE-SORT] selected_group_ids=%s", selected_group_ids)

            # Fetch all channels and filter by selected groups
            page = 1
            channels_to_reorder = []
            while True:
                try:
                    result = await self.client.get_channels(page=page, page_size=500)
                    channels = result.get("results", [])
                    for channel in channels:
                        # An explicitly configured selection must never widen to all groups.
                        channel_group_id = channel.get("channel_group_id")
                        if filter_by_group and channel_group_id not in selected_group_ids:
                            continue

                        # Add all channels - we'll check stream count later when we fetch full details
                        # The paginated list might not include full stream data
                        channels_to_reorder.append(channel)

                    if not result.get("next"):
                        break
                    page += 1
                    if page > 50:
                        raise RuntimeError(
                            "Channel pagination exceeded the 50-page safety limit"
                        )
                except Exception as e:
                    logger.error(
                        "[STREAM-PROBE] Failed to fetch channels page %s for auto-reorder: %s",
                        page, redact_exception_text(e),
                    )
                    raise

            logger.info("[STREAM-PROBE-SORT] Found %s channels to potentially reorder", len(channels_to_reorder))

            # For each channel, fetch full details, get stream stats, and reorder
            for channel in channels_to_reorder:
                try:
                    channel_id = channel["id"]
                    channel_name = display_name(channel, UNNAMED_CHANNEL)

                    # Fetch full channel details to get streams list
                    full_channel = await self.client.get_channel(channel_id)
                    stream_ids = full_channel.get("streams", [])

                    if len(stream_ids) <= 1:
                        logger.debug("[STREAM-PROBE-SORT] Channel %s (%s) - Skipping, only %s streams", channel_id, channel_name, len(stream_ids))
                        continue  # Skip if 0 or 1 streams

                    logger.info("[STREAM-PROBE-SORT] Processing channel %s (%s) with %s streams: %s", channel_id, channel_name, len(stream_ids), stream_ids)

                    metadata_criteria = self._stream_metadata_criteria_for(
                        sort_settings
                    )
                    pin_channel = {**channel, **full_channel}
                    pinned_master = (
                        pin_channel.get("channel_group_id") in pins
                    )
                    streams_data = (
                        await self.client.get_streams_by_ids(stream_ids)
                        if metadata_criteria or pinned_master
                        else []
                    )
                    split = _event_sync_pin_split(
                        pin_channel, stream_ids, pins,
                        _stream_identity_from(streams_data), channel_name,
                    )
                    if split is None:
                        continue
                    pinned, sortable = split
                    # Log raw stream data for debugging
                    for s in streams_data:
                        stream_id = s.get("id", s.get("stream_id"))
                        logger.debug(
                            "[STREAM-PROBE-SORT] Channel %s: Stream %s ('%s') has raw m3u_account=%r",
                            channel_id,
                            stream_id,
                            s.get("name", "Unknown"),
                            s.get("m3u_account"),
                        )
                    # Extract M3U account IDs (handles both direct ID and nested object formats)
                    # Dispatcharr may return either "id" or "stream_id" depending on version/endpoint.
                    # custom_streams criterion: collect operator-added custom stream IDs
                    # (Dispatcharr is_custom) from the same already-fetched stream data,
                    # only when the criterion is active (mirrors how m3u_priority gates).
                    custom_active = "custom_streams" in metadata_criteria
                    catchup_active = "catchup" in metadata_criteria
                    m3u_active = "m3u_priority" in metadata_criteria
                    stream_m3u_map = {}
                    custom_stream_ids: set[int] = set()
                    catchup_stream_ids: set[int] = set()
                    stream_metadata_known_ids: set[int] = set()
                    for s in streams_data:
                        stream_id = s.get("id", s.get("stream_id"))
                        if stream_id is None:
                            continue
                        stream_metadata_known_ids.add(int(stream_id))
                        if m3u_active:
                            stream_m3u_map[int(stream_id)] = self._extract_m3u_account_id(
                                s.get("m3u_account")
                            )
                        if custom_active and s.get("is_custom"):
                            custom_stream_ids.add(int(stream_id))
                        if catchup_active and s.get("is_catchup"):
                            catchup_stream_ids.add(int(stream_id))
                    logger.debug("[STREAM-PROBE-SORT] Channel %s: Built M3U map for %s streams: %s", channel_id, len(stream_m3u_map), stream_m3u_map)

                    # Fetch stream stats for this channel's streams (uses get_session and StreamStats imported at top of file)
                    logger.info("[STREAM-PROBE-SORT] Channel %s: Opening database session...", channel_id)
                    with get_session() as session:
                        logger.info("[STREAM-PROBE-SORT] Channel %s: Querying stats for stream_ids: %s", channel_id, stream_ids)
                        stats_records = session.query(StreamStats).filter(
                            StreamStats.stream_id.in_(stream_ids)
                        ).all()
                        logger.info("[STREAM-PROBE-SORT] Channel %s: Query returned %s records", channel_id, len(stats_records))

                        # Build stats map
                        stats_map = {stat.stream_id: stat for stat in stats_records}
                        logger.info("[STREAM-PROBE-SORT] Channel %s: Found stats for %s/%s streams", channel_id, len(stats_map), len(stream_ids))

                        # Sort streams using smart sort logic (similar to frontend)
                        sorted_stream_ids = pinned + smart_sort_streams(
                            sortable,
                            stats_map,
                            stream_m3u_map,
                            channel_name=channel_name,
                            custom_stream_ids=custom_stream_ids,
                            catchup_stream_ids=catchup_stream_ids,
                            stream_metadata_known_ids=stream_metadata_known_ids,
                            **sort_settings,
                        )
                        logger.info("[STREAM-PROBE-SORT] Channel %s: Original order: %s", channel_id, stream_ids)
                        logger.info("[STREAM-PROBE-SORT] Channel %s: Sorted order:   %s", channel_id, sorted_stream_ids)
                        logger.info("[STREAM-PROBE-SORT] Channel %s: Order changed: %s", channel_id, sorted_stream_ids != stream_ids)

                        # Only update if order changed
                        if sorted_stream_ids != stream_ids:
                            # Build detailed stream info for before/after
                            streams_before = []
                            streams_after = []
                            for idx, stream_id in enumerate(stream_ids):
                                stat = stats_map.get(stream_id)
                                streams_before.append({
                                    "id": stream_id,
                                    "name": stat.stream_name if stat else UNREAD_STREAM,
                                    "position": idx + 1,
                                    "status": stat.probe_status if stat else "unknown",
                                    "resolution": stat.resolution if stat else None,
                                    "bitrate": stat.bitrate if stat else None,
                                })

                            for idx, stream_id in enumerate(sorted_stream_ids):
                                stat = stats_map.get(stream_id)
                                streams_after.append({
                                    "id": stream_id,
                                    "name": stat.stream_name if stat else UNREAD_STREAM,
                                    "position": idx + 1,
                                    "status": stat.probe_status if stat else "unknown",
                                    "resolution": stat.resolution if stat else None,
                                    "bitrate": stat.bitrate if stat else None,
                                })

                            # Debug logging: log the proposed changes
                            logger.debug("[STREAM-PROBE-SORT] Channel %s (%s) - Proposing reorder:", channel_id, channel_name)
                            before_str = [f"{s['name']} (pos={s['position']}, status={s['status']}, res={s['resolution']}, br={s['bitrate']})" for s in streams_before]
                            after_str = [f"{s['name']} (pos={s['position']}, status={s['status']}, res={s['resolution']}, br={s['bitrate']})" for s in streams_after]
                            logger.debug("[STREAM-PROBE-SORT]   Before: %s", before_str)
                            logger.debug("[STREAM-PROBE-SORT]   After:  %s", after_str)

                            # Execute the reorder
                            try:
                                await self.client.update_channel(channel_id, {"streams": sorted_stream_ids})
                                logger.debug("[STREAM-PROBE-SORT] Successfully reordered channel %s (%s)", channel_id, channel_name)
                            except Exception as update_err:
                                logger.error(
                                    "[STREAM-PROBE-SORT] Failed to update channel %s (%s): %s",
                                    channel_id, channel_name, redact_exception_text(update_err),
                                )
                                raise  # Re-raise to be caught by outer exception handler

                            # The pinned master is never deprioritized.
                            deprioritized = _priority_deprioritized_streams(
                                sorted_stream_ids[len(pinned):],
                                stats_map,
                                sort_settings,
                                stream_m3u_map,
                                custom_stream_ids,
                                catchup_stream_ids,
                                stream_metadata_known_ids,
                            )

                            # Build journal description
                            desc_parts = [
                                f"Smart sort reordered {len(stream_ids)} streams in "
                                f"'{channel_name}'{_PIN_NOTE if pinned else ''}"
                            ]
                            if deprioritized:
                                reasons = {}
                                for d in deprioritized:
                                    reasons.setdefault(d["reason"], []).append(d["name"])
                                reason_strs = []
                                for reason, names in reasons.items():
                                    label = health_deprioritization_label(reason)
                                    reason_strs.append(f"{len(names)} {label}")
                                desc_parts.append(f"({', '.join(reason_strs)} deprioritized)")

                            # The reorder already landed upstream; a lost row is
                            # an unrecorded change (bead ftidn, rule 2), counted
                            # for the batch and reported once (_report_reorder_residue).
                            self._note_reorder_journal(
                                journal.log_entry(
                                    category="channel",
                                    action_type="smart_sort",
                                    entity_id=channel_id,
                                    entity_name=channel_name,
                                    description=" ".join(desc_parts),
                                    before_value={"streams": [s["name"] for s in streams_before]},
                                    after_value={
                                        "streams": [s["name"] for s in streams_after],
                                        "deprioritized": deprioritized,
                                    },
                                ),
                                context=f"smart_sort channel {channel_id}",
                            )

                            reordered.append({
                                "channel_id": channel_id,
                                "channel_name": channel_name,
                                "stream_count": len(stream_ids),
                                "streams_before": streams_before,
                                "streams_after": streams_after,
                            })
                        else:
                            logger.debug("[STREAM-PROBE-SORT] Channel %s (%s) - No reorder needed (already in correct order)", channel_id, channel_name)

                except Exception as e:
                    logger.error(
                        "[STREAM-PROBE] Failed to reorder channel %s: %s",
                        channel.get('id', 'unknown'), redact_exception_text(e),
                    )
                    continue

        except Exception as e:
            logger.error(
                "[STREAM-PROBE] Auto-reorder channels failed: %s", redact_exception_text(e)
            )
            await self._report_reorder_residue()
            raise

        await self._report_reorder_residue()
        return reordered

    async def _auto_reorder_channels_for_streams(self, probed_stream_ids: list[int]) -> list[dict]:
        """Reorder only channels that contain one of ``probed_stream_ids``.

        Used by the bulk-by-ID probe (probe_streams_by_ids) so auto-reorder stays
        scoped to channels the operator actually touched — matching the prior
        synchronous bulk endpoint's behavior — rather than reordering the whole
        lineup the way the group-scoped _auto_reorder_channels would.
        """
        reordered = []
        sort_settings = self._sort_settings_snapshot()
        probed_set = set(probed_stream_ids)

        # Fetch all channels and keep those containing a probed stream.
        all_channels = []
        page = 1
        while True:
            try:
                result = await self.client.get_channels(page=page, page_size=500)
                batch = result.get("results", [])
                if not batch:
                    break
                all_channels.extend(batch)
                if not result.get("next"):
                    break
                page += 1
                if page > 50:  # Safety limit
                    break
            except Exception as e:
                logger.error(
                    "[STREAM-PROBE-SORT] Failed to fetch channels page %s for bulk reorder: %s",
                    page, redact_exception_text(e),
                )
                break

        affected = [
            ch for ch in all_channels
            if any(sid in probed_set for sid in ch.get("streams", []))
        ]
        if not affected:
            return []

        # bead q0iva: pinned Event Sync master channels keep their auto-sync
        # master stream first; identifying it needs each stream's account
        # and group, which rides the bulk by-ids read below.
        from channel_pipeline_engine import load_event_sync_master_pins
        pins = await load_event_sync_master_pins(self.client)
        if pins is None:
            logger.warning(
                "[STREAM-PROBE-SORT] Bulk auto-reorder skipped this cycle: "
                "Event Sync master channels could not be resolved "
                "(group settings unavailable)"
            )
            return []
        any_pinned = any(ch.get("channel_group_id") in pins for ch in affected)

        # Build a stats map for every stream across the affected channels.
        all_stream_ids = list({sid for ch in affected for sid in ch.get("streams", [])})
        stats_map = {}
        with get_session() as session:
            for i in range(0, len(all_stream_ids), 500):
                chunk = all_stream_ids[i:i + 500]
                for stat in session.query(StreamStats).filter(StreamStats.stream_id.in_(chunk)).all():
                    stats_map[stat.stream_id] = stat

        # Build an M3U account map for m3u_priority sorting, and a custom-stream
        # ID set for the custom_streams criterion (only when that criterion is
        # active — mirrors the m3u_priority gating).
        metadata_criteria = self._stream_metadata_criteria_for(sort_settings)
        custom_active = "custom_streams" in metadata_criteria
        catchup_active = "catchup" in metadata_criteria
        m3u_active = "m3u_priority" in metadata_criteria
        stream_m3u_map = {}
        custom_stream_ids: set[int] = set()
        catchup_stream_ids: set[int] = set()
        stream_metadata_known_ids: set[int] = set()
        stream_identity: dict[int, tuple] = {}
        try:
            streams_data = (
                await self.client.get_streams_by_ids(all_stream_ids)
                if metadata_criteria or any_pinned
                else []
            )
            stream_identity = _stream_identity_from(streams_data)
            for s in streams_data:
                sid = s.get("id", s.get("stream_id"))
                if sid is not None:
                    stream_metadata_known_ids.add(int(sid))
                    if m3u_active:
                        stream_m3u_map[int(sid)] = self._extract_m3u_account_id(s.get("m3u_account"))
                    if custom_active and s.get("is_custom"):
                        custom_stream_ids.add(int(sid))
                    if catchup_active and s.get("is_catchup"):
                        catchup_stream_ids.add(int(sid))
        except Exception as e:
            logger.warning(
                "[STREAM-PROBE-SORT] Failed to fetch M3U data for bulk reorder: %s",
                redact_exception_text(e),
            )

        for ch in affected:
            channel_id = ch["id"]
            channel_name = display_name(ch, UNNAMED_CHANNEL)
            stream_ids = ch.get("streams", [])
            if len(stream_ids) < 2:
                continue
            split = _event_sync_pin_split(
                ch, stream_ids, pins, stream_identity, channel_name,
            )
            if split is None:
                continue
            pinned, sortable = split
            sorted_ids = pinned + smart_sort_streams(
                stream_ids=sortable,
                stats_map=stats_map,
                stream_m3u_map=stream_m3u_map,
                channel_name=channel_name,
                custom_stream_ids=custom_stream_ids,
                catchup_stream_ids=catchup_stream_ids,
                stream_metadata_known_ids=stream_metadata_known_ids,
                **sort_settings,
            )
            if sorted_ids == stream_ids:
                continue
            try:
                await self.client.update_channel(channel_id, {"streams": sorted_ids})
            except Exception as e:
                logger.error(
                    "[STREAM-PROBE-SORT] Failed to update channel %s during bulk reorder: %s",
                    channel_id, redact_exception_text(e),
                )
                continue

            deprioritized = _priority_deprioritized_streams(
                sorted_ids[len(pinned):],
                stats_map,
                sort_settings,
                stream_m3u_map,
                custom_stream_ids,
                catchup_stream_ids,
                stream_metadata_known_ids,
            )

            desc_parts = [
                f"Smart sort reordered {len(stream_ids)} streams in "
                f"'{channel_name}'{_PIN_NOTE if pinned else ''}"
            ]
            if deprioritized:
                reasons = {}
                for d in deprioritized:
                    reasons.setdefault(d["reason"], []).append(d["name"])
                reason_strs = []
                for reason, names in reasons.items():
                    label = health_deprioritization_label(reason)
                    reason_strs.append(f"{len(names)} {label}")
                desc_parts.append(f"({', '.join(reason_strs)} deprioritized)")

            self._note_reorder_journal(
                journal.log_entry(
                    category="channel",
                    action_type="smart_sort",
                    entity_id=channel_id,
                    entity_name=channel_name,
                    description=" ".join(desc_parts),
                    after_value={"deprioritized": deprioritized} if deprioritized else None,
                ),
                context=f"smart_sort channel {channel_id}",
            )
            reordered.append({
                "channel_id": channel_id,
                "channel_name": channel_name,
                "stream_count": len(stream_ids),
            })

        await self._report_reorder_residue()
        return reordered

    async def _auto_hide_after_probe(self, run_started_at, channel_group_ids) -> dict:
        """Run the auto-hide pass (channel_health_visibility) after a complete run."""
        try:
            import channel_health_visibility

            return await channel_health_visibility.run_after_probe(
                self.client,
                run_started_at=run_started_at,
                channel_group_ids=channel_group_ids,
            )
        except Exception as e:  # noqa: BLE001 - never fails the probe run
            logger.error("[STREAM-PROBE] Auto-hide pass failed: %s", redact_exception_text(e))
            return {"status": "failed"}

    def _note_reorder_journal(self, result, *, context: str) -> None:
        """Count one smart-sort row this batch could not journal (bead ftidn).

        Counted, never alerted per row: see :meth:`_report_reorder_residue`.
        Inside a task run ``journal_residue.note`` also counts it on the run,
        which amends the task's completion alert.
        """
        if not journal_residue.note(
            result, kind=journal_residue.MUTATION, context=context,
            log_tag="STREAM-PROBE-SORT",
        ):
            self._probe_journal_unwritten += 1

    async def _report_reorder_residue(self) -> None:
        """Say ONCE that this batch's reorders lost journal rows (review B1).

        A probe with its own completion notification carries the count on it:
        ``_finalize_probe_notification`` amends that one notification and its
        alert, the way the M3U and EPG refresh pollers amend theirs. With no
        notification to amend, one aggregated warning is raised here for the
        whole batch. A UI-started probe is not a task run, so a locked journal
        on a 200-channel probe used to raise 200 alerts.
        """
        if not self._probe_journal_unwritten or self._probe_notification_id:
            return
        await journal_residue.alert_unwritten(
            self._probe_journal_unwritten,
            context="smart sort after probe",
            log_tag="STREAM-PROBE-SORT",
            source="stream_probe",
            alert_category="probe_failures",
        )
        self._probe_journal_unwritten = 0

    def _smart_sort_streams(
        self,
        stream_ids: list[int],
        stats_map: dict,
        stream_m3u_map: dict[int, int] = None,
        channel_name: str = "unknown",
        custom_stream_ids: set[int] | None = None,
        catchup_stream_ids: set[int] | None = None,
        stream_metadata_known_ids: set[int] | None = None,
    ) -> list[int]:
        """Sort stream IDs using smart sort logic. Delegates to module-level function."""
        return smart_sort_streams(
            stream_ids,
            stats_map,
            stream_m3u_map=stream_m3u_map or {},
            channel_name=channel_name,
            custom_stream_ids=custom_stream_ids,
            catchup_stream_ids=catchup_stream_ids,
            stream_metadata_known_ids=stream_metadata_known_ids,
            **self._sort_settings_snapshot(),
        )

    async def probe_all_streams(
        self,
        channel_groups_override: list[str] | None = None,
        channel_group_ids_override: frozenset[int] | None = None,
        skip_m3u_refresh: bool = False,
        stream_ids_filter: list[int] = None,
        start_send_alerts: bool = True,
        completion_send_alerts: bool = True,
        allow_reorder_after_probe: bool = True,
    ):
        """Probe all streams that are in channels (runs in background).

        Uses parallel probing - streams from different M3U accounts (or same M3U with
        available capacity) are probed concurrently for faster completion.

        Args:
            channel_groups_override: Optional list of channel group names to filter by.
                                    None probes all groups; an empty list probes none.
            channel_group_ids_override: Invocation-local scheduled group IDs. These
                                        are validated once and never converted to names.
            skip_m3u_refresh: If True, skip M3U refresh even if configured.
                             Use this for on-demand probes from the UI.
            stream_ids_filter: Optional list of specific stream IDs to probe.
                              If provided, only these streams will be probed (useful for re-probing failed streams).
            start_send_alerts: Whether the info-level "probe started" notification
                               should dispatch an external alert. Callers pass the
                               gated ``send_alerts AND alert_on_info`` value so the
                               start alert respects the per-task config (GH #462).
            completion_send_alerts: Whether final probe results dispatch directly
                                    to external alerts. Scheduled tasks pass False
                                    because TaskEngine owns their gated completion.
            allow_reorder_after_probe: Whether this invocation may apply the global
                                       auto-reorder setting. False suppresses reorder
                                       without changing the shared setting.
        """
        logger.info("[STREAM-PROBE] probe_all_streams called with channel_groups_override=%s, channel_group_ids_override=%s, skip_m3u_refresh=%s, stream_ids_filter=%s", channel_groups_override, channel_group_ids_override, skip_m3u_refresh, len(stream_ids_filter) if stream_ids_filter else 0)
        logger.info("[STREAM-PROBE] Settings: parallel_probing_enabled=%s, max_concurrent_probes=%s, "
                     "profile_distribution_strategy=%s",
                     self.parallel_probing_enabled, self.max_concurrent_probes,
                     self.profile_distribution_strategy)

        rejection = self._probe_run_rejection(asyncio.current_task())
        if rejection == "cancelled":
            return {"status": "cancelled", "probed": 0, "reordered_channels": 0}
        if rejection:
            logger.warning("[STREAM-PROBE] Probe already in progress")
            return {"status": "already_running"}

        self._probe_run_task = asyncio.current_task()
        self._probing_in_progress = True
        self._probe_cancelled = False  # Reset cancellation flag
        self._probe_paused = False  # Reset paused flag
        self._probe_progress_current = 0
        self._probe_progress_total = 0
        self._probe_progress_status = "fetching"
        self._probe_progress_current_stream = ""
        self._probe_progress_success_count = 0
        self._probe_progress_failed_count = 0
        self._probe_progress_skipped_count = 0
        self._probe_success_streams = []
        self._probe_failed_streams = []
        self._probe_skipped_streams = []
        self._probe_black_screen_streams = []
        self._probe_progress_black_screen_count = 0
        self._probe_low_fps_streams = []
        self._probe_progress_low_fps_count = 0
        self._probe_low_bitrate_streams = []
        self._probe_progress_low_bitrate_count = 0
        self._probe_journal_unwritten = 0
        self._probe_live_status_stop = None
        self._probe_run_error = None
        self._account_ramp_state = {}  # Fresh ramp state for each probe run

        active_tasks = {}  # Retained until provider cleanup has been awaited.
        probed_count = 0
        start_time = datetime.utcnow()
        try:
            resolved_group_ids = await self._resolve_channel_group_ids(
                channel_groups_override,
                channel_group_ids_override,
            )
            if resolved_group_ids == frozenset():
                if stream_ids_filter is None and not self._probe_cancelled:
                    self._last_probe_scope_kind = "scoped"
                    self._last_probe_channel_stream_ids = set()
                self._probe_progress_status = self._probe_terminal_status()
                self._probe_progress_current_stream = ""
                self._save_probe_history(start_time, 0, reordered_channels=[])
                return {
                    "status": self._probe_progress_status,
                    "probed": 0,
                    "reordered_channels": 0,
                }

            # Refresh M3U accounts if configured AND not explicitly skipped
            # On-demand probes from UI should skip refresh; only scheduled probes refresh
            if self.refresh_m3us_before_probe and not skip_m3u_refresh:
                logger.info("[STREAM-PROBE] Refreshing all M3U accounts before probing...")
                self._probe_progress_status = "refreshing"
                self._probe_progress_current_stream = "Refreshing M3U accounts..."
                try:
                    await self.client.refresh_all_m3u_accounts()
                    logger.info("[STREAM-PROBE] M3U refresh triggered successfully")
                    # Wait a reasonable amount of time for refresh to complete
                    # Since Dispatcharr doesn't provide refresh status, we wait 60 seconds
                    await asyncio.sleep(60)
                    logger.info("[STREAM-PROBE] M3U refresh wait period completed")
                except Exception as e:
                    logger.warning(
                        "[STREAM-PROBE] Failed to refresh M3U accounts: %s", redact_exception_text(e)
                    )
                    logger.info("[STREAM-PROBE] Continuing with probe despite refresh failure")
            elif skip_m3u_refresh:
                logger.info("[STREAM-PROBE] Skipping M3U refresh (on-demand probe)")

            # Fetch all channel stream IDs and channel mappings
            self._probe_progress_status = "fetching"
            logger.info("[STREAM-PROBE] Fetching channel stream IDs (resolved group IDs: %s)...", resolved_group_ids)
            channel_stream_ids, stream_to_channels, stream_to_channel_number = await self._fetch_channel_stream_ids(
                channel_group_ids_override=resolved_group_ids
            )
            logger.info("[STREAM-PROBE] Found %s unique streams across all channels", len(channel_stream_ids))

            if not channel_stream_ids:
                if stream_ids_filter is None and not self._probe_cancelled:
                    self._last_probe_scope_kind = "all" if resolved_group_ids is None else "scoped"
                    self._last_probe_channel_stream_ids = set()
                self._probe_progress_status = self._probe_terminal_status()
                self._probe_progress_current_stream = ""
                self._save_probe_history(start_time, 0, reordered_channels=[])
                return {
                    "status": self._probe_progress_status,
                    "probed": 0,
                    "reordered_channels": 0,
                }

            # Fetch M3U accounts to map account IDs to names and max_streams
            m3u_accounts_map, _m3u_max_streams = await self._load_m3u_account_profiles()

            # Fetch all streams
            logger.info("[STREAM-PROBE] Fetching stream details...")
            all_streams = await self._fetch_all_streams()
            logger.debug("[STREAM-PROBE] Fetched %s total streams from Dispatcharr", len(all_streams))

            # Log the stream IDs we're looking for
            logger.debug("[STREAM-PROBE] Looking for %s channel stream IDs: %s", len(channel_stream_ids), sorted(channel_stream_ids))

            # Get all stream IDs from Dispatcharr
            all_stream_ids = {s["id"] for s in all_streams}
            logger.debug("[STREAM-PROBE] Dispatcharr returned %s unique stream IDs", len(all_stream_ids))

            # Find which channel stream IDs are missing from Dispatcharr's stream list
            missing_ids = channel_stream_ids - all_stream_ids
            if missing_ids:
                logger.warning("[STREAM-PROBE] %s channel stream IDs NOT FOUND in Dispatcharr streams: %s", len(missing_ids), sorted(missing_ids))
                # Log which channels reference these missing streams
                for missing_id in missing_ids:
                    channel_names = stream_to_channels.get(missing_id, ["Unknown"])
                    logger.warning("[STREAM-PROBE]   Missing stream %s is referenced by channels: %s", missing_id, channel_names)

            # Filter to only streams that are in channels
            streams_to_probe = [s for s in all_streams if s["id"] in channel_stream_ids]
            logger.debug("[STREAM-PROBE] Matched %s streams to probe", len(streams_to_probe))

            # If stream_ids_filter is provided, further filter to only those specific streams
            # This is used for re-probing specific failed streams
            if stream_ids_filter:
                stream_ids_filter_set = set(stream_ids_filter)
                original_count = len(streams_to_probe)
                streams_to_probe = [s for s in streams_to_probe if s["id"] in stream_ids_filter_set]
                logger.info("[STREAM-PROBE] Filtered to %s specific streams (from %s channel streams, requested %s)", len(streams_to_probe), original_count, len(stream_ids_filter))

            # Skip recently probed streams if configured
            if self.skip_recently_probed_hours > 0:
                from datetime import timedelta
                skip_threshold = datetime.utcnow() - timedelta(hours=self.skip_recently_probed_hours)

                # Query StreamStats for recently probed streams (only successful probes)
                # get_session and StreamStats already imported at top of file
                with get_session() as session:
                    recent_probes = session.query(StreamStats).filter(
                        StreamStats.stream_id.in_([s["id"] for s in streams_to_probe]),
                        StreamStats.probe_status == "success",
                        StreamStats.last_probed >= skip_threshold
                    ).all()

                    recently_probed_ids = {stat.stream_id for stat in recent_probes}
                    original_count = len(streams_to_probe)
                    streams_to_probe = [s for s in streams_to_probe if s["id"] not in recently_probed_ids]
                    skipped_count = original_count - len(streams_to_probe)

                    if skipped_count > 0:
                        logger.info("[STREAM-PROBE] Skipped %s streams that were successfully probed within the last %s hour(s)", skipped_count, self.skip_recently_probed_hours)

            # Sort streams by their lowest channel number (lowest first)
            streams_to_probe.sort(key=lambda s: stream_to_channel_number.get(s["id"], 999999))
            logger.info("[STREAM-PROBE] Sorted %s streams by channel number", len(streams_to_probe))

            self._probe_progress_total = len(streams_to_probe)
            self._probe_progress_status = "probing"

            # Create progress notification
            await self._create_probe_notification(len(streams_to_probe), send_alerts=start_send_alerts)

            # Log diagnostic info if no streams to probe
            if len(streams_to_probe) == 0:
                logger.warning("[STREAM-PROBE] No streams to probe! channel_stream_ids=%s, "
                              "all_streams=%s, stream_ids_filter=%s, "
                              "groups_override=%s",
                              len(channel_stream_ids), len(all_streams),
                              len(stream_ids_filter) if stream_ids_filter else 'None',
                              channel_groups_override)
            else:
                logger.info("[STREAM-PROBE] Starting probe of %s streams", len(streams_to_probe))

            if streams_to_probe:
                # Sequential mode also queues providers independently; shared
                # admission limits actual media connections to one in that mode.
                logger.info("[STREAM-PROBE] Starting parallel probe of %s streams (filtered from %s total)", len(streams_to_probe), len(all_streams))
                logger.info("[STREAM-PROBE] Rate limit settings: max_concurrent_probes=%s", self.max_concurrent_probes)

                # Results lock for thread-safe updates
                results_lock = asyncio.Lock()

                async def probe_single_stream(stream: dict, display_string: str) -> tuple[str, dict]:
                    """Probe a single stream and return (status, stream_info)."""
                    stream_id = stream["id"]
                    stream_name = display_name(stream, UNNAMED_STREAM)
                    stream_url = stream.get("url", "")
                    m3u_account_id = self._extract_m3u_account_id(stream.get("m3u_account"))
                    if m3u_account_id:
                        self._init_account_ramp(m3u_account_id)

                    result = await self.probe_stream(
                        stream_id, stream_url, stream_name, stream=stream,
                        _provider_wait_timeout=0 if m3u_account_id in saturated_accounts else None,
                    )
                    if self.wait_expired_on_viewers(result):
                        saturated_accounts.add(m3u_account_id)
                    probe_status = result.get("probe_status", "failed")
                    error_message = result.get("error_message", "")
                    self._note_live_status_stop(result)
                    stream_info = {"id": stream_id, "name": stream_name, "url": stream_url}
                    if probe_status == "skipped":
                        stream_info["reason"] = error_message
                    elif probe_status != "success":
                        stream_info["error"] = error_message or "Unknown error"
                        if m3u_account_id:
                            self._record_probe_failure(m3u_account_id, error_message)
                    else:
                        if m3u_account_id:
                            self._record_probe_success(m3u_account_id)
                        for flag in ("is_black_screen", "is_low_fps", "is_low_bitrate"):
                            if result.get(flag, False):
                                stream_info[flag] = True
                    return probe_status, stream_info

                # Process streams with parallel probing
                pending_streams = list(streams_to_probe)  # Streams waiting to be probed
                active_tasks = {}  # task -> (stream, display_string)
                # Accounts whose capacity wait ran out on busy provider
                # connections in this run (see wait_expired_on_viewers).
                saturated_accounts: set = set()

                while pending_streams or active_tasks:
                    if self._probe_cancelled:
                        self._probe_progress_status = "cancelled"
                        self._cancel_probe_tasks(active_tasks)
                        break

                    # Check for pause - wait while paused
                    while self._probe_paused and not self._probe_cancelled:
                        if self._probe_progress_status != "paused":
                            self._probe_progress_status = "paused"
                            self._probe_progress_current_stream = "Probe paused"
                            await self._update_probe_notification()
                        await asyncio.sleep(1)

                    # If cancelled while paused, break
                    if self._probe_cancelled:
                        self._probe_progress_status = "cancelled"
                        self._cancel_probe_tasks(active_tasks)
                        break

                    # Restore status after unpause
                    if self._probe_progress_status == "paused":
                        self._probe_progress_status = "probing"

                    # Live status is blocked: no stream left can be admitted,
                    # so none waits. Each is skipped with the one reason.
                    if self._probe_live_status_stop is not None and pending_streams:
                        probed_count += self._skip_unstarted_streams(pending_streams)
                        self._probe_progress_current = probed_count
                        pending_streams.clear()

                    # Start probes up to the per-account and overall bounds
                    # (GH #1074): every started stream sits in admission,
                    # polling Dispatcharr until it is admitted, so the bound
                    # covers waiters, not only media. Same rule as
                    # run_account_queues, re-evaluated each round, so the last
                    # account with work regains the single-account limit.
                    active_per_account: dict = {}
                    for s, _ in active_tasks.values():
                        key = self._extract_m3u_account_id(s.get("m3u_account"))
                        active_per_account[key] = active_per_account.get(key, 0) + 1
                    pending_by_account: dict = {}
                    for stream in pending_streams:
                        key = self._extract_m3u_account_id(stream.get("m3u_account"))
                        pending_by_account.setdefault(key, deque()).append(stream)
                    account_limit = self.account_worker_limit(
                        self.max_concurrent_probes, PROBE_MAX_IN_FLIGHT,
                        len(pending_by_account.keys() | active_per_account.keys()),
                    )
                    streams_started_this_round = []
                    while (len(active_tasks) < PROBE_MAX_IN_FLIGHT and not self._probe_cancelled
                           and self._probe_live_status_stop is None):
                        # Least-busy account first, then channel order, like
                        # the FIFO gate: accounts progress side by side.
                        candidates = [
                            key for key, rows in pending_by_account.items()
                            if rows and active_per_account.get(key, 0) < account_limit
                        ]
                        if not candidates:
                            break
                        m3u_account_id = min(candidates, key=lambda key: active_per_account.get(key, 0))
                        stream = pending_by_account[m3u_account_id].popleft()
                        active_per_account[m3u_account_id] = active_per_account.get(m3u_account_id, 0) + 1
                        stream_id = stream["id"]
                        stream_name = display_name(stream, UNNAMED_STREAM)
                        stream_url = stream.get("url", "")

                        # Build display string
                        display_parts = []
                        if stream_id in stream_to_channels and stream_to_channels[stream_id]:
                            channel_names = stream_to_channels[stream_id]
                            if len(channel_names) == 1:
                                display_parts.append(channel_names[0])
                            else:
                                display_parts.append(f"{channel_names[0]} (+{len(channel_names)-1})")
                        else:
                            display_parts.append("Unknown Channel")
                        display_parts.append(stream_name)

                        if m3u_account_id and m3u_account_id in m3u_accounts_map:
                            m3u_name = m3u_accounts_map[m3u_account_id]
                            display_string = f"{display_parts[0]}: {display_parts[1]} | {m3u_name}"
                        else:
                            display_string = f"{display_parts[0]}: {display_parts[1]}"

                        # Shared admission owns capacity checks and waiting;
                        # never reject from a second, stale scheduler snapshot.
                        if not self._probe_cancelled:
                            # Start the probe task
                            task = asyncio.create_task(probe_single_stream(stream, display_string))
                            active_tasks[task] = (stream, display_string)
                            self._bulk_probe_tasks.add(task)
                            streams_started_this_round.append(stream)

                            # Update progress display with active streams
                            # Capacity waiters do not count as active media.
                            active_displays = [info[1] for info in active_tasks.values()]
                            actual_concurrent = sum(self._probe_account_connections.values())
                            if len(active_displays) == 1:
                                self._probe_progress_current_stream = active_displays[0]
                            elif actual_concurrent <= 1:
                                # Tasks queued but only 0-1 actually running
                                self._probe_progress_current_stream = f"[{len(active_displays)} queued] {active_displays[0]}"
                            else:
                                self._probe_progress_current_stream = f"[{actual_concurrent} parallel] {active_displays[0]}"

                    # Remove started streams from pending
                    for stream in streams_started_this_round:
                        pending_streams.remove(stream)

                    # If we have active tasks, wait for at least one to complete
                    if active_tasks:
                        done, _ = await asyncio.wait(active_tasks.keys(), return_when=asyncio.FIRST_COMPLETED)

                        completed_had_hdhomerun = False
                        for task in done:
                            stream, display_string = active_tasks.pop(task)
                            self._bulk_probe_tasks.discard(task)
                            stream_url = stream.get("url", "")
                            if ':5004/' in stream_url or 'hdhomerun' in stream_url.lower():
                                completed_had_hdhomerun = True
                            try:
                                probe_status, stream_info = task.result()
                                async with results_lock:
                                    if probe_status == "success":
                                        self._probe_progress_success_count += 1
                                        self._probe_success_streams.append(stream_info)
                                        if stream_info.get("is_black_screen"):
                                            self._probe_progress_black_screen_count += 1
                                            self._probe_black_screen_streams.append(stream_info)
                                        if stream_info.get("is_low_fps"):
                                            self._probe_progress_low_fps_count += 1
                                            self._probe_low_fps_streams.append(stream_info)
                                        if stream_info.get("is_low_bitrate"):
                                            self._probe_progress_low_bitrate_count += 1
                                            self._probe_low_bitrate_streams.append(stream_info)
                                    elif probe_status == "skipped":
                                        self._probe_progress_skipped_count += 1
                                        self._probe_skipped_streams.append(stream_info)
                                    else:
                                        self._probe_progress_failed_count += 1
                                        self._probe_failed_streams.append(stream_info)
                                probed_count += 1
                                self._probe_progress_current = probed_count
                                await self._update_probe_notification()
                            except asyncio.CancelledError:
                                logger.debug("[STREAM-PROBE] Probe task cancelled")
                            except Exception as e:
                                logger.error(
                                    "[STREAM-PROBE] Probe task failed: %s", redact_exception_text(e)
                                )
                                probed_count += 1
                                self._probe_progress_current = probed_count
                                await self._update_probe_notification()

                        # Small delay only for HDHomeRun devices to let tuners release
                        if completed_had_hdhomerun:
                            await asyncio.sleep(0.5)
                    elif not pending_streams:
                        # No active tasks and no pending streams - we're done
                        break
                    else:
                        # All pending streams are waiting for M3U capacity - wait a bit and retry
                        await asyncio.sleep(0.5)
            if self._probe_cancelled:
                # FIRST_COMPLETED can leave other cancelled children cleaning up.
                # Do not publish a terminal envelope or release run ownership yet.
                await self._cancel_and_join_probe_tasks(active_tasks)
                self._probe_progress_status = self._probe_terminal_status()
                self._probe_progress_current_stream = ""
                self._save_probe_history(start_time, probed_count, reordered_channels=[])
                await self._finalize_probe_notification(send_alerts=completion_send_alerts)
                return {"status": "cancelled", "probed": probed_count, "reordered_channels": 0}

            if self._probe_live_status_stop is not None:
                raise ProbeRunStopped(self._probe_live_status_stop)

            logger.info("[STREAM-PROBE] Completed probing %s streams", probed_count)
            logger.info("[STREAM-PROBE] Final counts: success=%s, "
                       "failed=%s, skipped=%s",
                       self._probe_progress_success_count,
                       self._probe_progress_failed_count,
                       self._probe_progress_skipped_count)
            self._probe_progress_status = "completed"
            self._probe_progress_current_stream = ""

            # Auto-reorder streams if configured
            reordered_channels = []
            logger.info(
                "[STREAM-PROBE-SORT] Checking auto_reorder_after_probe=%s, allow_reorder_after_probe=%s",
                self.auto_reorder_after_probe,
                allow_reorder_after_probe,
            )
            if self.auto_reorder_after_probe and allow_reorder_after_probe and not self._probe_progress_skipped_count:
                logger.info("[STREAM-PROBE] Auto-reorder is enabled, reordering streams in probed channels...")
                self._probe_progress_status = "reordering"
                self._probe_progress_current_stream = "Reordering streams..."
                try:
                    reordered_channels = await self._auto_reorder_channels(
                        stream_to_channels=stream_to_channels,
                        channel_group_ids_override=resolved_group_ids,
                    )
                    logger.info("[STREAM-PROBE-SORT] Auto-reordered %s channels", len(reordered_channels))
                except Exception as e:
                    logger.error("[STREAM-PROBE] Auto-reorder failed: %s", redact_exception_text(e))
                    raise

            # Bead vw2e3: hide channels whose streams all failed, show ECM-hidden
            # ones that recovered. Complete runs only: every stream in the run's
            # groups, not a re-probe of chosen streams. Off by default; a failure
            # here is logged and never fails the probe run.
            if stream_ids_filter is None and not self._probe_cancelled:
                await self._auto_hide_after_probe(start_time, resolved_group_ids)

            # Publish reprobe scope only after the complete scheduled run succeeds.
            if stream_ids_filter is None and not self._probe_cancelled and not self._probe_progress_skipped_count:
                self._last_probe_scope_kind = "all" if resolved_group_ids is None else "scoped"
                self._last_probe_channel_stream_ids = set(channel_stream_ids)
                logger.info("[STREAM-PROBE] Saved %s channel stream IDs for reprobe scoping", len(self._last_probe_channel_stream_ids))

            # Cancellation during an in-flight reorder cannot undo its writes,
            # but must not publish a successful scope/history/result afterward.
            self._probe_progress_status = self._probe_terminal_status()
            self._probe_progress_current_stream = ""
            # Save to probe history
            self._save_probe_history(start_time, probed_count, reordered_channels=reordered_channels)

            # Finalize notification with success/warning status
            await self._finalize_probe_notification(send_alerts=completion_send_alerts)

            return {"status": self._probe_progress_status, "probed": probed_count, "reordered_channels": len(reordered_channels), **self._probe_deferred_fields()}
        except Exception as e:
            logger.error("[STREAM-PROBE] Probe all streams failed: %s", redact_exception(e))
            self._probe_progress_status = self._probe_terminal_status(failed=True)
            self._probe_progress_current_stream = ""

            # Save failed run to history: the safe mapping, not ``str(e)``
            # (f88y3.14); the scrubbed chain is in the log line above.
            stored = _stored_probe_failure(e)
            self._probe_run_error = stored
            self._save_probe_history(start_time, probed_count, error=stored)

            # Finalize notification with error status
            await self._finalize_probe_notification(send_alerts=completion_send_alerts)

            return {"status": self._probe_progress_status, "error": stored, "probed": probed_count}
        finally:
            try:
                if active_tasks:
                    await self._cancel_and_join_probe_tasks(active_tasks)
            finally:
                self._bulk_probe_tasks.difference_update(active_tasks)
                self._probing_in_progress = False
                self._probe_run_task = None

    async def probe_streams_by_ids(
        self,
        stream_ids: list[int],
        start_send_alerts: bool = True,
        allow_reorder_after_probe: bool = True,
    ):
        """Probe a specific list of stream IDs in the background (on-demand bulk probe).

        This is the async backing for POST /api/stream-stats/probe/bulk. It reuses
        the SAME progress / results / history envelope as ``probe_all_streams`` —
        the very state that ``get_probe_progress``, ``get_probe_results`` and
        ``get_probe_history`` read — so a manual bulk probe shows up there exactly
        like a scheduled probe-all run (fixing the results-envelope half of
        enhancedchannelmanager-znc76.5).

        Unlike ``probe_all_streams`` it is NOT scoped to streams-in-channels: any
        stream ID that exists in Dispatcharr is probed. It also skips the M3U
        refresh and channel-scoped scheduling that probe-all does. Shared account
        admission still applies to each probe, as for single/pipeline probes.
        Concurrency is bounded by ``max_concurrent_probes`` per M3U account
        and by ``PROBE_MAX_IN_FLIGHT`` overall (``run_account_queues``).

        Args:
            stream_ids: Specific stream IDs to probe.
            start_send_alerts: Whether the info-level "probe started" notification
                should dispatch an external alert (gated value — see
                ``probe_all_streams``; GH #462).
            allow_reorder_after_probe: Whether this invocation may apply the global
                auto-reorder setting. False leaves channel order unchanged.

        Returns:
            Dict envelope: {status, probed, total, success, failed} or
            {status: "already_running"} if a probe is in progress.
        """
        logger.info("[STREAM-PROBE] probe_streams_by_ids called with %s stream IDs", len(stream_ids))

        rejection = self._probe_run_rejection(asyncio.current_task())
        if rejection == "cancelled":
            return {"status": "cancelled", "probed": 0, "total": len(stream_ids), "success": 0, "failed": 0}
        if rejection:
            logger.warning("[STREAM-PROBE] Probe already in progress — refusing bulk probe")
            return {"status": "already_running"}

        self._probe_run_task = asyncio.current_task()
        # Reset the shared probe envelope (mirrors probe_all_streams setup) so
        # get_probe_progress / get_probe_results report THIS bulk run.
        self._probing_in_progress = True
        self._probe_cancelled = False
        self._probe_paused = False
        self._probe_progress_current = 0
        self._probe_progress_total = 0
        self._probe_progress_status = "fetching"
        self._probe_progress_current_stream = ""
        self._probe_progress_success_count = 0
        self._probe_progress_failed_count = 0
        self._probe_progress_skipped_count = 0
        self._probe_success_streams = []
        self._probe_failed_streams = []
        self._probe_skipped_streams = []
        self._probe_black_screen_streams = []
        self._probe_progress_black_screen_count = 0
        self._probe_low_fps_streams = []
        self._probe_progress_low_fps_count = 0
        self._probe_low_bitrate_streams = []
        self._probe_progress_low_bitrate_count = 0
        self._probe_journal_unwritten = 0
        self._probe_live_status_stop = None
        self._probe_run_error = None
        self._account_ramp_state = {}

        probed_count = 0
        start_time = datetime.utcnow()
        try:
            # Fetch all streams once and select the requested IDs (preserving
            # request order). Streams not found in Dispatcharr are recorded as
            # failures so the tallies stay honest.
            all_streams = await self._fetch_all_streams()
            stream_map = {s["id"]: s for s in all_streams}
            streams_to_probe = []
            for sid in stream_ids:
                stream = stream_map.get(sid)
                if stream:
                    streams_to_probe.append(stream)
                else:
                    logger.warning("[STREAM-PROBE] Bulk probe: stream %s not found in Dispatcharr", sid)
                    self._probe_progress_failed_count += 1
                    self._probe_failed_streams.append(
                        {"id": sid, "name": UNREAD_STREAM, "url": "", "error": "Stream not found"}
                    )
                    probed_count += 1

            self._probe_progress_total = len(stream_ids)
            self._probe_progress_current = probed_count
            self._probe_progress_status = "probing"

            await self._create_probe_notification(len(stream_ids), send_alerts=start_send_alerts)

            # Shared admission bounds actual media, not capacity waiters.
            results_lock = asyncio.Lock()
            # Accounts whose capacity wait ran out on busy provider connections
            # in this run: the rest of their streams defer at the first provider
            # refusal, so they cannot hold overall slots window after window.
            saturated_accounts: set = set()
            # Streams _probe_one finished, so a stopped run can skip the rest.
            finished: set[int] = set()

            async def _probe_one(stream: dict):
                nonlocal probed_count
                stream_id = stream["id"]
                stream_name = display_name(stream, UNNAMED_STREAM)
                stream_url = stream.get("url", "")
                if not self._probe_cancelled:
                    self._probe_progress_current_stream = stream_name
                    account_id = self._extract_m3u_account_id(stream.get("m3u_account"))
                    result = await self.probe_stream(
                        stream_id, stream_url, stream_name, stream=stream,
                        _provider_wait_timeout=0 if account_id in saturated_accounts else None,
                    )
                    if self.wait_expired_on_viewers(result):
                        saturated_accounts.add(account_id)
                    probe_status = result.get("probe_status", "failed")
                    error_message = result.get("error_message", "")
                    self._note_live_status_stop(result)
                    stream_info = {"id": stream_id, "name": stream_name, "url": stream_url}
                    finished.add(id(stream))
                    async with results_lock:
                        if probe_status == "success":
                            self._probe_progress_success_count += 1
                            self._probe_success_streams.append(stream_info)
                            if result.get("is_black_screen", False):
                                self._probe_progress_black_screen_count += 1
                                self._probe_black_screen_streams.append(stream_info)
                            if result.get("is_low_fps", False):
                                self._probe_progress_low_fps_count += 1
                                self._probe_low_fps_streams.append(stream_info)
                            if result.get("is_low_bitrate", False):
                                self._probe_progress_low_bitrate_count += 1
                                self._probe_low_bitrate_streams.append(stream_info)
                        elif probe_status == "skipped":
                            self._probe_progress_skipped_count += 1
                            stream_info["reason"] = error_message
                            self._probe_skipped_streams.append(stream_info)
                        else:
                            self._probe_progress_failed_count += 1
                            stream_info["error"] = error_message or "Unknown error"
                            self._probe_failed_streams.append(stream_info)
                        probed_count += 1
                        self._probe_progress_current = probed_count
                    await self._update_probe_notification()

            if streams_to_probe and not self._probe_cancelled:
                # Bound waiters per provider and overall (PROBE_MAX_IN_FLIGHT):
                # a large saturated playlist must neither starve another
                # provider nor create one polling task/control-plane request
                # loop per stream, and many providers must not multiply the
                # per-provider bound past the shared Dispatcharr client's pool.
                workers = self.max_concurrent_probes if self.parallel_probing_enabled else 1
                try:
                    await self.run_account_queues(
                        streams_to_probe, _probe_one,
                        account_of=lambda stream: stream.get("m3u_account"),
                        per_account=workers, total=PROBE_MAX_IN_FLIGHT, widen_last=True,
                        stop=lambda: self._probe_cancelled or self._probe_live_status_stop is not None,
                        track=True,
                    )
                except asyncio.CancelledError:
                    if not self._probe_cancelled or asyncio.current_task().cancelling():
                        raise

            if self._probe_live_status_stop is not None and not self._probe_cancelled:
                probed_count += self._skip_unstarted_streams(
                    [s for s in streams_to_probe if id(s) not in finished]
                )
                self._probe_progress_current = probed_count
                raise ProbeRunStopped(self._probe_live_status_stop)

            self._probe_progress_status = self._probe_terminal_status()
            self._probe_progress_current_stream = ""

            logger.info(
                "[STREAM-PROBE] Bulk probe completed: %s/%s probed (%s success, %s failed)",
                probed_count, len(stream_ids),
                self._probe_progress_success_count, self._probe_progress_failed_count,
            )

            # Honor auto_reorder_after_probe (opt-in). Unlike probe-all (which can
            # reorder a whole group), a bulk-by-ID probe only reorders channels
            # that actually contain a probed stream — matching the prior bulk
            # endpoint's scope so opted-in users don't lose that behavior.
            reordered_channels = []
            if (
                self.auto_reorder_after_probe
                and allow_reorder_after_probe
                and not self._probe_cancelled
                and not self._probe_progress_skipped_count
            ):
                self._probe_progress_status = "reordering"
                self._probe_progress_current_stream = "Reordering streams..."
                try:
                    reordered_channels = await self._auto_reorder_channels_for_streams(stream_ids)
                    logger.info("[STREAM-PROBE-SORT] Bulk probe auto-reordered %s channels", len(reordered_channels))
                except Exception as e:
                    logger.error(
                        "[STREAM-PROBE] Bulk probe auto-reorder failed: %s", redact_exception_text(e)
                    )
            # Match probe-all: cancellation during reorder remains terminally
            # cancelled, while history retains any returned, already-landed work.
            self._probe_progress_status = self._probe_terminal_status()
            self._probe_progress_current_stream = ""

            # Reuse the shared history + notification finalization path.
            self._save_probe_history(start_time, probed_count, reordered_channels=reordered_channels)
            await self._finalize_probe_notification()

            return {
                "status": self._probe_progress_status,
                "probed": probed_count,
                "total": len(stream_ids),
                "success": self._probe_progress_success_count,
                "failed": self._probe_progress_failed_count,
                **self._probe_deferred_fields(),
            }
        except Exception as e:
            logger.error("[STREAM-PROBE] Bulk probe failed: %s", redact_exception(e))
            self._probe_progress_status = self._probe_terminal_status(failed=True)
            self._probe_progress_current_stream = ""
            stored = _stored_probe_failure(e)
            self._probe_run_error = stored
            self._save_probe_history(start_time, probed_count, error=stored)
            await self._finalize_probe_notification()
            return {"status": self._probe_progress_status, "error": stored, "probed": probed_count}
        finally:
            self._probing_in_progress = False
            self._probe_run_task = None

    def get_probe_progress(self) -> dict:
        """Get current probe all streams progress."""
        # Get ramp-up / hold summary
        rate_limit_info = self._get_ramp_summary()

        progress = {
            "in_progress": self._probing_in_progress,
            "total": self._probe_progress_total,
            "current": self._probe_progress_current,
            "status": self._probe_progress_status,
            "deferred_reason": self._probe_deferred_fields().get("deferred_reason"),
            "current_stream": self._probe_progress_current_stream,
            "success_count": self._probe_progress_success_count,
            "failed_count": self._probe_progress_failed_count,
            "skipped_count": self._probe_progress_skipped_count,
            "black_screen_count": self._probe_progress_black_screen_count,
            "low_fps_count": self._probe_progress_low_fps_count,
            "low_bitrate_count": self._probe_progress_low_bitrate_count,
            "percentage": round((self._probe_progress_current / self._probe_progress_total * 100) if self._probe_progress_total > 0 else 0, 1),
            "rate_limited": rate_limit_info["is_rate_limited"],
            "rate_limited_hosts": rate_limit_info["hosts"],
            "max_backoff_remaining": rate_limit_info["max_backoff_remaining"]
        }
        # Log when probing is in progress for debugging
        if self._probing_in_progress:
            logger.debug("[STREAM-PROBE] in_progress=True, status=%s, %s/%s", self._probe_progress_status, self._probe_progress_current, self._probe_progress_total)
        return progress

    def _get_ramp_summary(self) -> dict:
        """Get a summary of current ramp-up / hold status for all accounts."""
        current_time = time.time()
        held_accounts = []
        max_hold = 0.0
        for account_id, state in self._account_ramp_state.items():
            remaining = state["hold_until"] - current_time
            if remaining > 0:
                held_accounts.append({
                    # Operator-facing: the account's name, never its ID (ly1ns).
                    "host": self._m3u_account_names.get(account_id, UNREAD_M3U_ACCOUNT),
                    "backoff_remaining": round(remaining, 1),
                    "consecutive_429s": state["total_failures"],
                })
                max_hold = max(max_hold, remaining)
        return {
            "is_rate_limited": len(held_accounts) > 0,
            "hosts": held_accounts,
            "max_backoff_remaining": round(max_hold, 1) if max_hold > 0 else 0,
        }

    def _note_live_status_stop(self, result: dict) -> None:
        """Stop the current run at the first stream refused by a blocked live status page."""
        if result.get("live_status_blocked") and self._probe_live_status_stop is None:
            self._probe_live_status_stop = result.get("error_message") or PROBE_LIVE_STATUS_STOPPED_PREFIX
            logger.error("[STREAM-PROBE] Stopping the probe run: %s", self._probe_live_status_stop)

    def _skip_unstarted_streams(self, streams: list) -> int:
        """Record streams a stopped run never started as skipped, with the stop reason.

        Returns:
            How many streams were recorded.
        """
        reason = self._probe_live_status_stop or ""
        for stream in streams:
            stream_id = stream["id"]
            self._probe_skipped_streams.append({
                "id": stream_id, "name": display_name(stream, UNNAMED_STREAM),
                "url": stream.get("url", ""), "reason": reason,
            })
        self._probe_progress_skipped_count += len(streams)
        return len(streams)

    def _failure_breakdown(self) -> list:
        """Group the last run's failures by cause, most common first.

        Bead enhancedchannelmanager-3dn59. The operator previously saw only a
        failure COUNT, so "every probe against this provider is being refused by
        our own SSRF guard" was indistinguishable from scattered provider
        errors -- which is what turned a one-line answer into an incident.

        Reasons are the per-stream ``error`` already stored on
        ``_probe_failed_streams``: a fixed operator-safe string chosen in
        ``probe_stream`` (see :data:`OPERATOR_SAFE_EXCEPTION_TYPES`), never
        subprocess text.

        Returns:
            A list of ``{"reason": str, "count": int}`` sorted by descending
            count then reason, so the ordering is deterministic.
        """
        counts: dict = {}
        for info in self._probe_failed_streams:
            reason = (info.get("error") or "").strip() or "Unknown error"
            counts[reason] = counts.get(reason, 0) + 1
        return [
            {"reason": reason, "count": count}
            for reason, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

    def get_probe_results(self) -> dict:
        """Get detailed results of the last probe all streams operation."""
        return {
            "success_streams": self._probe_success_streams,
            "failed_streams": self._probe_failed_streams,
            "skipped_streams": self._probe_skipped_streams,
            "black_screen_streams": self._probe_black_screen_streams,
            "low_fps_streams": self._probe_low_fps_streams,
            "low_bitrate_streams": self._probe_low_bitrate_streams,
            "success_count": len(self._probe_success_streams),
            "failed_count": len(self._probe_failed_streams),
            "skipped_count": len(self._probe_skipped_streams),
            "black_screen_count": len(self._probe_black_screen_streams),
            "low_fps_count": len(self._probe_low_fps_streams),
            "low_bitrate_count": len(self._probe_low_bitrate_streams),
            # Cause breakdown, not just a count (bead
            # enhancedchannelmanager-3dn59).
            "failure_breakdown": self._failure_breakdown(),
        }

    def _probe_terminal_status(self, *, failed: bool = False, status: str = "completed") -> str:
        """Cancellation wins over an aborting failure, then normal completion.

        Diagnostics are orthogonal: a cancelled run may retain an error, and an
        exception with an empty message still fails an uncancelled run. Callers
        decide what aborts: bulk's optional best-effort reorder remains nonfatal.
        History also preserves an already-recorded cancelled/failed status.
        """
        if self._probe_cancelled or status == "cancelled":
            return "cancelled"
        if not failed and status == "completed" and self._probe_progress_skipped_count:
            return "deferred"
        return "failed" if failed else status

    def _probe_deferred_fields(self) -> dict:
        return {"deferred_reason": PROBE_DEFERRED_REASON} if self._probe_progress_status == "deferred" else {}

    def _save_probe_history(self, start_time: datetime, total: int, error: str = None, reordered_channels: list = None):
        """Save a probe run to history (keeps last 5 runs)."""
        end_time = datetime.utcnow()
        duration_seconds = int((end_time - start_time).total_seconds())

        history_entry = {
            "timestamp": start_time.isoformat() + "Z",
            "end_timestamp": end_time.isoformat() + "Z",
            "duration_seconds": duration_seconds,
            "total": total,
            "success_count": self._probe_progress_success_count,
            "failed_count": self._probe_progress_failed_count,
            "skipped_count": self._probe_progress_skipped_count,
            "status": self._probe_terminal_status(failed=bool(error), status=self._probe_progress_status),
            "error": error,
            "deferred_reason": self._probe_deferred_fields().get("deferred_reason"),
            "success_streams": list(self._probe_success_streams),  # Copy the list
            "failed_streams": list(self._probe_failed_streams),    # Copy the list
            # Why the failures happened, not just how many (bead
            # enhancedchannelmanager-3dn59).
            "failure_breakdown": self._failure_breakdown(),
            "skipped_streams": list(self._probe_skipped_streams),  # Copy the list
            "black_screen_count": self._probe_progress_black_screen_count,
            "black_screen_streams": list(self._probe_black_screen_streams),  # Copy the list
            "low_fps_count": self._probe_progress_low_fps_count,
            "low_bitrate_count": self._probe_progress_low_bitrate_count,
            "low_bitrate_streams": list(self._probe_low_bitrate_streams),
            "low_fps_streams": list(self._probe_low_fps_streams),  # Copy the list
            "reordered_channels": reordered_channels or [],  # List of channels that were reordered
            # Include sort configuration used for this run (for UI display)
            "sort_config": {
                "priority": list(self.stream_sort_priority),
                "enabled": dict(self.stream_sort_enabled),
                "deprioritize_failed": self.deprioritize_failed_streams,
                "deprioritize_black_screen": self.deprioritize_black_screen,
                "deprioritize_low_fps": self.deprioritize_low_fps,
                "deprioritize_low_bitrate": self.deprioritize_low_bitrate,
                "deprioritize_unstable": self.deprioritize_unstable,
                "deprioritize_stalled": self.deprioritize_stalled,
                "tie_order": self.stream_sort_tie_order,
                "low_bitrate_threshold": self.low_bitrate_threshold,
                "playback_reconnect_threshold": self.playback_reconnect_threshold,
                "playback_start_failure_threshold": self.playback_start_failure_threshold,
            } if reordered_channels else None,
        }

        # Add to history and keep only last 5
        self._probe_history.insert(0, history_entry)
        self._probe_history = self._probe_history[:5]

        reorder_msg = f", {len(reordered_channels or [])} channels reordered" if reordered_channels else ""
        logger.info("[STREAM-PROBE] Saved probe history entry: %s streams, %s success, %s failed, %s skipped%s", total, self._probe_progress_success_count, self._probe_progress_failed_count, self._probe_progress_skipped_count, reorder_msg)
        logger.info("[STREAM-PROBE] History entry stream lists: success_streams=%s, "
                   "failed_streams=%s, skipped_streams=%s",
                   len(history_entry['success_streams']),
                   len(history_entry['failed_streams']),
                   len(history_entry['skipped_streams']))
        # Top causes only. A guard message can name a host, so a run spread over
        # many hosts could otherwise emit one line per host; the breakdown is
        # complete in the run report either way.
        breakdown = history_entry["failure_breakdown"]
        for entry in breakdown[:10]:
            logger.info(
                "[STREAM-PROBE] Failure cause: %s x%s", entry["reason"], entry["count"]
            )
        if len(breakdown) > 10:
            logger.info(
                "[STREAM-PROBE] ... and %s further failure cause(s); see the probe "
                "run report for the full breakdown", len(breakdown) - 10
            )

        # Persist to disk
        self._persist_probe_history()

    def get_probe_history(self) -> list:
        """Get probe run history (last 5 runs).

        A scrubbed copy: runs persisted before f88y3.14 hold raw exception
        text in ``error`` (the run's and each failed stream's), and the
        history survives restarts (enhancedchannelmanager-f88y3.17, S9-5).
        """
        from models import scrub_stored_error_values

        return scrub_stored_error_values(self._probe_history)

    @staticmethod
    def get_all_stats() -> list:
        """Get all stream stats from database."""
        session = get_session()
        try:
            stats = session.query(StreamStats).all()
            return [s.to_dict() for s in stats]
        finally:
            session.close()

    @staticmethod
    def get_stats_by_stream_ids(stream_ids: list[int]) -> dict[int, dict]:
        """Get stats for multiple streams by their IDs.

        Uses batched queries to avoid massive IN clauses that can cause
        performance issues with large numbers of stream IDs.
        """
        if not stream_ids:
            return {}

        # Batch size of 500 to avoid massive IN clauses
        # SQLite handles this much better than 1900+ parameters
        BATCH_SIZE = 500
        result = {}

        session = get_session()
        try:
            # Process in batches to avoid huge IN clauses
            for i in range(0, len(stream_ids), BATCH_SIZE):
                batch = stream_ids[i:i + BATCH_SIZE]
                stats = session.query(StreamStats).filter(
                    StreamStats.stream_id.in_(batch)
                ).all()
                for s in stats:
                    result[s.stream_id] = s.to_dict()
            return result
        finally:
            session.close()

    @staticmethod
    def get_stats_by_stream_id(stream_id: int) -> Optional[dict]:
        """Get stats for a specific stream."""
        session = get_session()
        try:
            stats = (
                session.query(StreamStats).filter_by(stream_id=stream_id).first()
            )
            return stats.to_dict() if stats else None
        finally:
            session.close()

    @staticmethod
    def get_stats_summary() -> dict:
        """Get summary of probe statistics."""
        from sqlalchemy import func

        session = get_session()
        try:
            total = session.query(func.count(StreamStats.id)).scalar() or 0
            success = (
                session.query(func.count(StreamStats.id))
                .filter(StreamStats.probe_status == "success")
                .scalar()
                or 0
            )
            failed = (
                session.query(func.count(StreamStats.id))
                .filter(StreamStats.probe_status == "failed")
                .scalar()
                or 0
            )
            timeout = (
                session.query(func.count(StreamStats.id))
                .filter(StreamStats.probe_status == "timeout")
                .scalar()
                or 0
            )
            pending = (
                session.query(func.count(StreamStats.id))
                .filter(StreamStats.probe_status == "pending")
                .scalar()
                or 0
            )
            # ECM-side errors (q7yir): not stream failures, counted apart.
            error = (
                session.query(func.count(StreamStats.id))
                .filter(StreamStats.probe_status == PROBE_ECM_ERROR_STATUS)
                .scalar()
                or 0
            )

            return {
                "total": total,
                "success": success,
                "failed": failed,
                "timeout": timeout,
                "pending": pending,
                "error": error,
            }
        finally:
            session.close()

    @staticmethod
    def delete_stats(stream_id: int) -> bool:
        """Delete stats for a specific stream."""
        session = get_session()
        try:
            deleted = (
                session.query(StreamStats)
                .filter_by(stream_id=stream_id)
                .delete()
            )
            session.commit()
            return deleted > 0
        except Exception as e:
            logger.error(
                "[STREAM-PROBE] Failed to delete stats for stream %s: %s",
                stream_id, redact_exception_text(e),
            )
            session.rollback()
            return False
        finally:
            session.close()

    @staticmethod
    def purge_old_stats(days: int = 30):
        """Remove stats for streams not probed in specified days."""
        cutoff = datetime.utcnow() - timedelta(days=days)
        session = get_session()
        try:
            deleted = (
                session.query(StreamStats)
                .filter(StreamStats.last_probed < cutoff)
                .delete()
            )
            session.commit()
            if deleted > 0:
                logger.info("[STREAM-PROBE] Purged %s old stream stats", deleted)
        except Exception as e:
            logger.error("[STREAM-PROBE] Failed to purge old stats: %s", redact_exception_text(e))
            session.rollback()
        finally:
            session.close()


# Global prober instance
_prober: Optional[StreamProber] = None


def get_prober() -> Optional[StreamProber]:
    """Get the global prober instance."""
    logger.debug("[STREAM-PROBE] get_prober() called, returning: %s (instance exists: %s)", _prober is not None, _prober is not None)
    return _prober


def set_prober(prober: StreamProber):
    """Set the global prober instance."""
    global _prober
    _prober = prober
    logger.info("[STREAM-PROBE] Stream prober instance set: %s", prober is not None)


def ensure_prober() -> Optional[StreamProber]:
    """Get the global prober, creating one if it doesn't exist and settings are configured.

    This provides self-healing if the prober was never created at startup
    (e.g., settings not yet configured) or was lost during a failed restart.
    """
    global _prober
    if _prober is not None:
        return _prober

    try:
        from config import get_settings, stream_sort_point_rules_for_evaluator
        from dispatcharr_client import get_client

        settings = get_settings()
        if not settings.is_configured():
            logger.debug("[STREAM-PROBE] Cannot create prober - settings not configured")
            return None

        logger.info("[STREAM-PROBE] Prober not found, creating new instance...")
        prober = StreamProber(
            get_client(),
            probe_timeout=settings.stream_probe_timeout,
            use_resdet_for_resolution=settings.use_resdet_for_resolution,
            user_timezone=settings.user_timezone,
            bitrate_sample_duration=settings.bitrate_sample_duration,
            parallel_probing_enabled=settings.parallel_probing_enabled,
            max_concurrent_probes=settings.max_concurrent_probes,
            probe_capacity_wait_timeout=settings.probe_capacity_wait_timeout,
            profile_distribution_strategy=settings.profile_distribution_strategy,
            skip_recently_probed_hours=settings.skip_recently_probed_hours,
            refresh_m3us_before_probe=settings.refresh_m3us_before_probe,
            auto_reorder_after_probe=settings.auto_reorder_after_probe,
            probe_retry_count=settings.probe_retry_count,
            probe_retry_delay=settings.probe_retry_delay,
            deprioritize_failed_streams=settings.deprioritize_failed_streams,
            deprioritize_black_screen=settings.deprioritize_black_screen,
            deprioritize_low_fps=settings.deprioritize_low_fps,
            deprioritize_low_bitrate=settings.deprioritize_low_bitrate,
            low_bitrate_threshold=settings.low_bitrate_threshold,
            deprioritize_unstable=settings.deprioritize_unstable,
            deprioritize_stalled=settings.deprioritize_stalled,
            playback_reconnect_threshold=settings.playback_reconnect_threshold,
            playback_start_failure_threshold=settings.playback_start_failure_threshold,
            black_screen_detection_enabled=settings.black_screen_detection_enabled,
            black_screen_sample_duration=settings.black_screen_sample_duration,
            low_fps_threshold=settings.low_fps_threshold,
            stream_sort_priority=settings.stream_sort_priority,
            stream_sort_enabled=settings.stream_sort_enabled,
            stream_fetch_page_limit=settings.stream_fetch_page_limit,
            m3u_account_priorities=settings.m3u_account_priorities,
            failed_stream_sort_order=settings.failed_stream_sort_order,
            stream_sort_strategy=settings.stream_sort_strategy,
            stream_sort_point_rules=stream_sort_point_rules_for_evaluator(settings),
            stream_sort_tie_order=settings.stream_sort_tie_order,
        )
        _prober = prober
        logger.info("[STREAM-PROBE] Auto-created prober instance")
        # Not started through start(); re-derive stored verdicts here too.
        prober.reclassify_unstable_best_effort()

        # Wire up notification callbacks if available
        try:
            from services.notification_service import (
                create_notification_internal,
                update_notification_internal,
                delete_notifications_by_source_internal,
            )
            prober.set_notification_callbacks(
                create_callback=create_notification_internal,
                update_callback=update_notification_internal,
                delete_by_source_callback=delete_notifications_by_source_internal,
            )
        except Exception as e:
            logger.warning(
                "[STREAM-PROBE] Could not set notification callbacks: %s", redact_exception_text(e)
            )

        return _prober
    except Exception as e:
        logger.error("[STREAM-PROBE] Failed to auto-create prober: %s", redact_exception_text(e))
        return None

"""
Playback Probe Task.

Plays the lead stream of the most-watched channels for several minutes and
counts in-place reconnects and failed starts. A short probe only shows that a
source starts; this task shows whether it keeps playing cleanly.

A reconnect is an in-place reconnect mid-stream: an ffmpeg ``Will reconnect
at`` line with a non-zero byte offset. A start that ffmpeg could not get going
(nonzero exit without such a reconnect, or only offset-0 reconnect lines)
counts as a failed start. Timestamp discontinuities are recorded for
information only: ffmpeg prints one per track per event and also prints them
during failed starts.

One stream is sampled at a time. A fresh channel status read skips a channel
that is playing and records which channels already hold the stream's M3U
account. The sample is then admitted by the stream prober's shared probe
admission (``StreamProber.probe_stream``, the path every stream probe takes):
it re-reads the stream and the M3U accounts, validates the route, defers
server-group accounts, picks a profile with a free connection (rewriting the
URL with ``require_match``) and holds a local reservation until ffmpeg has
exited. One admission attempt is made; a busy account is skipped and comes
round again on a later run. While a sample runs, the task re-reads the
channel status every ``VIEWER_POLL_SECONDS`` and aborts the sample within one
status poll (about 5 s) when a viewer starts on the same account; it narrows,
not closes, the race in #1032.

A stream without a stats row from an earlier metadata probe is skipped; this
task never creates one.

The run claims the prober's run ownership, so it never runs beside a stream
probe or Black Screen Scan; ``cancel_probe`` and ``stop()`` cancel the
running sample and wait for its ffmpeg to exit. Pause holds the next stream
before admission; a running sample is not interrupted.
"""
import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlsplit

import httpx
from sqlalchemy import or_

from bandwidth_tracker import BandwidthTracker
from database import get_session
from log_utils import redact_exception
from models import StreamStats
from security.ssrf import SSRFError
from security.stream_outbound import (
    RELAY_FORMAT_WHITELIST,
    RELAY_MANIFEST_REFUSED,
    validated_subprocess_input,
)
from stream_prober import (
    FFMPEG_FORMAT_REFUSED_RE,
    PROBE_SCHEME_DOWNGRADE,
    RELAY_PROTOCOL_WHITELIST,
    extract_m3u_account_id,
)
from safe_detail import log_safe_detail, operator_safe_detail
from stream_user_agent import StreamUserAgentResolver
from task_scheduler import TaskScheduler, TaskResult, ScheduleConfig, ScheduleType
from task_registry import register_task

logger = logging.getLogger(__name__)

# How often a running sample re-reads the channel status for a new viewer.
VIEWER_POLL_SECONDS = 5
# Upper bound on one channel status read during or right after a sample
# (the same 10 s bound shared admission uses for its status read).
VIEWER_POLL_TIMEOUT_SECONDS = 10
# Outcomes that may be the provider dropping ECM's connection because a viewer
# took the account's slot; one more status read decides before they count.
_EXIT_OUTCOMES_CHECKED_FOR_VIEWER = frozenset({"failed_start", "failed", "ended_early"})
# Headroom over the sample length for relay startup and ffmpeg buffering. A
# clean exit more than this short of the sample length counts as ended early.
SAMPLE_DEADLINE_GRACE_SECONDS = 30
# Number of complete samples kept per stream; the sum columns cover this window.
WINDOW_SIZE = 3
# Run-wide wall-clock budget; defaults keep 10 channels x 5 minutes inside it.
DEFAULT_RUN_BUDGET_MINUTES = 60
# Shortest sample: WINDOW_SIZE complete samples of this length must reach the
# unstable classifier's minimum exposure (StreamProber.PLAYBACK_MIN_EXPOSURE_SECONDS,
# 600 s) even when each ends up to SAMPLE_DEADLINE_GRACE_SECONDS short;
# shorter samples would leave a stream unclassified forever.
MIN_SAMPLE_MINUTES = 4
MAX_SAMPLE_MINUTES = 30
DEFAULT_SAMPLE_MINUTES = 5

DISCONTINUITY_MARKER = "timestamp discontinuity"
RECONNECT_RE = re.compile(r"Will reconnect at (\d+) in")
REDACTED_URL = "[REDACTED stream URL]"
# Skip reason for a stream whose input is not HTTP(S): ffmpeg's reconnect
# options, which the counts rely on, exist only for HTTP through the relay.
UNSUPPORTED_TRANSPORT = "unsupported_transport"
# Outcome for a stream whose media format ECM does not probe: FFmpeg refused it
# under the format whitelist, or the relay refused a DASH/IMF manifest. ECM's
# input policy, so it is no verdict on the stream: not a start failure.
UNSUPPORTED_FORMAT = "unsupported_format"
# Outcomes counted toward playback_start_failures: ffmpeg could not start, or
# started and then died (nonzero exit after a reconnect, or a clean exit well
# short of the sample length).
STARTED_AND_DIED_OUTCOMES = frozenset({"failed_start", "failed", "ended_early"})


def _is_http_url(url: Optional[str]) -> bool:
    return isinstance(url, str) and urlsplit(url).scheme.lower() in ("http", "https")


def parse_ffmpeg_stderr(text: str) -> tuple[int, int, int]:
    """Return (discontinuities, reconnects, start_retries) from ffmpeg stderr lines.

    ``reconnects`` counts ``Will reconnect at`` lines with a non-zero byte
    offset, one per in-place reconnect. Offset 0 means ffmpeg retried a start
    that delivered nothing; those lines count as ``start_retries``.
    """
    discontinuities = 0
    reconnects = 0
    start_retries = 0
    for line in text.splitlines():
        if DISCONTINUITY_MARKER in line:
            discontinuities += 1
        match = RECONNECT_RE.search(line)
        if match:
            if int(match.group(1)):
                reconnects += 1
            else:
                start_retries += 1
    return discontinuities, reconnects, start_retries


def _last_stderr_line(text: str, *urls: str) -> Optional[str]:
    """Last non-empty stderr line with stream URLs redacted, or None."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    line = lines[-1]
    for url in urls:
        if url:
            line = line.replace(url, REDACTED_URL)
    return "".join(char if char.isprintable() else " " for char in line).strip()[:300]


def _deadline_detail(sample_seconds: int) -> str:
    return f"ffmpeg did not exit within {sample_seconds + SAMPLE_DEADLINE_GRACE_SECONDS}s"


def _clamp(value: Optional[int], default: int, low: int, high: int) -> int:
    if value is None:
        return default
    return max(low, min(high, int(value)))


@dataclass
class PlaybackSample:
    """Outcome of one sample.

    ``outcome`` is one of:

    - ``complete``: ffmpeg exited 0 after playing about ``-t`` seconds.
    - ``failed_start``: ffmpeg exited nonzero without an in-place reconnect,
      or its only reconnect lines had offset 0, also when it was still
      retrying at the deadline (``timed_out``).
    - ``failed``: ffmpeg exited nonzero after an in-place reconnect.
    - ``ended_early``: ffmpeg exited 0 well before ``-t``.
    - ``viewer``: a channel on the same account started (seen at a poll, or
      at the final status read after ffmpeg exited ``failed_start``,
      ``failed`` or ``ended_early``: the provider may have dropped ECM's
      connection for that viewer, which is not the stream failing).
    - ``status_unavailable``: the channel status could not be re-read
      (including at that final read).
    - ``cancelled`` (a stop noticed at a poll), or ``deadline`` when ffmpeg
      did not exit within the wall-clock budget.
    - ``unsupported_format``: the media format is not one ECM probes (FFmpeg
      refused it under the format whitelist, or the relay refused a DASH or
      IMF manifest). No verdict: it only stamps ``last_playback_probed``.

    Only complete samples enter the window. ``failed_start``, ``failed`` and
    ``ended_early`` increment the stream's start-failure count. Every outcome
    here except ``unsupported_transport`` stamps ``last_playback_probed``; a
    ``deadline`` only stamps it (a hung ffmpeg is no evidence of clean play).
    A sample cancelled by the probe Cancel action returns no outcome and
    records nothing.
    """

    outcome: str
    seconds: int
    discontinuities: int
    reconnects: int
    drop_reason: Optional[str] = None
    stderr_line: Optional[str] = None
    timed_out: bool = False


@dataclass
class _AccountMap:
    """Run-local account attribution read once per run (never the prober's maps)."""

    profile_accounts: dict[int, int] = field(default_factory=dict)
    account_ids: set[int] = field(default_factory=set)


@dataclass
class _WorkItem:
    channel_uuid: str
    channel_name: str
    stream: dict


@register_task
class PlaybackProbeTask(TaskScheduler):
    """Sample playback stability of the top watched channels' streams."""

    task_id = "playback_probe"
    task_name = "Playback Probe"
    task_description = "Play top channels' streams for several minutes and count reconnects and failed starts"

    def __init__(self, schedule_config: Optional[ScheduleConfig] = None):
        if schedule_config is None:
            schedule_config = ScheduleConfig(
                schedule_type=ScheduleType.MANUAL,
                schedule_time="04:00",
            )
        super().__init__(schedule_config)

        self._prober = None
        self._top_channels: Optional[int] = None
        self._sample_minutes: Optional[int] = None
        self._playback_retest_days: Optional[int] = None
        self._run_budget_minutes: Optional[int] = None

    def get_config(self) -> dict:
        return {
            "top_channels": self._top_channels,
            "sample_minutes": self._sample_minutes,
            "playback_retest_days": self._playback_retest_days,
            "run_budget_minutes": self._run_budget_minutes,
        }

    def update_config(self, config: dict) -> None:
        if "top_channels" in config:
            self._top_channels = config["top_channels"]
        if "sample_minutes" in config:
            self._sample_minutes = config["sample_minutes"]
        if "playback_retest_days" in config:
            self._playback_retest_days = config["playback_retest_days"]
        if "run_budget_minutes" in config:
            self._run_budget_minutes = config["run_budget_minutes"]
        logger.info("[%s] Config updated: top_channels=%s, sample_minutes=%s, playback_retest_days=%s, "
                    "run_budget_minutes=%s", self.task_id, self._top_channels, self._sample_minutes,
                    self._playback_retest_days, self._run_budget_minutes)

    def _effective_sample_minutes(self) -> int:
        """Configured sample length, clamped to the supported range.

        Schedules saved before the 4-minute minimum existed may still hold
        1-3 minutes; those are raised at runtime (and logged) rather than
        refused, so the schedule keeps running and can classify streams.
        """
        minutes = _clamp(self._sample_minutes, DEFAULT_SAMPLE_MINUTES, 1, MAX_SAMPLE_MINUTES)
        if minutes < MIN_SAMPLE_MINUTES:
            logger.warning(
                "[%s] Sample Length %s min raised to the %s-minute minimum: three shorter samples "
                "cannot reach the 10 minutes needed to classify a stream",
                self.task_id, minutes, MIN_SAMPLE_MINUTES,
            )
            minutes = MIN_SAMPLE_MINUTES
        return minutes

    @staticmethod
    def _now() -> float:
        """Monotonic clock for the run budget (patched in tests)."""
        return time.monotonic()

    def set_prober(self, prober):
        """Set the StreamProber instance that owns run ownership and shared admission."""
        self._prober = prober
        logger.info("[%s] Prober set", self.task_id)

    async def validate_config(self) -> tuple[bool, str]:
        if self._prober is None:
            return False, "StreamProber not initialized"
        return True, ""

    def _stop_requested(self, prober, owner) -> bool:
        return self._cancel_requested or prober.probe_run_cancelled(owner)

    async def _wait_while_paused(self, prober, owner) -> None:
        while prober._probe_paused and not self._stop_requested(prober, owner):
            await asyncio.sleep(1)

    async def execute(self) -> TaskResult:
        """Execute the playback probe.

        The prober is captured once, so a settings restart that installs a new
        one with ``set_prober`` cannot move the claim or the cancel flag mid-run.
        """
        started_at = datetime.utcnow()
        prober = self._prober

        if prober is None:
            return TaskResult(
                success=False,
                message="StreamProber not initialized",
                error="NOT_INITIALIZED",
                started_at=started_at,
                completed_at=datetime.utcnow(),
            )

        owner = prober.claim_probe_run(self.task_name)
        if owner is None:
            return TaskResult(
                success=False,
                message="A probe is already in progress",
                error="ALREADY_RUNNING",
                started_at=started_at,
                completed_at=datetime.utcnow(),
            )

        try:
            return await self._run(prober, owner, started_at)
        finally:
            prober.release_probe_run(owner)

    async def _run(self, prober, owner, started_at: datetime) -> TaskResult:
        top_channels = _clamp(self._top_channels, 10, 1, 100)
        sample_seconds = self._effective_sample_minutes() * 60
        retest_days = _clamp(self._playback_retest_days, 7, 1, 90)
        budget_seconds = _clamp(self._run_budget_minutes, DEFAULT_RUN_BUDGET_MINUTES, 1, 720) * 60
        run_started = self._now()

        self._set_progress(status="starting", current_item="Finding top watched channels...")
        work_items = await self._build_work_items(prober, top_channels, retest_days)
        account_map = await self._profile_account_map(prober)
        if account_map is None:
            # Without the accounts no viewer on a stream's account can be
            # recognised while it plays, so nothing is sampled. Capacity
            # itself is decided per stream by the prober's shared admission.
            return TaskResult(
                success=False,
                message="M3U accounts unavailable; no stream was sampled",
                error="M3U_ACCOUNTS_UNAVAILABLE",
                started_at=started_at,
                completed_at=datetime.utcnow(),
                total_items=len(work_items),
            )

        total = len(work_items)
        logger.info("[%s] Sampling %d streams for %ss each", self.task_id, total, sample_seconds)
        self._set_progress(status="sampling", total=total, current=0,
                           current_item=f"Sampling {total} streams...")

        sampled = []
        incomplete = []
        skipped = []
        errors = []
        not_reached = []
        unsupported = 0

        for index, item in enumerate(work_items):
            await self._wait_while_paused(prober, owner)
            if self._stop_requested(prober, owner):
                break
            if self._now() - run_started + sample_seconds > budget_seconds:
                # The budget guards provider connections: never start a sample
                # that would run past it. Work items are ordered least recently
                # sampled first, so these streams lead the next run.
                not_reached = [
                    {"id": left.stream["id"], "name": left.stream.get("name") or f"Stream {left.stream['id']}"}
                    for left in work_items[index:]
                ]
                logger.info("[%s] Run budget of %ss reached; %d streams roll to the next run",
                            self.task_id, budget_seconds, len(not_reached))
                break
            stream = item.stream
            stream_id = stream["id"]
            name = stream.get("name") or f"Stream {stream_id}"
            self._set_progress(current=index, current_item=f"{item.channel_name}: {name}",
                               success_count=len(sampled), failed_count=len(errors),
                               skipped_count=len(skipped) + len(incomplete))

            if not _is_http_url(stream.get("url")):
                # Reconnect counting relies on ffmpeg's HTTP reconnect options
                # through the ECM relay; direct udp/rtp/rtmp inputs would
                # refuse them and read as failed starts. Not a measurement.
                logger.info("[%s] Skipping stream %s (%s): %s", self.task_id, stream_id, name,
                            UNSUPPORTED_TRANSPORT)
                skipped.append({"id": stream_id, "name": name, "reason": UNSUPPORTED_TRANSPORT})
                unsupported += 1
                continue

            admitted: dict = {}  # set once shared admission hands over the stream
            try:
                skip_reason, account_id, baseline = await self._check_channel(prober, item, account_map)
                if not skip_reason and not self._has_stats(stream_id):
                    skip_reason = "no probe stats yet"
                if skip_reason:
                    logger.info("[%s] Skipping stream %s (%s): %s", self.task_id, stream_id, name, skip_reason)
                    skipped.append({"id": stream_id, "name": name, "reason": skip_reason})
                    continue

                async def sample_admitted(admitted_id: int, media_url: str, _fresh: dict, *,
                                          stream=stream, account_id=account_id, baseline=baseline) -> dict:
                    # Runs under the prober's reservation on the admitted,
                    # freshly validated and (for a non-default profile)
                    # require_match-rewritten URL.
                    admitted["stream_id"] = admitted_id
                    user_agent = await StreamUserAgentResolver(prober.client).resolve(stream, stream_id=admitted_id)
                    sample = await self._sample_stream(
                        prober, media_url, owner=owner, user_agent=user_agent,
                        sample_seconds=sample_seconds, account_id=account_id, baseline=baseline,
                        account_map=account_map,
                    )
                    return {"stream_id": admitted_id, "probe_status": "sampled", "sample": sample}

                # One immediate admission attempt: a busy account rolls the
                # stream to a later run instead of holding the run open.
                result = await prober.probe_stream_in_run(
                    stream_id, stream.get("url"), name, stream=stream,
                    _media_operation=sample_admitted, _capacity_wait_timeout=0,
                    _cancel_check=lambda: self._stop_requested(prober, owner),
                )
                status = result.get("probe_status")
                if status == "cancelled" or (status == "skipped" and self._stop_requested(prober, owner)):
                    incomplete.append({"id": stream_id, "name": name, "reason": "cancelled"})
                    continue
                if status == "skipped":
                    reason = result.get("error_message") or "Probe skipped"
                    logger.info("[%s] Skipping stream %s (%s): %s", self.task_id, stream_id, name, reason)
                    skipped.append({"id": stream_id, "name": name, "reason": reason})
                    continue
                sample = result["sample"]
                if sample.outcome == UNSUPPORTED_TRANSPORT:
                    # The admitted (rewritten) route is not HTTP; nothing ran.
                    skipped.append({"id": stream_id, "name": name, "reason": UNSUPPORTED_TRANSPORT})
                    unsupported += 1
                    continue
                if sample.outcome == UNSUPPORTED_FORMAT:
                    # ffmpeg reached the provider, so the attempt starts the
                    # retest clock; a format ECM does not probe is no verdict.
                    self._record_attempt(stream_id)
                    skipped.append({"id": stream_id, "name": name, "reason": UNSUPPORTED_FORMAT})
                    continue
                if sample.outcome == "complete":
                    self._record_sample(stream_id, sample, prober)
                elif sample.outcome in STARTED_AND_DIED_OUTCOMES:
                    # A post-start death counts like a failed start, so a
                    # stream that keeps dying is classified unstable.
                    self._record_start_failure(stream_id, prober)
                else:
                    # deadline, viewer, status_unavailable, cancelled at a poll:
                    # ffmpeg ran, so the attempt starts the retest clock and
                    # moves the stream behind streams not tried yet; no
                    # verdict input. (A probe Cancel action returns status
                    # "cancelled" above and records nothing.)
                    self._record_attempt(stream_id)
            except Exception as e:
                # The log may name a refused host and address; the report may not (bead sfmql).
                detail = operator_safe_detail(e) or "Playback sample failed"
                logger.warning("[%s] Playback sample failed for stream %s: %s", self.task_id, stream_id,
                               log_safe_detail(e) or detail)
                errors.append({"id": stream_id, "name": name, "error": detail})
                if admitted:
                    # Admitted (a provider connection was attempted) but the
                    # sample raised, e.g. the relay could not open the stream.
                    try:
                        self._record_attempt(stream_id)
                    except Exception as stamp_error:  # noqa: BLE001 - report the original failure
                        logger.warning("[%s] Could not record the attempt for stream %s (%s)",
                                       self.task_id, stream_id, type(stamp_error).__name__)
                continue

            if sample.outcome == "complete":
                sampled.append({
                    "id": stream_id,
                    "name": name,
                    "channel": item.channel_name,
                    "seconds": sample.seconds,
                    "discontinuities": sample.discontinuities,
                    "reconnects": sample.reconnects,
                    "drop_reason": sample.drop_reason,
                })
            elif sample.outcome == "deadline":
                errors.append({"id": stream_id, "name": name, "error": _deadline_detail(sample_seconds)})
            elif sample.outcome in ("failed_start", "failed", "ended_early"):
                detail = sample.stderr_line or "no ffmpeg output"
                if sample.timed_out:
                    detail = f"{_deadline_detail(sample_seconds)}; {detail}"
                errors.append({"id": stream_id, "name": name, "error": f"{sample.outcome}: {detail}"})
            else:
                incomplete.append({"id": stream_id, "name": name, "reason": sample.outcome})

        cancelled = self._stop_requested(prober, owner)
        self._set_progress(
            status="cancelled" if cancelled else "completed",
            current=len(sampled) + len(incomplete) + len(skipped) + len(errors),
            total=total,
            success_count=len(sampled),
            failed_count=len(errors),
            skipped_count=len(skipped) + len(incomplete),
        )

        details = {
            "sampled_streams": sampled[:50],
            "incomplete_streams": incomplete[:50],
            "skipped_streams": skipped[:50],
            "error_streams": errors[:50],
            "not_reached_streams": not_reached[:50],
            "unsupported_transport_count": unsupported,
            "sample_seconds": sample_seconds,
            "run_budget_seconds": budget_seconds,
        }
        result = dict(
            started_at=started_at,
            completed_at=datetime.utcnow(),
            total_items=total,
            success_count=len(sampled),
            failed_count=len(errors),
            skipped_count=len(skipped) + len(incomplete) + len(not_reached),
            details=details,
        )
        if cancelled:
            return TaskResult(success=False, message="Playback probe cancelled", error="CANCELLED", **result)
        budget_note = f", {len(not_reached)} not reached within the run budget" if not_reached else ""
        return TaskResult(
            success=True,
            message=(f"Sampled {len(sampled)} of {total} streams: {len(incomplete)} incomplete, "
                     f"{len(skipped)} skipped, {len(errors)} errors{budget_note}"),
            **result,
        )

    async def _all_channels(self, prober) -> list[dict]:
        channels: list[dict] = []
        page = 1
        while True:
            response = await prober.client.get_channels(page=page, page_size=500)
            channels.extend(response.get("results", []))
            if not response.get("next"):
                return channels
            page += 1
            if page > 50:
                raise RuntimeError("Channel pagination exceeded the 50-page safety limit")

    async def _build_work_items(self, prober, top_channels: int, retest_days: int) -> list[_WorkItem]:
        """Lead stream of each top channel, plus streams due for a retest.

        A non-lead stream is retested when it already has a playback sample
        or a failed start, and its last playback attempt is older than
        ``retest_days`` (or unrecorded), so a source that lost the lead
        position, including one demoted for failed starts before it ever
        completed a sample, still gets a fresh measurement.
        """
        top = BandwidthTracker.get_top_watched_channels(limit=top_channels, sort_by="time")
        if not top:
            return []
        channels_by_uuid = {
            str(ch["uuid"]): ch for ch in await self._all_channels(prober) if ch.get("uuid")
        }
        selected = [channels_by_uuid[str(t["channel_id"])] for t in top
                    if str(t.get("channel_id")) in channels_by_uuid]

        candidate_ids = {sid for ch in selected for sid in (ch.get("streams") or [])[1:]}
        cutoff = datetime.utcnow() - timedelta(days=retest_days)
        session = get_session()
        try:
            due_ids = {
                row.stream_id for row in session.query(StreamStats).filter(
                    StreamStats.stream_id.in_(candidate_ids),
                    or_(StreamStats.playback_samples.isnot(None), StreamStats.playback_start_failures > 0),
                    or_(StreamStats.last_playback_probed.is_(None), StreamStats.last_playback_probed < cutoff),
                ).all()
            } if candidate_ids else set()
        finally:
            session.close()

        items: list[_WorkItem] = []
        seen: set[int] = set()
        for channel in selected:
            stream_ids = channel.get("streams") or []
            wanted = [sid for i, sid in enumerate(stream_ids)
                      if (i == 0 or sid in due_ids) and sid not in seen]
            if not wanted:
                continue
            try:
                streams = {s["id"]: s for s in await prober.client.get_channel_streams(channel["id"])}
            except Exception as e:
                logger.warning("[%s] Failed to fetch streams for channel %s: %s",
                               self.task_id, channel.get("id"), redact_exception(e))
                continue
            for sid in wanted:
                stream = streams.get(sid)
                if stream and stream.get("url"):
                    seen.add(sid)
                    items.append(_WorkItem(
                        channel_uuid=str(channel["uuid"]),
                        channel_name=channel.get("name") or f"Channel {channel['id']}",
                        stream=stream,
                    ))
        return self._least_recently_sampled_first(items)

    @staticmethod
    def _least_recently_sampled_first(items: list[_WorkItem]) -> list[_WorkItem]:
        """Never-sampled streams first, then oldest sample first; ties keep rank order.

        A run that stops at its budget leaves the streams it did not reach
        with the oldest timestamps, so the next run starts with them.
        """
        if not items:
            return items
        session = get_session()
        try:
            last = dict(session.query(StreamStats.stream_id, StreamStats.last_playback_probed).filter(
                StreamStats.stream_id.in_([item.stream["id"] for item in items]),
            ).all())
        finally:
            session.close()
        return sorted(items, key=lambda item: (
            last.get(item.stream["id"]) is not None, last.get(item.stream["id"]) or datetime.min,
        ))

    async def _profile_account_map(self, prober) -> Optional[_AccountMap]:
        """Profile id -> account id from one M3U accounts read, or None.

        A run-local map used only to attribute live channels to accounts
        while sampling; the prober's own profile maps are left alone.
        """
        try:
            accounts = await prober.client.get_m3u_accounts()
        except Exception as e:  # noqa: BLE001 - an unreadable control plane samples nothing
            logger.warning("[%s] Failed to read M3U accounts (%s)", self.task_id, type(e).__name__)
            return None
        if not isinstance(accounts, list) or not accounts:
            return None
        account_map = _AccountMap()
        for account in accounts:
            if not isinstance(account, dict) or type(account.get("id")) is not int:
                return None
            account_map.account_ids.add(account["id"])
            for profile in account.get("profiles") or []:
                if not isinstance(profile, dict) or type(profile.get("id")) is not int:
                    return None
                account_map.profile_accounts[profile["id"]] = account["id"]
        return account_map

    @staticmethod
    def _account_channel_ids(channels, account_id: int, account_map: _AccountMap) -> set[str]:
        """Ids of the playing channels whose connection belongs to ``account_id``.

        Raises ``LookupError`` for a channel whose profile cannot be attributed
        to an account: an unattributable connection may be on this account.
        """
        if not isinstance(channels, list):
            raise LookupError("channel status has no channel list")
        ids = set()
        for channel in channels:
            if not isinstance(channel, dict):
                raise ValueError("malformed channel status entry")
            profile_id = channel.get("m3u_profile_id")
            if type(profile_id) is not int or profile_id not in account_map.profile_accounts:
                raise LookupError("channel profile not attributable")
            if account_map.profile_accounts[profile_id] == account_id:
                ids.add(str(channel.get("channel_id")))
        return ids

    async def _check_channel(self, prober, item: _WorkItem,
                             account_map: _AccountMap) -> tuple[Optional[str], Optional[int], set[str]]:
        """Return (skip_reason, account_id, account channel ids) for one item.

        One fresh status read decides whether the channel is playing and
        which channels already hold the stream's account; that set is the
        baseline the viewer poll compares against. Free capacity is decided
        afterwards by the prober's shared admission, not here.
        """
        try:
            status = await prober.client.get_channel_stats()
        except Exception as e:  # noqa: BLE001 - an unreadable status samples nothing
            logger.warning("[%s] Failed to read channel status (%s)", self.task_id, type(e).__name__)
            return "channel status unavailable", None, set()
        channels = status.get("channels", []) if isinstance(status, dict) else None
        if isinstance(channels, list) and item.channel_uuid in {
            str(ch.get("channel_id")) for ch in channels if isinstance(ch, dict)
        }:
            return "channel is playing", None, set()

        account_id = extract_m3u_account_id(item.stream.get("m3u_account"))
        if not account_id or account_id not in account_map.account_ids:
            return "M3U account unknown", None, set()
        try:
            baseline = self._account_channel_ids(channels, account_id, account_map)
        except LookupError:
            return "channel status unavailable", None, set()
        return None, account_id, baseline

    async def _poll_viewer(self, prober, account_id: int, baseline: set[str],
                           account_map: _AccountMap, *, timeout: Optional[float] = None) -> Optional[str]:
        """Return ``viewer`` or ``status_unavailable`` to abort the sample, else None.

        Compares channel ids rather than counts, so a viewer that replaces
        another between two polls is still seen. A connection that cannot be
        attributed to an account aborts the sample as ``status_unavailable``.
        The read is bounded by ``timeout`` (default ``VIEWER_POLL_TIMEOUT_SECONDS``);
        a read that does not answer in time is ``status_unavailable``.
        """
        try:
            status = await asyncio.wait_for(
                prober.client.get_channel_stats(),
                timeout=VIEWER_POLL_TIMEOUT_SECONDS if timeout is None else timeout,
            )
            channels = status.get("channels", [])
            current = self._account_channel_ids(channels, account_id, account_map)
        except Exception as e:  # noqa: BLE001 - unknown status ends the sample
            logger.warning("[%s] Channel status unusable during a sample (%s)", self.task_id, type(e).__name__)
            return "status_unavailable"
        if current - baseline:
            return "viewer"
        return None

    async def _sample_stream(self, prober, url: str, *, owner, user_agent: str,
                             sample_seconds: int, account_id: int, baseline: set[str],
                             account_map: Optional[_AccountMap] = None) -> PlaybackSample:
        """Play ``url`` for ``sample_seconds`` through the SSRF relay.

        The relay does not reconnect upstream; ffmpeg's ``-reconnect`` asks
        the relay again, so each reconnect line is one upstream drop, and
        ``-reconnect_at_eof`` makes a clean upstream close a reconnect too.
        The relay's recorded failure names the cause of the last drop.

        Only HTTP(S) is sampled: the reconnect options are ffmpeg HTTP
        options, and a direct (non-relay) input returns
        ``unsupported_transport`` without spawning ffmpeg.
        """
        if not _is_http_url(url):
            return PlaybackSample(outcome=UNSUPPORTED_TRANSPORT, seconds=0, discontinuities=0, reconnects=0)
        deadline = sample_seconds + SAMPLE_DEADLINE_GRACE_SECONDS
        async with validated_subprocess_input(
            url, headers={"User-Agent": user_agent}, scheme_downgrade=PROBE_SCHEME_DOWNGRADE,
            timeout=prober._subprocess_http_timeout(deadline),
            startup_timeout=30.0,
        ) as subprocess_input:
            if not subprocess_input.is_http_relay:
                return PlaybackSample(outcome=UNSUPPORTED_TRANSPORT, seconds=0, discontinuities=0, reconnects=0)
            cmd = [
                "ffmpeg",
                "-nostats",
                "-loglevel", "warning",
                "-protocol_whitelist", RELAY_PROTOCOL_WHITELIST,
                "-format_whitelist", RELAY_FORMAT_WHITELIST,
                "-timeout", "15000000",
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_on_network_error", "1",
                "-reconnect_at_eof", "1",
                "-reconnect_delay_max", "2",
                "-i", subprocess_input.argument,
                "-t", str(sample_seconds),
                "-map", "0", "-c", "copy", "-f", "null", "-",
            ]
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            started = time.monotonic()
            communicate = asyncio.ensure_future(process.communicate())
            outcome = None
            try:
                while not communicate.done():
                    remaining = deadline - (time.monotonic() - started)
                    if remaining <= 0:
                        outcome = "deadline"
                        break
                    await asyncio.wait({communicate}, timeout=min(VIEWER_POLL_SECONDS, remaining))
                    if communicate.done():
                        break
                    if self._stop_requested(prober, owner):
                        outcome = "cancelled"
                        break
                    outcome = await self._poll_viewer(prober, account_id, baseline, account_map or _AccountMap())
                    if outcome:
                        break
                elapsed = time.monotonic() - started
            finally:
                # Also on an exception or cancellation: no ffmpeg outlives its sample.
                if not communicate.done():
                    process.kill()
                _, stderr = await asyncio.shield(communicate)

            drop_reason = None
            format_refused = False
            try:
                await subprocess_input.raise_for_relay_failure()
            except httpx.HTTPError as exc:
                drop_reason = type(exc).__name__
            except SSRFError as exc:
                if str(exc) != RELAY_MANIFEST_REFUSED:  # stored-exception-text: compared, never stored
                    raise
                format_refused = True

        stderr_text = stderr.decode(errors="replace")
        discontinuities, reconnects, start_retries = parse_ffmpeg_stderr(stderr_text)
        timed_out = outcome == "deadline"
        if outcome is None and (format_refused or FFMPEG_FORMAT_REFUSED_RE.search(stderr_text)):
            outcome = UNSUPPORTED_FORMAT
        elif timed_out and start_retries and not reconnects:
            # ffmpeg was still retrying a start that never delivered data.
            outcome = "failed_start"
        elif outcome is None:
            if not reconnects and (process.returncode != 0 or start_retries):
                outcome = "failed_start"
            elif process.returncode != 0:
                outcome = "failed"
            elif elapsed < sample_seconds - SAMPLE_DEADLINE_GRACE_SECONDS:
                outcome = "ended_early"
            else:
                outcome = "complete"
        if outcome in _EXIT_OUTCOMES_CHECKED_FOR_VIEWER and not timed_out:
            # ffmpeg exited between polls. A viewer that started on the same
            # account can make the provider drop ECM's connection; that is
            # not the stream failing. One last status read, bounded by the
            # poll timeout and by what is left of the sample's deadline.
            budget = min(VIEWER_POLL_TIMEOUT_SECONDS, max(0.0, deadline - (time.monotonic() - started)))
            abort = await self._poll_viewer(prober, account_id, baseline, account_map or _AccountMap(),
                                            timeout=budget)
            if abort:
                outcome = abort
        return PlaybackSample(
            outcome=outcome,
            seconds=min(int(elapsed), sample_seconds),
            discontinuities=discontinuities,
            reconnects=reconnects,
            drop_reason=drop_reason,
            stderr_line=_last_stderr_line(stderr_text, url, subprocess_input.argument),
            timed_out=timed_out,
        )

    @staticmethod
    def _has_stats(stream_id: int) -> bool:
        """Whether the stream has a stats row; this task never creates one."""
        session = get_session()
        try:
            return session.query(StreamStats.id).filter_by(stream_id=stream_id).first() is not None
        finally:
            session.close()

    @staticmethod
    def _record_attempt(stream_id: int) -> None:
        """Stamp an attempt that reached the provider without a verdict input.

        Used for deadline, viewer, status_unavailable and cancelled outcomes
        and for an admitted sample that raised. ``cancelled`` here is a stop
        noticed at a status poll while ffmpeg ran (task cancel, probe reset);
        the probe Cancel action (``cancel_probe``) cancels the sample's task
        at once, returns no outcome and records nothing, like a cancel
        before media: the retest clock runs and the
        stream moves behind streams not tried yet, so it cannot hold the
        front of the queue; window, counters and is_unstable are unchanged.
        """
        session = get_session()
        try:
            stats = session.query(StreamStats).filter_by(stream_id=stream_id).one()
            stats.last_playback_probed = datetime.utcnow()
            session.commit()
        finally:
            session.close()

    def _record_start_failure(self, stream_id: int, prober) -> None:
        """Count a failed start (or a post-start death) without touching the window.

        The attempt time goes into ``last_playback_probed`` so the stream's
        retest clock runs: a stream demoted for failed starts is retested
        after ``playback_retest_days`` instead of never.
        """
        session = get_session()
        try:
            stats = session.query(StreamStats).filter_by(stream_id=stream_id).one()
            stats.playback_start_failures = (stats.playback_start_failures or 0) + 1
            stats.last_playback_probed = datetime.utcnow()
            stats.is_unstable = prober.classify_unstable(
                stats.playback_seconds, stats.playback_reconnects, stats.playback_start_failures
            )
            session.commit()
        finally:
            session.close()

    def _record_sample(self, stream_id: int, sample: PlaybackSample, prober) -> None:
        """Append a complete sample to the stream's window, refresh the sums
        and clear the start-failure count."""
        now = datetime.utcnow()
        session = get_session()
        try:
            stats = session.query(StreamStats).filter_by(stream_id=stream_id).one()
            window = json.loads(stats.playback_samples) if stats.playback_samples else []
            window.append({
                "at": now.isoformat() + "Z",
                "seconds": sample.seconds,
                "discontinuities": sample.discontinuities,
                "reconnects": sample.reconnects,
            })
            window = window[-WINDOW_SIZE:]
            stats.playback_samples = json.dumps(window)
            stats.playback_seconds = sum(s["seconds"] for s in window)
            stats.playback_discontinuities = sum(s["discontinuities"] for s in window)
            stats.playback_reconnects = sum(s["reconnects"] for s in window)
            stats.playback_start_failures = 0
            stats.last_playback_probed = now
            stats.is_unstable = prober.classify_unstable(
                stats.playback_seconds, stats.playback_reconnects, stats.playback_start_failures
            )
            session.commit()
        finally:
            session.close()

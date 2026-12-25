"""
M3U Digest Task.

Scheduled task to send digest emails with M3U playlist changes.
"""
import asyncio
import functools
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, List, Dict

from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

import safe_regex
from database import get_session
from dispatcharr_client import get_client
from discord_markdown import discord_body_for_log, no_mentions
from log_utils import redact_exception, redact_exception_text, stored_exception_text
from models import M3UChangeLog, M3UDigestSettings
from task_scheduler import TaskScheduler, TaskResult, ScheduleConfig, ScheduleType
from task_registry import register_task
from m3u_digest_template import M3UDigestTemplate

logger = logging.getLogger(__name__)

# How the digest is routed to Discord alert methods (GH #1026, #1027 review
# finding 8). It is a scheduled report about M3U changes, so it is filed under
# the M3U refreshes category at Info severity, and each Discord destination's
# own toggles decide whether it receives it.
DIGEST_ALERT_CATEGORY = "m3u_refresh"
DIGEST_ALERT_SEVERITY = "info"

# Hard cap on how many change rows a single digest run will load into memory.
# The email/Discord templates only render the 20 most-recent items per
# account-and-type, so loading more than this never affects the rendered output —
# it only risks OOM. An unbounded .all() over the change log (each row can carry
# its own stream-name JSON blob) drove RSS to ~18.5 GiB and corrupted the SQLite
# DB on a large deployment (GH #473). 5000 is far above any sane digest size.
MAX_DIGEST_CHANGES = 5000

# Discord messages one digest may post before a truncation notice replaces
# the rest (bead enhancedchannelmanager-tikjr). Since ga5r3 an oversized
# section is split rather than rejected, so a provider with many long,
# punctuation-heavy names could make one digest post dozens of messages. Ten
# 1,900-character messages hold several accounts' worth of the 15-row lists
# render_discord emits, and ten posts at the 0.5 s spacing stay well inside
# Discord's per-channel rate limit. A constant rather than a digest setting:
# it is a flood guard, not a preference, and the full change list is always
# in ECM.
DISCORD_DIGEST_MAX_MESSAGES = 10

# Total seconds one digest run may spend waiting on Discord 429 Retry-After.
DISCORD_RATE_LIMIT_BUDGET_SECONDS = 30

# Retries of one message after a 429, and posts a whole run may make per
# message it carries. With the 1 s floor below these bound the loop even if
# Discord (or anything in front of it) keeps answering 429 with Retry-After 0:
# the wait budget alone does not, because a zero wait never spends it.
DISCORD_MAX_RETRIES_PER_MESSAGE = 3
DISCORD_MAX_POSTS_PER_MESSAGE_IN_RUN = 3

# The shortest wait after a 429, and the wait when Retry-After is missing or
# invalid. A "0", tiny or negative header would otherwise retry immediately.
_MIN_RETRY_AFTER_SECONDS = 1.0


# The generic webhook copy of the digest (bead 0m06f.7.2): one ecm.alert.v1
# document of this category per accepting webhook destination, routed by the
# same Info / M3U refreshes rule as the Discord copy.
WEBHOOK_DIGEST_CATEGORY = "m3u_digest"

# Bounds on that document's metadata, so a run that loads MAX_DIGEST_CHANGES
# rows still posts a bounded body: measured at about 86 KB with maximal ASCII
# names, about 264 KB when every character is a 4-byte UTF-8 one (httpx
# sends compact UTF-8 JSON) and about 385 KB, the worst case, when every
# character is a control character, which JSON escapes to six bytes
# (``\u0001``); not megabytes. The change list
# keeps the newest changes; the per-change name list and name length match
# what the Discord digest shows (5 names, 100 characters). Everything past a
# bound is counted in the matching *_omitted field, never silently dropped.
WEBHOOK_DIGEST_MAX_CHANGES = 100
WEBHOOK_DIGEST_MAX_STREAM_NAMES = 5
WEBHOOK_DIGEST_MAX_NAME_LENGTH = 100
WEBHOOK_DIGEST_MAX_ACCOUNTS = 50

# change_type -> (totals key, counts the rows' ``count`` rather than 1), the
# same arithmetic as M3UDigestTemplate._get_summary.
_WEBHOOK_TOTALS = {
    "group_added": ("groups_added", False),
    "group_removed": ("groups_removed", False),
    "streams_added": ("streams_added", True),
    "streams_removed": ("streams_removed", True),
}


def _retry_after_seconds(header_value) -> float:
    """Parse a Retry-After header as seconds, floored at one second."""
    try:
        seconds = float(header_value)
    except (TypeError, ValueError):
        return _MIN_RETRY_AFTER_SECONDS
    if seconds != seconds:  # NaN
        return _MIN_RETRY_AFTER_SECONDS
    return max(seconds, _MIN_RETRY_AFTER_SECONDS)


def _discord_truncation_notice(remaining: int) -> str:
    """Final message of a digest cut at DISCORD_DIGEST_MAX_MESSAGES."""
    plural = "s" if remaining != 1 else ""
    return (
        "**M3U Changes (truncated)**\n"
        f"_...digest truncated: {remaining} more message{plural} not sent. "
        "See M3U Changes in ECM for the full digest._"
    )


@dataclass
class WebhookDigest:
    """The webhook copy of one digest run, built off the event loop.

    ``metadata`` is already JSON-safe and credential-scrubbed
    (``alert_methods_webhook.redact_details``). Each destination gets its own
    ``ecm.alert.v1`` document from it at send time, so every delivery has its
    own ``event_id``.
    """

    title: str
    message: str
    metadata: Dict
    entity_id: Optional[str]


def _webhook_text(value) -> Optional[str]:
    """A provider-supplied name, scrubbed, then cut to the length cap.

    Scrubbing comes first: a cut credential (half a ``password=`` value, a
    URL with its ``@host`` cut off) is no longer recognisable to the
    scrubber, so truncating first could publish part of a secret.
    """
    if value is None:
        return None
    from alert_methods import truncate_text
    from log_utils import redact_stored_credentials

    return truncate_text(redact_stored_credentials(str(value)), WEBHOOK_DIGEST_MAX_NAME_LENGTH)


def _iso_utc(moment: Optional[datetime]) -> Optional[str]:
    if moment is None:
        return None
    return moment.replace(microsecond=0, tzinfo=None).isoformat() + "Z"


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _webhook_change(change) -> Dict:
    names = change.get_stream_names()
    if not isinstance(names, list):
        names = []
    return {
        "account_id": change.m3u_account_id,
        "change_type": change.change_type,
        "group_name": _webhook_text(change.group_name),
        "count": change.count,
        "enabled": change.enabled,
        "change_time": _iso_utc(change.change_time),
        "stream_names": [_webhook_text(name) for name in names[:WEBHOOK_DIGEST_MAX_STREAM_NAMES]],
        "stream_names_omitted": max(len(names) - WEBHOOK_DIGEST_MAX_STREAM_NAMES, 0),
    }


def build_webhook_digest(
    changes: List, since: Optional[datetime], *, show_detailed_list: bool = True,
) -> WebhookDigest:
    """The webhook copy of a digest: summary title and message, bounded metadata.

    ``changes`` are the run's filtered changes, newest first; none means a
    test send. The metadata holds the per-type totals for every change, a
    per-account breakdown (at most ``WEBHOOK_DIGEST_MAX_ACCOUNTS``) and, when
    ``show_detailed_list`` is on, the newest ``WEBHOOK_DIGEST_MAX_CHANGES``
    changes. ``entity_id`` is the M3U account id when every change is from
    one account; the account name is not stored with a change, so there is no
    ``source``.
    """
    from alert_methods_webhook import redact_details

    changes = list(changes or [])
    totals = {key: 0 for key, _ in _WEBHOOK_TOTALS.values()}
    accounts: Dict[int, Dict] = {}
    for change in changes:
        account = accounts.setdefault(change.m3u_account_id, {
            "account_id": change.m3u_account_id, "change_count": 0,
            **{key: 0 for key in totals},
        })
        account["change_count"] += 1
        key, by_count = _WEBHOOK_TOTALS.get(change.change_type, (None, False))
        if key is not None:
            amount = (change.count or 0) if by_count else 1
            totals[key] += amount
            account[key] += amount

    account_ids = sorted(accounts)
    listed = [_webhook_change(c) for c in changes[:WEBHOOK_DIGEST_MAX_CHANGES]] if show_detailed_list else []
    metadata = {
        "since": _iso_utc(since),
        "is_test": not changes,
        "detailed": bool(show_detailed_list),
        "change_count": len(changes),
        "account_count": len(account_ids),
        "totals": totals,
        "accounts": [accounts[i] for i in account_ids[:WEBHOOK_DIGEST_MAX_ACCOUNTS]],
        "accounts_omitted": max(len(account_ids) - WEBHOOK_DIGEST_MAX_ACCOUNTS, 0),
        "changes": listed,
        "changes_omitted": len(changes) - len(listed),
    }

    if not changes:
        return WebhookDigest(
            title="M3U Digest Test",
            message=(
                "This is a test M3U change digest from Enhanced Channel Manager. If your "
                "receiver got it, M3U digest delivery to this webhook is configured correctly."
            ),
            metadata=redact_details(metadata),
            entity_id=None,
        )

    if len(account_ids) == 1:
        title = f"M3U Digest: {_plural(len(changes), 'change')} detected"
    else:
        title = f"M3U Digest: {_plural(len(changes), 'change')} across {len(account_ids)} accounts"
    since_text = f" since {since.strftime('%Y-%m-%d %H:%M')} UTC" if since else ""
    message = (
        f"{_plural(len(changes), 'change')}{since_text} across {_plural(len(account_ids), 'M3U account')}: "
        f"{_plural(totals['groups_added'], 'group')} added, "
        f"{_plural(totals['groups_removed'], 'group')} removed, "
        f"{_plural(totals['streams_added'], 'stream')} added, "
        f"{_plural(totals['streams_removed'], 'stream')} removed."
    )
    return WebhookDigest(
        title=title,
        message=message,
        metadata=redact_details(metadata),
        entity_id=str(account_ids[0]) if len(account_ids) == 1 else None,
    )


@dataclass
class _DigestPayload:
    """Result of the synchronous (off-loop) digest build step.

    ``_build_digest_payload`` runs the blocking work — DB load, exclude
    filtering, and template rendering — in a worker thread and returns this
    so ``execute()`` can do the async delivery (email/Discord) back on the
    event loop. Either ``early_result`` is set (the run short-circuited:
    disabled / no recipients / below threshold / no changes) and the caller
    returns it verbatim, or the rendered content fields are populated.
    """

    # Short-circuit: when set, execute() returns this TaskResult directly.
    early_result: Optional["TaskResult"] = None

    # Rendered, ready-to-deliver content (None when early_result is set).
    subject: Optional[str] = None
    html_content: Optional[str] = None
    plain_content: Optional[str] = None
    discord_content: Optional[List[str]] = None
    webhook_digest: Optional[WebhookDigest] = None

    # Delivery context carried back to the event loop.
    changes: List = field(default_factory=list)
    recipients: List[str] = field(default_factory=list)
    send_to_discord: bool = False
    send_to_webhook: bool = False
    is_test: bool = False
    since: Optional[datetime] = None
    # Include / exclude patterns dropped after a timeout (w17a3 L1).
    patterns_timed_out: int = 0


class _FilteredChange:
    """Proxy that wraps an M3UChangeLog to override stream names/count after filtering."""

    def __init__(self, original, kept_names: list):
        self._original = original
        self._kept_names = kept_names

    def get_stream_names(self) -> list:
        return self._kept_names

    @property
    def count(self):
        return len(self._kept_names)

    def __getattr__(self, name):
        return getattr(self._original, name)


class _PatternMatcher:
    """Digest patterns with a per-run circuit breaker (w17a3 L1).

    A pattern that times out once is dropped for the rest of the run, with
    one WARNING, instead of costing ``safe_regex``'s timeout on every later
    name. A dropped pattern counts as NOT matched, the filters' existing
    contract for a timeout. ``report`` (a dict, or None) collects the number
    of dropped patterns under ``"patterns_timed_out"`` for the task result.
    """

    def __init__(self, regexes, kind: str, report: Optional[dict]):
        self.regexes = list(regexes)
        self.kind = kind
        self.report = report

    def __bool__(self) -> bool:
        return bool(self.regexes)

    def matches(self, value) -> bool:
        for rx in list(self.regexes):
            try:
                if safe_regex.search(rx, value, raise_on_timeout=True) is not None:
                    return True
            except safe_regex.RegexTimeoutError:
                self.regexes.remove(rx)
                logger.warning(
                    "[M3U-DIGEST] A %s pattern timed out and is skipped for the rest of this run",
                    self.kind,
                )
                if self.report is not None:
                    self.report["patterns_timed_out"] = self.report.get("patterns_timed_out", 0) + 1
        return False


def apply_exclude_filters(changes, group_patterns_raw, stream_patterns_raw, report=None):
    """Apply user-supplied exclude patterns to a list of change rows.

    This is the production exclude-filter used by ``M3UDigestTask.execute()``.
    It is a module-level function (rather than an inline block) so the unit
    tests can drive the exact code path the task runs, instead of a
    hand-copied reimplementation.

    Group patterns drop an entire change when its ``group_name`` matches.
    Stream patterns filter individual stream names within ``streams_added`` /
    ``streams_removed`` changes; a change whose stream names are all excluded
    is dropped, and a partially-excluded change is wrapped in
    ``_FilteredChange`` so its count/names reflect the survivors.

    Patterns are compiled via ``safe_regex`` so oversized patterns are
    rejected up-front (PatternTooLongError) and syntactically invalid ones
    are logged and skipped (SafeRegexError). Matching goes through
    ``safe_regex.search`` so every call has a per-invocation ReDoS timeout —
    on timeout or other failure, search returns None and the row is treated
    as NOT matched (i.e. not excluded), which is the safe default for an
    exclude filter.

    A pattern that times out is dropped for the rest of the run
    (:class:`_PatternMatcher`); ``report`` collects the count.

    Returns the filtered list; the input list is not mutated. When no
    patterns are supplied, ``changes`` is returned unchanged.
    """
    if not group_patterns_raw and not stream_patterns_raw:
        return changes

    group_regexes = _PatternMatcher(
        _compile_digest_patterns(group_patterns_raw, "group"), "group exclude", report,
    )
    stream_regexes = _PatternMatcher(
        _compile_digest_patterns(stream_patterns_raw, "stream"), "stream exclude", report,
    )

    filtered_changes = []
    for change in changes:
        # Check group exclude: if group_name matches any pattern, drop it
        if group_regexes and change.group_name:
            if group_regexes.matches(change.group_name):
                continue

        # Check stream exclude: filter individual stream names
        if stream_regexes and change.change_type in ("streams_added", "streams_removed"):
            original_names = change.get_stream_names()
            if original_names:
                kept = [n for n in original_names if not stream_regexes.matches(n)]
                if not kept:
                    continue  # All streams excluded, drop entire entry
                if len(kept) < len(original_names):
                    # Partial exclusion — wrap in a proxy to override count/names
                    change = _FilteredChange(change, kept)

        filtered_changes.append(change)
    return filtered_changes


def _compile_digest_patterns(patterns_raw, kind):
    """Compile stored digest patterns through ``safe_regex``, skipping bad ones.

    A pattern that no longer compiles (stored before write-time validation,
    or edited in the database) is logged and skipped, the same contract as
    ``apply_exclude_filters``.
    """
    compiled = []
    for p in patterns_raw:
        try:
            compiled.append(safe_regex.compile(p, flags=re.IGNORECASE))
        except safe_regex.SafeRegexError as e:
            logger.debug("[M3U-DIGEST] Suppressed invalid %s regex pattern: %s", kind, e)
    return compiled


def apply_include_filters(changes, group_patterns_raw, stream_patterns_raw, report=None):
    """Scope a list of change rows to the user's include patterns (GH #1069).

    Runs BEFORE ``apply_exclude_filters`` in ``M3UDigestTask``, so an
    exclusion always wins over an inclusion.

    With no include pattern configured, ``changes`` is returned unchanged
    (the pre-#1069 behaviour). Otherwise a change is kept only when it
    matches an include rule, group and stream rules forming a union:

    - its ``group_name`` matches a group include pattern: the whole change
      is kept, every stream name included; or
    - it is a ``streams_added`` / ``streams_removed`` change and some of its
      stream names match a stream include pattern: only the matching names
      are kept (``_FilteredChange`` when that is a subset).

    Group added/removed changes carry no stream names, so with only stream
    include patterns set they are out of scope.

    Safety is the exclude filter's: patterns compile via ``safe_regex`` (the
    500-character cap) and every match goes through ``safe_regex.search``
    with its per-call ReDoS timeout. A timeout, or a stored pattern that no
    longer compiles, counts as NOT matched, so a bad pattern can only narrow
    the digest, never widen it; the timeout is logged as a ``[SAFE_REGEX]``
    warning. Include scoping stays on whenever a pattern is configured, even
    if none of them compiles.

    Returns a new list; the input list is not mutated.
    """
    if not group_patterns_raw and not stream_patterns_raw:
        return changes

    group_regexes = _PatternMatcher(
        _compile_digest_patterns(group_patterns_raw, "group include"), "group include", report,
    )
    stream_regexes = _PatternMatcher(
        _compile_digest_patterns(stream_patterns_raw, "stream include"), "stream include", report,
    )

    scoped = []
    for change in changes:
        if group_regexes and change.group_name and group_regexes.matches(change.group_name):
            scoped.append(change)
            continue

        if stream_regexes and change.change_type in ("streams_added", "streams_removed"):
            names = change.get_stream_names()
            kept = [n for n in names if stream_regexes.matches(n)]
            if kept:
                scoped.append(change if len(kept) == len(names) else _FilteredChange(change, kept))
    return scoped


def get_or_create_digest_settings(db: Session) -> M3UDigestSettings:
    """Get or create the M3U digest settings singleton."""
    settings = db.query(M3UDigestSettings).first()
    if not settings:
        settings = M3UDigestSettings(
            enabled=False,
            frequency="daily",
            include_group_changes=True,
            include_stream_changes=True,
            min_changes_threshold=1,
        )
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


def get_frequency_delta(frequency: str) -> timedelta:
    """Get the timedelta for a frequency setting."""
    if frequency == "immediate":
        return timedelta(minutes=5)  # Look back 5 minutes for immediate
    elif frequency == "hourly":
        return timedelta(hours=1)
    elif frequency == "daily":
        return timedelta(days=1)
    elif frequency == "weekly":
        return timedelta(weeks=1)
    else:
        return timedelta(days=1)


@register_task
class M3UDigestTask(TaskScheduler):
    """
    Task to send M3U change digest emails.

    Supports two modes:
    - Scheduled: Runs on configured interval (hourly/daily/weekly)
    - Immediate: Can be triggered after M3U refresh to send changes immediately
    """

    task_id = "m3u_digest"
    task_name = "M3U Change Digest"
    task_description = "Send email digest of M3U playlist changes"
    # This task's config lives in its OWN store (the m3u digest settings
    # table — get_config reads it, update_config writes it, and the
    # /api/m3u digest-settings endpoints edit it directly without going
    # through the registry). A ScheduledTask.config snapshot would go stale
    # the moment those endpoints run, and hydrating it at startup would
    # clobber the newer settings — so the registry must neither persist nor
    # rehydrate this surface (gjb01).
    persist_config = False

    def __init__(self, schedule_config: Optional[ScheduleConfig] = None):
        # Default to daily at 8 AM
        if schedule_config is None:
            schedule_config = ScheduleConfig(
                schedule_type=ScheduleType.MANUAL,
                schedule_time="08:00",
            )
        super().__init__(schedule_config)

    def get_config(self) -> dict:
        """Get digest task configuration (from DB settings)."""
        db = get_session()
        try:
            settings = get_or_create_digest_settings(db)
            return settings.to_dict()
        finally:
            db.close()

    def update_config(self, config: dict) -> None:
        """Update digest settings in database."""
        db = get_session()
        try:
            settings = get_or_create_digest_settings(db)

            if "enabled" in config:
                settings.enabled = config["enabled"]
            if "frequency" in config:
                settings.frequency = config["frequency"]
            if "email_recipients" in config:
                settings.set_email_recipients(config["email_recipients"])
            if "include_group_changes" in config:
                settings.include_group_changes = config["include_group_changes"]
            if "include_stream_changes" in config:
                settings.include_stream_changes = config["include_stream_changes"]
            if "min_changes_threshold" in config:
                settings.min_changes_threshold = config["min_changes_threshold"]
            if "account_ids" in config:
                settings.set_account_ids(config["account_ids"])

            db.commit()
        finally:
            db.close()

    async def execute(self, force: bool = False, m3u_account_id: Optional[int] = None) -> TaskResult:
        """
        Execute the M3U digest task.

        The heavy, loop-blocking work — the bounded SQLAlchemy load, the
        exclude-pattern filtering loop, and the CPU-bound template rendering —
        runs in a worker thread via ``run_in_threadpool`` (see
        ``_build_digest_payload``). Async delivery (email via threaded smtplib,
        Discord via aiohttp) then happens back on the event loop. This keeps a
        heavy digest from freezing every other request (GH #473), where the
        inline synchronous body blocked the loop for ~182s.

        Args:
            force: If True, send digest even if disabled or below threshold
            m3u_account_id: Optional filter for specific M3U account
        """
        started_at = datetime.utcnow()

        try:
            self._set_progress(status="fetching_changes")

            # Offload the blocking DB load + filter + render to a worker thread.
            # The builder owns its own DB session (do NOT share a SQLAlchemy
            # Session across threads) and returns rendered, ready-to-deliver
            # content — or an early_result to short-circuit.
            account_names = await self._fetch_account_names()
            payload: _DigestPayload = await run_in_threadpool(
                self._build_digest_payload, force, m3u_account_id, started_at,
                account_names=account_names,
            )

            if payload.early_result is not None:
                return payload.early_result

            recipients = payload.recipients
            send_to_discord = payload.send_to_discord
            send_to_webhook = payload.send_to_webhook
            changes = payload.changes

            # Track delivery results
            email_success = False
            discord_success = False
            webhook_success = False
            delivery_methods = []

            # Send email if recipients configured
            if recipients:
                self._set_progress(status="sending_email")
                email_success = await self._send_digest_email(
                    recipients=recipients,
                    subject=payload.subject,
                    html_content=payload.html_content,
                    plain_content=payload.plain_content,
                )
                if email_success:
                    delivery_methods.append(f"email ({len(recipients)} recipients)")

            # Send to Discord if enabled (aiohttp — already async, stays on loop)
            if send_to_discord:
                self._set_progress(status="sending_discord")
                discord_success = await self._send_digest_discord(
                    changes=changes,
                    discord_content=payload.discord_content,
                    is_test=payload.is_test,
                )
                if discord_success:
                    delivery_methods.append("Discord")

            # Send to generic webhooks if enabled (the 8hatb send path)
            if send_to_webhook and payload.webhook_digest is not None:
                self._set_progress(status="sending_webhook")
                webhook_success = await self._send_digest_webhooks(changes, payload.webhook_digest)
                if webhook_success:
                    delivery_methods.append("webhook")

            # Check if at least one delivery succeeded
            if email_success or discord_success or webhook_success:
                # Update last digest time (only for real digests, not tests).
                # Single-row UPDATE+commit — negligible vs the offloaded body,
                # so it stays on the loop in its own short-lived session.
                if changes:
                    db = get_session()
                    try:
                        s = get_or_create_digest_settings(db)
                        s.last_digest_at = datetime.utcnow()
                        db.commit()
                    finally:
                        db.close()

                # Build result message
                if changes:
                    message = f"Sent M3U digest with {len(changes)} changes via {', '.join(delivery_methods)}"
                else:
                    message = f"Test sent successfully via {', '.join(delivery_methods)}"
                timed_out = payload.patterns_timed_out
                if timed_out == 1:
                    message += " (1 digest pattern timed out and was skipped)"
                elif timed_out:
                    message += f" ({timed_out} digest patterns timed out and were skipped)"

                return TaskResult(
                    success=True,
                    message=message,
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=len(changes),
                    success_count=len(changes),
                    details={
                        "changes_count": len(changes),
                        "recipients": recipients,
                        "discord_enabled": send_to_discord,
                        "webhook_enabled": send_to_webhook,
                        "email_success": email_success,
                        "discord_success": discord_success,
                        "webhook_success": webhook_success,
                        "since": payload.since.isoformat() if changes else None,
                        "is_test": payload.is_test,
                        "patterns_timed_out": payload.patterns_timed_out,
                    },
                )
            else:
                failed_methods = []
                if recipients and not email_success:
                    failed_methods.append("email")
                if send_to_discord and not discord_success:
                    failed_methods.append("Discord")
                if send_to_webhook and not webhook_success:
                    failed_methods.append("webhook")

                return TaskResult(
                    success=False,
                    message=f"Failed to send M3U digest via {', '.join(failed_methods)}",
                    error="All delivery methods failed",
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=len(changes),
                )

        except Exception as e:
            logger.error("[%s] M3U digest failed: %s", self.task_id, redact_exception(e))
            return TaskResult(
                success=False,
                message=f"M3U digest failed: {stored_exception_text(e)}",
                error=stored_exception_text(e),
                started_at=started_at,
                completed_at=datetime.utcnow(),
            )

    async def _fetch_account_names(self) -> Optional[Dict[int, Optional[str]]]:
        """M3U account id -> name, for the digest's section headings.

        The digest names each account rather than showing its ID number
        (enhancedchannelmanager-ly1ns). Best effort: when Dispatcharr can't
        be read the digest still goes out, its headings saying the name could
        not be read, so this returns ``None`` and logs the failure.
        """
        try:
            accounts = await get_client().get_m3u_accounts()
        except Exception as e:
            logger.warning(
                "[%s] Could not read M3U account names for the digest: %s",
                self.task_id, redact_exception(e),
            )
            return None
        return {
            account["id"]: account.get("name")
            for account in (accounts or [])
            if isinstance(account, dict) and "id" in account
        }

    def _build_digest_payload(
        self,
        force: bool,
        m3u_account_id: Optional[int],
        started_at: datetime,
        account_names: Optional[Dict[int, Optional[str]]] = None,
    ) -> _DigestPayload:
        """
        Synchronous, loop-blocking digest build — run via ``run_in_threadpool``.

        Owns its own DB session (a SQLAlchemy Session is NOT thread-safe and
        must never be shared across the event loop and a worker thread). Loads
        the bounded change set, applies settings/exclude filtering, evaluates
        the threshold, and renders the email/Discord content. Returns a
        ``_DigestPayload`` whose ``early_result`` short-circuits ``execute()``
        when there is nothing to deliver, or whose rendered fields carry the
        content for async delivery back on the event loop.

        NOTE: this runs OFF the event loop, so it must not touch
        ``self._progress`` notification scheduling or any other event-loop
        state. ``self._set_progress`` calls stay in ``execute()``.
        """
        # Filled by the include / exclude filters (patterns dropped on timeout).
        filter_report: dict = {}
        db = get_session()
        try:
            settings = get_or_create_digest_settings(db)

            # Check if enabled
            if not settings.enabled and not force:
                return _DigestPayload(early_result=TaskResult(
                    success=True,
                    message="M3U digest is disabled",
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=0,
                ))

            # Check for at least one delivery method
            recipients = settings.get_email_recipients()
            send_to_discord = getattr(settings, 'send_to_discord', False)
            send_to_webhook = bool(getattr(settings, 'send_to_webhook', False))

            if not recipients and not send_to_discord and not send_to_webhook:
                return _DigestPayload(early_result=TaskResult(
                    success=False,
                    message="No delivery methods configured (no email recipients, Discord and webhook disabled)",
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=0,
                ))

            # Determine time range
            since = settings.last_digest_at
            if not since:
                # First time - use frequency to determine lookback
                since = datetime.utcnow() - get_frequency_delta(settings.frequency)

            # Get changes since last digest.
            # Bounded load (MAX_DIGEST_CHANGES): the templates only show the 20
            # newest items per account-and-type, so an unbounded .all() here is
            # pure memory risk with no effect on the rendered digest (GH #473).
            query = db.query(M3UChangeLog).filter(M3UChangeLog.change_time >= since)
            if m3u_account_id:
                # Single-account request (test send, immediate digest for one
                # account) — takes precedence over the account_ids scope below.
                query = query.filter(M3UChangeLog.m3u_account_id == m3u_account_id)
            else:
                # GH #496: scope the scheduled digest to the operator-selected
                # accounts. Empty/unset account_ids means "all accounts" (the
                # pre-existing behavior) — DB logging in M3UChangeLog is never
                # filtered, only what gets built into the notification here.
                account_ids = settings.get_account_ids()
                if account_ids:
                    query = query.filter(M3UChangeLog.m3u_account_id.in_(account_ids))

            total_changes = query.count()
            if total_changes > MAX_DIGEST_CHANGES:
                logger.warning(
                    "[%s] %s changes since %s exceeds cap of %s — digest will "
                    "summarize the %s most-recent changes only",
                    self.task_id, total_changes, since.isoformat(),
                    MAX_DIGEST_CHANGES, MAX_DIGEST_CHANGES,
                )

            changes = (
                query.order_by(M3UChangeLog.change_time.desc())
                .limit(MAX_DIGEST_CHANGES)
                .all()
            )

            # Filter by settings
            if not settings.include_group_changes:
                changes = [c for c in changes if c.change_type not in ("group_added", "group_removed")]
            if not settings.include_stream_changes:
                changes = [c for c in changes if c.change_type not in ("streams_added", "streams_removed")]

            # Scope to the include patterns first (GH #1069; no-op when none
            # is set), then apply exclude patterns on top so an exclusion
            # always wins (see apply_include_filters / apply_exclude_filters
            # for the safe_regex / graceful-fallback contract).
            changes = apply_include_filters(
                changes,
                settings.get_include_group_patterns(),
                settings.get_include_stream_patterns(),
                report=filter_report,
            )
            changes = apply_exclude_filters(
                changes,
                settings.get_exclude_group_patterns(),
                settings.get_exclude_stream_patterns(),
                report=filter_report,
            )

            # Check threshold
            if len(changes) < settings.min_changes_threshold and not force:
                logger.info(
                    "[%s] Only %s changes, below threshold of %s",
                    self.task_id, len(changes), settings.min_changes_threshold
                )
                return _DigestPayload(early_result=TaskResult(
                    success=True,
                    message=f"No digest sent: only {len(changes)} changes (threshold: {settings.min_changes_threshold})",
                    started_at=started_at,
                    completed_at=datetime.utcnow(),
                    total_items=len(changes),
                ))

            if not changes:
                if not force:
                    return _DigestPayload(early_result=TaskResult(
                        success=True,
                        message="No changes to report since last digest",
                        started_at=started_at,
                        completed_at=datetime.utcnow(),
                        total_items=0,
                    ))
                # Force mode with no changes - send a test email
                subject = "[ECM] M3U Digest Test - Configuration Verified"
                html_content = """
                <html>
                <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; padding: 20px; background-color: #f5f5f5;">
                    <div style="max-width: 600px; margin: 0 auto; background: white; border-radius: 8px; padding: 30px; box-shadow: 0 2px 4px rgba(0,0,0,0.1);">
                        <h1 style="color: #22C55E; margin-top: 0;">✓ Test Successful</h1>
                        <p style="color: #333; font-size: 16px;">
                            Your M3U Digest email configuration is working correctly.
                        </p>
                        <p style="color: #666; font-size: 14px;">
                            When there are actual M3U changes to report, you will receive digest emails at this address.
                        </p>
                        <hr style="border: none; border-top: 1px solid #eee; margin: 20px 0;">
                        <p style="color: #999; font-size: 12px;">
                            This is a test email from Enhanced Channel Manager.
                        </p>
                    </div>
                </body>
                </html>
                """
                plain_content = """
M3U Digest Test - Configuration Verified

Your M3U Digest email configuration is working correctly.

When there are actual M3U changes to report, you will receive digest emails at this address.

---
This is a test email from Enhanced Channel Manager.
                """.strip()
                discord_content = None
            else:
                # Build digest content (CPU-bound string building — off-loop).
                template = M3UDigestTemplate(account_names=account_names)
                show_detailed = getattr(settings, 'show_detailed_list', True)
                html_content = template.render_html(changes, since, show_detailed_list=show_detailed)
                plain_content = template.render_plain(changes, since, show_detailed_list=show_detailed)
                subject = template.get_subject(changes)
                discord_content = (
                    template.render_discord(changes, since, show_detailed_list=show_detailed)
                    if send_to_discord else None
                )

            webhook_digest = (
                build_webhook_digest(
                    changes, since,
                    show_detailed_list=getattr(settings, 'show_detailed_list', True),
                )
                if send_to_webhook else None
            )

            return _DigestPayload(
                patterns_timed_out=filter_report.get("patterns_timed_out", 0),
                subject=subject,
                html_content=html_content,
                plain_content=plain_content,
                discord_content=discord_content,
                webhook_digest=webhook_digest,
                changes=changes,
                recipients=recipients,
                send_to_discord=send_to_discord,
                send_to_webhook=send_to_webhook,
                is_test=not bool(changes),
                since=since,
            )
        finally:
            db.close()

    async def _send_digest_email(
        self,
        recipients: List[str],
        subject: str,
        html_content: str,
        plain_content: str,
    ) -> bool:
        """
        Send the digest email using shared SMTP settings or alert methods.

        Priority:
        1. Shared SMTP settings (from General Settings)
        2. First enabled SMTP alert method (fallback)

        Returns True if email was sent successfully.
        """
        from config import get_settings

        # First, try shared SMTP settings
        settings = get_settings()
        if settings.is_smtp_configured():
            logger.info("[%s] Using shared SMTP settings", self.task_id)
            smtp_config = {
                "smtp_host": settings.smtp_host,
                "smtp_port": settings.smtp_port,
                "smtp_user": settings.smtp_user,
                "smtp_password": settings.smtp_password,
                "from_email": settings.smtp_from_email,
                "from_name": settings.smtp_from_name,
                "use_tls": settings.smtp_use_tls,
                "use_ssl": settings.smtp_use_ssl,
            }
            success = await self._send_custom_email_with_config(
                smtp_config,
                recipients,
                subject,
                html_content,
                plain_content,
            )
            if success:
                return True
            logger.warning("[%s] Shared SMTP failed, trying alert methods", self.task_id)

        # Fall back to SMTP alert methods
        try:
            from alert_methods import get_alert_manager

            alert_manager = get_alert_manager()

            # Find SMTP alert methods
            smtp_methods = [
                m for m in alert_manager.get_methods()
                if m.method_type == "smtp" and m.enabled
            ]

            if not smtp_methods:
                logger.warning("[%s] No enabled SMTP alert methods found", self.task_id)
                return False

            # Use the first enabled SMTP method
            smtp_method = smtp_methods[0]
            logger.info("[%s] Using SMTP alert method: %s", self.task_id, smtp_method.name)

            success = await self._send_custom_email_with_config(
                smtp_method.config,
                recipients,
                subject,
                html_content,
                plain_content,
            )
            return success

        except Exception as e:
            logger.error("[%s] Failed to send digest email: %s", self.task_id, redact_exception_text(e))
            return False

    async def _send_custom_email_with_config(
        self,
        config: Dict,
        recipients: List[str],
        subject: str,
        html_content: str,
        plain_content: str,
    ) -> bool:
        """Send a custom email with pre-built HTML content using SMTP config dict.

        The synchronous smtplib I/O (connect / STARTTLS / login / sendmail) is
        offloaded to a worker thread so SMTP latency cannot block the asyncio
        event loop (GH #473). If this send is cancelled, the worker stops
        before its next step and its blocked I/O fails (bead t68y7).
        """
        from security.smtp_outbound import run_smtp_in_thread

        return await run_smtp_in_thread(functools.partial(
            self._send_custom_email_with_config_sync,
            config,
            recipients,
            subject,
            html_content,
            plain_content,
        ))

    def _send_custom_email_with_config_sync(
        self,
        config: Dict,
        recipients: List[str],
        subject: str,
        html_content: str,
        plain_content: str,
        scope=None,
    ) -> bool:
        """Blocking smtplib send — runs in a worker thread, never on the loop.

        ``scope`` is the ``SMTPCancelScope`` of the awaiting task, or ``None``
        for a send nothing can cancel.
        """
        import ssl
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart

        from security.smtp_outbound import (
            SMTPCancelScope,
            SMTPSendCancelled,
            close_smtp,
            open_smtp,
            smtp_failure_log_text,
        )
        from security.ssrf import SSRFError

        if scope is None:
            scope = SMTPCancelScope()

        try:
            smtp_host = config.get("smtp_host")
            smtp_port = int(config.get("smtp_port", 587))
            from_email = config.get("from_email")
            from_name = config.get("from_name", "ECM M3U Digest")

            if not all([smtp_host, from_email]):
                logger.error("[%s] Missing SMTP configuration", self.task_id)
                return False

            # Build the email
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = f"{from_name} <{from_email}>"
            msg["To"] = ", ".join(recipients)

            msg.attach(MIMEText(plain_content, "plain"))
            msg.attach(MIMEText(html_content, "html"))

            # Connect and send
            use_ssl = config.get("use_ssl", False)
            use_tls = config.get("use_tls", True)

            # Bead nnqqz: refused hosts raise SSRFError before any socket.
            server = scope.attach(open_smtp(smtp_host, smtp_port, use_ssl=use_ssl, timeout=30))
            # Bead kvrpd: a failed STARTTLS, login or send closes the
            # connection too, not only a successful send.
            try:
                if not use_ssl:
                    if use_tls:
                        context = ssl.create_default_context()
                        scope.checkpoint()
                        server.starttls(context=context)

                # Authenticate if credentials provided
                smtp_user = config.get("smtp_user")
                smtp_password = config.get("smtp_password")
                if smtp_user and smtp_password:
                    scope.checkpoint()
                    server.login(smtp_user, smtp_password)

                scope.checkpoint()
                server.sendmail(from_email, recipients, msg.as_string())
            finally:
                close_smtp(server)

            logger.info("[%s] Sent digest email to %s recipients", self.task_id, len(recipients))
            return True

        except SMTPSendCancelled:
            logger.info("[%s] Digest email not sent: the send was cancelled", self.task_id)
            return False
        except SSRFError:
            logger.error(
                "[%s] Digest email not sent: SMTP host refused by the outbound address policy",
                self.task_id,
            )
            return False
        except Exception as e:
            # Bead v6i92: a server refusal by its reply code only; the reply
            # text and the recipient addresses stay out of the log.
            logger.error(
                "[%s] SMTP error: %s",
                self.task_id, smtp_failure_log_text(e) or redact_exception_text(e),
            )
            return False

    async def _send_digest_discord(
        self,
        changes: List,
        discord_content: Optional[List[str]],
        is_test: bool = False,
    ) -> bool:
        """
        Send the digest to every Discord destination whose filters accept it.

        Since GH #1026 every Discord destination is an Alert Methods row (the
        shared settings webhook was migrated into one). The digest is routed
        like an alert of severity :data:`DIGEST_ALERT_SEVERITY` (Info) in
        category :data:`DIGEST_ALERT_CATEGORY` (M3U refreshes), by each row's
        own toggles: an enabled Discord row receives it when its Info toggle is
        on and its M3U refreshes filter accepts at least one account in the
        digest. A test message names no account, so a row whose M3U refreshes
        filter is limited to chosen accounts does not receive it.

        Each destination gets its own retry caps and rate-limit budget.

        Args:
            changes: List of M3UChangeLog entries
            discord_content: List of message chunks (each under 2000 chars)
            is_test: If True, send a test message instead of content

        Returns True only when at least one destination accepted the digest
        and every one that did received all of it.
        """
        destinations = self._digest_discord_destinations(changes)
        if not destinations:
            logger.warning(
                "[%s] No enabled Discord alert method accepts the M3U digest "
                "(Info severity, M3U refreshes category)",
                self.task_id,
            )
            return False

        delivered = 0
        for name, webhook_url in destinations:
            if await self._post_digest_to_webhook(name, webhook_url, discord_content, is_test):
                delivered += 1
            else:
                logger.warning("[%s] M3U digest was not fully delivered to Discord method '%s'", self.task_id, name)
        logger.info(
            "[%s] M3U digest delivered to %s of %s Discord method(s)",
            self.task_id, delivered, len(destinations),
        )
        return delivered == len(destinations)

    def _digest_discord_destinations(self, changes: List) -> List[tuple]:
        """``(name, webhook_url)`` of every enabled Discord row that accepts the digest."""
        import json

        from alert_methods import method_accepts
        from models import AlertMethod

        account_ids = sorted({
            change.m3u_account_id for change in (changes or [])
            if getattr(change, "m3u_account_id", None)
        })
        destinations = []
        try:
            db = get_session()
            try:
                rows = db.query(AlertMethod).filter(
                    AlertMethod.method_type == "discord",
                    AlertMethod.enabled == True,  # noqa: E712 -- SQLAlchemy column comparison
                ).order_by(AlertMethod.id).all()
                for row in rows:
                    if not method_accepts(row, DIGEST_ALERT_SEVERITY, DIGEST_ALERT_CATEGORY, account_ids):
                        logger.debug("[%s] Discord method '%s' filters out the M3U digest", self.task_id, row.name)
                        continue
                    try:
                        config = json.loads(row.config) if isinstance(row.config, str) else (row.config or {})
                    except (json.JSONDecodeError, TypeError):
                        config = {}
                    destinations.append((row.name, config.get("webhook_url") if isinstance(config, dict) else None))
            finally:
                db.close()
        except Exception as e:
            logger.warning("[%s] Failed to look up Discord alert methods: %s", self.task_id, redact_exception(e))
        return destinations

    async def _send_digest_webhooks(self, changes: List, digest: WebhookDigest) -> bool:
        """Send the digest to every generic webhook destination whose filters accept it.

        Routed like the Discord copy (:meth:`_send_digest_discord`): an
        enabled webhook row receives it when its Info toggle is on and its
        M3U refreshes filter accepts at least one account in the digest. Each
        destination gets one ``ecm.alert.v1`` document of category
        :data:`WEBHOOK_DIGEST_CATEGORY`, sent through
        :meth:`alert_methods_webhook.WebhookMethod.deliver`, so the SSRF
        check, the pinned transport, the no-redirect rule and the delivery
        deadline all apply. Destinations are sent concurrently, each within
        its own deadline, so the whole send is bounded by the longest one.

        Returns True only when at least one destination accepted the digest
        and every one that did received it.
        """
        from alert_methods import AlertMessage
        from alert_methods_webhook import build_payload

        destinations = self._digest_webhook_destinations(changes)
        if not destinations:
            logger.warning(
                "[%s] No enabled webhook alert method accepts the M3U digest "
                "(Info severity, M3U refreshes category)",
                self.task_id,
            )
            return False

        message = AlertMessage(
            title=digest.title,
            message=digest.message,
            notification_type=DIGEST_ALERT_SEVERITY,
            source="M3U Digest",
            alert_category=DIGEST_ALERT_CATEGORY,
        )
        async def deliver_to(name, method) -> bool:
            if method is None:
                logger.warning("[%s] Webhook method '%s' has an unreadable configuration; skipped", self.task_id, name)
                return False
            payload = build_payload(
                message, category=WEBHOOK_DIGEST_CATEGORY,
                subject=(None, digest.entity_id), metadata=digest.metadata,
            )
            if await method.deliver(payload):
                return True
            # last_error is fixed, operator-safe text (8hatb).
            logger.warning(
                "[%s] M3U digest was not delivered to webhook method '%s': %s",
                self.task_id, name, method.last_error,
            )
            return False

        # Concurrently, so the run (and POST /api/m3u/digest/test, which
        # awaits it) takes about the longest destination's deadline, not the
        # sum of them (0m06f.7.3 L4). deliver() catches its own failures.
        results = await asyncio.gather(
            *(deliver_to(name, method) for name, method in destinations)
        )
        delivered = sum(1 for ok in results if ok)
        logger.info(
            "[%s] M3U digest delivered to %s of %s webhook method(s)",
            self.task_id, delivered, len(destinations),
        )
        return delivered == len(destinations)

    def _digest_webhook_destinations(self, changes: List) -> List[tuple]:
        """``(name, WebhookMethod or None)`` of every enabled webhook row that accepts the digest.

        Built through ``alert_methods.create_method``, the factory every
        stored method is loaded with, which also registers the row's URL and
        header secrets with the log scrubber. None marks a row whose config
        cannot be read.
        """
        import json

        # Importing the module registers the webhook type. One import style
        # for the module in this file (CodeQL py/import-and-import-from).
        from alert_methods_webhook import WebhookMethod  # noqa: F401
        from alert_methods import create_method, method_accepts
        from models import AlertMethod

        account_ids = sorted({
            change.m3u_account_id for change in (changes or [])
            if getattr(change, "m3u_account_id", None)
        })
        destinations = []
        try:
            db = get_session()
            try:
                rows = db.query(AlertMethod).filter(
                    AlertMethod.method_type == "webhook",
                    AlertMethod.enabled == True,  # noqa: E712 -- SQLAlchemy column comparison
                ).order_by(AlertMethod.id).all()
                for row in rows:
                    if not method_accepts(row, DIGEST_ALERT_SEVERITY, DIGEST_ALERT_CATEGORY, account_ids):
                        logger.debug("[%s] Webhook method '%s' filters out the M3U digest", self.task_id, row.name)
                        continue
                    try:
                        config = json.loads(row.config) if isinstance(row.config, str) else row.config
                    except (json.JSONDecodeError, TypeError):
                        config = None
                    method = (
                        create_method("webhook", row.id, row.name, config)
                        if isinstance(config, dict) else None
                    )
                    destinations.append((row.name, method))
            finally:
                db.close()
        except Exception as e:
            logger.warning(
                "[%s] Failed to look up webhook alert methods: %s", self.task_id, redact_exception(e),
            )
        return destinations

    async def _post_digest_to_webhook(
        self,
        name: str,
        webhook_url: Optional[str],
        discord_content: Optional[List[str]],
        is_test: bool,
    ) -> bool:
        """Post the digest (or the test message) to one Discord webhook."""
        import aiohttp
        from notification_validation import (
            is_redirect_status,
            is_valid_discord_webhook,
            redirect_refusal_message,
        )

        # The shared Discord host allowlist: the URL is POSTed verbatim.
        if not is_valid_discord_webhook(webhook_url):
            logger.error("[%s] Discord method '%s' has an invalid webhook URL; skipped", self.task_id, name)
            return False

        try:
            async with aiohttp.ClientSession() as session:
                if is_test:
                    # Send test message
                    payload = {
                        "content": (
                            "**✓ M3U Digest Test Successful**\n\n"
                            "Your Discord webhook is configured correctly for M3U Digest notifications.\n"
                            "When there are actual M3U changes to report, you will receive digests here."
                        ),
                        "username": "ECM M3U Digest",
                        "allowed_mentions": no_mentions(),
                    }

                    async with session.post(
                        webhook_url,
                        json=payload,
                        timeout=aiohttp.ClientTimeout(total=10),
                        allow_redirects=False,
                    ) as response:
                        if response.status == 204:
                            logger.info("[%s] Discord test message sent successfully", self.task_id)
                            return True
                        if is_redirect_status(response.status):
                            logger.error(
                                "[%s] Discord method '%s': %s", self.task_id, name,
                                redirect_refusal_message("Discord", response.status),
                            )
                            return False
                        else:
                            # Upstream output: it can echo the webhook token.
                            text = await response.text()
                            logger.error(
                                "[%s] Discord webhook failed: %s - %s", self.task_id, response.status,
                                discord_body_for_log(text, webhook_url),
                            )
                            return False

                # Send actual digest content - may be multiple messages
                if not discord_content:
                    logger.warning("[%s] No Discord content to send", self.task_id)
                    return False

                messages = list(discord_content[:DISCORD_DIGEST_MAX_MESSAGES])
                dropped = len(discord_content) - len(messages)
                if dropped > 0:
                    logger.warning(
                        "[%s] Discord digest has %s messages; sending the first %s and a truncation notice",
                        self.task_id, len(discord_content), DISCORD_DIGEST_MAX_MESSAGES,
                    )
                    messages.append(_discord_truncation_notice(dropped))

                rate_limit_waited = 0.0
                posts = 0
                max_posts = DISCORD_MAX_POSTS_PER_MESSAGE_IN_RUN * len(messages)
                for i, chunk in enumerate(messages):
                    # Chunks carry provider-controlled names: never let them ping.
                    payload = {
                        "content": chunk,
                        "username": "ECM M3U Digest",
                        "allowed_mentions": no_mentions(),
                    }

                    retries = 0
                    while True:
                        posts += 1
                        async with session.post(
                            webhook_url,
                            json=payload,
                            timeout=aiohttp.ClientTimeout(total=10),
                            allow_redirects=False,
                        ) as response:
                            if response.status == 204:
                                logger.debug("[%s] Discord message %s/%s sent", self.task_id, i + 1, len(messages))
                                break
                            if is_redirect_status(response.status):
                                logger.error(
                                    "[%s] Discord method '%s': %s", self.task_id, name,
                                    redirect_refusal_message("Discord", response.status),
                                )
                                return False
                            if response.status != 429:
                                # Upstream output: it can echo the webhook token.
                                text = await response.text()
                                logger.error(
                                    "[%s] Discord webhook failed: %s - %s", self.task_id, response.status,
                                    discord_body_for_log(text, webhook_url),
                                )
                                return False
                            retry_after = _retry_after_seconds(response.headers.get("Retry-After"))

                        # A 429 is retried after Retry-After, so a long digest
                        # survives repeated throttling, within three bounds:
                        # retries per message, posts per run, and total wait.
                        retries += 1
                        if retries > DISCORD_MAX_RETRIES_PER_MESSAGE:
                            logger.warning(
                                "[%s] Discord retry cap (%s per message) reached: %s/%s messages sent; "
                                "stopping the digest",
                                self.task_id, DISCORD_MAX_RETRIES_PER_MESSAGE, i, len(messages),
                            )
                            return False
                        if posts >= max_posts:
                            logger.warning(
                                "[%s] Discord attempt cap (%s posts for this run) reached: %s/%s messages sent; "
                                "stopping the digest",
                                self.task_id, max_posts, i, len(messages),
                            )
                            return False
                        if rate_limit_waited + retry_after > DISCORD_RATE_LIMIT_BUDGET_SECONDS:
                            logger.warning(
                                "[%s] Discord rate-limit wait budget (%ss) exhausted: %s/%s messages sent, "
                                "Retry-After %.1fs after %.1fs already waited; stopping the digest",
                                self.task_id, DISCORD_RATE_LIMIT_BUDGET_SECONDS, i, len(messages),
                                retry_after, rate_limit_waited,
                            )
                            return False
                        logger.warning("[%s] Discord rate limited, waiting %.1fs", self.task_id, retry_after)
                        rate_limit_waited += retry_after
                        await asyncio.sleep(retry_after)

                    # Small delay between messages to avoid rate limiting
                    if i < len(messages) - 1:
                        await asyncio.sleep(0.5)

                logger.info("[%s] Sent %s Discord message(s)", self.task_id, len(messages))
                return True

        # The exception text can name the request URL, which is the secret.
        # Scrubbed as in alert_methods_discord; the catch-all logs the
        # scrubbed chain, not a raw exc_info traceback
        # (enhancedchannelmanager-f88y3.27).
        except aiohttp.ClientError as e:
            logger.error(
                "[%s] Discord connection error: %s: %s",
                self.task_id, type(e).__name__, redact_exception_text(e),
            )
            return False
        except Exception as e:
            logger.error("[%s] Discord unexpected error: %s", self.task_id, redact_exception(e))
            return False


async def send_immediate_digest(m3u_account_id: int) -> TaskResult:
    """
    Send an immediate digest for a specific M3U account.
    Called after M3U refresh if immediate mode is enabled.
    """
    db = get_session()
    try:
        settings = get_or_create_digest_settings(db)

        if not settings.enabled or settings.frequency != "immediate":
            return TaskResult(
                success=True,
                message="Immediate digest not enabled",
                started_at=datetime.utcnow(),
                completed_at=datetime.utcnow(),
            )

        # GH #496: an immediate digest fires for exactly one M3U account (the
        # one that was just refreshed). If the operator has scoped digest
        # notifications to a subset of accounts and this account isn't in it,
        # skip sending — the operator deliberately excluded this account's
        # notifications (its changes are still logged to M3UChangeLog by the
        # refresh path regardless of this decision).
        account_ids = settings.get_account_ids()
        if account_ids and m3u_account_id not in account_ids:
            logger.info(
                "[M3U-DIGEST] Skipping immediate digest for m3u_account_id=%s: "
                "not in selected digest accounts %s",
                m3u_account_id, account_ids,
            )
            return TaskResult(
                success=True,
                # Operator-facing: no ID number (the log line above keeps it;
                # enhancedchannelmanager-78qyx).
                message=(
                    "Immediate digest skipped: this M3U account is not one of the "
                    "accounts selected for digest notifications"
                ),
                started_at=datetime.utcnow(),
                completed_at=datetime.utcnow(),
            )

        task = M3UDigestTask()
        return await task.execute(m3u_account_id=m3u_account_id)
    finally:
        db.close()

"""Record and replay exact Dispatcharr writes for channel-pipeline plans."""
from __future__ import annotations

import asyncio
import copy
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from services.mutation_plan_store import canonical_hash

logger = logging.getLogger(__name__)


PIPELINE_WRITE_METHODS = frozenset({
    "assign_channel_numbers", "create_channel", "create_channel_group", "create_logo",
    "delete_channel", "delete_channel_group", "update_channel", "update_profile_channel",
})

# Every normal successful API run side effect suppressed during plan_only must
# be recreated after replay. This inventory is asserted by tests and reviewed
# alongside the external write chokepoint inventory above.
PIPELINE_INTERNAL_SIDE_EFFECTS = frozenset({
    "execution_record", "rollback_snapshot", "journal_entries",
    "event_review_candidates", "rule_statistics", "conflict_records",
    "database_commit", "managed_channel_ledger", "stream_probe",
    "provider_refresh", "dummy_epg_refresh", "xmltv_cache",
    "notification", "live_data_refresh",
})


@dataclass
class PlannedWrite:
    method: str
    args: list[Any]
    kwargs: dict[str, Any]
    event_sync: dict[str, Any] | None = None


@dataclass(frozen=True)
class PlanningContext:
    """Explicit capability boundary for a mutation-free planning traversal.

    This is intentionally distinct from ``dry_run``: dry-run produces a user
    simulation and therefore skips writes, while planning executes normal
    decision logic against a shadow client so it can record the exact writes.
    Internal sinks must key off this context rather than inferring safety from
    the Dispatcharr client type.
    """

    enabled: bool = False

    @property
    def allow_internal_side_effects(self) -> bool:
        return not self.enabled


@dataclass
class PipelineWritePlan:
    writes: list[PlannedWrite] = field(default_factory=list)
    channel_preconditions: dict[str, dict[str, Any]] = field(default_factory=dict)
    group_preconditions: dict[str, dict[str, Any]] = field(default_factory=dict)
    profile_preconditions: dict[str, bool] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "writes": [vars(write) for write in self.writes],
            "channel_preconditions": self.channel_preconditions,
            "group_preconditions": self.group_preconditions,
            "profile_preconditions": self.profile_preconditions,
        }

    def accounting(self) -> dict[str, int]:
        """Authoritative counts derived from exact operations, never previews."""
        targets: set[tuple[str, Any]] = set()
        for index, write in enumerate(self.writes):
            if write.method == "assign_channel_numbers":
                targets.update(("channel", value) for value in write.args[0])
            elif write.method == "update_profile_channel":
                targets.add(("channel", write.args[1]))
            elif write.method in {"update_channel", "delete_channel"}:
                targets.add(("channel", write.args[0]))
            elif write.method == "delete_channel_group":
                targets.add(("group", write.args[0]))
            else:
                # Each create is a distinct future entity even when payloads match.
                targets.add((write.method, index))
        return {"write_count": len(self.writes), "unique_target_count": len(targets)}


# Outcome of the write at ``failed_index`` (GH #1009, PR #1010 review item 1).
FAILED_OUTCOME_REJECTED = "rejected"    # upstream provably refused it before mutating
FAILED_OUTCOME_UNKNOWN = "unknown"      # it may or may not have landed (lost response, 5xx, ...)

# Writes whose failure must not abort a replay. A logo is cosmetic: losing it
# costs one image, while aborting costs every planned channel create, stream
# merge and EPG assignment behind it. Dispatcharr answers 400 for a duplicate
# logo URL and logo rows outlive their channels, so this collision recurs on
# every event-cycle rollover. Classified by recorded method, never by HTTP
# status, so a structural write that happens to fail with 400 still aborts.
SOFT_FAIL_WRITE_METHODS = frozenset({"create_logo"})


@dataclass
class ReplayOutcome:
    """Truthful per-write record of a replay, for durable evidence.

    ``skipped`` holds one dict per write that did NOT run against upstream:
    a soft-fail write that raised (``reason="soft_failure"``) or a later
    write reduced to nothing because every field it carried depended on a
    skipped create (``reason="dependency_skipped"``). ``reused`` holds the
    plan indices of creates that resolved an existing upstream row instead
    of creating one. Finalization must consult these instead of assuming
    every planned write succeeded (PR #1014 review item 3).
    """

    skipped: list[dict[str, Any]] = field(default_factory=list)
    reused: list[int] = field(default_factory=list)
    #: The task running this replay's compensation, once a write failed or the
    #: replay was cancelled; its result is the :class:`PartialReplayError`
    #: describing what was applied. ``None`` while nothing has gone wrong. It
    #: can outlive the replay's own task (bead hjtln.25), so a caller that
    #: records the failure waits for it to be done.
    compensation: asyncio.Task | None = None


# Strong references to compensation tasks still running, so the event loop
# cannot garbage-collect one whose replay was cancelled before it finished.
_COMPENSATION_TASKS: set[asyncio.Task] = set()


class PartialReplayError(RuntimeError):
    """Upstream has no transaction; exposes exactly how far replay reached.

    Three disjoint outcome classes are reported, so a caller can neither
    repeat an operation that already landed nor skip one that never did:

    * ``completed`` — writes whose upstream call returned successfully, in
      order. This is FORWARD-CALL HISTORY, not current upstream state: the
      compensation pass may since have undone some of them, and an empty
      ``compensation_errors`` says only that compensation raised nothing,
      not that every effect was restored.
    * ``failed_write`` — the write at ``failed_index``, with
      ``failed_outcome`` saying whether upstream provably rejected it
      (``"rejected"``: a 4xx response or a refused connection) or whether its
      effect is ``"unknown"`` (timeout, dropped connection, 5xx, anything
      else). An unknown outcome may have mutated upstream.
    * ``not_applied`` — the writes AFTER the failed one. They were never
      attempted. The failed write is deliberately NOT in this list.

    ``pre_mutation`` is True only when nothing completed, compensation was
    clean, and the failed write was ``"rejected"``; it is the one case in
    which a fresh prepare + commit is known to be safe.

    Target strings are bounded descriptors (see :func:`describe_write_target`):
    ``method:<resolved upstream id>`` where the id is known, otherwise a plan
    operation index. They never include payload contents.
    """

    def __init__(
        self, failed_index: int, completed: list[str], compensation_errors: list[str],
        *, failed_write: str = "", not_applied: list[str] | None = None,
        pre_mutation: bool = False, failed_outcome: str = FAILED_OUTCOME_UNKNOWN,
    ):
        super().__init__(f"pipeline replay failed at write {failed_index}")
        self.failed_index = failed_index
        self.completed = completed
        self.compensation_errors = compensation_errors
        self.failed_write = failed_write
        self.not_applied = list(not_applied or [])
        self.pre_mutation = pre_mutation
        self.failed_outcome = failed_outcome


def describe_write_target(
    write: PlannedWrite, index: int, remap: dict[int, int] | None = None,
    *, created_id: int | None = None,
) -> str:
    """Bounded, payload-free descriptor of a planned write's target.

    PR #1010 review items 2 and 3: the descriptor names the RESOLVED upstream
    resource when the plan's temp id has already been mapped (``-1`` -> ``101``),
    renders a still-unresolved future resource explicitly as ``pending(<temp>)``
    instead of failing, and never stringifies argument dictionaries or URLs
    (a ``create_logo`` payload can carry a credentialed URL). Writes whose
    first argument is not an id (creates) are identified by plan position.
    """
    remap = remap or {}

    def _id(value: Any) -> str:
        if isinstance(value, bool) or not isinstance(value, int):
            return f"#{index}"
        if value < 0:
            return str(remap[value]) if value in remap else f"pending({value})"
        return str(value)

    if created_id is not None:
        # A completed create: name the upstream resource it produced, so a
        # failed compensation can still be located.
        return f"{write.method}#{index}->{created_id}"
    if not write.args:
        return f"{write.method}#{index}"
    first = write.args[0]
    if isinstance(first, int) and not isinstance(first, bool):
        return f"{write.method}:{_id(first)}"
    if isinstance(first, list) and first and all(
        isinstance(item, int) and not isinstance(item, bool) for item in first
    ):
        return f"{write.method}:[{','.join(_id(item) for item in first)}]"
    return f"{write.method}#{index}"


def _safe_compensation_error(method: str, error: BaseException) -> str:
    """``"<method>: <safe text>"`` for one failed compensation write.

    ``compensation_errors`` reaches the ``POST /run/commit`` 424 body, the
    execution log and the snapshot evidence, and an httpx error names the URL
    it was talking to (enhancedchannelmanager-f88y3.5, review F3). The text is
    the ``upstream_error_detail`` mapping when the error carries a Dispatcharr
    status, otherwise ``scrub_upstream_error_text`` (URLs dropped, credentials
    masked); a scrub failure gives a fixed message. The full chain is logged
    through ``redact_exception``.
    """
    from dispatcharr_client import scrub_upstream_error_text, upstream_error_detail
    from log_utils import redact_exception

    logger.warning(
        "[PIPELINE-REPLAY] compensation %s failed: %s", method, redact_exception(error)
    )
    try:
        detail = upstream_error_detail(error) if isinstance(error, Exception) else None
        text = detail or scrub_upstream_error_text(str(error))
    except Exception:  # noqa: BLE001 - never fall back to the raw text
        text = "see the server log for details."
    return f"{method}: {text}"


def _failure_precludes_mutation(exc: BaseException) -> bool:
    """True only when the failure provably happened before upstream mutated.

    A 4xx response is a rejection (429 rate limit, 400 validation, 404 gone)
    and a refused connection never reached Dispatcharr, nor did a request the
    outbound policy refused before connecting (bead 8mpbh). Timeouts, dropped
    connections, 5xx, and every unknown exception are treated as "may have
    landed" so a caller is never told a retry is safe when it is not.
    """
    from media_connection_errors import OutboundRefusedError

    if isinstance(exc, httpx.HTTPStatusError):
        return 400 <= exc.response.status_code < 500
    return isinstance(exc, (httpx.ConnectError, OutboundRefusedError))


class PlanningDispatcharrClient:
    """Delegate reads while replacing every supported write with a recording."""

    def __init__(self, client) -> None:
        self._client = client
        self.plan = PipelineWritePlan()
        self._next_temp_id = -1
        self._shadow_channels: dict[int, dict[str, Any]] = {}

    def __getattr__(self, name: str):
        return getattr(self._client, name)

    async def get_channel(self, channel_id: int) -> dict[str, Any]:
        if channel_id in self._shadow_channels:
            return copy.deepcopy(self._shadow_channels[channel_id])
        return await self._client.get_channel(channel_id)

    async def event_sync_change(self, operation: dict) -> dict:
        """Record the semantic operation; only real replay writes its intent."""
        channel_id = operation["channel_id"]
        current = await self.get_channel(channel_id)
        from services.event_sync_cleanup import _ids
        before = _ids(current)
        sid = operation["stream_id"]
        after = ([s for s in before if s != sid] if operation["action"] == "detach"
                 else before if sid in before else [*before, sid])
        if after == before:
            return {"skipped": True, "channel": current, "before": before}
        self.plan.channel_preconditions.setdefault(str(channel_id), {
            key: copy.deepcopy(current.get(key)) for key in
            ("id", "uuid", "name", "streams", "channel_group_id", "auto_created", "auto_created_by")
        })
        current["streams"] = after
        self._shadow_channels[channel_id] = copy.deepcopy(current)
        self.plan.writes.append(PlannedWrite("update_channel", [channel_id, {"streams": after}], {},
                                            event_sync=copy.deepcopy(operation)))
        return {"skipped": False, "channel": current, "before": before}

    async def _channel_before(self, channel_id: int) -> dict[str, Any]:
        if channel_id in self._shadow_channels:
            return copy.deepcopy(self._shadow_channels[channel_id])
        channel = await self._client.get_channel(channel_id)
        relevant = {
            "id": channel_id,
            "name": channel.get("name"),
            "streams": list(channel.get("streams", []) or []),
            "channel_group_id": channel.get("channel_group_id"),
            "logo_id": channel.get("logo_id"),
            "tvg_id": channel.get("tvg_id"),
            "channel_number": channel.get("channel_number"),
            "stream_profile_id": channel.get("stream_profile_id"),
            "epg_data_id": channel.get("epg_data_id"),
        }
        self.plan.channel_preconditions.setdefault(str(channel_id), copy.deepcopy(relevant))
        self._shadow_channels[channel_id] = relevant
        return copy.deepcopy(relevant)

    def _record(self, method: str, *args, **kwargs) -> None:
        self.plan.writes.append(PlannedWrite(method, copy.deepcopy(list(args)), copy.deepcopy(kwargs)))

    async def create_channel(self, data: dict) -> dict:
        temp_id = self._next_temp_id
        self._next_temp_id -= 1
        created = {"id": temp_id, **copy.deepcopy(data)}
        self._shadow_channels[temp_id] = created
        self._record("create_channel", data)
        return copy.deepcopy(created)

    async def create_channel_group(self, name: str) -> dict:
        temp_id = self._next_temp_id
        self._next_temp_id -= 1
        self._record("create_channel_group", name)
        return {"id": temp_id, "name": name}

    async def create_logo(self, data: dict, **kwargs) -> dict:
        temp_id = self._next_temp_id
        self._next_temp_id -= 1
        # kwargs (e.g. precheck=False) are recorded so replay passes them on.
        self._record("create_logo", data, **kwargs)
        return {"id": temp_id, **copy.deepcopy(data)}

    async def update_channel(self, channel_id: int, data: dict) -> dict:
        current = await self._channel_before(channel_id)
        current.update(copy.deepcopy(data))
        self._shadow_channels[channel_id] = current
        self._record("update_channel", channel_id, data)
        return copy.deepcopy(current)

    async def delete_channel(self, channel_id: int) -> None:
        await self._channel_before(channel_id)
        self._record("delete_channel", channel_id)
        self._shadow_channels.pop(channel_id, None)

    async def delete_channel_group(self, group_id: int) -> None:
        groups = await self._client.get_channel_groups()
        group = next((item for item in groups if item.get("id") == group_id), None)
        if group is None:
            raise ValueError(f"channel group {group_id} not found during planning")
        self.plan.group_preconditions[str(group_id)] = {
            "id": group_id, "name": group.get("name")
        }
        self._record("delete_channel_group", group_id)

    async def assign_channel_numbers(self, channel_ids: list[int], starting_number=None) -> dict:
        for channel_id in channel_ids:
            await self._channel_before(channel_id)
        self._record("assign_channel_numbers", channel_ids, starting_number)
        return {"status": "planned"}

    async def update_profile_channel(self, profile_id: int, channel_id: int, data: dict) -> dict:
        await self._channel_before(channel_id)
        profiles = await self._client.get_channel_profiles()
        profile = next((item for item in profiles if item.get("id") == profile_id), None)
        if profile is None:
            raise ValueError(f"channel profile {profile_id} not found during planning")
        members = {
            item.get("id") if isinstance(item, dict) else item
            for item in (profile.get("channels") or [])
        }
        self.plan.profile_preconditions[f"{profile_id}:{channel_id}"] = channel_id in members
        self._record("update_profile_channel", profile_id, channel_id, data)
        return copy.deepcopy(data)


async def validate_read_set(client, plan: PipelineWritePlan) -> None:
    """Validate every existing channel before replay performs its first write."""
    for raw_id, expected in plan.channel_preconditions.items():
        current = await client.get_channel(int(raw_id))
        actual = {key: current.get(key) for key in expected if key != "id"}
        actual["id"] = int(raw_id)
        if canonical_hash(actual) != canonical_hash(expected):
            raise ValueError(f"channel {raw_id} drifted")
    if plan.group_preconditions:
        groups = {str(item.get("id")): item for item in await client.get_channel_groups()}
        for raw_id, expected in plan.group_preconditions.items():
            current = groups.get(raw_id)
            if current is None or current.get("name") != expected.get("name"):
                raise ValueError(f"channel group {raw_id} drifted")
    if plan.profile_preconditions:
        profiles = {item.get("id"): item for item in await client.get_channel_profiles()}
        for key, expected in plan.profile_preconditions.items():
            profile_id, channel_id = map(int, key.split(":"))
            profile = profiles.get(profile_id)
            members = {
                item.get("id") if isinstance(item, dict) else item
                for item in ((profile or {}).get("channels") or [])
            }
            if (channel_id in members) is not expected:
                raise ValueError(f"channel profile membership {key} drifted")


# Sentinel a skipped create's temp id maps to while a payload is being
# resolved. It is stripped from dict payloads (the field is simply not sent),
# so an existing channel's logo is left untouched rather than cleared to null
# (PR #1014 review item 2), and a new channel is created without the field.
_SKIPPED = object()


def _strip_skipped(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _strip_skipped(item) for key, item in value.items() if item is not _SKIPPED}
    if isinstance(value, list):
        return [_strip_skipped(item) for item in value if item is not _SKIPPED]
    return value


async def replay_write_plan(
    client, plan: PipelineWritePlan, *, read_set_validated: bool = False,
    execution_id: int | None = None, outcome: ReplayOutcome | None = None,
) -> tuple[list[Any], dict[int, int | None]]:
    """Validate first, then replay only recorded writes with temp-ID remapping.

    A write in :data:`SOFT_FAIL_WRITE_METHODS` that raises is logged and
    skipped: its result is ``None`` and, for a create, its temporary id maps to
    ``None``. A later payload FIELD that referenced the skipped id is omitted
    from the request (never sent as ``None``), so an existing channel keeps
    its current logo and a new channel is simply created without one; a later
    ``update_channel`` left with no fields is skipped entirely. A positional
    reference to a skipped id (a write that cannot proceed without it) still
    aborts. Every other failure aborts and compensates as before, and the
    reported ``failed_index`` is the failing write's true plan position, not
    the count of successful writes (PR #1014 review item 4).

    Pass an :class:`ReplayOutcome` to receive which writes were skipped or
    resolved an existing row, for durable evidence.
    """
    if not read_set_validated:
        await validate_read_set(client, plan)
    remap: dict[int, int | None] = {}
    results: list[Any] = []
    outcome = outcome if outcome is not None else ReplayOutcome()

    def mapped(value: Any) -> Any:
        if isinstance(value, int) and value < 0:
            if value not in remap:
                raise ValueError(f"unresolved temporary id {value}")
            resolved = remap[value]
            return _SKIPPED if resolved is None else resolved
        if isinstance(value, list):
            return [mapped(item) for item in value]
        if isinstance(value, dict):
            return {key: mapped(item) for key, item in value.items()}
        return value

    def resolve(value: Any) -> Any:
        resolved = mapped(value)
        if resolved is _SKIPPED:
            raise ValueError("write depends on a skipped create")
        if isinstance(resolved, list):
            if any(item is _SKIPPED for item in resolved):
                raise ValueError("write depends on a skipped create")
            return [_strip_skipped(item) for item in resolved]
        return _strip_skipped(resolved)

    def _skip(index: int, write: PlannedWrite, reason: str, error_type: str | None = None) -> None:
        entry = {"index": index, "method": write.method, "reason": reason}
        if error_type:
            entry["error_type"] = error_type
        outcome.skipped.append(entry)
        results.append(None)

    next_temp = -1
    completed: list[tuple[int, PlannedWrite, list[Any], Any]] = []
    # Set only once the failed write's call was actually issued; a mapping
    # error before the call means upstream was never contacted.
    attempted = False
    failed_index = 0
    try:
        for index, write in enumerate(plan.writes):
            failed_index = index
            attempted = False
            args = resolve(write.args)
            kwargs = resolve(write.kwargs)
            if (
                write.method == "update_channel" and len(args) > 1
                and isinstance(args[1], dict) and not args[1]
                and isinstance(write.args[1], dict) and write.args[1]
            ):
                # Every field this update carried referenced a skipped create;
                # there is nothing truthful left to send.
                logger.warning(
                    "[PIPELINE-REPLAY] write %s (update_channel) skipped: all of its fields "
                    "depended on a skipped write", index,
                )
                _skip(index, write, "dependency_skipped")
                continue
            attempted = True
            if write.event_sync:
                from services.event_sync_cleanup import apply_change
                result = await apply_change(client, write.event_sync, execution_id)
            elif write.method in SOFT_FAIL_WRITE_METHODS:
                try:
                    result = await getattr(client, write.method)(*args, **kwargs)
                except Exception as soft_exc:  # noqa: BLE001 - cosmetic write
                    logger.warning(
                        "[PIPELINE-REPLAY] write %s (%s) failed and was skipped: %s",
                        index, write.method, type(soft_exc).__name__,
                    )
                    if write.method.startswith("create_"):
                        remap[next_temp] = None
                        next_temp -= 1
                    _skip(index, write, "soft_failure", type(soft_exc).__name__)
                    continue
                if isinstance(result, dict) and result.get("ecm_reused"):
                    outcome.reused.append(index)
            else:
                result = await getattr(client, write.method)(*args, **kwargs)
            if write.method.startswith("create_"):
                real_id = result.get("id") if isinstance(result, dict) else None
                if real_id is None:
                    raise RuntimeError(f"{write.method} did not return an id")
                remap[next_temp] = int(real_id)
                next_temp -= 1
            results.append(result)
            completed.append((index, write, args, result))
    except (Exception, asyncio.CancelledError) as exc:
        # Compensation runs in its own task, awaited through shield (bead
        # hjtln.25). A cancelled replay must still undo what it already wrote.
        # On this uvicorn/Starlette stack a client disconnect does not cancel
        # a handler; event-loop teardown at shutdown does (and, before
        # /run/commit was exempted, the request timeout did). Under an anyio
        # cancel scope a cancelled task is re-cancelled at every await, so
        # compensation awaited inline would stop at its first Dispatcharr call.
        # The shield stops a cancellation of THIS task, first or repeated,
        # from reaching the compensation task; this task still ends on it.
        # ``outcome.compensation`` lets the caller record the result once the
        # compensation is done, even if this task has already gone.
        compensation = asyncio.ensure_future(
            _compensate_failed_replay(
                client, plan, exc, completed, remap,
                failed_index=failed_index, attempted=attempted,
                execution_id=execution_id,
            )
        )
        _COMPENSATION_TASKS.add(compensation)
        compensation.add_done_callback(_COMPENSATION_TASKS.discard)
        outcome.compensation = compensation
        report = await asyncio.shield(compensation)
        if isinstance(exc, asyncio.CancelledError):
            # Never turn a cancellation into an ordinary error: the canceller
            # (asyncio.timeout, an anyio scope) relies on seeing it.
            raise
        raise report from exc
    return results, remap


async def _compensate_failed_replay(
    client, plan: PipelineWritePlan, exc: BaseException,
    completed: list[tuple[int, PlannedWrite, list[Any], Any]],
    remap: dict[int, int | None], *, failed_index: int, attempted: bool,
    execution_id: int | None,
) -> PartialReplayError:
    """Undo a failed or cancelled replay's reversible writes; describe the rest.

    Returns (never raises) the :class:`PartialReplayError` the replay reports.
    """
    compensation_errors: list[str] = []
    if any(write.event_sync for write in plan.writes):
        from services.event_sync_cleanup import rollback_batch
        recovery = await rollback_batch(client, str(execution_id))
        if not recovery["success"]:
            compensation_errors.append(recovery["error"])
    # Best effort for reversible writes. Deletes and profile membership are
    # explicitly not recreated because upstream cannot preserve their IDs.
    for _, done, args, result in reversed(completed):
        if done.event_sync:
            continue
        try:
            if done.method == "create_channel":
                await client.delete_channel(result["id"])
            elif done.method == "create_channel_group":
                await client.delete_channel_group(result["id"])
            elif done.method == "update_channel" and args[0] > 0:
                before = plan.channel_preconditions.get(str(args[0]))
                if before:
                    if any(write.event_sync and write.event_sync["channel_id"] == args[0] for write in plan.writes):
                        compensation_errors.append(
                            f"update_channel:{args[0]} overlaps Event Sync recovery; full preimage refused"
                        )
                        continue
                    await client.update_channel(args[0], {
                        key: value for key, value in before.items() if key != "id"
                    })
        except Exception as compensation_exc:  # noqa: BLE001
            compensation_errors.append(
                _safe_compensation_error(done.method, compensation_exc)
            )
    completed_targets = [
        describe_write_target(
            item[1], item[0], remap,
            created_id=(
                item[3].get("id") if item[1].method.startswith("create_")
                and isinstance(item[3], dict) else None
            ),
        )
        for item in completed
    ]
    failed_write = (
        describe_write_target(plan.writes[failed_index], failed_index, remap)
        if failed_index < len(plan.writes) else ""
    )
    # Writes AFTER the failed one were never attempted. The failed write
    # itself is classified separately (rejected vs unknown), never as
    # "not applied": a lost response may have landed upstream. A write
    # interrupted by a cancellation is "unknown": its call was in flight.
    not_applied = [
        describe_write_target(write, position, remap)
        for position, write in enumerate(plan.writes)
        if position > failed_index
    ]
    rejected = (not attempted) or _failure_precludes_mutation(exc)
    return PartialReplayError(
        failed_index, completed_targets, compensation_errors,
        failed_write=failed_write,
        not_applied=not_applied,
        failed_outcome=FAILED_OUTCOME_REJECTED if rejected else FAILED_OUTCOME_UNKNOWN,
        pre_mutation=(not completed and not compensation_errors and rejected),
    )


def journal_entries_for_plan(
    plan: PipelineWritePlan, remap: dict[int, int | None], execution_id: int,
    outcome: ReplayOutcome | None = None,
) -> list[dict[str, Any]]:
    """Build target-specific audit rows for every replayed mutation semantic.

    Writes the replay skipped, and creates that resolved an existing upstream
    row instead of creating one, mutated nothing and get no success row
    (PR #1014 review item 3). Payload fields that referenced a skipped create
    are omitted, mirroring what was actually sent.
    """
    entries: list[dict[str, Any]] = []
    skipped_indices = {entry["index"] for entry in (outcome.skipped if outcome else [])}
    reused_indices = set(outcome.reused) if outcome else set()

    def without_skipped_refs(payload: Any) -> Any:
        if isinstance(payload, dict):
            return {
                key: value for key, value in payload.items()
                if not (isinstance(value, int) and value < 0 and remap.get(value, value) is None)
            }
        return payload
    def append(action: str, entity_id: Any, name: Any, before: Any, after: Any, description: str):
        entries.append({
            "category": "auto_creation", "action_type": action,
            "entity_id": entity_id, "entity_name": name,
            "description": description, "before_value": before,
            "after_value": after, "user_initiated": False,
            "mutation_source": "auto_creation", "batch_id": str(execution_id),
        })

    next_temp = -1
    # A channel can be updated several times in one replay. Provenance must
    # describe each transition, not repeatedly compare every write with the
    # pre-run snapshot.
    shadow = {
        int(channel_id): copy.deepcopy(value)
        for channel_id, value in plan.channel_preconditions.items()
    }
    for index, write in enumerate(plan.writes):
        if write.event_sync:
            # Already durably journaled at real replay, not reconstructed.
            continue
        method = write.method
        if method.startswith("create_"):
            entity_id = remap.get(next_temp, next_temp)
            next_temp -= 1
            if index in skipped_indices or entity_id is None or index in reused_indices:
                # Skipped (nothing created) or reused (an existing row was
                # resolved): no mutation happened, so no success row.
                continue
            payload = write.args[0] if write.args else {}
            append(method, entity_id, payload.get("name") if isinstance(payload, dict) else str(payload),
                   None, payload, f"Planned pipeline executed {method} for {entity_id}")
            if method == "create_channel" and isinstance(payload, dict):
                shadow[entity_id] = {"id": entity_id, **copy.deepcopy(payload)}
            continue
        if method == "assign_channel_numbers":
            starting_number = write.args[1]
            for index, channel_id in enumerate(write.args[0]):
                resolved_id = remap.get(channel_id, channel_id)
                before_channel = shadow.setdefault(resolved_id, {})
                old_number = before_channel.get("channel_number")
                new_number = (
                    starting_number + index if starting_number is not None else None
                )
                append("assign_channel_number", resolved_id, before_channel.get("name"),
                       {"channel_number": old_number}, {"channel_number": new_number},
                       "Planned pipeline assigned channel number")
                before_channel["channel_number"] = new_number
            continue
        if method == "update_profile_channel":
            profile_id, raw_id, payload = write.args
            channel_id = remap.get(raw_id, raw_id)
            append("assign_channel_profile", channel_id, None,
                   {"profile_id": profile_id}, payload,
                   f"Planned pipeline updated profile {profile_id} membership")
            continue
        if index in skipped_indices:
            continue
        raw_id = write.args[0] if write.args else None
        entity_id = remap.get(raw_id, raw_id)
        before = copy.deepcopy(shadow.get(entity_id, plan.channel_preconditions.get(str(raw_id), {})))
        payload = write.args[1] if len(write.args) > 1 else None
        payload = without_skipped_refs(payload)
        if method == "update_channel" and isinstance(payload, dict) and "streams" in payload:
            old_streams = set(before.get("streams", []) or [])
            new_streams = set(payload.get("streams", []) or [])
            for stream_id in sorted(new_streams - old_streams):
                append("merge_stream", entity_id, before.get("name"),
                       {"stream_ids": sorted(old_streams)}, {"stream_id": stream_id},
                       f"Planned pipeline attached stream {stream_id} to channel {entity_id}")
            # ``stream_ids`` is the ordered list the stream was removed from,
            # so a rollback can put it back in its place (bead hjtln.9).
            ordered_before = list(before.get("streams", []) or [])
            for stream_id in sorted(old_streams - new_streams):
                append("remove_stream", entity_id, before.get("name"),
                       {"stream_id": stream_id, "stream_ids": ordered_before},
                       {"stream_ids": sorted(new_streams)},
                       f"Planned pipeline removed stream {stream_id} from channel {entity_id}")
            remaining = {key: value for key, value in payload.items() if key != "streams"}
            if remaining:
                append(method, entity_id, before.get("name"), before, remaining,
                       f"Planned pipeline updated channel {entity_id}")
        else:
            append(method, entity_id, before.get("name"), before, payload,
                   f"Planned pipeline executed {method} for {entity_id}")
        if method == "update_channel" and isinstance(payload, dict):
            updated = copy.deepcopy(before)
            updated.update(copy.deepcopy(payload))
            shadow[entity_id] = updated
        elif method == "delete_channel":
            shadow.pop(entity_id, None)
    return entries

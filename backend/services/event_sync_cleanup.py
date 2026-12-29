"""Rule-owned, cross-account Event Sync detaches and their surgical inverse.

HTTP is outside SQLite transactions. List PATCH has no upstream CAS: a fresh
read narrows, but cannot eliminate, the race with external writers.
"""
from contextlib import contextmanager
from datetime import datetime
import json
import logging
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from database import get_database_url
from config import get_settings
from models import ChannelPipelineRule, JournalEntry
from services import event_sync_staleness
from services.event_sync_exclusion_store import load_exclusion_keys
from services.event_sync_preflight import (
    CHECK_GROUP_SETTINGS_FOUND, check_event_sync_group_settings, native_source_group_ids,
    resolve_effective_master_group_id,
)
from services.event_sync_resolver import (
    SecondaryStream, build_master_name_to_id, resolve_event_sync,
)
from services.event_sync_review_store import load_review_decisions

logger = logging.getLogger(__name__)


class UncertainMutationError(RuntimeError):
    """PATCH started, but its outcome could not be confirmed."""


class PendingChangeError(RuntimeError):
    """Another Event Sync change on the channel is still unresolved."""


#: Why the rollback could not resolve a change the run left uncertain (bead
#: dhjgy), as ``uncertainReason`` on its ``streams_not_restored`` line. A
#: retry can succeed after the first three; after the others it would stop
#: at the same change.
RETRYABLE_UNCERTAIN_REASONS = frozenset({
    "fresh_read_failed",       # the channel or stream could not be read
    "verification_mismatch",   # the read-back did not show the pre-run state
    "write_failed",            # Dispatcharr or the journal write failed
})
UNCERTAIN_REASONS = RETRYABLE_UNCERTAIN_REASONS | {
    "identity_changed",        # the channel or stream is no longer the one the run changed
    "native_protected",        # removing the stream would detach a native stream
    "change_pending",          # another unresolved change on the channel blocks writes
    "unresolvable",            # the journal does not describe an inverse
}


class _Unresolved(Exception):
    """The inverse of one change stopped for ``reason`` (bead dhjgy)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@contextmanager
def _session():
    # StaticPool readers may roll back a shared DBAPI connection. Keep these
    # durable intent transactions private (the mapping writer uses this pattern).
    engine = create_engine(get_database_url(), poolclass=NullPool)
    try:
        with Session(engine, expire_on_commit=False) as session:
            yield session
    finally:
        engine.dispose()


def valid_id(value):
    return type(value) is int and 0 < value <= 9223372036854775807


def _uuid(value):
    try:
        return str(UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def native_guard(channel: dict, stream: dict, native_groups) -> str | None:
    """Reason a stream must stay attached as native, or None.

    Native means Dispatcharr auto-sync put it there: a stream from the
    channel's owner account AND from an auto-sync source group
    (``native_source_group_ids``). A same-account stream from a secondary
    group is an ordinary Event Sync attachment, left to the ownership proof
    (GH #1155). Unknown groups fail closed.
    """
    if channel.get("auto_created") is not True:
        return "native_auto_created_required"
    if not valid_id(channel.get("auto_created_by")):
        return "native_owner_unknown"
    if not valid_id(stream.get("m3u_account")):
        return "stream_account_unknown"
    if channel["auto_created_by"] != stream["m3u_account"]:
        return None
    if (not isinstance(native_groups, list) or not native_groups
            or any(not valid_id(gid) for gid in native_groups)):
        return "native_groups_unknown"
    if not valid_id(stream.get("channel_group")):
        return "stream_group_unknown"
    if stream["channel_group"] in native_groups:
        return "same_account_protected"
    return None


def _same_account(channel: dict, stream: dict) -> bool:
    return (valid_id(channel.get("auto_created_by")) and valid_id(stream.get("m3u_account"))
            and channel["auto_created_by"] == stream["m3u_account"])


async def _native_groups_for(client, channel: dict, stream: dict, config: dict,
                             all_settings: dict | None = None):
    """Native source groups for a same-account stream; None (no read) otherwise.

    native_guard never consults the groups for a cross-account stream, so a
    settings outage must not block that stream's detach or rollback.
    """
    if not _same_account(channel, stream):
        return None
    if all_settings is None:
        all_settings = await client.get_all_m3u_group_settings()
    return native_source_group_ids(
        all_settings, await client.get_m3u_group_settings_by_provider(),
        config.get("master_group_id"), channel["auto_created_by"],
    )


def _ids(channel):
    raw = channel.get("streams")
    if not isinstance(raw, list):
        raise ValueError("channel memberships unavailable")
    ids = [s.get("id") if isinstance(s, dict) else s for s in raw]
    if any(not valid_id(s) for s in ids) or len(set(ids)) != len(ids):
        raise ValueError("channel membership identity uncertain")
    return ids


def rule_identity(rule_id: int) -> dict:
    if not valid_id(rule_id):
        raise ValueError("rule identity unavailable")
    with _session() as session:
        rule = session.get(ChannelPipelineRule, rule_id)
        if rule is None or not rule.is_event_sync() or not isinstance(rule.created_at, datetime):
            raise ValueError("rule creation identity unavailable")
        return {"rule_id": rule_id, "rule_created_at": rule.created_at.isoformat()}


async def _pages(fetch, **kwargs):
    rows = []
    seen = set()
    for page in range(1, 101):
        response = await fetch(page=page, page_size=500, **kwargs)
        if isinstance(response, list):
            batch, more, count = response, False, len(response)
        elif isinstance(response, dict) and isinstance(response.get("results"), list):
            batch, more, count = response["results"], response.get("next"), response.get("count")
            if "next" not in response or type(count) is not int or count < 0:
                raise ValueError("incomplete page metadata")
        else:
            raise ValueError("malformed page")
        for row in batch:
            if not isinstance(row, dict) or not valid_id(row.get("id")) or row["id"] in seen:
                raise ValueError("malformed or duplicate page identity")
            seen.add(row["id"])
        rows.extend(batch)
        if len(rows) > 50000 or more and not batch:
            raise ValueError("truncated or stalled pagination")
        if not more:
            if count != len(rows):
                raise ValueError("incomplete page count")
            return rows
    raise ValueError("truncated pagination")


def _history(channel_id):
    # Existing idx_journal_entity narrows this read; no arbitrary 1000-row cap.
    with _session() as session:
        rows = session.query(JournalEntry).filter(
            JournalEntry.category == "event_sync", JournalEntry.entity_id == channel_id,
        ).order_by(JournalEntry.id).all()
        return [(r.id, r.action_type, json.loads(r.before_value or "{}"),
                 json.loads(r.after_value or "{}")) for r in rows]


async def plan_cleanup(client, rule_id: int, config: dict) -> dict:
    plan = {"decisions": [], "operations": [], "error": None}
    if config.get("detach_stale_streams") is not True:
        return plan
    try:
        identity = rule_identity(rule_id)
        # The attach scorer deliberately falls back on settings failure. A
        # destructive decision must instead load explicitly and fail closed.
        aliases = get_settings().event_sync_team_aliases
        if not isinstance(aliases, list) or any(
            not isinstance(group, dict) or not isinstance(group.get("terms"), list)
            or any(not isinstance(term, str) for term in group["terms"])
            for group in aliases
        ):
            raise ValueError("team alias settings unavailable")
        aliases = [group["terms"] for group in aliases]
        with _session() as session:
            decisions = load_review_decisions(session, rule_id)
            exclusions = load_exclusion_keys(session, rule_id)
        settings = await client.get_all_m3u_group_settings()
        if not isinstance(settings, dict):
            raise ValueError("group settings unavailable")
        preflight = await check_event_sync_group_settings(client, config, all_settings=settings)
        if any(failure["check"] == CHECK_GROUP_SETTINGS_FOUND for failure in preflight["failures"]):
            plan["error"] = "configured_group_settings_unavailable"
            return plan
        group = resolve_effective_master_group_id(settings, config["master_group_id"])
        channels = await _pages(client.get_channels, channel_group=group)
        if any(ch.get("channel_group_id") != group for ch in channels):
            raise ValueError("master group identity uncertain")
        scopes = config.get("secondary") or [
            {"group_id": gid, "m3u_account_id": None} for gid in config["secondary_group_ids"]
        ]
        if config.get("include_master_group_streams"):
            scopes = [*scopes, {"group_id": config["master_group_id"], "m3u_account_id": None}]
        accounts = await client.get_m3u_accounts()
        if not isinstance(accounts, list) or any(not valid_id(a.get("id")) for a in accounts):
            raise ValueError("accounts unavailable")
        account_ids = {account["id"] for account in accounts}
        stale = event_sync_staleness.previous_day_names(
            [a["id"] for a in accounts], event_sync_staleness.local_midnight_utc(),
        )
        streams = {}
        names = {}
        for scope in scopes:
            gid = scope["group_id"]
            names[gid] = await client._channel_group_name_for_id(gid)
            if not names[gid]:
                raise ValueError("configured group unavailable")
            rows = await _pages(client.get_streams, channel_group_name=names[gid],
                                m3u_account=scope.get("m3u_account_id"))
            for row in rows:
                if not isinstance(row.get("name"), str) or not row["name"]:
                    raise ValueError("stream name unavailable")
                if row.get("channel_group") != gid:
                    raise ValueError("stream group identity uncertain")
                if scope.get("m3u_account_id") is not None and row.get("m3u_account") != scope["m3u_account_id"]:
                    raise ValueError("stream scope identity uncertain")
                if row["id"] in streams and streams[row["id"]] != row:
                    raise ValueError("stream identity changed during pagination")
                streams[row["id"]] = row
        master_names = await build_master_name_to_id(
            channels, client, bool(config.get("parse_master_from_stream")),
        )
        native_by_owner = {}
        for channel in channels:
            cid = channel["id"]
            history = _history(cid)
            pending = any(after.get("state") in {"intent", "uncertain"} for _, _, _, after in history)
            for sid in _ids(channel):
                row = {"channel_id": cid, "channel_name": channel.get("name"),
                       "stream_id": sid, "decision": "preserve", "reason": "ownership_unknown_or_expired"}
                plan["decisions"].append(row)
                fetched = await client.get_streams_by_ids([sid])
                if not isinstance(fetched, list) or len(fetched) != 1 or fetched[0].get("id") != sid:
                    row["reason"] = "stream_identity_unavailable"
                    continue
                stream = fetched[0]
                native_groups = None
                if _same_account(channel, stream):
                    owner = channel["auto_created_by"]
                    if owner not in native_by_owner:  # one per-provider read per owner per plan
                        native_by_owner[owner] = await _native_groups_for(
                            client, channel, stream, config, settings)
                    native_groups = native_by_owner[owner]
                reason = native_guard(channel, stream, native_groups)
                if reason:
                    row["reason"] = reason
                    continue
                if channel["auto_created_by"] not in account_ids or stream["m3u_account"] not in account_ids:
                    row["reason"] = "account_identity_unavailable"
                    continue
                uuid = _uuid(channel.get("uuid"))
                if not uuid:
                    row["reason"] = "channel_identity_unknown"
                    continue
                if pending:
                    row["reason"] = "uncertain_prior_mutation"
                    continue
                proof = None
                for _, action, before, after in history:
                    operation = after.get("operation", {})
                    if operation.get("stream_id") == sid:
                        if after.get("state") == "cancelled":
                            continue
                        proof = None
                        preimage = before.get("stream_ids") if isinstance(before, dict) else None
                        if (not isinstance(preimage, list) or any(not valid_id(s) for s in preimage)
                                or len(set(preimage)) != len(preimage)):
                            row["reason"] = "ownership_preimage_missing_or_invalid"
                            continue
                        if (action == "merge_stream" and after.get("state") == "confirmed"
                                and after.get("version") == 1 and sid not in preimage
                                and sid in after.get("stream_ids", [])):
                            proof = operation
                if (not proof or any(proof.get(k) != v for k, v in identity.items())
                        or proof.get("channel_uuid") != uuid
                        or proof.get("stream_account") != stream.get("m3u_account")):
                    continue
                gid = stream.get("channel_group")
                if not valid_id(gid) or not isinstance(stream.get("name"), str):
                    row["reason"] = "stream_identity_unknown"
                    continue
                secondary = SecondaryStream(
                    name=stream["name"], group_id=gid, stream_id=sid,
                    provider_id=stream["m3u_account"],
                    name_seen_before_today=event_sync_staleness.name_seen_before_today(
                        stale, stream["m3u_account"], names.get(gid), stream["name"],
                    ),
                )
                resolved = resolve_event_sync(config, sorted(master_names), [secondary],
                                              decisions=decisions, exclusions=exclusions, team_aliases=aliases)
                own_names = [name for name, mid in master_names.items() if mid == cid]
                if (not own_names or any(name in resolved.unparsed_master_names for name in own_names)
                        or len(resolved.resolved) != 1):
                    row["reason"] = "master_identity_or_matching_unavailable"
                    continue
                result = resolved.resolved[0]
                if result.disposition in {"ambiguous", "parse_failed"}:
                    row["reason"] = "matching_" + result.disposition
                    continue
                if result.disposition not in {"would_attach", "unmatched", "excluded_by_operator"}:
                    row["reason"] = "matching_unknown"
                    continue
                in_scope = any(gid == s["group_id"] and s.get("m3u_account_id") in
                               (None, stream["m3u_account"]) for s in scopes)
                if in_scope and (sid not in streams or any(
                    streams[sid].get(key) != stream.get(key) for key in ("name", "channel_group", "m3u_account")
                )):
                    row["reason"] = "stream_changed_or_missing_from_scope_read"
                    continue
                if (in_scope and result.best is not None
                        and master_names.get(result.best.master_name) == cid):
                    row["reason"] = "still_matches"
                    continue
                row.update(decision="would_detach", reason="no_longer_matches_current_rule")
                plan["operations"].append({**identity, "channel_id": cid, "channel_uuid": uuid,
                                           "stream_id": sid, "stream_account": stream["m3u_account"],
                                           "stream_group": gid,
                                           "action": "detach", "config": config,
                                           "channel_name": channel.get("name"), "stream_name": stream["name"],
                                           "owner_account": channel["auto_created_by"], "master_group": group,
                                           "native_groups": native_groups,
                                           "master_identity_name": next(name for name, mid in master_names.items() if mid == cid)})
    except Exception as error:
        logger.warning("[EVENT-SYNC] Cleanup evaluation incomplete: %s", error)
        plan["operations"] = []
        plan["error"] = "incomplete_cleanup_evaluation"
        for row in plan["decisions"]:
            row.update(decision="preserve", reason="incomplete_cleanup_evaluation")
    return plan


def write_intent(operation: dict, batch_id: str, channel: dict, before: list, after: list,
                 resolving: int | None = None) -> int:
    """Record the intent of one Event Sync write before it is sent.

    Refuses while any Event Sync change on the channel is pending, except
    ``resolving``: the run's own uncertain change whose inverse this intent
    is (bead dhjgy).
    """
    with _session() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        if not str(batch_id).startswith("undo:"):
            from channel_pipeline_schema import validate_event_sync_config
            rule = session.get(ChannelPipelineRule, operation["rule_id"])
            current = rule.get_event_sync_config() if rule is not None else None
            expected = json.loads(json.dumps(operation["config"]))
            if (rule is None or not rule.enabled or current is None
                    or rule.created_at.isoformat() != operation["rule_created_at"]
                    or validate_event_sync_config(current) or validate_event_sync_config(expected)
                    or current != expected):
                raise ValueError("rule configuration or identity changed before intent")
        pending = session.query(JournalEntry).filter(
            JournalEntry.category == "event_sync", JournalEntry.entity_id == channel["id"],
            JournalEntry.id != (resolving or 0),
        ).all()
        if any(json.loads(row.after_value or "{}").get("state") in {"intent", "uncertain"} for row in pending):
            raise PendingChangeError("uncertain prior Event Sync mutation blocks further writes")
        entry = JournalEntry(
            category="event_sync", action_type="merge_stream" if operation["action"] == "attach" else "detach_stream",
            entity_id=channel["id"], entity_name=channel.get("name") or str(channel["id"]),
            description=f"Event Sync {operation['action']} stream {operation['stream_id']}: intent",
            before_value=json.dumps({"stream_ids": before}),
            after_value=json.dumps({"version": 1, "state": "intent", "operation": operation, "stream_ids": after}),
            batch_id=str(batch_id), user_initiated=False, mutation_source="auto_creation",
        )
        session.add(entry)
        session.commit()
        return entry.id


def _outcome(entry_id: int, state: str):
    with _session() as session:
        entry = session.get(JournalEntry, entry_id)
        if entry is None:
            raise RuntimeError("cleanup intent disappeared")
        data = json.loads(entry.after_value)
        data["state"] = state
        entry.after_value = json.dumps(data)
        entry.description = f"Event Sync {data['operation']['action']} stream {data['operation']['stream_id']}: {state}"
        session.commit()


async def apply_change(client, operation: dict, batch_id: str) -> dict:
    if not batch_id or any(not valid_id(operation.get(k)) for k in ("rule_id", "channel_id", "stream_id", "stream_account")):
        raise ValueError("mutation identity unavailable")
    if any(operation.get(k) != v for k, v in rule_identity(operation["rule_id"]).items()):
        raise ValueError("rule identity changed")
    if operation["action"] == "detach":
        plan = await plan_cleanup(client, operation["rule_id"], operation["config"])
        if operation not in plan["operations"]:
            raise ValueError("cleanup decision changed or incomplete")
    elif operation["action"] != "attach":
        raise ValueError("unknown Event Sync operation")
    channel = await client.get_channel(operation["channel_id"])
    if (not valid_id(channel.get("id")) or channel["id"] != operation["channel_id"]
            or _uuid(channel.get("uuid")) != operation.get("channel_uuid") or not _uuid(channel.get("uuid"))):
        raise ValueError("channel identity changed")
    streams = await client.get_streams_by_ids([operation["stream_id"]])
    if (not isinstance(streams, list) or len(streams) != 1 or not valid_id(streams[0].get("id"))
            or not valid_id(streams[0].get("m3u_account")) or streams[0].get("id") != operation["stream_id"]
            or streams[0].get("m3u_account") != operation["stream_account"]):
        raise ValueError("stream identity changed")
    # native_groups came from the re-plan just above: the operation matched it.
    if operation["action"] == "detach" and native_guard(channel, streams[0], operation.get("native_groups")):
        raise ValueError("native attachment protected")
    if operation["action"] == "detach" and (
        channel.get("name") != operation["channel_name"]
        or channel.get("auto_created_by") != operation["owner_account"]
        or channel.get("channel_group_id") != operation["master_group"]
        or streams[0].get("name") != operation["stream_name"]
        or streams[0].get("channel_group") != operation["stream_group"]
    ):
        raise ValueError("matching inputs changed immediately before mutation")
    if operation["action"] == "detach" and operation["config"].get("parse_master_from_stream"):
        current_identity = await build_master_name_to_id([channel], client, True)
        if current_identity.get(operation["master_identity_name"]) != channel["id"]:
            raise ValueError("master matching identity changed")
    before = _ids(channel)
    sid = operation["stream_id"]
    after = ([s for s in before if s != sid] if operation["action"] == "detach"
             else before if sid in before else [*before, sid])
    if before == after:
        return {"skipped": True, "channel": channel}
    entry_id = write_intent(operation, batch_id, channel, before, after)
    patch_started = False
    try:
        fresh = await client.get_channel(channel["id"])
        if any(fresh.get(key) != channel.get(key) for key in (
            "id", "uuid", "name", "channel_group_id", "auto_created", "auto_created_by",
        )):
            _outcome(entry_id, "cancelled")
            raise ValueError("channel identity changed after intent")
        fresh_streams = await client.get_streams_by_ids([sid])
        if (not isinstance(fresh_streams, list) or len(fresh_streams) != 1
                or not valid_id(fresh_streams[0].get("id")) or fresh_streams[0]["id"] != sid
                or not valid_id(fresh_streams[0].get("m3u_account"))
                or fresh_streams[0]["m3u_account"] != operation["stream_account"]):
            raise ValueError("stream identity changed after intent")
        if operation["action"] == "detach" and (
            native_guard(fresh, fresh_streams[0],
                         await _native_groups_for(client, fresh, fresh_streams[0], operation["config"]))
            or fresh_streams[0].get("name") != operation["stream_name"]
            or fresh_streams[0].get("channel_group") != operation["stream_group"]
        ):
            raise ValueError("stream authority or matching identity changed after intent")
        if operation["action"] == "detach" and operation["config"].get("parse_master_from_stream"):
            fresh_identity = await build_master_name_to_id([fresh], client, True)
            if fresh_identity.get(operation["master_identity_name"]) != channel["id"]:
                raise ValueError("master matching identity changed after intent")
        before = _ids(fresh)
        after = ([s for s in before if s != sid] if operation["action"] == "detach"
                 else before if sid in before else [*before, sid])
        if before == after:
            _outcome(entry_id, "cancelled")
            return {"skipped": True, "channel": fresh, "before": before}
        with _session() as session:
            intent = session.get(JournalEntry, entry_id)
            if intent is None:
                raise RuntimeError("intent unavailable")
            data = json.loads(intent.after_value)
            data["stream_ids"] = after
            intent.before_value = json.dumps({"stream_ids": before})
            intent.after_value = json.dumps(data)
            session.commit()
        patch_started = True
        await client.update_channel(channel["id"], {"streams": after})
        actual = await client.get_channel(channel["id"])
        if _uuid(actual.get("uuid")) != operation["channel_uuid"] or _ids(actual) != after:
            raise RuntimeError("upstream outcome not confirmed")
        _outcome(entry_id, "confirmed")
    except Exception as error:
        # The already-committed intent remains blocking even if this update fails.
        try:
            _outcome(entry_id, "uncertain" if patch_started else "cancelled")
        except Exception:
            logger.exception("[EVENT-SYNC] Could not record uncertain intent outcome")
        if patch_started:
            raise UncertainMutationError("Event Sync mutation outcome uncertain; further cleanup blocked") from error
        raise RuntimeError("Event Sync mutation cancelled before PATCH; reevaluate cleanup") from error
    return {"skipped": False, "channel": actual, "journal_id": entry_id, "before": before}


def _undo_batch(batch_id: str, rid: int) -> str:
    """The batch of the inverse a rollback writes for journal row ``rid``."""
    return f"undo:{batch_id}:{rid}"


def _resume_intent(undo_id: int, rid: int, channel: dict, before: list, after: list) -> None:
    """Point an inverse intent a failed rollback left at a fresh read.

    Like :func:`write_intent`, refuses while any other Event Sync change on
    the channel is pending; the change being inverted and its own inverse
    are the two rows this retry resolves.
    """
    with _session() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        pending = session.query(JournalEntry).filter(
            JournalEntry.category == "event_sync", JournalEntry.entity_id == channel["id"],
            JournalEntry.id.notin_([rid, undo_id]),
        ).all()
        if any(json.loads(row.after_value or "{}").get("state") in {"intent", "uncertain"} for row in pending):
            raise PendingChangeError("uncertain prior Event Sync mutation blocks further writes")
        intent = session.get(JournalEntry, undo_id)
        if intent is None:
            raise RuntimeError("intent unavailable")
        data = json.loads(intent.after_value)
        data.update(state="intent", stream_ids=after)
        intent.before_value = json.dumps({"stream_ids": before})
        intent.after_value = json.dumps(data)
        session.commit()


def _not_restored(entries: list, names: dict, uncertain: dict) -> list[dict]:
    """The run's changes a failed rollback left, newest first.

    One line per change not yet reverted, in the shape of the Channel
    Pipeline rollback's ``streams_not_restored`` (bead hjtln.34): a stream
    the run attached is ``remove_failed``, one it detached
    ``restore_failed``. A change in ``uncertain`` (journal id to reason or
    None) also carries ``uncertain`` True: one the run itself left
    uncertain, or the one the rollback stopped at without inverting it.
    When the rollback tried and could not resolve it, ``uncertainReason``
    says why (bead dhjgy, :data:`UNCERTAIN_REASONS`).
    """
    lines = []
    for rid, data in entries:
        if data.get("state") == "reverted":
            continue
        op = data.get("operation") or {}
        line = {
            "channelId": op.get("channel_id"), "channelName": names.get(rid),
            "streamId": op.get("stream_id"),
            "reason": "remove_failed" if op.get("action") == "attach" else "restore_failed",
        }
        if rid in uncertain:
            line["uncertain"] = True
            if uncertain[rid]:
                line["uncertainReason"] = uncertain[rid]
        lines.append(line)
    return lines


#: Marks an inverse that resolves a change the run left uncertain (bead
#: dhjgy), so that change stays out of the journal count after it is
#: reverted, as the run's saved changes never held it.
_RESOLVES_RUN_UNCERTAIN = "resolves_run_uncertain"

#: Stage of one inverse at which an unexpected error stopped it, to reason.
_STAGE_REASONS = {
    "read": "fresh_read_failed",
    "intent": "write_failed",
    "write": "write_failed",
    "verify": "fresh_read_failed",
    "record": "write_failed",
}


async def rollback_batch(client, batch_id: str, expected_count: int | None = None,
                         resolve_uncertain: bool = False) -> dict:
    """Invert a run's Event Sync changes, newest first, stopping at the first
    that fails.

    A failed attempt after the history was read returns
    ``streams_not_restored``: every change not reverted. A retry resumes an
    inverse an earlier attempt started (bead hjtln.34): the inverse removes,
    or puts back, one stream id on a fresh read, and a read-back confirms
    it, so the retry reaches the same state whether or not the earlier
    write landed.

    A change the run itself left uncertain (its write's outcome unknown) is
    inverted the same way when ``resolve_uncertain`` is set (bead dhjgy):
    the inverse restores the stream's pre-run state whatever the run's
    write did, and the change is marked reverted only once a read confirms
    that state. Until then it stays uncertain, which keeps refusing later
    Event Sync writes on its channel, and an attempt that cannot resolve it
    stops with ``uncertain_cleanup_unresolved`` and ``uncertain_reason``.
    Without ``resolve_uncertain`` (the prepared-plan replay compensation,
    which runs while the failed write may still land) the attempt stops
    there with ``uncertain_cleanup_outcome``, as does any change whose
    journal describes no inverse.

    ``expected_count`` is the number of changes the run saved. Those are
    the changes it confirmed, so the changes it left uncertain are not
    counted against it.

    A ``cancelled`` change (its intent was written, its write never sent)
    is skipped, listed nowhere and not counted (bead oydgj). A journal that
    holds only cancelled changes has nothing to undo.
    """
    try:
        with _session() as session:
            rows = session.query(JournalEntry).filter(
                JournalEntry.category == "event_sync", JournalEntry.batch_id == str(batch_id),
            ).order_by(JournalEntry.id.desc()).all()
            entries = [(r.id, json.loads(r.after_value or "{}")) for r in rows]
            names = {r.id: r.entity_name for r in rows}
            undo_rows = session.query(JournalEntry).filter(
                JournalEntry.category == "event_sync",
                JournalEntry.batch_id.like(f"undo:{batch_id}:%"),
            ).all()
            undos: dict[str, list] = {}
            for row in undo_rows:
                undos.setdefault(row.batch_id, []).append(
                    (row.id, json.loads(row.after_value or "{}")),
                )
        entries = [(rid, data) for rid, data in entries if data.get("version") == 1]
    except Exception:
        logger.exception("[EVENT-SYNC] Recovery history unavailable")
        return {"success": False, "error": "cleanup_history_unavailable"}
    # A cancelled change was never sent (apply_change cancels only before
    # its PATCH), so it has nothing to undo and is not among the saved
    # changes (bead oydgj).
    cancelled = [rid for rid, data in entries if data.get("state") == "cancelled"]
    entries = [(rid, data) for rid, data in entries if data.get("state") != "cancelled"]
    def own_inverse(rid: int) -> list:
        return undos.get(_undo_batch(batch_id, rid), [])

    def left_uncertain_by_run(rid: int, data: dict) -> bool:
        # The rollback writes its inverse intent before it marks a change
        # uncertain, so an open change with no inverse row is the run's. One
        # whose inverse carries the marker was the run's before it resolved.
        own = own_inverse(rid)
        if not own:
            return data.get("state") in {"intent", "uncertain"}
        return len(own) == 1 and (own[0][1].get("operation") or {}).get(_RESOLVES_RUN_UNCERTAIN) is True

    run_uncertain = {rid for rid, data in entries if left_uncertain_by_run(rid, data)}
    saved = len(entries) - len(run_uncertain)
    if expected_count is not None and saved != expected_count:
        return {"success": False, "error": "cleanup_history_incomplete_or_expired",
                "journal_count": saved}
    if not entries and not cancelled:
        return {"success": False, "error": "cleanup_history_missing_or_expired"}
    touched = 0
    reverted: set[int] = set()

    def failed(error: str, stop: int | None = None, reason: str | None = None) -> dict:
        left = [(i, {**d, "state": "reverted"} if i in reverted else d) for i, d in entries]
        flags = {rid: None for rid in run_uncertain}
        if stop is not None:
            flags[stop] = reason
        result = {
            "success": False, "error": error, "entities_restored": touched,
            "streams_not_restored": _not_restored(left, names, flags),
        }
        if reason:
            result["uncertain_reason"] = reason
        return result

    for rid, data in entries:
        if data.get("state") == "reverted":
            continue
        own = own_inverse(rid)
        by_run = rid in run_uncertain
        if by_run and not resolve_uncertain:
            return failed("uncertain_cleanup_outcome", stop=rid)
        # An inverse this rollback started and did not finish: its intent is
        # still open, or it was confirmed but the change was not marked
        # reverted after it. A run-left change can still read "intent" if
        # marking it uncertain failed after its inverse intent was written.
        resume = (len(own) == 1 and own[0][1].get("state") in {"intent", "reverted"}
                  and (data.get("state") in {"confirmed", "uncertain"}
                       or (by_run and data.get("state") == "intent")))
        fresh = not own and (data.get("state") == "confirmed" or by_run)
        if not resume and not fresh:
            return failed("uncertain_cleanup_outcome", stop=rid,
                          reason="unresolvable" if resolve_uncertain else None)
        try:
            touched += await _invert_one(client, batch_id, rid, data, own if resume else None, by_run)
            reverted.add(rid)
        except Exception as error:
            reason = getattr(error, "reason", None) or "write_failed"
            if by_run:
                logger.warning("[EVENT-SYNC] Change %s the run left uncertain is still "
                               "unresolved: %s", rid, reason)
                return failed("uncertain_cleanup_unresolved", stop=rid, reason=reason)
            logger.warning("[EVENT-SYNC] Surgical cleanup rollback failed: %s", reason)
            return failed("cleanup_rollback_failed")
    return {"success": True, "surgical_unmerge": True, "entities_removed": 0, "entities_restored": touched}


async def _invert_one(client, batch_id: str, rid: int, data: dict, resume: list | None,
                      by_run: bool) -> int:
    """Invert journal row ``rid`` on a fresh read; return the writes made (0 or 1).

    ``resume`` is the inverse row an earlier attempt left, if any. Raises
    :class:`_Unresolved` naming why the inverse stopped; the change is
    marked reverted only after a read shows the pre-run state.
    """
    stage = "read"
    try:
        op = data["operation"]
        if not isinstance(op, dict) or any(
            not valid_id(op.get(k)) for k in ("channel_id", "stream_id", "stream_account", "rule_id")
        ):
            raise _Unresolved("unresolvable")
        channel = await client.get_channel(op["channel_id"])
        if not isinstance(channel, dict) or not valid_id(channel.get("id")) or not _uuid(channel.get("uuid")):
            raise ValueError("channel read unusable")
        if channel["id"] != op["channel_id"] or _uuid(channel["uuid"]) != op["channel_uuid"]:
            raise _Unresolved("identity_changed")
        streams = await client.get_streams_by_ids([op["stream_id"]])
        if not isinstance(streams, list):
            raise ValueError("stream read unusable")
        if (len(streams) != 1 or not valid_id(streams[0].get("id")) or not valid_id(streams[0].get("m3u_account"))
                or streams[0].get("id") != op["stream_id"] or streams[0].get("m3u_account") != op["stream_account"]):
            raise _Unresolved("identity_changed")
        before = _ids(channel)
        sid = op["stream_id"]
        if op["action"] == "attach":
            # Same rule as cleanup, so rollback never detaches a native stream.
            if native_guard(channel, streams[0],
                            await _native_groups_for(client, channel, streams[0], op["config"])):
                raise _Unresolved("native_protected")
            after = [s for s in before if s != sid]
        elif op["action"] == "detach":
            after = before if sid in before else [*before, sid]
        else:
            raise _Unresolved("unresolvable")
        # Persist inverse intent in a separate batch so retry never inverts
        # an inverse. A retry reuses the intent an earlier attempt left
        # and recomputes it from this read; it never guesses an outcome.
        stage = "intent"
        if resume:
            undo_id = resume[0][0]
            _resume_intent(undo_id, rid, channel, before, after)
        else:
            undo = {**op, "action": "detach" if op["action"] == "attach" else "attach"}
            if by_run:
                undo[_RESOLVES_RUN_UNCERTAIN] = True
            undo_id = write_intent(undo, _undo_batch(batch_id, rid), channel, before, after,
                                   resolving=rid if by_run else None)
        stage = "record"
        _outcome(rid, "uncertain")
        written = 0
        if after != before:
            stage = "write"
            await client.update_channel(channel["id"], {"streams": after})
            stage = "verify"
            actual = await client.get_channel(channel["id"])
            if _uuid(actual.get("uuid")) != op["channel_uuid"] or _ids(actual) != after:
                raise _Unresolved("verification_mismatch")
            written = 1
        # With no write, the fresh read above already shows the pre-run state.
        stage = "record"
        _outcome(undo_id, "reverted")
        _outcome(rid, "reverted")
        return written
    except _Unresolved:
        raise
    except PendingChangeError as error:
        raise _Unresolved("change_pending") from error
    except Exception as error:
        logger.exception("[EVENT-SYNC] Surgical cleanup rollback step failed (%s)", stage)
        raise _Unresolved(_STAGE_REASONS[stage]) from error

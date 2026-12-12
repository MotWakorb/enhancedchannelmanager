"""Event Sync pre-flight checks (bead enhancedchannelmanager-ti939.1.3).

Verifies the Dispatcharr-side preconditions of an event_sync rule BEFORE a
preview (Phase 1A) or run (Phase 1B) executes:

* the MASTER group has ``auto_channel_sync`` **ON** — Dispatcharr owns the
  master channels' lifecycle; with auto-sync off no master channels exist
  and the whole feature silently matches nothing, so this must surface as
  an explicit failure in results rather than an empty preview;
* every SECONDARY group has ``auto_channel_sync`` **OFF** — a secondary
  with auto-sync on means Dispatcharr is creating duplicate channels from
  a group that event_sync treats as a pure stream source.
* every configured group is M3U-BACKED: present in some account's group
  settings directly, or (whole-group scope only) reachable as the Channel
  Group Override TARGET of an auto-synced group (``_build_override_maps``).
  For a whole-group MASTER this is an ownership constraint, not a lookup:
  Dispatcharr owns master-channel lifecycle from an auto-synced M3U group,
  so a hand-curated Dispatcharr channel group is not a supported master
  and the ``group_settings_found`` message says so. For a PROVIDER-SCOPED
  master the check consults only the selected ``(provider, group)`` row, so
  its message is scoped to that association and does not claim the group
  is absent from every account.

**READ-ONLY by contract.** This module inspects group settings via the
Dispatcharr client's ``get_all_m3u_group_settings()`` and must NEVER write
or toggle any Dispatcharr setting — guided toggles are a Phase 2 operator
convenience (epic ti939.3), and even then they are explicit operator
actions, never a side effect of a check. Unit tests pin this with a
client mock exposing only the read method.

Known edge (documented, not coded around): Dispatcharr channel groups are
GLOBAL BY NAME (bd-dgs64, config.py ~L104-117). ``get_all_m3u_group_settings``
collapses per-account settings to one entry per group ID, preferring an
entry with ``auto_channel_sync`` enabled — so a secondary group whose NAME
is also auto-synced by another account reads as auto_channel_sync ON here
and fails the secondary check. That is the correct surface: ANY account
auto-syncing that group ID means Dispatcharr is creating channels from it.
Real event groups are provider-distinct-named.
"""
from __future__ import annotations

import logging

from operator_names import name_phrase

logger = logging.getLogger(__name__)

# Machine-readable check identifiers (preview/run results contract).
CHECK_MASTER_AUTO_SYNC_ON = "master_auto_sync_on"
CHECK_SECONDARY_AUTO_SYNC_OFF = "secondary_auto_sync_off"
CHECK_GROUP_SETTINGS_FOUND = "group_settings_found"
# bead 2ey2y: rule-level WARNING id (surfaced in ``warnings``, never flips
# ``ok``) — the stale-dateless demote rail is enabled but has no snapshot
# data to act on, so it silently fails open.
CHECK_STALENESS_RAIL_SNAPSHOTS = "staleness_rail_snapshots"


def _build_override_maps(all_settings: dict) -> tuple[dict, dict]:
    """Resolve Dispatcharr Channel Group Override relationships (bead 6xxmp/override).

    A Channel Group Override never rewrites a STREAM's group, but auto-sync
    creates the CHANNELS into the override TARGET group, while the
    ``auto_channel_sync`` setting lives on the ORIGINAL (source) group
    (``custom_properties.group_override`` holds the target group ID — same
    shape ``routers/channel_groups.py`` reads for orphan detection). So an
    operator who points the master at their auto-synced provider group gets
    an EMPTY master set (its channels are in the target), and an operator who
    points it at the target hits a group with no direct M3U setting.

    Returns ``(target_to_source_setting, source_to_target_id)``:
    * ``target_to_source_setting``: override TARGET group id -> the source
      group's setting dict (preferring an ``auto_channel_sync``-ON source —
      that is the one actually creating channels into the target).
    * ``source_to_target_id``: source group id -> its override TARGET id.
    """
    target_to_source: dict[int, dict] = {}
    source_to_target: dict[int, int] = {}
    for gid, setting in all_settings.items():
        cp = setting.get("custom_properties")
        target = cp.get("group_override") if isinstance(cp, dict) else None
        if not isinstance(target, int):
            continue
        source_to_target[gid] = target
        existing = target_to_source.get(target)
        if existing is None or (
            setting.get("auto_channel_sync")
            and not existing.get("auto_channel_sync")
        ):
            target_to_source[target] = setting
    return target_to_source, source_to_target


def resolve_effective_master_group_id(
    all_settings: dict, master_group_id: int
) -> int:
    """Channel-group id where the master group's channels ACTUALLY live.

    Follows a Channel Group Override: if the configured master group is an
    override SOURCE (an auto-synced group whose channels Dispatcharr places
    in a different target group), the auto-created master channels live in
    that TARGET group — so callers must fetch/filter master channels by the
    returned id, not the raw ``master_group_id``. A group with no override
    resolves to itself; picking the target directly also resolves to itself.
    """
    _target_to_source, source_to_target = _build_override_maps(all_settings)
    return source_to_target.get(master_group_id, master_group_id)


def effective_group_resolver(all_settings: dict):
    """Return ``gid -> effective group id`` with the override maps built once.

    Same answer as :func:`resolve_effective_master_group_id`, for callers that
    resolve many group ids against one ``all_settings``. Calling that function
    per gid rebuilds the override maps every time, which is quadratic in the
    group count: about 4s of event-loop time at 2,358 groups (bead 3s8xh).
    """
    _target_to_source, source_to_target = _build_override_maps(all_settings)
    return lambda gid: source_to_target.get(gid, gid)


def resolve_master_stream_group_ids(
    all_settings: dict, master_group_id: int
) -> set[int]:
    """M3U group ids the master channels' auto-sync streams can carry.

    The inverse view of :func:`resolve_effective_master_group_id`: an
    override never rewrites a STREAM's group, so when the configured master
    is an override TARGET the auto-sync streams still sit in the override
    SOURCE group(s). Returns the raw ``master_group_id`` plus every source
    group whose override points at it. Used to identify a master channel's
    own auto-sync stream (bead g73sm).
    """
    _target_to_source, source_to_target = _build_override_maps(all_settings)
    group_ids = {master_group_id}
    group_ids.update(
        source for source, target in source_to_target.items()
        if target == master_group_id
    )
    return group_ids


def native_source_group_ids(
    all_settings: dict, by_provider: dict, master_group_id: int, owner_account: int,
) -> list[int]:
    """Stream groups whose owner-account streams are native auto-sync attachments.

    Dispatcharr auto-sync attaches a stream from the auto-synced M3U group to
    the channel it creates. A Channel Group Override moves the CHANNELS, never
    a stream's own group, and the rule may name either side of the override
    (the auto-synced source, or the target its channels land in). So the
    native set is the configured master group, its effective channel group,
    and every override source pointing into either.

    Overrides are per (account, group) in Dispatcharr, but ``all_settings``
    keeps one row per group, so the channel owner's own rows from
    ``by_provider`` (``get_m3u_group_settings_by_provider``) are merged in.
    Over-protecting a group only preserves a stream. Raises ``ValueError``
    when an identity is unavailable, so callers fail closed.
    """
    if (type(master_group_id) is not int or master_group_id <= 0
            or type(owner_account) is not int or owner_account <= 0
            or not isinstance(all_settings, dict) or not isinstance(by_provider, dict)):
        raise ValueError("master group identity unavailable")
    _target_to_source, collapsed = _build_override_maps(all_settings)
    if any(not isinstance(key, tuple) or len(key) != 2 for key in by_provider):
        raise ValueError("per-provider group settings unavailable")
    _owner_targets, owner = _build_override_maps(
        {gid: setting for (account, gid), setting in by_provider.items() if account == owner_account}
    )
    family = {master_group_id, collapsed.get(master_group_id, master_group_id),
              owner.get(master_group_id, master_group_id)}
    sources = {gid for mapping in (collapsed, owner)
               for gid, target in mapping.items() if target in family}
    return sorted(family | sources)


def _failure(
    *, group_id: int, role: str, check: str, expected: str, got: str,
    message: str, conflicting_rule: str | None = None,
) -> dict:
    """One pre-flight failure entry (teaching shape: expected/got/message).

    ``conflicting_rule`` (bead yjchp): the name of ANOTHER enabled
    event_sync rule whose MASTER group is the failing group — present only
    on cross-rule ``secondary_auto_sync_off`` failures, so the UI can link
    the two rules. Omitted (not null-valued) otherwise to keep the
    long-standing failure shape byte-identical for every other failure.
    """
    failure = {
        "group_id": group_id,
        "role": role,
        "check": check,
        "expected": expected,
        "got": got,
        "message": message,
    }
    if conflicting_rule is not None:
        failure["conflicting_rule"] = conflicting_rule
    return failure


def build_event_sync_master_rule_lookup(
    rules, *, exclude_rule_id: int | None = None
) -> dict[int, str]:
    """Map master_group_id -> rule name for ENABLED event_sync rules.

    Cross-rule context for :func:`check_event_sync_group_settings` (bead
    yjchp): when rule A lists a group as a SECONDARY while that same group
    is rule B's MASTER, the ``secondary_auto_sync_off`` failure's stock
    advice ("disable auto_channel_sync") would break rule B — masters
    REQUIRE auto-sync ON. Callers build this lookup from their rule source
    (engine: DB-loaded rules; preview: a session query) and pass it in;
    this module stays free of DB imports.

    ``rules`` is any iterable of ChannelPipelineRule-shaped objects
    (``.id`` / ``.name`` / ``.is_event_sync()`` / ``.get_event_sync_config()``).
    ``exclude_rule_id`` drops the rule under check itself — a rule is never
    its own conflict. Rules whose config is missing or explicitly disabled
    (``enabled: false``) are skipped: a disabled rule's master imposes no
    live constraint.
    """
    lookup: dict[int, str] = {}
    for rule in rules:
        if exclude_rule_id is not None and rule.id == exclude_rule_id:
            continue
        if not rule.is_event_sync():
            continue
        config = rule.get_event_sync_config()
        if not config or not config.get("enabled", True):
            continue
        master_group_id = config.get("master_group_id")
        if master_group_id is None:
            master_group_id = (config.get("master") or {}).get("group_id")
        if master_group_id is not None:
            lookup[master_group_id] = rule.name
    return lookup


def count_snapshot_covered_streams(
    resolved_streams, group_names: dict, stale_lookup: dict
) -> int:
    """How many resolved secondary streams have snapshot COVERAGE (bead 2ey2y).

    A stream is *covered* when its (provider, group-name) pair was captured
    in the previous-day staleness lookup
    (:func:`services.event_sync_staleness.previous_day_names`) — i.e. the
    stale-dateless demote rail has data it can act on for that stream.
    Coverage is NOT a staleness verdict: a group captured AT the snapshot
    cap still counts as covered, because positive membership (the only
    demote trigger) remains detectable for capped groups.

    ``resolved_streams`` is any iterable of resolver ``ResolvedStream``-shaped
    objects (``.stream.provider_id`` / ``.stream.group_id``); ``group_names``
    maps group id -> channel-group NAME (snapshot groups are keyed by name).
    """
    covered = 0
    for r in resolved_streams:
        stream = r.stream
        gname = group_names.get(stream.group_id)
        if (
            stream.provider_id is not None
            and gname
            and gname in stale_lookup.get(stream.provider_id, {})
        ):
            covered += 1
    return covered


def build_staleness_rail_warning(
    config: dict,
    *,
    secondary_stream_count: int,
    snapshot_covered_count: int,
) -> dict | None:
    """Rule-level pre-flight WARNING: the stale-dateless rail is inert (2ey2y).

    The jqwfq demote rail (``assume_current_date`` + ``demote_stale_dateless``)
    FAILS OPEN when no qualifying M3USnapshot covers the rule's secondary
    streams — correct behavior, but silently inert: the operator believes the
    rail protects them when it cannot. This surfaces that state as an explicit
    warning in the pre-flight result's ``warnings`` list (never a failure —
    ``ok`` is untouched, nothing is misconfigured on the Dispatcharr side).

    Fires only when ALL of:

    * ``assume_current_date`` is on (the rail is otherwise irrelevant);
    * ``demote_stale_dateless`` is on (absent key reads TRUE — the backend
      default, matching the engine/schema default-fill);
    * at least one secondary stream was fetched (an empty fetch has louder
      problems than rail coverage);
    * ZERO fetched streams are snapshot-covered
      (:func:`count_snapshot_covered_streams`).

    Returns the warning entry dict, or ``None`` when the rail is off or has
    usable data. Entry shape mirrors the failure teaching shape minus the
    group fields (``check`` / ``expected`` / ``got`` / ``message``) — this is
    a rule-level condition, not a per-group one.
    """
    if not config.get("assume_current_date"):
        return None
    if not config.get("demote_stale_dateless", True):
        return None
    if secondary_stream_count <= 0 or snapshot_covered_count > 0:
        return None
    logger.warning(
        "[EVENT-SYNC] staleness rail inert: assume_current_date + "
        "demote_stale_dateless are ON but no previous-day M3U snapshot "
        "covers any of the %d secondary stream(s) — the stale-dateless "
        "guard fails open for this rule",
        secondary_stream_count,
    )
    return {
        "check": CHECK_STALENESS_RAIL_SNAPSHOTS,
        "expected": (
            "a previous-day M3U snapshot covering at least one secondary "
            "stream's provider + group"
        ),
        "got": (
            f"no snapshot coverage for any of {secondary_stream_count} "
            f"secondary stream(s)"
        ),
        "message": (
            "The stale-dateless guard is enabled (assume current date + "
            "demote stale dateless) but currently INERT: no previous-day "
            "M3U snapshot covers this rule's secondary streams, so no "
            "dateless name can be recognized as yesterday's leftover and "
            "every match is treated as fresh (the guard fails open). "
            "Snapshots are captured by the M3U change monitor (~2x daily) "
            "for enabled groups only — a young deployment, a disabled "
            "change monitor, or groups not enabled for capture all leave "
            "the guard without data. It starts protecting automatically "
            "once a qualifying snapshot exists."
        ),
    }


async def check_event_sync_group_settings(
    client, config: dict, all_settings: dict | None = None,
    other_master_rules: dict[int, str] | None = None,
    group_names: dict[int, str | None] | None = None,
    account_names: dict[int, str | None] | None = None,
) -> dict:
    """Pre-flight an event_sync config against live Dispatcharr group settings.

    Args:
        client: Dispatcharr API client. Only
            ``get_all_m3u_group_settings()`` is called — this helper is
            read-only by contract (see module docstring).
        config: A validated event_sync_config dict (``master_group_id``,
            ``secondary_group_ids``).
        all_settings: Optional pre-fetched
            ``get_all_m3u_group_settings()`` result — passed by callers that
            also resolve the override relationship (preview/run) to avoid a
            second fetch. Fetched here when omitted.
        other_master_rules: Optional master_group_id -> rule-name map for
            OTHER enabled event_sync rules (see
            :func:`build_event_sync_master_rule_lookup`, bead yjchp). When a
            failing secondary group is another rule's MASTER, the
            ``secondary_auto_sync_off`` message is tailored — advising the
            stock "disable auto_channel_sync" there would break that other
            rule (masters require auto-sync ON). The machine-readable
            ``check`` id is unchanged; the failure gains a
            ``conflicting_rule`` field. ``None`` (the default) keeps every
            message byte-identical to prior behavior.
        group_names: Optional channel group id -> name map. Messages name
            groups and M3U accounts, never their ID numbers
            (enhancedchannelmanager-ly1ns); a group missing from the map is
            described as one whose name ECM could not read.
        account_names: Optional M3U account id -> name map. Account names
            the group settings rows carry are used as well.

    Returns:
        ``{"ok": bool, "failures": [ ... ], "warnings": []}`` where each
        failure carries ``group_id`` / ``role`` / ``check`` / ``expected`` /
        ``got`` / ``message``. ``ok`` is True only when every check passed. A
        group absent from every account's settings fails
        ``group_settings_found`` — scoping to a group no provider carries
        is a stale config worth surfacing, not a silent no-op.
        ``warnings`` (bead 2ey2y) is always an EMPTY list here — advisory
        rule-level entries (e.g. :func:`build_staleness_rail_warning`) are
        appended by the preview/bundle callers AFTER the stream fetch, since
        they need data this settings-only check does not have. Warnings
        never flip ``ok``.
    """
    # bead jiscc: read the provider-scoped nested shape (P1 keeps it in sync
    # with the flat keys; fall back to whole-group scopes for a bare config).
    master_scope = config.get("master") or {
        "group_id": config.get("master_group_id"), "m3u_account_id": None,
    }
    secondary_scopes = config.get("secondary") or [
        {"group_id": g, "m3u_account_id": None}
        for g in (config.get("secondary_group_ids") or [])
    ]

    if all_settings is None:
        all_settings = await client.get_all_m3u_group_settings()
    target_to_source, _source_to_target = _build_override_maps(all_settings)

    # The non-collapsed per-(provider, group) view is only needed when a scope
    # is provider-specific — on a shared group the collapsed view (which
    # prefers auto_channel_sync ON) would misreport the other provider's row.
    needs_provider = (
        master_scope.get("m3u_account_id") is not None
        or any(s.get("m3u_account_id") is not None for s in secondary_scopes)
    )
    by_provider = (
        await client.get_m3u_group_settings_by_provider()
        if needs_provider else {}
    )

    def _scope_setting(scope: dict) -> dict | None:
        """Effective junction setting for a scope, or None if not found.

        Provider-scoped -> the specific (provider, group) row. Whole-group
        (provider None) -> the collapsed setting, resolving a Channel Group
        Override target through its source (bead override).
        """
        gid = scope.get("group_id")
        pid = scope.get("m3u_account_id")
        if pid is not None:
            return by_provider.get((pid, gid))
        setting = all_settings.get(gid)
        if setting is None:
            setting = target_to_source.get(gid)
        return setting

    # Operator-facing names (ly1ns). Account names come from the caller and
    # from the group settings rows themselves (``m3u_account_name``).
    known_accounts: dict = {}
    for row in list(all_settings.values()) + list(by_provider.values()):
        if isinstance(row, dict) and row.get("m3u_account_id") is not None:
            known_accounts.setdefault(row["m3u_account_id"], row.get("m3u_account_name"))
    known_accounts.update(account_names or {})

    def _group_text(gid) -> str:
        names = group_names or {}
        return name_phrase({"name": names[gid]} if gid in names else None, "group")

    def _account_text(pid) -> str:
        return name_phrase(
            {"name": known_accounts[pid]} if pid in known_accounts else None,
            "M3U account",
        )

    def _scope_label(scope: dict) -> str:
        pid = scope.get("m3u_account_id")
        base = _group_text(scope.get("group_id"))
        return f"{base} (from {_account_text(pid)})" if pid is not None else base

    def _whole_group_backed(scope: dict) -> bool:
        """True if ANY account's settings carry this group (directly or as
        an auto-synced group's Channel Group Override target), ignoring the
        scope's provider. Used only to word the diagnosis, never to decide it.
        """
        gid = scope.get("group_id")
        return gid in all_settings or gid in target_to_source

    def _missing_master_message(scope: dict, *, carried_by_some_account: bool) -> str:
        """Diagnosis for a master whose junction setting was not found.

        PR #1008 review: the provider-scoped lookup only consulted the
        selected ``(provider, group)`` row, so a miss there says nothing
        about other accounts. Word the failure for the scope that was
        actually checked; state the ownership constraint (hand-curated
        masters are unsupported) only when NO account carries the group.
        """
        pid = scope.get("m3u_account_id")
        label = _scope_label(scope)
        ownership = (
            "The master group must be M3U-backed: it must come from an M3U "
            "account with auto_channel_sync ON (directly, or as the Channel "
            "Group Override target of such a group), because Dispatcharr "
            "owns the master channels' lifecycle (it creates, updates and "
            "deletes them from that group). A hand-curated channel group is "
            "not supported as a master."
        )
        if pid is None:
            return (
                f"Master {label} is not an M3U-backed group: no M3U "
                f"account's group settings carry it, and it is not the "
                f"Channel Group Override target of an auto-synced group. "
                f"{ownership} If this group used to be M3U-backed, it may "
                f"have been removed or renamed on the provider, or that "
                f"provider may no longer carry it."
            )
        if carried_by_some_account:
            return (
                f"Master {label}: {_account_text(pid)} has no group settings "
                f"for {_group_text(scope.get('group_id'))}, but another M3U "
                f"account does carry it. Check the master's selected "
                f"provider — the rule may point at the wrong account, or "
                f"{_account_text(pid)} may have dropped or renamed the group. "
                f"The group itself is M3U-backed."
            )
        return (
            f"Master {label}: {_account_text(pid)} has no group settings for "
            f"{_group_text(scope.get('group_id'))}, and no other M3U account "
            f"carries it either. {ownership} If this group used to be "
            f"M3U-backed, it may have been removed or renamed on the "
            f"provider."
        )

    failures: list[dict] = []

    # --- Master ---------------------------------------------------------
    master_settings = _scope_setting(master_scope)
    if master_settings is None:
        failures.append(_failure(
            group_id=master_scope.get("group_id"),
            role="master",
            check=CHECK_GROUP_SETTINGS_FOUND,
            expected="group present in an M3U account's group settings",
            got="no settings for this (group, provider) on any account",
            message=_missing_master_message(
                master_scope,
                carried_by_some_account=_whole_group_backed(master_scope),
            ),
        ))
    elif not master_settings.get("auto_channel_sync"):
        failures.append(_failure(
            group_id=master_scope.get("group_id"),
            role="master",
            check=CHECK_MASTER_AUTO_SYNC_ON,
            expected="auto_channel_sync ON",
            got="auto_channel_sync OFF",
            message=(
                f"Master {_scope_label(master_scope)} has auto_channel_sync "
                f"OFF in Dispatcharr — Dispatcharr creates no master channels, "
                f"so event_sync has nothing to attach to. Enable "
                f"auto_channel_sync for it in Dispatcharr (ECM never toggles "
                f"it for you)."
            ),
        ))

    # --- Secondaries ----------------------------------------------------
    for scope in secondary_scopes:
        settings = _scope_setting(scope)
        if settings is None:
            failures.append(_failure(
                group_id=scope.get("group_id"),
                role="secondary",
                check=CHECK_GROUP_SETTINGS_FOUND,
                expected="group present in an M3U account's group settings",
                got="no settings for this (group, provider) on any account",
                message=(
                    f"Secondary {_scope_label(scope)} was not found in the "
                    f"M3U account's group settings — the group may have been "
                    f"removed or renamed, or that provider does not carry it."
                ),
            ))
        elif settings.get("auto_channel_sync"):
            conflicting_rule = (other_master_rules or {}).get(
                scope.get("group_id")
            )
            if conflicting_rule is not None:
                # Cross-rule conflict (bead yjchp): this group is another
                # enabled event_sync rule's MASTER — masters REQUIRE
                # auto_channel_sync ON, so the stock "disable it" advice
                # would break that rule. Advise restructuring instead.
                message = (
                    f"Secondary {_scope_label(scope)} has auto_channel_sync "
                    f"ON in Dispatcharr because it is the MASTER group of "
                    f"event_sync rule '{conflicting_rule}' (masters require "
                    f"auto_channel_sync ON). Do NOT disable auto_channel_sync "
                    f"— that would break '{conflicting_rule}'. Instead, "
                    f"remove this group from this rule's secondary groups, "
                    f"or point rule '{conflicting_rule}' at a different "
                    f"master group."
                )
            else:
                message = (
                    f"Secondary {_scope_label(scope)} has auto_channel_sync "
                    f"ON in Dispatcharr — Dispatcharr is creating its own "
                    f"channels from it, which duplicates the master channels "
                    f"event_sync attaches to. Disable auto_channel_sync for "
                    f"it in Dispatcharr (ECM never toggles it for you)."
                )
            failures.append(_failure(
                group_id=scope.get("group_id"),
                role="secondary",
                check=CHECK_SECONDARY_AUTO_SYNC_OFF,
                expected="auto_channel_sync OFF",
                got="auto_channel_sync ON",
                message=message,
                conflicting_rule=conflicting_rule,
            ))

    if failures:
        logger.warning(
            "[EVENT-SYNC] Pre-flight failed %s check(s) for master=%s "
            "secondaries=%s: %s",
            len(failures), master_scope,
            secondary_scopes,
            [(f["group_id"], f["check"]) for f in failures],
        )
    return {"ok": not failures, "failures": failures, "warnings": []}

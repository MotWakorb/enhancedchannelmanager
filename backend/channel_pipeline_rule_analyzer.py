"""
channel_pipeline_rule_analyzer — advisory analyzer for auto-creation rules.

Surfaces structural and regex-style configuration bugs in auto-creation
rules WITHOUT running them. Used by the /api/auto-creation/rules/analyze
endpoint (live-mode) and /from-bundle endpoint (debug-bundle upload).

Design rules:

* All findings are advisory — severity ``warning`` or ``info``. Saves
  never block on analyzer findings; that is what :mod:`regex_lint`'s
  strict path is for.
* The OR-grouping algorithm is duplicated from
  :func:`channel_pipeline_evaluator.evaluate_conditions` (lines 828–834).
  Duplication is intentional — the evaluator is performance-critical
  and we don't want a runtime import dependency just to read the
  algorithm. :func:`split_or_groups` and the test
  ``test_users_sports_rule_grouping`` lock the contract.
* External data (channel-group counts, execution history) is optional.
  When absent, the relevant findings simply aren't produced — never
  invent findings from missing data.

Bead: bd-0gntx (Phase 1).
"""
from __future__ import annotations

from dataclasses import dataclass, field as _dc_field
from typing import Iterable, Literal

from channel_pipeline_action_shape import flatten_actions_lenient
from regex_lint import (
    LintViolation,
    lint_conditions_json_advisory,
)


# Guard condition types — these constrain *which streams* a rule applies
# to (not *what value* a stream has). When ANDed with a regex/contains
# filter and then OR'd with bare regex/contains alternatives, the OR
# arms drop the guard and the rule fires for streams the user didn't
# intend.
_GUARD_TYPES = frozenset({
    "normalized_name_in_group",
    "normalized_name_not_in_group",
    "normalized_name_exists",
    "provider_is",
    # bd-rgw9p: stream_group_is constrains *which streams* qualify (the
    # stream's provider group) exactly like provider_is — same guard-drop
    # risk when ANDed with a regex/contains filter inside one OR-arm but
    # absent from a sibling OR-arm.
    "stream_group_is",
})


Severity = Literal["error", "warning", "info"]


@dataclass
class RuleFinding:
    """One advisory finding emitted by :func:`analyze_rule`."""

    rule_id: int | None
    rule_name: str
    code: str
    message: str
    severity: Severity = "warning"
    field: str = ""
    suggestion: str = ""
    detail: dict = _dc_field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "rule_name": self.rule_name,
            "code": self.code,
            "severity": self.severity,
            "field": self.field,
            "message": self.message,
            "suggestion": self.suggestion,
            "detail": dict(self.detail),
        }


# -------------------------------------------------------------------------
# Condition helpers.
# -------------------------------------------------------------------------


def split_or_groups(conditions: list) -> list[list]:
    """Split a flat condition list into OR-groups.

    Mirrors :func:`channel_pipeline_evaluator.evaluate_conditions` (the
    ``or_groups`` construction). Each ``connector="or"`` after a
    non-empty current group starts a new group; conditions within a
    group are AND'd. The first connector is effectively ignored
    because the leading group is empty when we encounter it.
    """
    if not conditions:
        return []

    groups: list[list] = [[]]
    for cond in conditions:
        connector = (
            cond.get("connector", "and") if isinstance(cond, dict)
            else getattr(cond, "connector", "and")
        )
        if connector == "or" and groups[-1]:
            groups.append([])
        groups[-1].append(cond)
    return [g for g in groups if g]


def _group_has_guard(group: list, guard_type: str) -> bool:
    for cond in group:
        ctype = (
            cond.get("type") if isinstance(cond, dict) else getattr(cond, "type", None)
        )
        if ctype == guard_type:
            return True
    return False


def _conditions_contain_only_never(group: list) -> bool:
    """A group is unsatisfiable if it includes a ``never`` condition.

    AND semantics within a group: any ``never`` makes the whole group
    unsatisfiable, regardless of the other conditions.
    """
    for cond in group:
        ctype = (
            cond.get("type") if isinstance(cond, dict) else getattr(cond, "type", None)
        )
        if ctype == "never":
            return True
    return False


# -------------------------------------------------------------------------
# Per-finding detectors.
# -------------------------------------------------------------------------


def _check_andor_drops_guard(
    rule_id: int | None, rule_name: str, conditions: list,
) -> list[RuleFinding]:
    """Find guards that appear in some OR-groups but not others.

    Real-world bug shape (the 2026-04-28 user's Sports rule)::

        name_in_group=X AND group_matches=A
        OR group_matches=B
        OR group_contains=C

    Group 1 has the guard ``name_in_group=X`` AND-ed with ``A``;
    groups 2 and 3 don't. Streams from B or C qualify regardless of
    whether they're in group X — almost certainly not what the user
    meant.
    """
    groups = split_or_groups(conditions)
    if len(groups) < 2:
        return []

    findings: list[RuleFinding] = []
    for guard_type in _GUARD_TYPES:
        guarded = [i for i, g in enumerate(groups) if _group_has_guard(g, guard_type)]
        if not guarded:
            continue
        unguarded = [i for i in range(len(groups)) if i not in guarded]
        if not unguarded:
            continue
        findings.append(RuleFinding(
            rule_id=rule_id,
            rule_name=rule_name,
            code="ANDOR_DROPS_GUARD",
            severity="warning",
            field="conditions",
            message=(
                f"This rule has a ``{guard_type}`` constraint in "
                f"OR-group(s) {guarded} but not in OR-group(s) "
                f"{unguarded}. Conditions chained as ``A AND B OR C`` "
                f"read as ``(A AND B) OR C`` — the guard does NOT "
                f"propagate into ``C``. Streams matched by the "
                f"unguarded OR-arms will fire this rule regardless "
                f"of whether they pass the ``{guard_type}`` check."
            ),
            suggestion=(
                "Either repeat the guard in every OR-group, or split "
                "this rule into one rule per OR-arm so each rule has "
                "its own guard."
            ),
            detail={
                "guard_type": guard_type,
                "or_groups_with_guard": guarded,
                "or_groups_missing_guard": unguarded,
            },
        ))
    return findings


def _check_merge_streams_no_target_channels(
    rule_id: int | None,
    rule_name: str,
    actions: list,
    target_group_id: int | None,
    channel_groups_diagnostic: dict | None,
) -> list[RuleFinding]:
    """Flag merge_streams when target_group_id has no channels.

    Without :paramref:`channel_groups_diagnostic`, this check is a
    no-op — we never invent findings from missing data.
    """
    if not channel_groups_diagnostic or target_group_id is None:
        return []

    has_merge = any(
        (a.get("type") if isinstance(a, dict) else getattr(a, "type", None))
        == "merge_streams"
        for a in (actions or [])
    )
    if not has_merge:
        return []

    groups = channel_groups_diagnostic.get("groups", []) or []
    target = next(
        (g for g in groups if g.get("id") == target_group_id),
        None,
    )
    if target is None:
        return []
    channel_count = target.get("channel_count")
    if channel_count is None or channel_count > 0:
        return []

    return [RuleFinding(
        rule_id=rule_id,
        rule_name=rule_name,
        code="MERGE_STREAMS_NO_TARGET_CHANNELS",
        severity="warning",
        field=f"target_group_id={target_group_id}",
        message=(
            f"This rule uses ``merge_streams`` to attach streams to "
            f"channels in group id={target_group_id} "
            f"({target.get('name', '?')}), but that group currently "
            f"has 0 channels. ``merge_streams`` only ATTACHES to "
            f"existing channels — it does not create them. Every "
            f"matched stream will be skipped."
        ),
        suggestion=(
            "If you want new channels created, switch the action to "
            "``create_channel``. Otherwise add channels to the target "
            "group first, then re-run."
        ),
        detail={
            "target_group_id": target_group_id,
            "channel_count": channel_count,
        },
    )]


def _check_merge_scope_not_target_group(
    rule_id: int | None,
    rule_name: str,
    actions: list,
    match_scope_target_group: bool,
) -> list[RuleFinding]:
    """Advise when a merging create_channel action searches all groups.

    Shape: a ``create_channel`` action with ``if_exists`` in
    (``merge``, ``merge_only``) on a rule whose
    ``match_scope_target_group`` is off. The existing-channel name
    lookup then searches *every* channel group, so a same-name channel
    in another group absorbs the stream and no channel is created in
    this rule's target group (channels_updated++, target group
    created=0). Advisory (``info``) — not a misconfiguration, but a
    common footgun (GH #226, bd-p6ko9).

    ``if_exists`` is a flat key on the action dict (``Action.to_dict``
    spreads the action's params onto the top level), so we read
    ``action.get("if_exists")`` directly.
    """
    if match_scope_target_group:
        return []

    merging_create = next(
        (
            a for a in (actions or [])
            if (
                (a.get("type") if isinstance(a, dict) else getattr(a, "type", None))
                == "create_channel"
            )
            and (
                (
                    a.get("if_exists") if isinstance(a, dict)
                    else getattr(a, "if_exists", None)
                )
                in ("merge", "merge_only")
            )
        ),
        None,
    )
    if merging_create is None:
        return []

    if_exists_val = (
        merging_create.get("if_exists") if isinstance(merging_create, dict)
        else getattr(merging_create, "if_exists", None)
    )
    return [RuleFinding(
        rule_id=rule_id,
        rule_name=rule_name,
        code="MERGE_SCOPE_NOT_TARGET_GROUP",
        severity="info",
        field="actions[create_channel].if_exists",
        message=(
            "This rule's Create Channel action merges into existing "
            "channels by name (``if_exists="
            f"{if_exists_val}``), but its merge lookup searches all "
            "channel groups (``match_scope_target_group`` is off) — if "
            "a channel with the same name already exists in another "
            "group, the stream merges there and no channel is created "
            "in this rule's target group."
        ),
        suggestion=(
            "Enable 'scope merge lookups to this rule's target group' "
            "on this rule if you want channels created in the target "
            "group."
        ),
        detail={"if_exists": if_exists_val},
    )]


def _action_type(action) -> str | None:
    return action.get("type") if isinstance(action, dict) else getattr(action, "type", None)


def _action_param(action, key: str):
    return action.get(key) if isinstance(action, dict) else getattr(action, key, None)


def _resolve_create_channel_group_id(
    actions: list, index: int, target_group_id: int | None,
) -> int | None:
    """Statically resolve the group a ``create_channel`` action lands in.

    Mirrors the runtime chain in
    :meth:`channel_pipeline_executor.ActionExecutor._execute_create_channel`::

        group_id = params.get("group_id") or exec_ctx.current_group_id
                   or rule_target_group_id

    ``exec_ctx.current_group_id`` is set by a ``create_group`` action earlier
    in the same action list (actions run in list order, one
    ``ExecutionContext`` per stream), and the group it resolves to depends on
    the stream's data at run time. So when a ``create_group`` precedes this
    action the landing group is NOT statically knowable and this function
    returns ``None`` rather than guessing.

    ``None`` therefore means "cannot resolve" and callers must stay silent,
    which also covers the rule that has no group configured anywhere.
    """
    explicit = _action_param(actions[index], "group_id")
    if explicit:
        return explicit
    for earlier in actions[:index]:
        if _action_type(earlier) == "create_group":
            return None
    return target_group_id or None


def _check_merge_scope_pinned_to_other_group(
    rule_id: int | None,
    rule_name: str,
    actions: list,
    target_group_id: int | None,
    match_scope_target_group: bool,
    match_scope_group_id: int | None,
    orphan_action: str | None,
) -> list[RuleFinding]:
    """Flag a merge-lookup scope pinned to a group the rule never creates in.

    Shape: ``match_scope_target_group`` on (so the lookup IS scoped) plus an
    explicit ``match_scope_group_id`` pin that differs from the group the
    rule's ``create_channel`` action actually lands in. The executor computes
    ``scope_group_id = rule_scope_group_id or group_id``, so the pin wins and
    every same-name lookup faithfully searches a group this rule's channels
    were never in. The lookup can therefore never hit: the rule re-creates its
    whole channel set on every run, and with ``orphan_action=delete`` the
    previous run's set is deleted right after, so every channel ID changes
    every run (GH #801, bead rtst2.1).

    This is the INVERSE of :func:`_check_merge_scope_not_target_group`
    (GH #226, bd-p6ko9), which covers the scope-off/search-all-groups
    direction and early-returns exactly when a pin is active.

    The check applies to every ``if_exists`` mode: the name lookup runs before
    ``if_exists`` is consulted, so a wrong scope makes ``merge``/``merge_only``
    lose the merge and makes ``skip``/``update`` create a duplicate.

    Severity is ``warning``, this module's ceiling for its own findings (the
    docstring reserves ``error`` for regex_lint's strict, save-blocking path).
    The churn consequence is carried in the message and in
    ``detail["deletes_orphans"]`` rather than by inventing a higher tier.
    """
    if not match_scope_target_group or not match_scope_group_id:
        return []

    for index, action in enumerate(actions or []):
        if _action_type(action) != "create_channel":
            continue
        create_group_id = _resolve_create_channel_group_id(
            actions, index, target_group_id,
        )
        if create_group_id is None or create_group_id == match_scope_group_id:
            continue

        deletes_orphans = (orphan_action or "delete") == "delete"
        churn = (
            "so the rule creates a duplicate set of channels on every run"
        )
        if deletes_orphans:
            churn += (
                ", and because ``orphan_action`` is ``delete`` the previous "
                "run's channels are then removed. Every channel ID changes "
                "on every run"
            )
        return [RuleFinding(
            rule_id=rule_id,
            rule_name=rule_name,
            code="MERGE_SCOPE_PINNED_TO_OTHER_GROUP",
            severity="warning",
            field="match_scope_group_id",
            message=(
                f"This rule's merge lookup is pinned to channel group "
                f"id={match_scope_group_id}, but its Create Channel action "
                f"creates channels in group id={create_group_id}. Every "
                f"same-name lookup searches a group this rule's channels are "
                f"never in, so the lookup can never match: {churn}."
            ),
            suggestion=(
                f"Set the merge lookup scope group to id={create_group_id} "
                f"(the group this rule creates channels in), or clear it to "
                f"'Auto' so the lookup follows the Create Channel action's "
                f"group."
            ),
            detail={
                "match_scope_group_id": match_scope_group_id,
                "create_group_id": create_group_id,
                "action_index": index,
                "orphan_action": orphan_action or "delete",
                "deletes_orphans": deletes_orphans,
            },
        )]
    return []


def _check_rule_has_no_hope_of_matching(
    rule_id: int | None, rule_name: str, conditions: list,
) -> list[RuleFinding]:
    """Flag rules where every OR-group is unsatisfiable.

    Conservative: only flags when EVERY group has a ``never`` (so the
    rule provably matches nothing). Empty conditions = always-true,
    handled elsewhere.
    """
    groups = split_or_groups(conditions)
    if not groups:
        return []
    if not all(_conditions_contain_only_never(g) for g in groups):
        return []
    return [RuleFinding(
        rule_id=rule_id,
        rule_name=rule_name,
        code="RULE_HAS_NO_HOPE_OF_MATCHING",
        severity="warning",
        field="conditions",
        message=(
            "Every OR-group on this rule contains a ``never`` "
            "condition. The rule will not match any stream, ever. "
            "Either remove the ``never`` conditions or delete/disable "
            "the rule."
        ),
        suggestion=(
            "Disable the rule, or remove the ``never`` conditions "
            "you no longer need."
        ),
        detail={"or_group_count": len(groups)},
    )]


def _check_disabled_normalization_groups(
    rule_id: int | None,
    rule_name: str,
    normalization_group_ids: list | None,
    normalization_groups: list | None,
) -> list[RuleFinding]:
    """Flag rules referencing DISABLED or missing normalization groups.

    enhancedchannelmanager-e8p1h: a rule can carry
    ``normalization_group_ids`` that point at groups that are globally
    disabled (or no longer exist). When that happens normalization
    silently applies nothing — prefixes/suffixes are never stripped and
    ``merge_streams target:auto`` matches almost nothing — with no
    warning anywhere.

    ``normalization_groups`` is optional external data shaped like the
    ``GET /api/normalization/groups`` response (``[{id, name, enabled}]``).
    When absent (e.g. the debug-bundle path, which has no group-enabled
    state) this check is a no-op — we never invent findings from missing
    data.
    """
    if not normalization_group_ids or normalization_groups is None:
        return []

    # id -> (name, enabled); ids absent from this map no longer exist.
    state = {
        g.get("id"): (g.get("name"), bool(g.get("enabled")))
        for g in normalization_groups
        if isinstance(g, dict)
    }
    disabled = []
    for gid in normalization_group_ids:
        if gid not in state:
            disabled.append({"id": gid, "name": None, "missing": True})
        elif not state[gid][1]:
            disabled.append({"id": gid, "name": state[gid][0], "missing": False})

    if not disabled:
        return []

    names = ", ".join(g["name"] or f"#{g['id']}" for g in disabled)
    return [RuleFinding(
        rule_id=rule_id,
        rule_name=rule_name,
        code="RULE_REFERENCES_DISABLED_NORMALIZATION_GROUP",
        severity="warning",
        field="normalization_group_ids",
        message=(
            f"This rule references normalization group(s) that are "
            f"disabled or missing ({names}). Normalization will apply NO "
            f"changes — provider prefixes/suffixes are not stripped and "
            f"merge_streams target:auto will match almost nothing."
        ),
        suggestion=(
            "Enable the referenced group(s) in Settings > Normalization, "
            "or update the rule to reference enabled groups."
        ),
        detail={"disabled_groups": disabled},
    )]


def _bubble_up_regex_advisories(
    rule_id: int | None, rule_name: str, conditions: list,
) -> list[RuleFinding]:
    """Re-emit regex_lint advisory violations as RuleFindings.

    The regex linter doesn't know which rule a violation belongs to;
    the analyzer wraps each violation with the rule's ``id`` and
    ``name`` so the API consumer can render them as per-rule findings.
    """
    viols = lint_conditions_json_advisory(conditions)
    return [_lint_violation_to_finding(rule_id, rule_name, v) for v in viols]


def _lint_violation_to_finding(
    rule_id: int | None, rule_name: str, v: LintViolation,
) -> RuleFinding:
    return RuleFinding(
        rule_id=rule_id,
        rule_name=rule_name,
        code=v.code,
        severity=v.severity if v.severity in ("error", "warning", "info") else "warning",
        field=v.field,
        message=v.message,
        suggestion="",
        detail=dict(v.detail),
    )


# -------------------------------------------------------------------------
# Public API.
# -------------------------------------------------------------------------


def analyze_rule(
    rule: dict,
    *,
    channel_groups_diagnostic: dict | None = None,
    normalization_groups: list | None = None,
) -> list[RuleFinding]:
    """Run all advisory checks on one rule; return RuleFindings.

    :param rule: a dict shaped like the auto-creation rule JSON
        returned by ``GET /api/auto-creation/rules`` (id, name,
        conditions, actions, target_group_id, …) or parsed from
        ``rules.yaml`` in a debug bundle.
    :param channel_groups_diagnostic: optional dict shaped like
        ``channel_groups_diagnostic.json`` from a debug bundle, with
        a top-level ``groups`` list of ``{id, name, channel_count}``.
        When present, enables the
        :data:`MERGE_STREAMS_NO_TARGET_CHANNELS` check.
    :param normalization_groups: optional list shaped like the
        ``GET /api/normalization/groups`` response
        (``[{id, name, enabled}]``). When present, enables the
        :data:`RULE_REFERENCES_DISABLED_NORMALIZATION_GROUP` check
        (enhancedchannelmanager-e8p1h).
    """
    rule_id = rule.get("id") if isinstance(rule, dict) else None
    rule_name = rule.get("name") or "" if isinstance(rule, dict) else ""
    conditions = rule.get("conditions") if isinstance(rule, dict) else None
    # GH #1055: a bundle from an older ECM can hold nested ``params``
    # actions; analyze the flat values the executor actually runs with.
    actions = flatten_actions_lenient(rule.get("actions")) if isinstance(rule, dict) else None
    target_group_id = rule.get("target_group_id") if isinstance(rule, dict) else None
    normalization_group_ids = (
        rule.get("normalization_group_ids") if isinstance(rule, dict) else None
    )
    match_scope_target_group = bool(
        rule.get("match_scope_target_group", False) if isinstance(rule, dict) else False
    )
    match_scope_group_id = (
        rule.get("match_scope_group_id") if isinstance(rule, dict) else None
    )
    orphan_action = rule.get("orphan_action") if isinstance(rule, dict) else None

    out: list[RuleFinding] = []
    out.extend(_bubble_up_regex_advisories(rule_id, rule_name, conditions or []))
    out.extend(_check_andor_drops_guard(rule_id, rule_name, conditions or []))
    out.extend(_check_rule_has_no_hope_of_matching(rule_id, rule_name, conditions or []))
    out.extend(_check_merge_streams_no_target_channels(
        rule_id, rule_name, actions or [], target_group_id, channel_groups_diagnostic,
    ))
    out.extend(_check_merge_scope_not_target_group(
        rule_id, rule_name, actions or [], match_scope_target_group,
    ))
    out.extend(_check_merge_scope_pinned_to_other_group(
        rule_id, rule_name, actions or [], target_group_id,
        match_scope_target_group, match_scope_group_id, orphan_action,
    ))
    out.extend(_check_disabled_normalization_groups(
        rule_id, rule_name, normalization_group_ids, normalization_groups,
    ))
    return out


def analyze_rules(
    rules: Iterable[dict],
    *,
    channel_groups_diagnostic: dict | None = None,
    normalization_groups: list | None = None,
) -> dict:
    """Bulk-analyze rules; return the API response shape.

    Response shape::

        {
          "rules": [
            {"rule_id": int|None, "rule_name": str,
             "findings": [<RuleFinding.to_dict()>, ...]},
            ...
          ],
          "summary": {"error": int, "warning": int, "info": int}
        }

    Per-rule order matches input order so the UI can pair findings
    with the user's rule list.
    """
    summary = {"error": 0, "warning": 0, "info": 0}
    out_rules: list[dict] = []
    for rule in rules or []:
        findings = analyze_rule(
            rule,
            channel_groups_diagnostic=channel_groups_diagnostic,
            normalization_groups=normalization_groups,
        )
        for f in findings:
            summary[f.severity] = summary.get(f.severity, 0) + 1
        out_rules.append({
            "rule_id": rule.get("id") if isinstance(rule, dict) else None,
            "rule_name": rule.get("name") or "" if isinstance(rule, dict) else "",
            "findings": [f.to_dict() for f in findings],
        })
    return {"rules": out_rules, "summary": summary}

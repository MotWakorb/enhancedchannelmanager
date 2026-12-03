"""Canonical wire shape for Channel Pipeline actions (GH #1055).

A Channel Pipeline action is stored, executed and edited as a FLAT dict::

    {"type": "create_channel", "name_template": "{stream_name}", "if_exists": "merge"}

Clients that followed the old ``/schema/actions`` response or the ``Action``
docstring sent the parameters inside a ``params`` wrapper instead::

    {"type": "create_channel", "params": {"name_template": "...", "if_exists": "merge"}}

That form was stored verbatim. ``Action.from_dict`` then produced
``params == {"params": {...}}``, so the executor ran with defaults and the
editor showed empty fields. The nested form is still ACCEPTED, and this
module flattens it everywhere an action is read or written.

Conflicts. When the same key is given at the top level and inside ``params``
with different values:

* write paths (API create/update, YAML import, YAML editor, ``/validate``)
  REJECT the action, because guessing which value the caller meant could
  silently store the wrong one;
* read paths and the stored-rule repair cannot ask anyone, so the TOP-LEVEL
  value wins. That is the value the executor and the editor already used for
  that key before this fix, so the rule keeps behaving as it did for that key.
  It also matches the repair the reporter used (``setdefault``).

This module is a leaf (no imports from ``channel_pipeline_schema``,
``regex_lint`` or ``models`` at import time) so those modules can all use it
without an import cycle.
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

PARAMS_WRAPPER_KEY = "params"


def flatten_action(action: Any) -> tuple[Any, list[str]]:
    """Return ``(flat_action, conflicting_keys)`` for one action.

    ``flat_action`` is a new dict; the input is never mutated. A ``params``
    value that is a dict is merged into the top level and removed, repeatedly,
    so a doubly wrapped action also comes out flat and a second call is a
    no-op. A ``params`` value that is not a dict is left where it is (it is an
    ordinary, unknown key and was never a wrapper). Anything that is not a
    dict is returned unchanged.

    ``conflicting_keys`` lists keys given at both levels with different
    values. The top-level value is kept for each of them.
    """
    if not isinstance(action, dict):
        return action, []
    flat = dict(action)
    conflicts: list[str] = []
    while isinstance(flat.get(PARAMS_WRAPPER_KEY), dict):
        nested = flat.pop(PARAMS_WRAPPER_KEY)
        for key, value in nested.items():
            if key in flat:
                if flat[key] != value and key not in conflicts:
                    conflicts.append(key)
                continue
            flat[key] = value
    return flat, conflicts


def has_params_wrapper(action: Any) -> bool:
    """True when ``action`` is a dict carrying a dict ``params`` wrapper."""
    return isinstance(action, dict) and isinstance(action.get(PARAMS_WRAPPER_KEY), dict)


def conflict_message(index: int, keys: list[str], prefix: str = "actions") -> str:
    """Human-readable error for keys given both flat and inside ``params``."""
    names = ", ".join(f"'{key}'" for key in keys)
    return (
        f"{prefix}[{index}]: {names} given both at the top level of the action "
        "and inside 'params' with different values; send action parameters at "
        "the top level only"
    )


def normalize_actions(actions: Any) -> tuple[Any, list[str]]:
    """Flatten every action in ``actions``.

    Returns ``(flat_actions, conflict_messages)``. Each message names the
    action index and the conflicting keys (see :func:`conflict_message`).
    A value that is not a list is returned unchanged with no messages, so
    callers keep their own type validation.
    """
    if not isinstance(actions, list):
        return actions, []
    flat_actions = []
    messages: list[str] = []
    for index, action in enumerate(actions):
        flat, conflicts = flatten_action(action)
        flat_actions.append(flat)
        if conflicts:
            messages.append(conflict_message(index, conflicts))
    return flat_actions, messages


def flatten_actions_lenient(actions: Any) -> Any:
    """Flatten ``actions`` for READ paths: top-level values win conflicts."""
    flat_actions, _ = normalize_actions(actions)
    return flat_actions


def flatten_actions_json(raw: Any) -> Any:
    """Return stored ``actions`` JSON text with any ``params`` wrapper flattened.

    Text that is not valid JSON, is not a list, or holds no wrapper is
    returned unchanged (same object), so a flat rule keeps its exact text.
    """
    try:
        actions = json.loads(raw)
    except (ValueError, TypeError):
        return raw
    if not isinstance(actions, list) or not any(has_params_wrapper(a) for a in actions):
        return raw
    return json.dumps(flatten_actions_lenient(actions))


def repair_nested_action_params(session) -> dict:
    """Flatten stored rules whose actions still use the ``params`` wrapper.

    Runs at every startup (see ``main.py``). It is content-idempotent: only
    rows containing at least one dict ``params`` wrapper are rewritten, so a
    second run, and every run over flat rules, changes nothing and leaves the
    stored text byte-for-byte as it was. Running on every boot (not once
    behind a marker) also repairs rules brought back by a database restore.

    Rows whose ``actions`` column is not valid JSON, or is not a JSON list,
    are skipped and logged; they never stop startup. For conflicting keys the
    top-level value is kept (see the module docstring); the full before and
    after action lists go to the journal so an operator can see what changed.

    Returns ``{"rules_repaired", "rules_skipped", "conflicts"}`` where
    ``conflicts`` counts actions in which a nested value was dropped.
    """
    # Imported here, not at module level: ``models`` imports this module.
    import journal
    from models import ChannelPipelineRule

    repaired = 0
    skipped = 0
    conflict_count = 0
    changes: list[tuple[int, str, list, list]] = []

    for rule in session.query(ChannelPipelineRule).order_by(ChannelPipelineRule.id).all():
        raw = rule.actions
        if not raw:
            continue
        try:
            actions = json.loads(raw)
        except (ValueError, TypeError):
            skipped += 1
            logger.warning(
                "[AUTO-CREATE] Skipped nested-params repair for rule id=%s: actions are not valid JSON",
                rule.id,
            )
            continue
        if not isinstance(actions, list):
            skipped += 1
            logger.warning(
                "[AUTO-CREATE] Skipped nested-params repair for rule id=%s: actions are not a JSON list",
                rule.id,
            )
            continue
        if not any(has_params_wrapper(action) for action in actions):
            continue
        flat_actions = []
        for index, action in enumerate(actions):
            flat, conflicts = flatten_action(action)
            if conflicts:
                conflict_count += 1
                logger.warning(
                    "[AUTO-CREATE] Rule id=%s actions[%s]: kept the top-level value for %s "
                    "and dropped the different value inside 'params'",
                    rule.id, index, conflicts,
                )
            flat_actions.append(flat)
        rule.actions = json.dumps(flat_actions)
        repaired += 1
        changes.append((rule.id, rule.name, actions, flat_actions))

    if changes:
        session.commit()
        for rule_id, rule_name, before, after in changes:
            journal.log_entry(
                category="auto_creation",
                action_type="update",
                entity_id=rule_id,
                entity_name=rule_name,
                description=(
                    f"Moved nested action 'params' to the top level of each action in "
                    f"rule '{rule_name}' (GH #1055)"
                ),
                before_value={"actions": before},
                after_value={"actions": after},
                user_initiated=False,
            )
        logger.info(
            "[AUTO-CREATE] Flattened nested action params in %s Channel Pipeline rule(s) "
            "(%s action(s) had conflicting values; top-level kept)",
            repaired, conflict_count,
        )
    return {"rules_repaired": repaired, "rules_skipped": skipped, "conflicts": conflict_count}

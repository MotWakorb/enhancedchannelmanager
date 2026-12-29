"""GH #1055 / enhancedchannelmanager-7f1v1: nested action ``params`` wrapper.

A Channel Pipeline action is a FLAT dict (``{"type": ..., <param>: ...}``).
Clients that followed the old ``/schema/actions`` shape sent
``{"type": ..., "params": {...}}``; that wrapper was stored verbatim and
``Action.from_dict`` turned it into ``params == {"params": {...}}``, so the
executor ran with defaults and the editor showed empty fields.

Layers covered here (pure logic + SQLite model + executor input):
  * ``flatten_action`` / ``normalize_actions`` shape and conflict rules.
  * ``Action.from_dict``, ``validate_rule`` and ``lint_actions_json``.
  * ``ChannelPipelineRule.get_actions`` on a stored nested rule.
  * The idempotent startup repair of stored rules.
  * A stored nested rule reaching the executor with its real values.
"""
import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from channel_pipeline_action_shape import (
    flatten_action,
    normalize_actions,
    repair_nested_action_params,
)
from channel_pipeline_schema import Action, validate_rule
from models import ChannelPipelineRule
from regex_lint import lint_actions_json


NESTED_CREATE = {
    "type": "create_channel",
    "params": {
        "name_template": "{stream_name} HD",
        "channel_number": "1000-1299",
        "group_id": 1689,
        "if_exists": "merge",
    },
}
FLAT_CREATE = {
    "type": "create_channel",
    "name_template": "{stream_name} HD",
    "channel_number": "1000-1299",
    "group_id": 1689,
    "if_exists": "merge",
}
CONDITIONS = [{"type": "always"}]


class TestFlattenAction:
    def test_nested_params_are_merged_and_wrapper_dropped(self):
        flat, conflicts = flatten_action(NESTED_CREATE)
        assert flat == FLAT_CREATE
        assert conflicts == []

    def test_flat_action_is_unchanged(self):
        flat, conflicts = flatten_action(FLAT_CREATE)
        assert flat == FLAT_CREATE
        assert conflicts == []

    def test_input_is_not_mutated(self):
        original = json.loads(json.dumps(NESTED_CREATE))
        flatten_action(original)
        assert original == NESTED_CREATE

    def test_conflicting_key_keeps_top_level_value_and_reports_it(self):
        flat, conflicts = flatten_action({
            "type": "create_channel",
            "if_exists": "skip",
            "params": {"if_exists": "merge", "group_id": 7},
        })
        assert flat == {"type": "create_channel", "if_exists": "skip", "group_id": 7}
        assert conflicts == ["if_exists"]

    def test_same_value_in_both_places_is_not_a_conflict(self):
        flat, conflicts = flatten_action({
            "type": "create_channel",
            "if_exists": "merge",
            "params": {"if_exists": "merge"},
        })
        assert flat == {"type": "create_channel", "if_exists": "merge"}
        assert conflicts == []

    def test_nested_type_that_disagrees_is_a_conflict(self):
        flat, conflicts = flatten_action({
            "type": "create_channel",
            "params": {"type": "create_group", "name_template": "x"},
        })
        assert flat == {"type": "create_channel", "name_template": "x"}
        assert conflicts == ["type"]

    def test_doubly_nested_params_flatten_to_a_fixpoint(self):
        flat, conflicts = flatten_action({
            "type": "create_channel",
            "params": {"if_exists": "merge", "params": {"group_id": 5}},
        })
        assert flat == {"type": "create_channel", "if_exists": "merge", "group_id": 5}
        assert conflicts == []
        assert flatten_action(flat) == (flat, [])

    @pytest.mark.parametrize("value", ["text", 3, None, ["a"]])
    def test_non_dict_params_value_is_left_alone(self, value):
        action = {"type": "log_match", "params": value}
        flat, conflicts = flatten_action(action)
        assert flat == action
        assert conflicts == []

    def test_non_dict_action_passes_through(self):
        assert flatten_action("skip") == ("skip", [])

    def test_normalize_actions_reports_conflicts_with_index(self):
        actions, conflicts = normalize_actions([
            {"type": "skip"},
            {"type": "create_channel", "if_exists": "skip", "params": {"if_exists": "merge"}},
        ])
        assert actions == [{"type": "skip"}, {"type": "create_channel", "if_exists": "skip"}]
        assert len(conflicts) == 1
        assert conflicts[0].startswith("actions[1]:")
        assert "if_exists" in conflicts[0]


class TestSchemaLayer:
    def test_from_dict_flattens_nested_params(self):
        action = Action.from_dict(NESTED_CREATE)
        assert action.type == "create_channel"
        assert "params" not in action.params
        assert action.params == {k: v for k, v in FLAT_CREATE.items() if k != "type"}
        assert action.to_dict() == FLAT_CREATE

    def test_validate_rule_accepts_nested_and_validates_the_real_values(self):
        # A nested bad if_exists used to pass (defaults were injected into the
        # wrapper); it must now be validated like a flat one.
        bad = {"type": "create_channel", "params": {"if_exists": "bogus"}}
        result = validate_rule(CONDITIONS, [bad])
        assert result["valid"] is False
        assert any("if_exists" in e for e in result["errors"])
        assert validate_rule(CONDITIONS, [NESTED_CREATE])["valid"] is True

    def test_validate_rule_rejects_conflicting_values(self):
        result = validate_rule(CONDITIONS, [{
            "type": "create_channel",
            "if_exists": "skip",
            "params": {"if_exists": "merge"},
        }])
        assert result["valid"] is False
        assert any("actions[0]" in e and "if_exists" in e for e in result["errors"])

    def test_regex_lint_sees_nested_patterns(self):
        viols = lint_actions_json([{
            "type": "create_channel",
            "params": {
                "name_template": "{stream_name}",
                "name_transform_pattern": "(a+)+b",
                "name_transform_replacement": "",
            },
        }])
        assert [v.field for v in viols] == ["actions[0].name_transform_pattern"]


class TestAnalyzer:
    def test_analyzer_reads_nested_params_from_an_old_bundle(self):
        from channel_pipeline_rule_analyzer import analyze_rule

        rule = {
            "id": 1, "name": "x",
            "match_scope_target_group": False,
            "conditions": [],
            "actions": [{"type": "create_channel",
                         "params": {"name_template": "{stream_name}", "if_exists": "merge"}}],
        }
        codes = {f.code for f in analyze_rule(rule)}
        assert "MERGE_SCOPE_NOT_TARGET_GROUP" in codes


def _stored_rule(session, name, actions_raw):
    rule = ChannelPipelineRule(
        name=name,
        enabled=True,
        priority=0,
        conditions=json.dumps(CONDITIONS),
        actions=actions_raw,
        run_on_refresh=False,
        stop_on_first_match=True,
        sort_order="asc",
        orphan_action="delete",
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    session.add(rule)
    session.commit()
    session.refresh(rule)
    return rule


class TestModelRead:
    def test_get_actions_returns_flat_for_stored_nested_rule(self, test_session):
        rule = _stored_rule(test_session, "legacy", json.dumps([NESTED_CREATE]))
        assert rule.get_actions() == [FLAT_CREATE]
        assert rule.to_dict()["actions"] == [FLAT_CREATE]


class TestRepairPass:
    def test_repair_flattens_nested_rules_and_is_idempotent(self, test_session):
        flat_raw = json.dumps([{"type": "skip"}], indent=None)
        nested = _stored_rule(test_session, "nested", json.dumps([
            {"type": "probe_streams"}, NESTED_CREATE,
        ]))
        flat = _stored_rule(test_session, "flat", flat_raw)
        malformed = _stored_rule(test_session, "malformed", "{not json")
        not_a_list = _stored_rule(test_session, "object", json.dumps({"type": "skip"}))

        with patch("journal.log_entry") as log_entry:
            first = repair_nested_action_params(test_session)
        assert first == {"rules_repaired": 1, "rules_skipped": 2, "conflicts": 0}
        log_entry.assert_called_once()
        kwargs = log_entry.call_args.kwargs
        assert kwargs["category"] == "auto_creation"
        assert kwargs["entity_id"] == nested.id
        assert kwargs["user_initiated"] is False
        assert kwargs["before_value"] == {"actions": [{"type": "probe_streams"}, NESTED_CREATE]}
        assert kwargs["after_value"] == {"actions": [{"type": "probe_streams"}, FLAT_CREATE]}

        test_session.expire_all()
        assert json.loads(test_session.get(ChannelPipelineRule, nested.id).actions) == [
            {"type": "probe_streams"}, FLAT_CREATE,
        ]
        # Untouched rows keep their exact stored text.
        assert test_session.get(ChannelPipelineRule, flat.id).actions == flat_raw
        assert test_session.get(ChannelPipelineRule, malformed.id).actions == "{not json"
        assert test_session.get(ChannelPipelineRule, not_a_list.id).actions == json.dumps({"type": "skip"})

        with patch("journal.log_entry") as log_entry:
            second = repair_nested_action_params(test_session)
        assert second == {"rules_repaired": 0, "rules_skipped": 2, "conflicts": 0}
        log_entry.assert_not_called()

    def test_repair_conflict_keeps_top_level_value_and_counts_it(self, test_session):
        rule = _stored_rule(test_session, "conflict", json.dumps([{
            "type": "create_channel",
            "if_exists": "skip",
            "params": {"if_exists": "merge", "group_id": 3},
        }]))
        with patch("journal.log_entry"):
            result = repair_nested_action_params(test_session)
        assert result == {"rules_repaired": 1, "rules_skipped": 0, "conflicts": 1}
        test_session.expire_all()
        assert json.loads(test_session.get(ChannelPipelineRule, rule.id).actions) == [
            {"type": "create_channel", "if_exists": "skip", "group_id": 3},
        ]

    def test_repair_with_no_rules_is_a_noop(self, test_session):
        with patch("journal.log_entry") as log_entry:
            assert repair_nested_action_params(test_session) == {
                "rules_repaired": 0, "rules_skipped": 0, "conflicts": 0,
            }
        log_entry.assert_not_called()


class TestStoredNestedRuleReachesExecutorWithRealValues:
    @pytest.mark.asyncio
    async def test_executor_receives_stored_values_not_defaults(self, test_session):
        from channel_pipeline_executor import ActionExecutor, ActionResult, ExecutionContext
        from channel_pipeline_evaluator import StreamContext

        rule = _stored_rule(test_session, "legacy", json.dumps([NESTED_CREATE]))
        captured = {}

        async def _capture(action, *args, **kwargs):
            captured["params"] = dict(action.params)
            return ActionResult(success=True, action_type=action.type, description="captured")

        executor = ActionExecutor(MagicMock(), existing_channels=[], existing_groups=[])
        with patch.object(ActionExecutor, "_execute_create_channel", side_effect=_capture):
            await executor.execute(
                rule.get_actions()[0],
                StreamContext(stream_id=1, stream_name="ESPN", m3u_account_id=1),
                ExecutionContext(),
                rule_target_group_id=42,
            )

        assert captured["params"]["if_exists"] == "merge"
        assert captured["params"]["channel_number"] == "1000-1299"
        assert captured["params"]["group_id"] == 1689
        assert captured["params"]["name_template"] == "{stream_name} HD"
        assert "params" not in captured["params"]

    @pytest.mark.asyncio
    async def test_raw_nested_dict_reaches_executor_flattened(self):
        """The executor's own ``Action.from_dict`` normalizes, too."""
        from channel_pipeline_executor import ActionExecutor, ActionResult, ExecutionContext
        from channel_pipeline_evaluator import StreamContext

        captured = {}

        async def _capture(action, *args, **kwargs):
            captured["params"] = dict(action.params)
            return ActionResult(success=True, action_type=action.type, description="captured")

        executor = ActionExecutor(MagicMock(), existing_channels=[], existing_groups=[])
        with patch.object(ActionExecutor, "_execute_create_channel", side_effect=_capture):
            await executor.execute(
                json.loads(json.dumps(NESTED_CREATE)),
                StreamContext(stream_id=1, stream_name="ESPN", m3u_account_id=1),
                ExecutionContext(),
            )
        assert captured["params"]["if_exists"] == "merge"
        assert captured["params"]["group_id"] == 1689

    @pytest.mark.asyncio
    async def test_real_create_uses_stored_group_and_number_range(self, test_session):
        """End to end through the real create_channel code, no capture."""
        from channel_pipeline_executor import ActionExecutor, ExecutionContext
        from channel_pipeline_evaluator import StreamContext

        rule = _stored_rule(test_session, "legacy", json.dumps([NESTED_CREATE]))
        created = {}

        async def _create_channel(data):
            created["data"] = data
            return {"id": 4242, "name": data["name"],
                    "channel_group_id": data.get("channel_group_id"),
                    "streams": data.get("streams", [])}

        client = MagicMock()
        client.create_channel = AsyncMock(side_effect=_create_channel)
        client.update_channel = AsyncMock(return_value={})
        executor = ActionExecutor(
            client, existing_channels=[],
            existing_groups=[{"id": 1689, "name": "Sports"}, {"id": 42, "name": "Rule"}],
        )
        result = await executor.execute(
            rule.get_actions()[0],
            StreamContext(stream_id=7, stream_name="ESPN", m3u_account_id=1),
            ExecutionContext(),
            rule_target_group_id=42,
        )
        assert result.success is True, result
        assert created["data"]["name"] == "ESPN HD"
        assert created["data"]["channel_group_id"] == 1689
        assert 1000 <= created["data"]["channel_number"] <= 1299

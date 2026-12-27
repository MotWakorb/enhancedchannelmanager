"""
Compound normalization conditions accept only the types the engine evaluates
(enhancedchannelmanager-zduak).

A compound condition is ``{type, value, negate, case_sensitive}``. It has no
slot for a tag group id or a match position, and
``NormalizationEngine._match_compound_conditions`` evaluates each entry with
``_match_single_condition``, which logs "Unknown condition type" and returns
no match for anything outside ``COMPOUND_CONDITION_TYPES``. A ``tag_group``
entry saved through the editor, the API or MCP therefore never matched (and,
negated, always matched). Saving such a condition is now refused with a 422;
rows already stored keep loading and keep their existing behaviour.
"""
from __future__ import annotations

import json

import pytest

from models import NormalizationRule, NormalizationRuleGroup, TagGroup
from normalization_engine import COMPOUND_CONDITION_TYPES, NormalizationEngine


@pytest.fixture
def norm_group(test_session):
    group = NormalizationRuleGroup(
        name="Compound Types Group", enabled=True, priority=0, is_builtin=False
    )
    test_session.add(group)
    test_session.commit()
    test_session.refresh(group)
    return group


def _stored_rule(test_session, group, conditions, logic="AND", action_type="remove"):
    rule = NormalizationRule(
        group_id=group.id,
        name="Legacy compound",
        enabled=True,
        priority=0,
        conditions=json.dumps(conditions),
        condition_logic=logic,
        action_type=action_type,
        is_builtin=False,
    )
    test_session.add(rule)
    test_session.commit()
    test_session.refresh(rule)
    return rule


def _create_payload(group_id, conditions):
    return {
        "group_id": group_id,
        "name": "Compound rule",
        "action_type": "remove",
        "conditions": conditions,
        "condition_logic": "AND",
    }


class TestCreateRefusesUnevaluatedCompoundTypes:
    @pytest.mark.asyncio
    async def test_tag_group_compound_condition_is_refused(
        self, async_client, test_session, norm_group
    ):
        payload = _create_payload(norm_group.id, [
            {"type": "contains", "value": "HD"},
            {"type": "tag_group", "value": "", "negate": False},
        ])
        response = await async_client.post("/api/normalization/rules", json=payload)

        assert response.status_code == 422
        err = response.json()["detail"]["error"]
        assert err["code"] == "UNSUPPORTED_CONDITION_TYPE"
        assert "Tag Group" in err["message"]
        assert err["details"][0]["field"] == "conditions[1].type"
        stored = test_session.query(NormalizationRule).filter(
            NormalizationRule.group_id == norm_group.id
        ).count()
        assert stored == 0

    @pytest.mark.asyncio
    async def test_unknown_compound_condition_type_is_refused(
        self, async_client, norm_group
    ):
        payload = _create_payload(norm_group.id, [{"type": "equals", "value": "ESPN"}])
        response = await async_client.post("/api/normalization/rules", json=payload)

        assert response.status_code == 422
        err = response.json()["detail"]["error"]
        assert err["code"] == "UNSUPPORTED_CONDITION_TYPE"
        assert err["details"][0]["field"] == "conditions[0].type"
        # The submitted value is not reflected back into the message.
        assert "equals" not in err["message"]

    @pytest.mark.asyncio
    async def test_non_string_type_is_refused_not_a_500(self, async_client, norm_group):
        payload = _create_payload(norm_group.id, [{"type": ["regex"], "value": "HD"}])
        response = await async_client.post("/api/normalization/rules", json=payload)
        assert response.status_code == 422
        assert response.json()["detail"]["error"]["code"] == "UNSUPPORTED_CONDITION_TYPE"

    @pytest.mark.asyncio
    async def test_every_evaluated_type_is_accepted(self, async_client, norm_group):
        conditions = [
            {"type": ctype, "value": "" if ctype == "always" else "HD"}
            for ctype in sorted(COMPOUND_CONDITION_TYPES)
        ]
        payload = _create_payload(norm_group.id, conditions)
        payload["condition_logic"] = "OR"
        response = await async_client.post("/api/normalization/rules", json=payload)

        assert response.status_code == 200
        assert response.json()["conditions"] == conditions

    @pytest.mark.asyncio
    async def test_type_omitted_defaults_to_always_and_is_accepted(
        self, async_client, norm_group
    ):
        payload = _create_payload(norm_group.id, [{"value": "HD"}])
        response = await async_client.post("/api/normalization/rules", json=payload)
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_simple_tag_group_rule_is_still_accepted(
        self, async_client, test_session, norm_group
    ):
        tag_group = TagGroup(name="Compound Types Quality", is_builtin=False)
        test_session.add(tag_group)
        test_session.commit()
        test_session.refresh(tag_group)
        payload = {
            "group_id": norm_group.id,
            "name": "Simple tag group",
            "condition_type": "tag_group",
            "tag_group_id": tag_group.id,
            "tag_match_position": "suffix",
            "action_type": "strip_suffix",
        }
        response = await async_client.post("/api/normalization/rules", json=payload)
        assert response.status_code == 200
        assert response.json()["condition_type"] == "tag_group"


class TestUpdateRefusesUnevaluatedCompoundTypes:
    @pytest.mark.asyncio
    async def test_patch_with_tag_group_condition_is_refused_and_row_unchanged(
        self, async_client, test_session, norm_group
    ):
        original = [{"type": "contains", "value": "HD"}]
        rule = _stored_rule(test_session, norm_group, original)

        response = await async_client.patch(
            f"/api/normalization/rules/{rule.id}",
            json={"conditions": [{"type": "tag_group", "value": ""}]},
        )

        assert response.status_code == 422
        assert response.json()["detail"]["error"]["code"] == "UNSUPPORTED_CONDITION_TYPE"
        test_session.expire_all()
        reloaded = test_session.get(NormalizationRule, rule.id)
        assert json.loads(reloaded.conditions) == original


class TestStoredTagGroupCompoundRulesAreUntouched:
    """Rows saved before the refusal existed must load and behave as before."""

    LEGACY = [
        {"type": "contains", "value": "HD"},
        {"type": "tag_group", "value": "", "negate": False},
    ]

    @pytest.mark.asyncio
    async def test_stored_row_still_loads(self, async_client, test_session, norm_group):
        rule = _stored_rule(test_session, norm_group, self.LEGACY)

        response = await async_client.get(f"/api/normalization/rules/{rule.id}")

        assert response.status_code == 200
        assert response.json()["conditions"] == self.LEGACY

    @pytest.mark.asyncio
    async def test_patch_that_leaves_conditions_alone_still_saves(
        self, async_client, test_session, norm_group
    ):
        rule = _stored_rule(test_session, norm_group, self.LEGACY)

        response = await async_client.patch(
            f"/api/normalization/rules/{rule.id}", json={"enabled": False},
        )

        assert response.status_code == 200
        assert response.json()["enabled"] is False
        assert response.json()["conditions"] == self.LEGACY

    def test_engine_behaviour_for_stored_row_is_unchanged(self, test_session, norm_group):
        # AND with a never-matching tag_group entry: the rule never fires.
        _stored_rule(test_session, norm_group, self.LEGACY)
        engine = NormalizationEngine(test_session)
        result = engine.normalize("ESPN HD", group_ids=[norm_group.id], resolve_mapping=False)
        assert result.normalized == "ESPN HD"

    def test_engine_negated_stored_entry_still_matches(self, test_session, norm_group):
        # NOT tag_group has always evaluated to true; that is preserved.
        _stored_rule(test_session, norm_group, [
            {"type": "ends_with", "value": "HD"},
            {"type": "tag_group", "value": "", "negate": True},
        ])
        engine = NormalizationEngine(test_session)
        result = engine.normalize("ESPN HD", group_ids=[norm_group.id], resolve_mapping=False)
        assert result.normalized == "ESPN"

"""GH #1055 / enhancedchannelmanager-7f1v1: write paths store actions FLAT.

Every API path that writes ``auto_creation_rules.actions`` (create, update,
duplicate, YAML import) must store the flat action shape even when the
client sends the nested ``{"type": ..., "params": {...}}`` form, and must
reject a request that gives the same key both ways with different values.
Layer: FastAPI router + real in-memory SQLite (raw column inspected).
"""
import json
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from models import ChannelPipelineRule


NESTED_CREATE = {
    "type": "create_channel",
    "params": {
        "name_template": "{stream_name}",
        "channel_number": "1000-1299",
        "group_id": 1689,
        "if_exists": "merge",
    },
}
FLAT_CREATE = {
    "type": "create_channel",
    "name_template": "{stream_name}",
    "channel_number": "1000-1299",
    "group_id": 1689,
    "if_exists": "merge",
}
CONFLICTING = {
    "type": "create_channel",
    "if_exists": "skip",
    "params": {"if_exists": "merge"},
}


def _payload(actions, name="repro"):
    return {
        "name": name,
        "enabled": True,
        "conditions": [{"type": "always"}],
        "actions": actions,
    }


def _raw_actions(session, rule_id):
    session.expire_all()
    return json.loads(session.get(ChannelPipelineRule, rule_id).actions)


class TestCreateAndUpdate:
    @pytest.mark.asyncio
    async def test_create_with_nested_params_stores_flat_and_get_shows_fields(
        self, async_client, test_session
    ):
        with patch("routers.channel_pipeline.journal"):
            created = await async_client.post(
                "/api/auto-creation/rules", json=_payload([NESTED_CREATE])
            )
        assert created.status_code == 200, created.text
        rule_id = created.json()["id"]
        assert created.json()["actions"] == [FLAT_CREATE]
        assert _raw_actions(test_session, rule_id) == [FLAT_CREATE]

        loaded = await async_client.get(f"/api/auto-creation/rules/{rule_id}")
        assert loaded.status_code == 200
        action = loaded.json()["actions"][0]
        # The fields the editor reads are present at the top level.
        assert action["name_template"] == "{stream_name}"
        assert action["channel_number"] == "1000-1299"
        assert action["group_id"] == 1689
        assert action["if_exists"] == "merge"
        assert "params" not in action

    @pytest.mark.asyncio
    async def test_create_with_conflicting_values_is_rejected_and_not_stored(
        self, async_client, test_session
    ):
        with patch("routers.channel_pipeline.journal"):
            response = await async_client.post(
                "/api/auto-creation/rules", json=_payload([CONFLICTING], name="conflict")
            )
        assert response.status_code == 422, response.text
        assert "if_exists" in response.text
        assert test_session.query(ChannelPipelineRule).filter_by(name="conflict").count() == 0

    @pytest.mark.asyncio
    async def test_update_with_nested_params_stores_flat(self, async_client, test_session):
        with patch("routers.channel_pipeline.journal"):
            created = await async_client.post(
                "/api/auto-creation/rules", json=_payload([{"type": "skip"}])
            )
            rule_id = created.json()["id"]
            updated = await async_client.put(
                f"/api/auto-creation/rules/{rule_id}", json={"actions": [NESTED_CREATE]}
            )
        assert updated.status_code == 200, updated.text
        assert updated.json()["actions"] == [FLAT_CREATE]
        assert _raw_actions(test_session, rule_id) == [FLAT_CREATE]

    @pytest.mark.asyncio
    async def test_update_with_conflicting_values_is_rejected(self, async_client, test_session):
        with patch("routers.channel_pipeline.journal"):
            created = await async_client.post(
                "/api/auto-creation/rules", json=_payload([{"type": "skip"}])
            )
            rule_id = created.json()["id"]
            updated = await async_client.put(
                f"/api/auto-creation/rules/{rule_id}", json={"actions": [CONFLICTING]}
            )
        assert updated.status_code == 422, updated.text
        assert _raw_actions(test_session, rule_id) == [{"type": "skip"}]

    @pytest.mark.asyncio
    async def test_validate_endpoint_reports_conflict(self, async_client):
        response = await async_client.post(
            "/api/auto-creation/validate",
            json={"conditions": [{"type": "always"}], "actions": [CONFLICTING]},
        )
        assert response.status_code == 200
        assert response.json()["valid"] is False
        assert any("if_exists" in e for e in response.json()["errors"])


class TestAnalyzeBody:
    @pytest.mark.asyncio
    async def test_analyze_body_sees_nested_values(self, async_client):
        body = _payload([{"type": "create_channel",
                          "params": {"name_template": "{stream_name}", "if_exists": "merge"}}])
        body["match_scope_target_group"] = False
        response = await async_client.post("/api/auto-creation/rules/analyze-body", json=body)
        assert response.status_code == 200, response.text
        codes = {f["code"] for r in response.json()["rules"] for f in r["findings"]}
        assert "MERGE_SCOPE_NOT_TARGET_GROUP" in codes


class TestDuplicate:
    @pytest.mark.asyncio
    async def test_duplicating_a_legacy_nested_rule_stores_the_copy_flat(
        self, async_client, test_session
    ):
        legacy = ChannelPipelineRule(
            name="legacy",
            enabled=True,
            priority=0,
            conditions=json.dumps([{"type": "always"}]),
            actions=json.dumps([NESTED_CREATE]),
            run_on_refresh=False,
            stop_on_first_match=True,
            sort_order="asc",
            orphan_action="delete",
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        test_session.add(legacy)
        test_session.commit()
        with patch("routers.channel_pipeline.journal"):
            copied = await async_client.post(f"/api/auto-creation/rules/{legacy.id}/duplicate")
        assert copied.status_code == 200, copied.text
        assert _raw_actions(test_session, copied.json()["id"]) == [FLAT_CREATE]


class TestYamlImport:
    @staticmethod
    def _client():
        client = AsyncMock()
        client.get_channel_groups.return_value = [{"id": 1689, "name": "Sports"}]
        client.get_m3u_accounts.return_value = []
        return client

    @pytest.mark.asyncio
    async def test_import_with_nested_params_stores_flat(self, async_client, test_session):
        import yaml

        content = yaml.safe_dump({"rules": [_payload([NESTED_CREATE], name="imported")]})
        with patch("routers.channel_pipeline.get_client", return_value=self._client()), \
             patch("routers.channel_pipeline.journal"):
            response = await async_client.post(
                "/api/auto-creation/import/yaml", json={"yaml_content": content}
            )
        assert response.status_code == 200, response.text
        assert response.json()["errors"] == []
        test_session.expire_all()
        stored = test_session.query(ChannelPipelineRule).filter_by(name="imported").one()
        assert json.loads(stored.actions) == [FLAT_CREATE]

    @pytest.mark.asyncio
    async def test_import_with_nested_group_name_resolves_it(self, async_client, test_session):
        import yaml

        action = {"type": "create_channel",
                  "params": {"name_template": "{stream_name}", "group_name": "Sports"}}
        content = yaml.safe_dump({"rules": [_payload([action], name="by-name")]})
        with patch("routers.channel_pipeline.get_client", return_value=self._client()), \
             patch("routers.channel_pipeline.journal"):
            response = await async_client.post(
                "/api/auto-creation/import/yaml", json={"yaml_content": content}
            )
        assert response.status_code == 200, response.text
        test_session.expire_all()
        stored = test_session.query(ChannelPipelineRule).filter_by(name="by-name").one()
        assert json.loads(stored.actions) == [
            {"type": "create_channel", "name_template": "{stream_name}", "group_id": 1689},
        ]

    @pytest.mark.asyncio
    async def test_import_with_conflicting_values_reports_rule_error(
        self, async_client, test_session
    ):
        import yaml

        content = yaml.safe_dump({"rules": [_payload([CONFLICTING], name="conflict")]})
        with patch("routers.channel_pipeline.get_client", return_value=self._client()), \
             patch("routers.channel_pipeline.journal"):
            response = await async_client.post(
                "/api/auto-creation/import/yaml", json={"yaml_content": content}
            )
        assert response.status_code == 200, response.text
        errors = response.json()["errors"]
        assert len(errors) == 1 and errors[0]["rule_name"] == "conflict"
        assert any("if_exists" in e for e in errors[0]["errors"])
        assert test_session.query(ChannelPipelineRule).filter_by(name="conflict").count() == 0


class TestActionSchemaDescribesFlatShape:
    @pytest.mark.asyncio
    async def test_schema_documents_flat_wire_format(self, async_client):
        response = await async_client.get("/api/auto-creation/schema/actions")
        assert response.status_code == 200
        wire = response.json()["wire_format"]
        assert wire["shape"] == "flat"
        example = wire["example"]
        assert example["type"] == "create_channel"
        assert "params" not in example
        assert "name_template" in example
        # The per-type parameter catalogue is still served under "params".
        actions = {a["type"]: a for a in response.json()["actions"]}
        assert "name_template" in actions["create_channel"]["params"]

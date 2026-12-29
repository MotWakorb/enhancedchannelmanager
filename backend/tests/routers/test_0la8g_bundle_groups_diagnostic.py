"""A real debug bundle arms MERGE_STREAMS_NO_TARGET_CHANNELS (bead 0la8g).

The rule analyzer's ``MERGE_STREAMS_NO_TARGET_CHANNELS`` check reads
``channel_groups_diagnostic["groups"]`` as a list of ``{id, name,
channel_count}``. The debug-bundle generator
(:func:`routers.channel_groups.build_channel_groups_diagnostic`) wrote
``channels_by_group_id`` instead, and that map only holds groups that HAVE
channels, so an empty target group was absent from it rather than present with
a zero. The finding could therefore never fire on a real bundle uploaded to
``/rules/analyze/from-bundle``; the only test of that path fed it a hand-built
``{"groups": [...]}`` the generator never produced.

Every test here drives the REAL bundle builder and posts its bytes to the REAL
route, so the generator and the analyzer are checked against each other rather
than each against a fixture of what the other is assumed to emit.
"""
from __future__ import annotations

import json
from datetime import datetime

import pytest
import yaml

from models import ChannelPipelineRule
from tests.routers.test_d0hoc_debug_bundle_credential_leak import (
    build_bundle,
    extract_members,
)

BUNDLE_ROUTE = "/api/auto-creation/rules/analyze/from-bundle"
FINDING = "MERGE_STREAMS_NO_TARGET_CHANNELS"

# Dispatcharr's channel-group objects carry ``channel_count`` (the same field
# /api/channel-groups surfaces). Group 10 holds the harness's one channel;
# group 99 exists in Dispatcharr but has none.
GROUPS = [
    {"id": 10, "name": "Synthetic Group", "channel_count": 1},
    {"id": 99, "name": "Empty Target", "channel_count": 0},
]


def _add_merge_rule(session, target_group_id: int) -> None:
    session.add(ChannelPipelineRule(
        name=f"Merge into {target_group_id}",
        enabled=True,
        priority=0,
        conditions=json.dumps([{"type": "stream_name_contains", "value": "ESPN"}]),
        actions=json.dumps([{"type": "merge_streams", "target": "auto"}]),
        target_group_id=target_group_id,
        run_on_refresh=False,
        stop_on_first_match=True,
        sort_order="asc",
        orphan_action="delete",
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    ))
    session.commit()


async def _real_bundle(test_engine, test_session, target_group_id: int) -> bytes:
    _add_merge_rule(test_session, target_group_id)
    return await build_bundle(test_engine, groups=GROUPS)


async def _analyze(async_client, payload: bytes) -> set[str]:
    response = await async_client.post(
        BUNDLE_ROUTE,
        files={"file": ("debug.tar.gz", payload, "application/gzip")},
    )
    assert response.status_code == 200, response.text
    return {f["code"] for r in response.json()["rules"] for f in r["findings"]}


class TestTheBundleCarriesWhatTheAnalyzerReads:
    @pytest.mark.asyncio
    async def test_diagnostic_lists_every_group_with_its_channel_count(
        self, async_client, test_engine, test_session,
    ):
        payload = await _real_bundle(test_engine, test_session, 99)
        members = extract_members(payload)
        diagnostic = json.loads(members["channel_groups_diagnostic.json"])
        assert "error" not in diagnostic, diagnostic
        assert diagnostic["groups"] == [
            {"id": 10, "name": "Synthetic Group", "channel_count": 1},
            {"id": 99, "name": "Empty Target", "channel_count": 0},
        ]
        # The pre-existing keys stay, for anyone already reading them.
        assert diagnostic["channels_by_group_id"]["10"]["count"] == 1
        # The rule the analyzer will check really targets group 99.
        rules = yaml.safe_load(members["rules.yaml"])["rules"]
        assert [r["target_group_id"] for r in rules] == [99]


class TestFromBundleFindingFires:
    @pytest.mark.asyncio
    async def test_merge_into_empty_group_is_flagged(
        self, async_client, test_engine, test_session,
    ):
        payload = await _real_bundle(test_engine, test_session, 99)
        assert FINDING in await _analyze(async_client, payload)

    @pytest.mark.asyncio
    async def test_merge_into_populated_group_is_not_flagged(
        self, async_client, test_engine, test_session,
    ):
        payload = await _real_bundle(test_engine, test_session, 10)
        assert FINDING not in await _analyze(async_client, payload)


class TestGroupCountWithoutDispatcharrField:
    @pytest.mark.asyncio
    async def test_missing_upstream_count_is_none_not_zero(self, async_client):
        """No ``channel_count`` from Dispatcharr must not read as "empty".

        Counting the bundle's own channel list instead would turn a partially
        fetched catalog (a skipped page) into false zeros, and the analyzer
        treats ``None`` as unknown and stays silent. (``async_client`` is
        requested for the database patching the generator's hidden-group
        query needs.)
        """
        from routers.channel_groups import build_channel_groups_diagnostic

        diagnostic = build_channel_groups_diagnostic(
            [{"id": 5, "name": "No Count Field"}], [],
        )
        assert diagnostic["groups"] == [
            {"id": 5, "name": "No Count Field", "channel_count": None},
        ]

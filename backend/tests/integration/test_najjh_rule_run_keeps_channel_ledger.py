"""Bead enhancedchannelmanager-najjh: a rule set to merge if the channel
exists created duplicate channels when it was run a second time.

Reproduced on a throwaway Dispatcharr 0.35.1 with a synthetic M3U: the
rule's own Run button (``POST /api/channel-pipeline/rules/{id}/run``) made a
new channel on every run, while ``POST /api/channel-pipeline/run`` did not.

The cause is the execution row, not the lookup. The per-rule route records
``rule_id`` on the execution it creates up front. The engine reloads that row,
and ``ChannelPipelineExecution.rule`` is a joined relationship, so the rule
comes with it, holding the ledger as it was BEFORE the run. Pass 4 then writes
the channels the run created into the rule's ``managed_channel_ids`` ledger.
Finally ``_save_execution`` merges the execution back, and the merge cascaded
into the stale rule and wrote the old ledger (``None`` on a first run) over
the new one. On the next run the rule's own channels were not in any ledger,
so the manual-channel gate (GH #801 / bead 0ippw) treated them as hand-built
and the rule created another copy.

Everything here is real except Dispatcharr: a SQLite database, the router's
own pending-execution helper and the real engine. The fake Dispatcharr
returns channels the way the real one does, without any ``auto_created``
marker.
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.orm import sessionmaker

import channel_pipeline_engine as engine_module
import database
from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineExecution, ChannelPipelineRule

GROUP_ID = 42
STREAM_ID = 201
STREAM_NAME = "Synth Sports"


@pytest.fixture
def wired_db(test_engine, monkeypatch):
    """Point every ``get_session`` on the run path at the test database."""
    SessionLocal = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False
    )
    monkeypatch.setattr(database, "_SessionLocal", SessionLocal)
    monkeypatch.setattr(engine_module, "get_session", SessionLocal)
    session = SessionLocal()
    try:
        session.query(ChannelPipelineExecution).delete()
        session.query(ChannelPipelineRule).delete()
        session.commit()
    finally:
        session.close()
    return SessionLocal


def _add_rule(SessionLocal, orphan_action: str) -> int:
    session = SessionLocal()
    try:
        rule = ChannelPipelineRule(
            name="Synth merge rule",
            enabled=True,
            priority=0,
            conditions=json.dumps([{"type": "stream_name_contains", "value": "Sports"}]),
            actions=json.dumps([{
                "type": "create_channel",
                "name_template": "{stream_name}",
                "if_exists": "merge",
                "group_id": GROUP_ID,
            }]),
            orphan_action=orphan_action,
        )
        session.add(rule)
        session.commit()
        return rule.id
    finally:
        session.close()


class FakeDispatcharr:
    """Keeps the channels it creates and lists them on the next run, the way
    the real API does: no ``auto_created`` key, because Dispatcharr neither
    stores nor returns ECM's provenance."""

    def __init__(self):
        self.channels: list[dict] = []
        self.client = MagicMock()
        self.client.get_channels = AsyncMock(side_effect=self._list_channels)
        self.client.get_channel_groups = AsyncMock(
            return_value=[{"id": GROUP_ID, "name": "Synth Target"}]
        )
        self.client.get_m3u_accounts = AsyncMock(
            return_value=[{"id": 1, "name": "Synth Provider"}]
        )
        self.client.get_streams = AsyncMock(side_effect=self._list_streams)
        self.client.create_channel = AsyncMock(side_effect=self._create_channel)
        self.client.update_channel = AsyncMock(side_effect=self._update_channel)
        self.client.get_epg_data = AsyncMock(return_value=[])
        self.client.get_epg_sources = AsyncMock(return_value=[])

    async def _list_channels(self, page=1, page_size=100, **_):
        rows = [dict(c, streams=list(c["streams"])) for c in self.channels]
        return {"count": len(rows), "next": None, "results": rows}

    async def _list_streams(self, page=1, page_size=1000, m3u_account=None, **_):
        rows = [{
            "id": STREAM_ID, "name": STREAM_NAME,
            "channel_group": GROUP_ID, "m3u_account": 1,
        }]
        rows = [r for r in rows if m3u_account in (None, r["m3u_account"])]
        return {"count": len(rows), "results": rows}

    async def _create_channel(self, payload):
        assert "auto_created" not in payload
        channel = {
            "id": 1000 + len(self.channels),
            "name": payload["name"],
            "channel_group_id": payload.get("channel_group_id"),
            "channel_number": payload.get("channel_number"),
            "streams": list(payload.get("streams") or []),
        }
        self.channels.append(channel)
        return dict(channel)

    async def _update_channel(self, channel_id, data):
        for channel in self.channels:
            if channel["id"] == channel_id and "streams" in data:
                channel["streams"] = list(data["streams"])
        return {}


async def _run_like_the_rule_run_button(engine, rule_id: int) -> dict:
    """What ``POST /rules/{rule_id}/run`` does: pre-create the execution row
    with the rule's id and name, then run the rule against that row."""
    from routers.channel_pipeline import _create_pending_execution

    execution_id = _create_pending_execution(
        mode="execute", triggered_by="api",
        rule_id=rule_id, rule_name="Synth merge rule",
    )
    return await engine.run_rule(
        rule_id=rule_id, dry_run=False, triggered_by="api",
        execution_id=execution_id,
    )


def _ledger(SessionLocal, rule_id: int) -> list[int]:
    session = SessionLocal()
    try:
        rule = session.query(ChannelPipelineRule).filter(
            ChannelPipelineRule.id == rule_id
        ).one()
        return rule.get_managed_channel_ids()
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("orphan_action", ["none", "delete"])
async def test_second_run_from_the_rule_merges_instead_of_duplicating(
    wired_db, orphan_action
):
    rule_id = _add_rule(wired_db, orphan_action)
    dispatcharr = FakeDispatcharr()

    first = await _run_like_the_rule_run_button(
        ChannelPipelineEngine(dispatcharr.client), rule_id
    )
    assert first["channels_created"] == 1
    created_id = dispatcharr.channels[0]["id"]
    assert _ledger(wired_db, rule_id) == [created_id], (
        "The run's ledger write was lost when the execution row was saved."
    )

    second = await _run_like_the_rule_run_button(
        ChannelPipelineEngine(dispatcharr.client), rule_id
    )

    assert second["channels_created"] == 0, (
        "Run 2 created a duplicate of the channel run 1 created."
    )
    assert [c["name"] for c in dispatcharr.channels] == [STREAM_NAME]
    dispatcharr.client.create_channel.assert_awaited_once()
    assert _ledger(wired_db, rule_id) == [created_id]


@pytest.mark.asyncio
async def test_saving_the_execution_does_not_write_the_rule_back(wired_db):
    """The mechanism on its own: an execution reloaded with its rule, saved
    after the rule changed, leaves the rule as it now is."""
    rule_id = _add_rule(wired_db, "delete")
    from routers.channel_pipeline import _create_pending_execution

    execution_id = _create_pending_execution(
        mode="execute", triggered_by="api",
        rule_id=rule_id, rule_name="Synth merge rule",
    )
    engine = ChannelPipelineEngine(MagicMock())
    execution = await engine._load_execution(execution_id)
    assert execution.rule is not None  # the stale copy rides along

    session = wired_db()
    try:
        rule = session.query(ChannelPipelineRule).filter(
            ChannelPipelineRule.id == rule_id
        ).one()
        rule.set_managed_channel_ids([7, 8])
        rule.enabled = False  # an operator edit made while the run was going
        session.commit()
    finally:
        session.close()

    execution.status = "completed"
    await engine._save_execution(execution)

    session = wired_db()
    try:
        rule = session.query(ChannelPipelineRule).filter(
            ChannelPipelineRule.id == rule_id
        ).one()
        saved = session.query(ChannelPipelineExecution).filter(
            ChannelPipelineExecution.id == execution_id
        ).one()
        assert rule.get_managed_channel_ids() == [7, 8]
        assert rule.enabled is False
        assert saved.status == "completed"
        assert saved.rule_id == rule_id
    finally:
        session.close()


@pytest.mark.asyncio
async def test_a_hand_built_channel_with_the_same_name_is_still_protected(wired_db):
    """The fix keeps the orzck protection: a channel no rule created is not a
    merge target unless the rule opts in, run after run."""
    rule_id = _add_rule(wired_db, "none")
    dispatcharr = FakeDispatcharr()
    dispatcharr.channels.append({
        "id": 77, "name": STREAM_NAME, "channel_group_id": GROUP_ID,
        "channel_number": 1, "streams": [],
    })

    await _run_like_the_rule_run_button(
        ChannelPipelineEngine(dispatcharr.client), rule_id
    )
    await _run_like_the_rule_run_button(
        ChannelPipelineEngine(dispatcharr.client), rule_id
    )

    manual = next(c for c in dispatcharr.channels if c["id"] == 77)
    assert manual["streams"] == []
    # One auto channel next to the hand-built one, made once, then reused.
    assert len(dispatcharr.channels) == 2
    dispatcharr.client.create_channel.assert_awaited_once()

"""Bead enhancedchannelmanager-njvjm (GH #1224): the Create Channel event
schedule is reachable over MCP.

The schedule is three keys on a create_channel action
(``event_show_before_minutes``, ``event_duration_minutes``,
``event_remove_after_minutes``), so the existing rule create/update tools
carry it; no new tool or route. A dry run through ``run_channel_pipeline``
lists the schedule warnings, when a skipped event's channel appears, and why
channels leave. Stream names are synthetic.
"""
import pytest
from unittest.mock import AsyncMock, patch

from ecm_client import ECMClient
from tools.channel_pipeline import _coerce_actions

KEYS = ("event_show_before_minutes", "event_duration_minutes", "event_remove_after_minutes")


def _register_and_get_mcp():
    from tools.channel_pipeline import register
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("test")
    register(mcp)
    return mcp


def test_create_tool_description_documents_the_schedule():
    tools = {t.name: t for t in _register_and_get_mcp()._tool_manager.list_tools()}
    description = tools["create_channel_pipeline_rule"].description
    for key in KEYS:
        assert key in description
    assert "does not run rules at event times" in description


def test_stringified_schedule_values_are_coerced():
    (action,) = _coerce_actions([{
        "type": "create_channel",
        "event_show_before_minutes": "180",
        "event_duration_minutes": "150.0",
        "event_remove_after_minutes": 30.0,
    }])
    assert action["event_show_before_minutes"] == 180
    assert action["event_duration_minutes"] == "150.0"  # not an int: backend rejects it
    assert action["event_remove_after_minutes"] == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, endpoint_args", [
    ("create_channel_pipeline_rule", {"name": "Cycling",
                                      "conditions": [{"type": "stream_name_contains",
                                                      "value": "Cycling"}]}),
    ("update_channel_pipeline_rule", {"rule_id": 7}),
])
async def test_schedule_keys_reach_the_backend_body(tool, endpoint_args):
    mcp = _register_and_get_mcp()
    client = ECMClient()
    client.post = AsyncMock(return_value={"rule": {"id": 7}})
    client.put = AsyncMock(return_value={"rule": {"id": 7}})
    client.patch = AsyncMock(return_value={"rule": {"id": 7}})
    with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
        result = await mcp.call_tool(tool, {
            **endpoint_args,
            "actions": [{
                "type": "create_channel",
                "event_show_before_minutes": 180,
                "event_duration_minutes": 150,
                "event_remove_after_minutes": 30,
            }],
        })
    assert "not in this endpoint's request_fields" not in str(result)
    sent = [m for m in (client.post, client.put, client.patch) if m.await_count]
    assert len(sent) == 1
    (action,) = sent[0].call_args.kwargs["json_data"]["actions"]
    assert action["event_show_before_minutes"] == 180
    assert action["event_duration_minutes"] == 150
    assert action["event_remove_after_minutes"] == 30


@pytest.mark.asyncio
async def test_dry_run_lists_appears_at_removal_reasons_and_warnings():
    preview = {
        "streams_evaluated": 3, "streams_matched": 1, "channels_created": 1,
        "dry_run_results": [
            {"stream_id": None, "stream_name": "[Event schedule] Rule 'Cycling'",
             "rule_id": 1, "rule_name": "Cycling",
             "action": "Warning: ECM does not run rules at event times: give the rule its own schedule.",
             "would_create": False, "would_modify": False,
             "event_schedule_warning": True,
             "warning_code": "event_schedule_needs_rule_schedule"},
            {"stream_id": 601, "stream_name": "Cycling: Later Race | Jan 1 2027 20:00",
             "rule_id": 1, "rule_name": "Cycling",
             "action": "Not yet: event starts 2027-01-01 20:00 CST; its channel appears at 2027-01-01 17:00 CST",
             "would_create": False, "would_modify": False,
             "event_window": {"status": "before_window", "appears_at": "2027-01-01T17:00:00-06:00"}},
            {"stream_id": 602, "stream_name": "Cycling: Soon Race | Jan 1 2027 14:00",
             "rule_id": 1, "rule_name": "Cycling", "action": "Would create channel",
             "would_create": True, "would_modify": False,
             "event_window": {"status": "inside", "removes_at": "2027-01-01T17:30:00-06:00"}},
            {"stream_id": None, "stream_name": "[Orphan] Cycling: Ended Stage",
             "rule_id": 1, "rule_name": "Cycling",
             "action": "Would delete orphaned channel 'Cycling: Ended Stage': event ended (assumed end 2027-01-01 11:00 CST, removal time 2027-01-01 11:30 CST)",
             "would_create": False, "would_modify": False,
             "event_window": {"status": "after_window", "reason": "event_ended"}},
        ],
    }
    client = AsyncMock()
    client.call_endpoint.side_effect = [{"preview": preview}]
    with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
        mcp = _register_and_get_mcp()
        result = await mcp.call_tool("run_channel_pipeline", {"dry_run": True})
    text = result[0][0].text
    assert "Event schedule warnings:" in text
    assert "does not run rules at event times" in text
    assert "appears at 2027-01-01 17:00" in text
    assert "event ended" in text
    # The would-create row is in the sample, not repeated in the schedule list.
    schedule_part = text.split("Event schedule (appears at / leaves because):")[1]
    assert "Soon Race" not in schedule_part


@pytest.mark.asyncio
async def test_prepared_preview_lists_the_event_schedule():
    """MCP's dry run is a prepared plan; a plan run has no dry_run_results,
    so the backend's preview carries ``event_schedule`` rows instead."""
    preview = {
        "streams_evaluated": 3, "streams_matched": 1, "channels_created": 1,
        "dry_run_results": [],
        "event_schedule": [
            {"stream_name": "[Event schedule] Rule 'Cycling'",
             "description": "ECM does not run rules at event times: give the rule its own schedule.",
             "warning_code": "event_schedule_needs_rule_schedule"},
            {"stream_name": "Cycling: Later Race | Jan 1 2027 20:00",
             "description": "Not yet: event starts 2027-01-01 20:00 CST; its channel appears at 2027-01-01 17:00 CST",
             "event_window": {"status": "before_window", "appears_at": "2027-01-01T17:00:00-06:00"}},
            {"stream_name": "[Orphan] Cycling: Ended Stage",
             "description": "Deleted orphaned channel 'Cycling: Ended Stage': event ended (assumed end 2027-01-01 11:00 CST, removal time 2027-01-01 11:30 CST)",
             "event_window": {"status": "after_window", "reason": "event_ended"}},
        ],
    }
    client = AsyncMock()
    client.call_endpoint.side_effect = [{"preview": preview}]
    with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
        mcp = _register_and_get_mcp()
        result = await mcp.call_tool("run_channel_pipeline", {"dry_run": True})
    text = result[0][0].text
    assert "Event schedule warnings:" in text
    assert "[Event schedule] Rule 'Cycling': Warning: ECM does not run rules at event times" in text
    assert "appears at 2027-01-01 17:00" in text
    assert "event ended" in text


@pytest.mark.asyncio
async def test_a_dry_run_without_a_schedule_prints_no_schedule_section():
    preview = {"streams_evaluated": 1, "dry_run_results": [
        {"stream_id": 1, "stream_name": "Cycling: Highlights", "action": "Would create channel",
         "would_create": True, "would_modify": False},
    ]}
    client = AsyncMock()
    client.call_endpoint.side_effect = [{"preview": preview}]
    with patch("tools.channel_pipeline.get_ecm_client", return_value=client):
        mcp = _register_and_get_mcp()
        result = await mcp.call_tool("run_channel_pipeline", {"dry_run": True})
    assert "Event schedule" not in result[0][0].text

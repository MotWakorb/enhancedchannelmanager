"""Rule active windows are operator-local days (bead oo2mx).

``active_from`` / ``active_until`` are inclusive calendar days in the Settings
``user_timezone`` (empty means UTC). Every consumer that decides whether a
rule is in its window reads "today" from ``operator_time.operator_today()``:

* ``ChannelPipelineEngine._load_rules`` (every pipeline run),
* ``_event_sync_pin_master_group_ids`` (the Event Sync master-pin loader the
  stream prober uses),
* ``tasks.channel_pipeline._query_refresh_rules`` via
  ``select_refresh_eligible_rules`` (the unattended M3U-refresh run and its
  preview),
* ``selected_pipeline_rules.selected_rule_issues`` (Run Selected).

Each scenario seeds the same four rules and freezes the operator clock:

* A: ``active_from = 2026-03-15`` (no end)
* B: ``active_until = 2026-03-14`` (no start)
* C: no window
* D: ``active_until = 2026-03-15`` (no start). Active in every scenario, so
  a consumer that ignores the frozen clock and reads the real one (any date
  after 2026-03-15) fails every case, not only the west one.

West (US Central, 23:30 on the 14th, UTC already the 15th): local today is
the 14th, so B is still active and A has not started; on the UTC date it
would be the reverse. East (Tokyo, 00:30 on the 15th, UTC still the 14th):
local today is the 15th, so A has started and B has ended; again the UTC
date gives the reverse. Unset and invalid zones read the UTC date.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

import channel_pipeline_engine
import operator_time
from channel_pipeline_engine import ChannelPipelineEngine
from models import ChannelPipelineRule
from selected_pipeline_rules import selected_rule_issues
from tasks.channel_pipeline import select_refresh_eligible_rules
from tests.fixtures.operator_clock import operator_clock

STARTS_15TH = "A"
ENDS_14TH = "B"
NO_WINDOW = "C"
ENDS_15TH = "D"

WEST_23_30 = (datetime(2026, 3, 15, 4, 30), "America/Chicago")   # local 14th
EAST_00_30 = (datetime(2026, 3, 14, 15, 30), "Asia/Tokyo")       # local 15th
UNSET = (datetime(2026, 3, 15, 4, 30), "")                       # UTC 15th
INVALID = (datetime(2026, 3, 15, 4, 30), "Not/AZone")            # UTC 15th

SCENARIOS = [
    pytest.param(*WEST_23_30, {ENDS_14TH, NO_WINDOW, ENDS_15TH},
                 id="west-local-14th"),
    pytest.param(*EAST_00_30, {STARTS_15TH, NO_WINDOW, ENDS_15TH},
                 id="east-local-15th"),
    pytest.param(*UNSET, {STARTS_15TH, NO_WINDOW, ENDS_15TH},
                 id="unset-is-utc"),
    pytest.param(*INVALID, {STARTS_15TH, NO_WINDOW, ENDS_15TH},
                 id="invalid-is-utc"),
]

_GROUP_OF = {STARTS_15TH: 101, ENDS_14TH: 102, NO_WINDOW: 103, ENDS_15TH: 104}


@pytest.fixture(autouse=True)
def _rearm_invalid_zone_warning():
    operator_time._reset_invalid_timezone_warnings_for_tests()
    yield
    operator_time._reset_invalid_timezone_warnings_for_tests()


def _rules(**extra) -> list[ChannelPipelineRule]:
    windows = {
        STARTS_15TH: dict(active_from=date(2026, 3, 15)),
        ENDS_14TH: dict(active_until=date(2026, 3, 14)),
        NO_WINDOW: {},
        ENDS_15TH: dict(active_until=date(2026, 3, 15)),
    }
    rules = []
    for priority, (name, window) in enumerate(windows.items()):
        fields = dict(
            name=name, enabled=True, priority=priority,
            conditions=json.dumps([{"type": "always"}]),
            actions=json.dumps([{"type": "skip"}]),
        )
        fields.update(window)
        fields.update(extra.get(name, extra.get("*", {})))
        rules.append(ChannelPipelineRule(**fields))
    return rules


@pytest.mark.asyncio
@pytest.mark.parametrize(("utc_now", "zone", "expected"), SCENARIOS)
async def test_engine_load_rules_uses_operator_local_day(
    test_session, utc_now, zone, expected,
):
    test_session.add_all(_rules())
    test_session.commit()
    engine = ChannelPipelineEngine(MagicMock())

    with operator_clock(utc_now, zone), \
            patch.object(channel_pipeline_engine, "get_session",
                         return_value=test_session):
        loaded = await engine._load_rules()

    assert {rule.name for rule in loaded} == expected


@pytest.mark.parametrize(("utc_now", "zone", "expected"), SCENARIOS)
def test_event_sync_pin_loader_uses_operator_local_day(
    test_engine, utc_now, zone, expected,
):
    factory = sessionmaker(bind=test_engine, expire_on_commit=False)
    session = factory()
    session.add_all(_rules(**{
        name: dict(event_sync_config=json.dumps({
            "master_group_id": group, "secondary_group_ids": [99],
            "pin_master_stream_first": True,
        }))
        for name, group in _GROUP_OF.items()
    }))
    session.commit()
    session.close()

    with operator_clock(utc_now, zone), \
            patch.object(channel_pipeline_engine, "get_session", factory):
        groups = channel_pipeline_engine._event_sync_pin_master_group_ids()

    assert set(groups) == {_GROUP_OF[name] for name in expected}


@pytest.mark.parametrize(("utc_now", "zone", "expected"), SCENARIOS)
def test_refresh_selector_uses_operator_local_day(
    test_session, utc_now, zone, expected,
):
    test_session.add_all(_rules(**{"*": dict(run_on_refresh=True)}))
    test_session.commit()

    with operator_clock(utc_now, zone):
        _ids, names = select_refresh_eligible_rules(test_session)

    assert set(names) == expected


@pytest.mark.parametrize(("utc_now", "zone", "expected"), SCENARIOS)
def test_selected_rule_issues_uses_operator_local_day(utc_now, zone, expected):
    rules = _rules()
    for index, rule in enumerate(rules, start=1):
        rule.id = index

    with operator_clock(utc_now, zone):
        issues = {rule.name: selected_rule_issues(rule) for rule in rules}

    runnable = {name for name, found in issues.items() if not found}
    assert runnable == expected
    for name in set(_GROUP_OF) - expected:
        assert [issue["reason"] for issue in issues[name]] == ["inactive"]


def test_selected_rule_issues_explicit_today_still_wins():
    """The ``today=`` override stays authoritative over the operator clock."""
    rule = _rules()[0]
    rule.id = 1
    with operator_clock(*WEST_23_30):
        assert selected_rule_issues(rule, today=date(2026, 3, 15)) == []


@pytest.mark.asyncio
async def test_list_rules_reads_operator_today_once(async_client, test_session):
    """GET /rules flags each rule runnable or not; it reads the operator's
    date once for the whole list, not once per rule (review N2)."""
    test_session.add_all(_rules())
    test_session.commit()
    today = MagicMock(return_value=date(2026, 3, 14))  # local 14th (west case)

    with patch.object(operator_time, "operator_today", today), \
            patch("selected_pipeline_rules.operator_today", today):
        response = await async_client.get("/api/channel-pipeline/rules")

    assert response.status_code == 200
    runnable = {r["name"] for r in response.json()["rules"] if r["runnable"]}
    assert runnable == {ENDS_14TH, NO_WINDOW, ENDS_15TH}
    assert today.call_count == 1

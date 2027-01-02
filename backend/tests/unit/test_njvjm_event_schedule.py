"""Bead enhancedchannelmanager-njvjm (GH #1224): when an event channel
appears and when it leaves.

The Create Channel event date window (bead 2eqie, GH #1223) reads an event's
date from the stream name and skips streams whose event is past or too far
ahead. Three optional settings on the same action now schedule the channel
around the event itself:

* ``event_show_before_minutes``: the channel appears this long before the
  event's start (and not before: PO decision 1, no channel at all);
* ``event_duration_minutes``: the assumed event length, default 180 minutes
  (the dummy EPG's default);
* ``event_remove_after_minutes``: the stream leaves the window this long
  after the assumed end, so Pass 4 removes its channel per Orphan Cleanup.

The start includes the time of day when the name carries one right after the
date ("Jan 1 2027 20:00", "Jun 6 2027 12:56AM ET"); a date-only name starts
at local midnight in the Settings timezone (settled in the design pass).
With none of the three set, every verdict is the 0008 verdict: the golden
fixture ``njvjm_event_window_0008_golden.json`` was recorded from the 0008
module (origin/dev b7f4f5174) and is replayed here.

All stream names are synthetic.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from channel_pipeline_event_window import (
    DEFAULT_EVENT_DURATION_MINUTES,
    EVENT_DURATION_MAX_MINUTES,
    EVENT_REMOVE_AFTER_MAX_MINUTES,
    EVENT_SHOW_BEFORE_MAX_MINUTES,
    REASON_EVENT_ENDED,
    REASON_NOT_YET_OPEN,
    STATUS_AFTER_WINDOW,
    STATUS_AMBIGUOUS,
    STATUS_BEFORE_WINDOW,
    STATUS_INSIDE,
    STATUS_NO_DATE,
    EventDateWindow,
    evaluate_event_window,
    event_date_window_for_actions,
    event_schedule_warnings,
    find_event_dates,
)
from channel_pipeline_schema import Action

TZ = ZoneInfo("America/Chicago")
NY = ZoneInfo("America/New_York")
# 2027-01-01 12:00 in the operator's timezone.
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=TZ)

GOLDEN = Path(__file__).resolve().parents[1] / "fixtures" / "njvjm_event_window_0008_golden.json"


def _window(**kwargs) -> EventDateWindow:
    return EventDateWindow(**kwargs)


def _verdict(name, now=NOW, **kwargs):
    return evaluate_event_window(name, now=now, window=_window(**kwargs))


class TestDefaultsReproduce0008:
    """With no schedule setting, the verdict is byte-for-byte 0008's."""

    def test_golden_verdicts_recorded_from_0008(self):
        golden = json.loads(GOLDEN.read_text())
        assert len(golden["cases"]) == 408
        for case in golden["cases"]:
            now = datetime.fromisoformat(case["now"]).replace(tzinfo=ZoneInfo(case["tz"]))
            window = event_date_window_for_actions(golden["actions"][case["actions"]])
            assert window is not None and window.scheduled is False
            verdict = evaluate_event_window(case["name"], now=now, window=window)
            got = verdict.as_dict()
            got.pop("now")
            got["skip"] = verdict.skip
            got["description"] = verdict.description
            assert got == case["verdict"], (case["tz"], case["now"], case["actions"], case["name"])

    def test_new_fields_default_to_unset(self):
        window = EventDateWindow()
        assert window.show_before_minutes is None
        assert window.remove_after_minutes is None
        assert window.duration_minutes == DEFAULT_EVENT_DURATION_MINUTES == 180
        assert window.scheduled is False

    def test_actions_without_the_new_keys_are_not_scheduled(self):
        window = event_date_window_for_actions([{"type": "create_channel"}])
        assert window == EventDateWindow()
        window = event_date_window_for_actions([{
            "type": "create_channel", "event_show_before_minutes": None,
            "event_duration_minutes": None, "event_remove_after_minutes": None,
        }])
        assert window == EventDateWindow()

    def test_unscheduled_verdict_dict_has_no_new_keys(self):
        verdict = _verdict("Cycling | Jan 1 2027 20:00")
        assert set(verdict.as_dict()) == {
            "status", "now", "event_start", "opens_at", "closes_at", "date_text",
        }


class TestStartTime:
    @pytest.mark.parametrize("name, expected", [
        ("Cycling: Example Race | Jan 1 2027 20:00", datetime(2027, 1, 1, 20, 0, tzinfo=TZ)),
        ("Cycling: Example Race | Jan 1 2027 8:15 PM", datetime(2027, 1, 1, 20, 15, tzinfo=TZ)),
        ("Cycling: Example Race | Jan 1 2027 8pm", datetime(2027, 1, 1, 20, 0, tzinfo=TZ)),
        ("Cycling: Example Race @ Jan 1 14:45 PM :EX", datetime(2027, 1, 1, 14, 45, tzinfo=TZ)),
        ("Cycling: Example Race 2027-01-01T18:30", datetime(2027, 1, 1, 18, 30, tzinfo=TZ)),
        ("Cycling: Example Race 2027-01-01 18:30", datetime(2027, 1, 1, 18, 30, tzinfo=TZ)),
        ("Cycling | Fri 1 Jan 06:00", datetime(2027, 1, 1, 6, 0, tzinfo=TZ)),
        ("Cycling 01/01/2027 19:00", datetime(2027, 1, 1, 19, 0, tzinfo=TZ)),
        ("Team A vs Team B @ Jan 1 12:00 AM", datetime(2027, 1, 1, 0, 0, tzinfo=TZ)),
        ("Team A vs Team B @ Jan 1 12:30 PM", datetime(2027, 1, 1, 12, 30, tzinfo=TZ)),
    ])
    def test_time_after_the_date_is_read_in_the_operator_timezone(self, name, expected):
        verdict = _verdict(name, show_before_minutes=60)
        assert verdict.event_start == expected

    def test_a_named_timezone_is_honoured(self):
        verdict = _verdict("Team A vs Team B | Jan 1 2027 08:00 PM ET", show_before_minutes=60)
        assert verdict.event_start == datetime(2027, 1, 1, 20, 0, tzinfo=NY)
        # Reported in the operator's timezone.
        assert verdict.event_start.tzinfo == TZ
        assert verdict.event_start.hour == 19

    def test_date_only_name_starts_at_local_midnight(self):
        verdict = _verdict("Cycling: Example Stage | Jan 2 2027", show_before_minutes=60)
        assert verdict.event_start == datetime(2027, 1, 2, tzinfo=TZ)
        assert verdict.time_read is False

    @pytest.mark.parametrize("name", [
        "Cycling | Jan 1 2027 - 3 Stages",       # a bare number is not a time
        "Cycling | Jan 1 2027 25:00",            # not a clock time
        "Cycling | Jan 1 2027 10 Amazing Climbs",
    ])
    def test_no_confident_time_is_midnight(self, name):
        verdict = _verdict(name, show_before_minutes=60)
        assert verdict.event_start == datetime(2027, 1, 1, tzinfo=TZ)

    def test_unscheduled_window_ignores_the_time_of_day(self):
        # 0008 reads only the date.
        verdict = _verdict("Cycling | Jan 1 2027 20:00")
        assert verdict.event_start == datetime(2027, 1, 1, tzinfo=TZ)


class TestShowBefore:
    def test_before_show_before_there_is_no_channel_and_the_reason_says_when(self):
        verdict = _verdict("Cycling: Example Race | Jan 1 2027 20:00", show_before_minutes=180)
        assert verdict.status == STATUS_BEFORE_WINDOW
        assert verdict.skip is True
        assert verdict.opens_at == datetime(2027, 1, 1, 17, 0, tzinfo=TZ)
        assert verdict.reason == REASON_NOT_YET_OPEN
        assert "appears at 2027-01-01 17:00" in verdict.description
        assert "starts 2027-01-01 20:00" in verdict.description
        assert verdict.as_dict()["appears_at"] == verdict.opens_at.isoformat()

    def test_inside_show_before_is_admitted(self):
        verdict = _verdict("Cycling: Example Race | Jan 1 2027 14:00", show_before_minutes=180)
        assert verdict.status == STATUS_INSIDE
        assert verdict.skip is False

    def test_show_before_replaces_the_day_lookahead(self):
        # A 90-day look-ahead would admit it; the 3-hour show-before does not.
        verdict = evaluate_event_window(
            "Cycling | Jan 5 2027 20:00", now=NOW,
            window=EventDateWindow(before_start_minutes=90 * 1440, show_before_minutes=180),
        )
        assert verdict.status == STATUS_BEFORE_WINDOW

    def test_without_remove_after_the_close_is_0008s(self):
        verdict = _verdict("Cycling | Dec 30 2026 20:00", show_before_minutes=180)
        # 0008 closes two days after the start of the event's day.
        assert verdict.closes_at == datetime(2027, 1, 1, tzinfo=TZ)
        assert verdict.status == STATUS_AFTER_WINDOW


class TestRemoveAfter:
    def test_removed_after_the_assumed_end_plus_remove_after(self):
        verdict = _verdict(
            "Cycling: Example Stage | Jan 1 2027 08:00", remove_after_minutes=30,
        )
        # 08:00 + 180 min + 30 min = 11:30 < 12:00.
        assert verdict.ends_at == datetime(2027, 1, 1, 11, 0, tzinfo=TZ)
        assert verdict.closes_at == datetime(2027, 1, 1, 11, 30, tzinfo=TZ)
        assert verdict.status == STATUS_AFTER_WINDOW
        assert verdict.reason == REASON_EVENT_ENDED
        assert verdict.description.startswith("Event ended")
        assert verdict.as_dict()["removes_at"] == verdict.closes_at.isoformat()
        assert verdict.as_dict()["ends_at"] == verdict.ends_at.isoformat()

    def test_still_inside_before_the_removal_time(self):
        verdict = _verdict(
            "Cycling: Example Stage | Jan 1 2027 09:00", remove_after_minutes=30,
        )
        # 09:00 + 3h + 30 min = 12:30 > 12:00.
        assert verdict.status == STATUS_INSIDE

    def test_duration_is_configurable(self):
        verdict = _verdict(
            "Cycling: Example Stage | Jan 1 2027 09:00",
            remove_after_minutes=0, duration_minutes=120,
        )
        assert verdict.closes_at == datetime(2027, 1, 1, 11, 0, tzinfo=TZ)
        assert verdict.status == STATUS_AFTER_WINDOW

    # A date with no time is an all-day event: it ends at the end of its
    # local day (the next local midnight), not start + duration, so an
    # evening event is never removed before it starts.
    def test_date_only_name_is_kept_through_its_day(self):
        name = "Cycling: Example Stage | Jan 1 2027"
        at_nine_pm = datetime(2027, 1, 1, 21, 0, tzinfo=TZ)
        verdict = _verdict(name, now=at_nine_pm, remove_after_minutes=30)
        assert verdict.status == STATUS_INSIDE
        assert verdict.ends_at == datetime(2027, 1, 2, tzinfo=TZ)
        assert verdict.closes_at == datetime(2027, 1, 2, 0, 30, tzinfo=TZ)
        still = _verdict(name, now=datetime(2027, 1, 2, 0, 29, tzinfo=TZ),
                         remove_after_minutes=30)
        assert still.status == STATUS_INSIDE

    def test_date_only_name_is_removed_after_end_of_day_plus_remove_after(self):
        verdict = _verdict("Cycling: Example Stage | Jan 1 2027",
                           now=datetime(2027, 1, 2, 0, 31, tzinfo=TZ),
                           remove_after_minutes=30)
        assert verdict.status == STATUS_AFTER_WINDOW
        assert "no time in the name" in verdict.description
        assert "end of its day" in verdict.description
        assert "180" not in verdict.description

    def test_date_only_duration_is_ignored(self):
        verdict = _verdict("Cycling | Jan 1 2027", remove_after_minutes=0,
                           duration_minutes=60)
        assert verdict.ends_at == datetime(2027, 1, 2, tzinfo=TZ)

    def test_end_of_day_is_the_real_next_local_midnight_on_a_dst_day(self):
        # 2027-03-14: America/Chicago springs forward, a 23-hour day.
        verdict = _verdict("Cycling | Mar 14 2027",
                           now=datetime(2027, 3, 14, 12, 0, tzinfo=TZ),
                           remove_after_minutes=30)
        assert verdict.event_start == datetime(2027, 3, 14, tzinfo=TZ)
        assert verdict.ends_at == datetime(2027, 3, 15, tzinfo=TZ)
        assert verdict.closes_at == datetime(2027, 3, 15, 0, 30, tzinfo=TZ)
        # Same-zone aware subtraction is wall-clock in Python; compare in UTC.
        utc = ZoneInfo("UTC")
        assert (verdict.closes_at.astimezone(utc) - verdict.event_start.astimezone(utc)
                == timedelta(hours=23, minutes=30))
        # +24h from midnight would have been 01:00 CDT on Mar 15.
        assert verdict.ends_at.utcoffset() == timedelta(hours=-5)

    def test_date_only_show_before_still_counts_from_midnight(self):
        verdict = _verdict("Cycling | Jan 2 2027", show_before_minutes=180)
        assert verdict.opens_at == datetime(2027, 1, 1, 21, 0, tzinfo=TZ)

    def test_month_only_name_ends_at_the_end_of_its_last_day(self):
        verdict = _verdict("Cycling: Example Classic June 2027",
                           now=datetime(2027, 6, 30, 23, 0, tzinfo=TZ),
                           remove_after_minutes=0)
        assert verdict.ends_at == datetime(2027, 7, 1, tzinfo=TZ)
        assert verdict.status == STATUS_INSIDE

    def test_without_show_before_the_open_is_0008s(self):
        verdict = _verdict("Cycling | Feb 20 2027 20:00", remove_after_minutes=30)
        assert verdict.status == STATUS_INSIDE
        assert verdict.opens_at == datetime(2027, 2, 20, tzinfo=TZ) - timedelta(days=90)

    def test_both_numeric_readings_must_agree_to_skip(self):
        # 01/02 20:00: Jan 2 (inside with a day's show-before) or Feb 1 (ahead).
        verdict = _verdict("Cycling 01/02 20:00", show_before_minutes=2 * 1440)
        assert verdict.status == STATUS_AMBIGUOUS
        assert verdict.skip is False

    def test_dateless_name_is_never_skipped(self):
        verdict = _verdict("Cycling: Example Highlights", show_before_minutes=60,
                           remove_after_minutes=0)
        assert verdict.status == STATUS_NO_DATE


class TestWindowFromActions:
    def test_the_three_settings_are_read(self):
        window = event_date_window_for_actions([{
            "type": "create_channel", "event_show_before_minutes": 120,
            "event_duration_minutes": 150, "event_remove_after_minutes": 15,
        }])
        assert window.show_before_minutes == 120
        assert window.duration_minutes == 150
        assert window.remove_after_minutes == 15
        assert window.scheduled is True

    def test_nested_params_shape_is_read(self):
        window = event_date_window_for_actions([{
            "type": "create_channel", "params": {"event_show_before_minutes": 60},
        }])
        assert window.show_before_minutes == 60

    def test_window_off_turns_the_schedule_off_too(self):
        assert event_date_window_for_actions([{
            "type": "create_channel", "event_date_window": False,
            "event_show_before_minutes": 60,
        }]) is None


class TestSchemaValidation:
    def _errors(self, **params):
        return Action(type="create_channel", params=dict(params)).validate()

    def test_valid_values(self):
        assert self._errors(event_show_before_minutes=0) == []
        assert self._errors(event_show_before_minutes=EVENT_SHOW_BEFORE_MAX_MINUTES) == []
        assert self._errors(event_duration_minutes=1) == []
        assert self._errors(event_duration_minutes=EVENT_DURATION_MAX_MINUTES) == []
        assert self._errors(event_remove_after_minutes=0) == []
        assert self._errors(event_remove_after_minutes=EVENT_REMOVE_AFTER_MAX_MINUTES) == []
        assert self._errors(event_show_before_minutes=None, event_duration_minutes=None,
                            event_remove_after_minutes=None) == []

    @pytest.mark.parametrize("key, value", [
        ("event_show_before_minutes", -1),
        ("event_show_before_minutes", EVENT_SHOW_BEFORE_MAX_MINUTES + 1),
        ("event_show_before_minutes", True),
        ("event_show_before_minutes", "60"),
        ("event_duration_minutes", 0),
        ("event_duration_minutes", EVENT_DURATION_MAX_MINUTES + 1),
        ("event_duration_minutes", 7.5),
        ("event_remove_after_minutes", -5),
        ("event_remove_after_minutes", EVENT_REMOVE_AFTER_MAX_MINUTES + 1),
        ("event_remove_after_minutes", False),
    ])
    def test_invalid_values(self, key, value):
        errors = self._errors(**{key: value})
        assert any(key in e for e in errors), errors


class TestWarnings:
    def test_unscheduled_window_has_no_warnings(self):
        assert event_schedule_warnings(EventDateWindow(), orphan_action="none") == []
        assert event_schedule_warnings(None, orphan_action="none") == []

    def test_scheduled_window_reminds_to_give_the_rule_a_schedule(self):
        (warning,) = event_schedule_warnings(
            EventDateWindow(show_before_minutes=180, remove_after_minutes=30),
            orphan_action="delete",
        )
        assert warning["code"] == "event_schedule_needs_rule_schedule"
        assert "does not run rules at event times" in warning["message"]
        assert "every 30 minutes" in warning["message"]

    def test_orphan_cleanup_none_warns_nothing_is_removed(self):
        codes = [w["code"] for w in event_schedule_warnings(
            EventDateWindow(remove_after_minutes=30), orphan_action="none",
        )]
        assert codes == ["event_schedule_needs_rule_schedule",
                         "event_schedule_orphan_cleanup_none"]

    def test_orphan_cleanup_none_without_remove_after_is_not_warned(self):
        codes = [w["code"] for w in event_schedule_warnings(
            EventDateWindow(show_before_minutes=30), orphan_action="none",
        )]
        assert codes == ["event_schedule_needs_rule_schedule"]

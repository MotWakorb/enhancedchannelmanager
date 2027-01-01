"""Bead enhancedchannelmanager-2eqie (GH #1223): the Channel Pipeline event
date window.

A rule matching stream names on a word ("Cycling") created channels for
events whose date passed months ago and for events many months ahead, and the
dry run showed them. A Create Channel action now skips a stream whose name
carries an event date outside the window:

* after the window (past): the date is more than one day before today (an
  event dated yesterday is still admitted, because an overnight event may
  still be live and the provider's timezone can put the same moment on the
  previous date);
* before the window (too far ahead): the date is more than the look-ahead
  after today. The window is stored as minute offsets from the event start;
  the default look-ahead is 90 days, the Channel Pipeline's ``{date+N}``
  range cap ``date_placeholders.MAX_DATE_RANGE_DAYS``.

A name with no date, or with a date that cannot be read with confidence, is
never skipped. A numeric date that could be either day-first or month-first
is skipped only when BOTH readings fall outside the window.

All stream names are synthetic. ``TODAY`` is the date the issue was filed.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from channel_pipeline_event_window import (
    DEFAULT_AFTER_START_MINUTES,
    DEFAULT_EVENT_LOOKAHEAD_MINUTES,
    EVENT_LOOKAHEAD_MAX_MINUTES,
    MINUTES_PER_DAY,
    STATUS_AFTER_WINDOW,
    STATUS_AMBIGUOUS,
    STATUS_BEFORE_WINDOW,
    STATUS_INSIDE,
    STATUS_NO_DATE,
    EventDateWindow,
    evaluate_event_window,
    event_date_window_for_actions,
    find_event_dates,
)
from channel_pipeline_schema import Action
from date_placeholders import MAX_DATE_RANGE_DAYS

TZ = ZoneInfo("America/Chicago")
TODAY = date(2026, 12, 14)
NOW = datetime(2026, 12, 14, 15, 30, tzinfo=TZ)
DAY = MINUTES_PER_DAY


def _verdict(name: str, lookahead_days: int = MAX_DATE_RANGE_DAYS, now: datetime = NOW):
    return evaluate_event_window(
        name, now=now, window=EventDateWindow(before_start_minutes=lookahead_days * DAY)
    )


def _skipped(name: str, **kwargs):
    verdict = _verdict(name, **kwargs)
    return verdict if verdict.skip else None


class TestDefaults:
    def test_default_lookahead_is_the_date_placeholder_range_cap_in_minutes(self):
        assert DEFAULT_EVENT_LOOKAHEAD_MINUTES == MAX_DATE_RANGE_DAYS * DAY == 90 * 1440

    def test_after_start_grace_is_two_days_from_the_start_of_the_event_day(self):
        assert DEFAULT_AFTER_START_MINUTES == 2 * DAY
        assert EventDateWindow() == EventDateWindow(
            before_start_minutes=90 * DAY, after_start_minutes=2 * DAY
        )

    def test_lookahead_max_is_ten_years(self):
        assert EVENT_LOOKAHEAD_MAX_MINUTES == 3650 * DAY

    def test_now_must_be_timezone_aware(self):
        with pytest.raises(ValueError):
            evaluate_event_window("x | Aug 26", now=datetime(2026, 12, 14), window=EventDateWindow())


class TestStructuredVerdict:
    def test_inside_carries_aware_start_and_window_edges(self):
        verdict = _verdict("Cycling: Stage 6 | Jan 10 2027")
        assert verdict.status == STATUS_INSIDE and not verdict.skip
        assert verdict.event_start == datetime(2027, 1, 10, tzinfo=TZ)
        assert verdict.event_start.tzinfo is TZ
        assert verdict.opens_at == verdict.event_start - timedelta(days=90)
        assert verdict.closes_at == verdict.event_start + timedelta(days=2)
        assert verdict.now == NOW
        assert verdict.description is None
        assert verdict.as_dict()["event_start"] == "2027-01-10T00:00:00-06:00"

    def test_no_date(self):
        verdict = _verdict("Cycling: Example Tour Highlights")
        assert verdict.status == STATUS_NO_DATE and not verdict.skip
        assert verdict.event_start is None and verdict.opens_at is None

    def test_after_window_is_past(self):
        verdict = _verdict("Cycling | Aug 26 2026")
        assert verdict.status == STATUS_AFTER_WINDOW and verdict.skip

    def test_before_window_is_too_far_ahead(self):
        verdict = _verdict("Cycling | Jun 6 2027")
        assert verdict.status == STATUS_BEFORE_WINDOW and verdict.skip

    def test_readings_that_disagree_are_ambiguous_and_admitted(self):
        verdict = _verdict("Cycling: Example Stage 02/12 20:00")
        assert verdict.status == STATUS_AMBIGUOUS and not verdict.skip


class TestReportedNames:
    """The two name shapes from the GH #1223 screenshots, with synthetic titles."""

    def test_yearless_month_first_date_months_ago_is_past(self):
        verdict = _skipped("Cycling: Example Tour @ Aug 26 14:45 PM :EX NL 10")
        assert verdict is not None
        assert verdict.status == STATUS_AFTER_WINDOW
        assert verdict.event_start.date() == date(2026, 8, 26)
        assert "2026-08-26" in verdict.description
        assert "past" in verdict.description.lower()

    def test_dated_event_six_months_ahead_is_beyond_lookahead(self):
        verdict = _skipped(
            "ExampleBikes 43: 2027 Example Cycling Classic - Men's "
            "| Sun Jun 6 2027 12:56AM ET"
        )
        assert verdict is not None
        assert verdict.status == STATUS_BEFORE_WINDOW
        assert verdict.event_start.date() == date(2027, 6, 6)
        assert "2027-06-06" in verdict.description
        assert "90" in verdict.description


class TestWindowEdges:
    @pytest.mark.parametrize("name", [
        "Cycling: Stage 5 | Dec 14 2026",          # today
        "Cycling: Stage 4 | Dec 13 2026",          # yesterday (grace)
        "Cycling: Stage 6 | Jan 10 2027",          # near future
        "Cycling: Stage 7 | Mar 14 2027",          # exactly today + 90
        "Cycling: Stage 8 @ Jan 5 07:00 PM ET",    # yearless, next January
    ])
    def test_inside_window_is_admitted(self, name):
        assert _skipped(name) is None

    def test_yesterday_is_admitted_until_its_next_midnight_passes(self):
        name = "Cycling: Stage 4 | Dec 13 2026"
        assert _skipped(name, now=datetime(2026, 12, 14, 23, 59, tzinfo=TZ)) is None
        verdict = _skipped(name, now=datetime(2026, 12, 15, 0, 0, tzinfo=TZ))
        assert verdict is not None and verdict.status == STATUS_AFTER_WINDOW

    def test_two_days_ago_is_past(self):
        verdict = _skipped("Cycling: Stage 3 | Dec 12 2026")
        assert verdict is not None and verdict.status == STATUS_AFTER_WINDOW

    def test_one_day_past_the_lookahead_is_skipped(self):
        verdict = _skipped("Cycling: Stage 9 | Mar 15 2027")
        assert verdict is not None and verdict.status == STATUS_BEFORE_WINDOW

    def test_rule_lookahead_zero_admits_only_today_and_yesterday(self):
        assert _skipped("Cycling | Dec 14 2026", lookahead_days=0) is None
        assert _skipped("Cycling | Dec 13 2026", lookahead_days=0) is None
        verdict = _skipped("Cycling | Dec 15 2026", lookahead_days=0)
        assert verdict is not None and verdict.status == STATUS_BEFORE_WINDOW

    def test_rule_lookahead_can_widen_the_window(self):
        assert _skipped("Cycling | Jun 6 2027", lookahead_days=365) is None


class TestFormats:
    @pytest.mark.parametrize("name, expected", [
        # Month-name first, with and without weekday, comma and year.
        ("Cycling: Stage 5 | Aug 12 2026", date(2026, 8, 12)),
        ("Cycling: Stage 5 Aug 12 2026", date(2026, 8, 12)),
        ("Cycling | Wednesday, August 12, 2026", date(2026, 8, 12)),
        ("Cycling | Sept 3", date(2026, 9, 3)),
        # Day first.
        ("Cycling: Example Race | 12 Aug 2026", date(2026, 8, 12)),
        ("Cycling: Example Race | 12 Aug 14:00", date(2026, 8, 12)),
        # ISO.
        ("Cycling 2026-08-12 Example Stage", date(2026, 8, 12)),
        # Event Sync's built-in shapes (services/event_sync_matcher.py).
        ("Team A vs Team B @ 11 Jul 06:00 PM ET", date(2026, 7, 11)),
        ("Team A vs Team B | Sun 12 Jul 02:00 EDT", date(2026, 7, 12)),
        ("Team A vs Team B @ Jan 17 02:45 PM ET", date(2027, 1, 17)),
        ("Team A vs Team B @ Jan 17 2027 02:45 PM ET", date(2027, 1, 17)),
    ])
    def test_single_reading(self, name, expected):
        readings = find_event_dates(name, today=TODAY)
        assert [r.first for r in readings] == [expected]

    def test_month_and_year_is_the_whole_month(self):
        (reading,) = find_event_dates("Cycling: Example Classic June 2027", today=TODAY)
        assert (reading.first, reading.last) == (date(2027, 6, 1), date(2027, 6, 30))
        verdict = _skipped("Cycling: Example Classic June 2027")
        assert verdict is not None and verdict.status == STATUS_BEFORE_WINDOW
        assert verdict.closes_at == datetime(2027, 6, 30, tzinfo=TZ) + timedelta(days=2)
        assert _skipped("Cycling: Example Series December 2026") is None
        past = _skipped("Cycling: Example Series August 2026")
        assert past is not None and past.status == STATUS_AFTER_WINDOW

    def test_numeric_date_with_time_gives_both_readings(self):
        readings = find_event_dates("Cycling 12/08 14:00", today=TODAY)
        assert sorted(r.first for r in readings) == [date(2026, 8, 12), date(2026, 12, 8)]

    def test_numeric_reading_that_is_not_a_month_is_dropped(self):
        readings = find_event_dates("Cycling 25/08 14:00", today=TODAY)
        assert [r.first for r in readings] == [date(2026, 8, 25)]

    def test_numeric_date_with_year(self):
        readings = find_event_dates("Cycling 12/08/2026 Example", today=TODAY)
        assert sorted(r.first for r in readings) == [date(2026, 8, 12), date(2026, 12, 8)]


class TestAmbiguity:
    def test_both_numeric_readings_past_is_skipped(self):
        verdict = _skipped("Cycling: Example Stage 12/08 14:00")
        assert verdict is not None and verdict.status == STATUS_AFTER_WINDOW

    def test_one_numeric_reading_inside_the_window_is_admitted(self):
        # Feb 12 2027 (inside) or Dec 2 2026 (past): not confident, keep it.
        assert _skipped("Cycling: Example Stage 02/12 20:00") is None

    def test_event_sync_numeric_shape_in_window_is_admitted(self):
        # "(12.20 9:15 AM ET)": Dec 20 2026; the day-first reading is invalid.
        assert _skipped("Team A vs Team B (12.20 9:15 AM ET)") is None


class TestNeverSkipped:
    @pytest.mark.parametrize("name", [
        "Cycling: Example Tour Highlights",
        "Example Sports 24/7",
        "Example Sports 1/2 Final",
        "2027 Example Cycling Classic",          # a year alone is not a date
        "Cycling: Example Race | Feb 30 2027",   # not a real date
        "Example News HD",
        "Cycling: Example Race Stage 12 08",
        "Example Channel 5.1 Surround",
        "Cycling | May Day Special",
    ])
    def test_no_confident_date(self, name):
        assert find_event_dates(name, today=TODAY) == []
        assert _verdict(name).status == STATUS_NO_DATE


class TestWindowFromActions:
    def test_rule_without_create_channel_has_no_window(self):
        assert event_date_window_for_actions([{"type": "merge_streams"}]) is None
        assert event_date_window_for_actions([]) is None

    def test_create_channel_defaults_to_on_with_default_lookahead(self):
        window = event_date_window_for_actions([{"type": "create_channel"}])
        assert window is not None
        assert window == EventDateWindow()

    def test_null_lookahead_uses_the_default(self):
        window = event_date_window_for_actions(
            [{"type": "create_channel", "event_lookahead_minutes": None}]
        )
        assert window.before_start_minutes == DEFAULT_EVENT_LOOKAHEAD_MINUTES

    def test_rule_sets_its_lookahead(self):
        window = event_date_window_for_actions(
            [{"type": "create_channel", "event_lookahead_minutes": 7 * DAY}]
        )
        assert window.before_start_minutes == 7 * DAY
        assert window.after_start_minutes == DEFAULT_AFTER_START_MINUTES

    def test_nested_params_shape_is_read(self):
        window = event_date_window_for_actions(
            [{"type": "create_channel", "params": {"event_lookahead_minutes": 180}}]
        )
        assert window.before_start_minutes == 180

    def test_rule_can_turn_the_window_off(self):
        assert event_date_window_for_actions(
            [{"type": "create_channel", "event_date_window": False}]
        ) is None


class TestSchemaValidation:
    def _errors(self, **params):
        return Action(type="create_channel", params=dict(params)).validate()

    def test_defaults_are_valid(self):
        assert self._errors() == []
        assert self._errors(event_date_window=True, event_lookahead_minutes=0) == []
        assert self._errors(event_lookahead_minutes=EVENT_LOOKAHEAD_MAX_MINUTES) == []
        assert self._errors(event_lookahead_minutes=None) == []

    @pytest.mark.parametrize("value", ["yes", 1, None])
    def test_event_date_window_must_be_boolean(self, value):
        errors = self._errors(event_date_window=value)
        assert any("event_date_window" in e for e in errors)

    @pytest.mark.parametrize("value", [-1, EVENT_LOOKAHEAD_MAX_MINUTES + 1, True, "30", 7.5])
    def test_lookahead_must_be_an_integer_in_range(self, value):
        errors = self._errors(event_lookahead_minutes=value)
        assert any("event_lookahead_minutes" in e for e in errors)

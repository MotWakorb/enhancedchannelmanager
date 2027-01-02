"""
channel_pipeline_event_window — the Create Channel event date window.

Bead enhancedchannelmanager-2eqie (GH #1223). A Channel Pipeline rule that
matches stream names on a word ("Cycling") created channels for events whose
date passed months ago and for events many months ahead. Provider event
listings carry the event's date in the stream name ("Cycling: Example Tour @
Aug 26 14:45 PM", "| Sun Jun 6 2027 12:56AM ET"), so a rule has the date to
hand; it just never looked.

A rule with a ``create_channel`` action now skips a stream whose name carries
an event date outside the window. The window is two offsets, in MINUTES,
relative to the event's start (``EventDateWindow``), so a later feature can
tighten either side without changing the shape:

* ``before_start_minutes``: how long before the start a channel may be
  created. Rule-settable as ``event_lookahead_minutes``; the default,
  ``DEFAULT_EVENT_LOOKAHEAD_MINUTES``, is the Channel Pipeline's existing
  future-date reach, the ``{date+N}`` range cap
  ``date_placeholders.MAX_DATE_RANGE_DAYS`` (90 days);
* ``after_start_minutes``: how long after the start a stream is still
  admitted. Fixed at ``DEFAULT_AFTER_START_MINUTES`` (2 days from the start
  of the event's day), so an event dated yesterday is still admitted: an
  overnight event may still be live, and the provider's timezone can put the
  same moment on the previous date from the operator's point of view.

Only the date is read, never the time of day, so an event's start is the
beginning of its day. Start times are timezone-aware, in the operator's
Settings timezone (``operator_time.get_user_timezone``, UTC when unset): the
provider's own timezone is not reliably in the name, and the operator's
calendar day is the clock rule active windows already use. A month-only date
("June 2027") spans the month: it opens on the 1st and closes after its last
day.

The window is ON by default for every ``create_channel`` action. The action's
``event_date_window: false`` turns it off (the pre-0.19 behaviour).

Event schedule (bead njvjm, GH #1224). Three optional settings on the same
action place the channel around the event itself instead of around its day:

* ``event_show_before_minutes``: the window opens this long before the
  event's START (date plus time of day). Replaces the day-based look-ahead.
  Policy: before it opens there is no channel at all;
* ``event_duration_minutes``: the assumed event length
  (``DEFAULT_EVENT_DURATION_MINUTES``, 180, as dummy EPG). Providers list a
  start, never an end. A name with a date but no time is an all-day event:
  its end is the end of its local day (the next local midnight) whatever
  the duration;
* ``event_remove_after_minutes``: the window closes this long after the
  assumed end (start + duration), replacing the 2-day grace. Once it closes
  the stream no longer counts for the rule, so Pass 4 (orphan cleanup)
  removes the channel per the rule's Orphan Cleanup setting.

With a schedule setting the time of day is read when it follows the date
("Jan 1 2027 20:00", "Jun 6 2027 12:56AM ET"): a 12- or 24-hour clock time,
optionally with a US or UTC zone abbreviation (``_ZONE_ABBREVIATIONS``); any
other time is in the Settings timezone. A date with no time starts at local
midnight in the Settings timezone. With none of
the three set, nothing here changes: the verdict is 0008's, byte for byte.

Precision over recall. A name is skipped only on a date read with confidence:

* a month name with a day ("Aug 26", "26 August 2026", "Sun Jun 6 2027"),
* an ISO date ("2026-08-26"),
* a numeric day/month with a 4-digit year ("26/08/2026") or immediately
  followed by a time ("26/08 14:00"); a bare "24/7" or "1/2" is not a date,
* a month name with a 4-digit year ("June 2027"), read as the whole month.

A bare year ("2027 Example Classic") is never a date. A date with no year
takes the year that puts it nearest to today, as Event Sync does. A numeric
date that reads both day-first and month-first is skipped only when BOTH
readings fall outside the window. An impossible date ("Feb 30") is not read.

The patterns below are module constants over stream names, so stdlib ``re``
is correct here (docs/style_guide.md#regex); none backtracks beyond a fixed
bound.
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from channel_pipeline_action_shape import flatten_action
from date_placeholders import MAX_DATE_RANGE_DAYS

MINUTES_PER_DAY = 24 * 60
DEFAULT_EVENT_LOOKAHEAD_MINUTES = MAX_DATE_RANGE_DAYS * MINUTES_PER_DAY
EVENT_LOOKAHEAD_MAX_MINUTES = 3650 * MINUTES_PER_DAY
DEFAULT_AFTER_START_MINUTES = 2 * MINUTES_PER_DAY

#: Event schedule (bead njvjm): the assumed event length, as dummy EPG.
DEFAULT_EVENT_DURATION_MINUTES = 180
EVENT_SHOW_BEFORE_MAX_MINUTES = EVENT_LOOKAHEAD_MAX_MINUTES
EVENT_DURATION_MAX_MINUTES = 7 * MINUTES_PER_DAY
EVENT_REMOVE_AFTER_MAX_MINUTES = 30 * MINUTES_PER_DAY

#: Per-stream verdict statuses.
STATUS_NO_DATE = "no_date"
STATUS_INSIDE = "inside"
#: Now is before the window opens: the event is further ahead than the look-ahead.
STATUS_BEFORE_WINDOW = "before_window"
#: Now is after the window closed: the event is in the past.
STATUS_AFTER_WINDOW = "after_window"
#: Readings disagree (a numeric date read both ways, one inside): admitted.
STATUS_AMBIGUOUS = "ambiguous"

#: The ``actions_executed`` type the engine logs for a skipped stream.
SKIP_ACTION_TYPE = "event_date_window"

#: Why a scheduled window keeps a stream out (``EventWindowVerdict.reason``).
#: The event's window has not opened: it is further ahead than show-before
#: (for a channel that already exists, the event moved later).
REASON_NOT_YET_OPEN = "not_yet_open"
#: The event ended: the assumed end plus remove-after has passed.
REASON_EVENT_ENDED = "event_ended"

_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_MONTH = (
    r"(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?"
    r"|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?"
    r"|dec(?:ember)?)"
)
_ORDINAL = r"(?:st|nd|rd|th)?"

# "2026-08-26"
_ISO_RE = re.compile(r"(?<!\d)(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})(?!\d)")

# "Aug 26", "Aug 26 2027", "August 26th, 2026", "Sun Jun 6 2027 12:56AM".
# The day may not run into a time ("Aug 14:00" is not August 14).
_MONTH_DAY_RE = re.compile(
    r"(?<![A-Za-z])" + _MONTH + r"\.?\s+(?P<day>\d{1,2})" + _ORDINAL
    + r"(?![\d:])(?:,?\s+(?P<year>\d{4})(?![\d:]))?",
    re.IGNORECASE,
)

# "26 Aug", "12 Aug 2026", "Sun 12 Jul 02:00".
_DAY_MONTH_RE = re.compile(
    r"(?<![\d:./])(?P<day>\d{1,2})" + _ORDINAL + r"\s+" + _MONTH
    + r"(?![A-Za-z])\.?(?:,?\s+(?P<year>\d{4})(?![\d:]))?",
    re.IGNORECASE,
)

# "26/08/2026", "08.26.2026": both orders are readings.
_NUMERIC_YEAR_RE = re.compile(
    r"(?<![\w./])(?P<a>\d{1,2})[/.](?P<b>\d{1,2})[/.](?P<year>\d{4})(?![\w./])"
)

# "26/08 14:00", "(7.12 9:15 AM ET)": numeric day/month only next to a time.
_NUMERIC_TIME_RE = re.compile(
    r"(?<![\w./])(?P<a>\d{1,2})[/.](?P<b>\d{1,2})(?![\w./])\s+\d{1,2}:\d{2}"
)

# "June 2027": the whole month.
_MONTH_YEAR_RE = re.compile(
    r"(?<![A-Za-z])" + _MONTH + r"\.?,?\s+(?P<year>\d{4})(?![\d:])",
    re.IGNORECASE,
)


# A clock time right after the date (bead njvjm): "20:00", "8:15 PM", "8pm",
# "T18:30", ", 12:56AM ET". A time needs a colon or an am/pm marker, so a
# bare number ("Jan 1 2027 - 3 Stages") is never a time. Matched at the end
# of the date with ``re.match(..., pos)``; every part is bounded.
_TIME_RE = re.compile(
    r"(?:[\s,]{0,3}(?:(?:at|@|-)\s{0,3})?|T)"
    r"(?P<hour>\d{1,2})"
    r"(?:(?::(?P<minute>\d{2}))(?:\s{0,2}(?P<ampm>[AaPp])\.?[Mm]\.?)?"
    r"|\s{0,2}(?P<ampm_only>[AaPp])\.?[Mm]\.?)"
    r"(?![\w:])"
    r"(?:\s{0,2}\(?(?P<zone>[A-Za-z]{2,4})\)?(?![A-Za-z]))?",
    re.IGNORECASE,
)

#: Zone abbreviations read after a time. Anything else (or none) is the
#: Settings timezone. Event Sync reads the same US suffixes as Eastern.
_ZONE_ABBREVIATIONS = {
    "et": "America/New_York", "est": "America/New_York", "edt": "America/New_York",
    "ct": "America/Chicago", "cst": "America/Chicago", "cdt": "America/Chicago",
    "mt": "America/Denver", "mst": "America/Denver", "mdt": "America/Denver",
    "pt": "America/Los_Angeles", "pst": "America/Los_Angeles",
    "pdt": "America/Los_Angeles",
    "utc": "UTC", "gmt": "UTC",
}


@dataclass(frozen=True)
class EventDateReading:
    """One reading of a date found in a stream name: an inclusive day range.

    ``clock`` is the time of day read right after the date (bead njvjm), and
    ``clock_zone`` the IANA zone of an abbreviation after it; both None when
    the name has none. Only a scheduled window uses them.
    """
    first: date
    last: date
    text: str
    clock: Optional[time] = None
    clock_zone: Optional[str] = None


@dataclass(frozen=True)
class EventDateWindow:
    """A rule's window, as offsets in minutes from the event's start.

    ``before_start_minutes`` / ``after_start_minutes`` count from the start of
    the event's DAY (bead 2eqie). The schedule fields (bead njvjm) count from
    the event's start time: ``show_before_minutes`` replaces the look-ahead
    and ``remove_after_minutes`` (after the assumed end, start +
    ``duration_minutes``) replaces the grace, each only when set.
    """
    before_start_minutes: int = DEFAULT_EVENT_LOOKAHEAD_MINUTES
    after_start_minutes: int = DEFAULT_AFTER_START_MINUTES
    show_before_minutes: Optional[int] = None
    duration_minutes: int = DEFAULT_EVENT_DURATION_MINUTES
    remove_after_minutes: Optional[int] = None

    @property
    def scheduled(self) -> bool:
        """True when a schedule setting is set (else the window is 0008's)."""
        return self.show_before_minutes is not None or self.remove_after_minutes is not None


@dataclass(frozen=True)
class EventWindowVerdict:
    """The per-stream result of the window check.

    ``skip`` is true only for ``before_window`` / ``after_window``. Times are
    timezone-aware; ``event_start`` / ``opens_at`` / ``closes_at`` are None for
    ``no_date``. For a month-only reading ``closes_at`` counts from the month's
    last day.
    """
    status: str
    now: datetime
    event_start: Optional[datetime] = None
    opens_at: Optional[datetime] = None
    closes_at: Optional[datetime] = None
    date_text: Optional[str] = None
    description: Optional[str] = None
    #: Bead njvjm: set only by a scheduled window.
    scheduled: bool = False
    ends_at: Optional[datetime] = None
    time_read: bool = False

    @property
    def skip(self) -> bool:
        return self.status in (STATUS_BEFORE_WINDOW, STATUS_AFTER_WINDOW)

    @property
    def reason(self) -> Optional[str]:
        """``REASON_NOT_YET_OPEN`` / ``REASON_EVENT_ENDED`` for a skip."""
        if self.status == STATUS_BEFORE_WINDOW:
            return REASON_NOT_YET_OPEN
        if self.status == STATUS_AFTER_WINDOW:
            return REASON_EVENT_ENDED
        return None

    def as_dict(self) -> dict:
        def iso(value):
            return value.isoformat() if value else None
        result = {
            "status": self.status,
            "now": iso(self.now),
            "event_start": iso(self.event_start),
            "opens_at": iso(self.opens_at),
            "closes_at": iso(self.closes_at),
            "date_text": self.date_text,
        }
        if self.scheduled:
            # The operator-facing names for the same instants (bead njvjm).
            result.update({
                "appears_at": iso(self.opens_at),
                "ends_at": iso(self.ends_at),
                "removes_at": iso(self.closes_at),
                "time_read": self.time_read,
                "reason": self.reason,
            })
        return result


def _nearest_year(month: int, day: int, today: date) -> Optional[date]:
    best: Optional[date] = None
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if best is None or abs((candidate - today).days) < abs((best - today).days):
            best = candidate
    return best


def _day(year: Optional[int], month: int, day: int, today: date) -> Optional[date]:
    if year is None:
        return _nearest_year(month, day, today)
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _clock_at(name: str, pos: int) -> tuple[Optional[time], Optional[str]]:
    """The clock time (and zone) starting at ``pos``, or ``(None, None)``."""
    m = _TIME_RE.match(name, pos)
    if not m:
        return None, None
    hour = int(m["hour"])
    minute = int(m["minute"]) if m["minute"] else 0
    marker = (m["ampm"] or m["ampm_only"] or "").lower()
    if marker:
        if hour == 0:
            return None, None
        if hour <= 12:
            hour = hour % 12 + (12 if marker == "p" else 0)
        # 13-23 with a marker ("14:45 PM", seen in provider names) is the
        # 24-hour reading.
    if hour > 23 or minute > 59:
        return None, None
    zone = _ZONE_ABBREVIATIONS.get((m["zone"] or "").lower())
    return time(hour, minute), zone


def _single(found: Optional[date], text: str, name: str = "", pos: int = -1) -> list[EventDateReading]:
    if not found:
        return []
    clock, zone = _clock_at(name, pos) if pos >= 0 else (None, None)
    return [EventDateReading(found, found, text, clock, zone)]


def find_event_dates(name: str, *, today: date) -> list[EventDateReading]:
    """Return the readings of the first confident date in ``name``.

    Empty when the name carries no confident date. Two readings only for a
    numeric date that is valid both day-first and month-first.
    """
    if not name:
        return []

    m = _ISO_RE.search(name)
    if m:
        return _single(
            _day(int(m["year"]), int(m["month"]), int(m["day"]), today), m.group(0),
            name, m.end(),
        )

    for pattern in (_MONTH_DAY_RE, _DAY_MONTH_RE):
        m = pattern.search(name)
        if m:
            year = int(m["year"]) if m["year"] else None
            month = _MONTHS[m["month"].lower()]
            return _single(
                _day(year, month, int(m["day"]), today), m.group(0).strip(), name, m.end()
            )

    for pattern in (_NUMERIC_YEAR_RE, _NUMERIC_TIME_RE):
        m = pattern.search(name)
        if m:
            year = int(m["year"]) if "year" in pattern.groupindex else None
            a, b = int(m["a"]), int(m["b"])
            readings: list[EventDateReading] = []
            clock, zone = _clock_at(name, m.end("year") if "year" in pattern.groupindex else m.end("b"))
            # Month-first (a = month), then day-first (a = day).
            for month, day in ((a, b), (b, a)):
                if not 1 <= month <= 12:
                    continue
                found = _day(year, month, day, today)
                if found and all(r.first != found for r in readings):
                    readings.append(EventDateReading(found, found, m.group(0), clock, zone))
            return readings

    m = _MONTH_YEAR_RE.search(name)
    if m:
        year = int(m["year"])
        month = _MONTHS[m["month"].lower()]
        last_day = calendar.monthrange(year, month)[1]
        return [EventDateReading(date(year, month, 1), date(year, month, last_day), m.group(0))]

    return []


def _start_of(day: date, tz: tzinfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=tz)


def _status(now: datetime, opens_at: datetime, closes_at: datetime) -> str:
    if now < opens_at:
        return STATUS_BEFORE_WINDOW
    if now >= closes_at:
        return STATUS_AFTER_WINDOW
    return STATUS_INSIDE


def _days_text(minutes: int) -> str:
    if minutes % MINUTES_PER_DAY == 0:
        return f"{minutes // MINUTES_PER_DAY} day(s)"
    return f"{minutes} minute(s)"


def _describe(status: str, reading: EventDateReading, now: datetime, window: EventDateWindow) -> str:
    when = (
        reading.first.isoformat()
        if reading.first == reading.last
        else f"{reading.first.isoformat()} to {reading.last.isoformat()}"
    )
    today = now.date().isoformat()
    if status == STATUS_AFTER_WINDOW:
        return (
            f"Skipped: event date {when} (read from \"{reading.text}\") is in the "
            f"past (today is {today}); no channel created"
        )
    return (
        f"Skipped: event date {when} (read from \"{reading.text}\") is more than "
        f"{_days_text(window.before_start_minutes)} ahead, this rule's event "
        f"look-ahead (today is {today}); no channel created"
    )


def _at(day: date, reading: EventDateReading, tz: tzinfo) -> datetime:
    """The reading's start on ``day`` in ``tz``: its clock time, or midnight."""
    if reading.clock is None:
        return _start_of(day, tz)
    zone = ZoneInfo(reading.clock_zone) if reading.clock_zone else tz
    return datetime.combine(day, reading.clock, tzinfo=zone).astimezone(tz)


def _clock_text(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M %Z").strip()


def _minutes_text(minutes: int) -> str:
    if minutes and minutes % 60 == 0:
        return f"{minutes // 60} hour(s)"
    return f"{minutes} minute(s)"


def _describe_scheduled(
    status: str, reading: EventDateReading, start: datetime, ends_at: datetime,
    opens_at: datetime, closes_at: datetime, window: EventDateWindow,
) -> str:
    """Skip text for a scheduled window (bead njvjm).

    An after-window skip reaches here only with remove-after set; without it
    the close is 0008's and so is its text.
    """
    read = f"read from \"{reading.text}\""
    if reading.clock is None:
        read += "; no time in the name, so the start is local midnight"
    if status == STATUS_BEFORE_WINDOW:
        if window.show_before_minutes is None:
            lead = f"{_days_text(window.before_start_minutes)} look-ahead"
        else:
            lead = f"{_minutes_text(window.show_before_minutes)} before the start"
        return (
            f"Not yet: event starts {_clock_text(start)} ({read}); its channel "
            f"appears at {_clock_text(opens_at)} ({lead}). No channel created"
        )
    if reading.clock is None:
        length = (
            "an all-day event, assumed to end at the end of its day, "
            f"{_clock_text(ends_at)}"
        )
    else:
        length = (
            f"assumed to end {_clock_text(ends_at)} "
            f"({_minutes_text(window.duration_minutes)} long)"
        )
    return (
        f"Event ended: it started {_clock_text(start)} ({read}), {length}; "
        f"removal time {_clock_text(closes_at)} has passed. No channel created"
    )


def evaluate_event_window(
    name: str, *, now: datetime, window: EventDateWindow
) -> EventWindowVerdict:
    """The window verdict for one stream name at the aware instant ``now``.

    Dates are placed in ``now``'s timezone. Skipped (``before_window`` /
    ``after_window``) only when every reading is outside on the same side;
    readings that disagree are ``ambiguous`` and admitted. A window with no
    schedule setting is 0008's; a scheduled one (bead njvjm) measures from
    the event's start time.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    tz = now.tzinfo
    readings = find_event_dates(name, today=now.date())
    if not readings:
        return EventWindowVerdict(status=STATUS_NO_DATE, now=now)

    scheduled = window.scheduled
    computed = []
    for reading in readings:
        if scheduled:
            start = _at(reading.first, reading, tz)
            if reading.clock is None:
                # A date with no time is an all-day event: it ends at the
                # end of its (last) local day, the next local midnight, so
                # an evening event is never removed before it starts. The
                # date arithmetic keeps a DST day at its real length.
                ends_at = _start_of(reading.last + timedelta(days=1), tz)
            else:
                ends_at = _at(reading.last, reading, tz) + timedelta(
                    minutes=window.duration_minutes
                )
            if window.show_before_minutes is None:
                opens_at = _start_of(reading.first, tz) - timedelta(
                    minutes=window.before_start_minutes
                )
            else:
                opens_at = start - timedelta(minutes=window.show_before_minutes)
            if window.remove_after_minutes is None:
                closes_at = _start_of(reading.last, tz) + timedelta(
                    minutes=window.after_start_minutes
                )
            else:
                closes_at = ends_at + timedelta(minutes=window.remove_after_minutes)
        else:
            start = _start_of(reading.first, tz)
            ends_at = None
            opens_at = start - timedelta(minutes=window.before_start_minutes)
            closes_at = _start_of(reading.last, tz) + timedelta(minutes=window.after_start_minutes)
        computed.append(
            (reading, start, ends_at, opens_at, closes_at, _status(now, opens_at, closes_at))
        )

    statuses = {item[5] for item in computed}
    reading, start, ends_at, opens_at, closes_at, status = computed[0]
    if len(statuses) > 1:
        status = STATUS_AMBIGUOUS
    description = None
    if status in (STATUS_BEFORE_WINDOW, STATUS_AFTER_WINDOW):
        ended_0008 = status == STATUS_AFTER_WINDOW and window.remove_after_minutes is None
        if scheduled and not ended_0008:
            description = _describe_scheduled(
                status, reading, start, ends_at, opens_at, closes_at, window
            )
        else:
            description = _describe(status, reading, now, window)
    return EventWindowVerdict(
        status=status,
        now=now,
        event_start=start,
        opens_at=opens_at,
        closes_at=closes_at,
        date_text=reading.text,
        description=description,
        scheduled=scheduled,
        ends_at=ends_at,
        time_read=scheduled and reading.clock is not None,
    )


def _valid_minutes(value, low: int, high: int) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, int)
        and low <= value <= high
    )


def _valid_lookahead(value) -> bool:
    return _valid_minutes(value, 0, EVENT_LOOKAHEAD_MAX_MINUTES)


#: The schedule params (bead njvjm): key -> (minimum, maximum, days shown).
_SCHEDULE_PARAMS = {
    "event_show_before_minutes": (0, EVENT_SHOW_BEFORE_MAX_MINUTES, "3650 days"),
    "event_duration_minutes": (1, EVENT_DURATION_MAX_MINUTES, "7 days"),
    "event_remove_after_minutes": (0, EVENT_REMOVE_AFTER_MAX_MINUTES, "30 days"),
}


def _schedule_value(flat: dict, key: str) -> Optional[int]:
    value = flat.get(key)
    low, high, _ = _SCHEDULE_PARAMS[key]
    return value if _valid_minutes(value, low, high) else None


def event_date_window_for_actions(actions: Iterable[dict]) -> Optional[EventDateWindow]:
    """The window of a rule's first ``create_channel`` action, or ``None``.

    ``None`` when the rule has no ``create_channel`` action or that action
    sets ``event_date_window: false`` (which turns the schedule off too).
    Values are validated at save time (``Action.validate``); anything
    unusable here falls back to the default, which for a schedule setting is
    unset.
    """
    for raw in actions or ():
        if not isinstance(raw, dict):
            continue
        flat, _conflicts = flatten_action(raw)
        if flat.get("type") != "create_channel":
            continue
        if flat.get("event_date_window", True) is False:
            return None
        lookahead = flat.get("event_lookahead_minutes")
        if not _valid_lookahead(lookahead):
            lookahead = DEFAULT_EVENT_LOOKAHEAD_MINUTES
        duration = _schedule_value(flat, "event_duration_minutes")
        return EventDateWindow(
            before_start_minutes=lookahead,
            show_before_minutes=_schedule_value(flat, "event_show_before_minutes"),
            duration_minutes=(
                DEFAULT_EVENT_DURATION_MINUTES if duration is None else duration
            ),
            remove_after_minutes=_schedule_value(flat, "event_remove_after_minutes"),
        )
    return None


def validate_create_channel_window_params(params: dict) -> list[str]:
    """Save-time validation of the window params on ``create_channel``."""
    errors: list[str] = []
    if "event_date_window" in params and not isinstance(params["event_date_window"], bool):
        errors.append("create_channel.event_date_window must be true or false")
    lookahead = params.get("event_lookahead_minutes")
    if lookahead is not None and not _valid_lookahead(lookahead):
        errors.append(
            "create_channel.event_lookahead_minutes must be a whole number of minutes "
            f"from 0 to {EVENT_LOOKAHEAD_MAX_MINUTES} (3650 days)"
        )
    for key, (low, high, shown) in _SCHEDULE_PARAMS.items():
        value = params.get(key)
        if value is not None and not _valid_minutes(value, low, high):
            errors.append(
                f"create_channel.{key} must be a whole number of minutes "
                f"from {low} to {high} ({shown}), or null for unset"
            )
    return errors


#: Warning codes (bead njvjm): shown in the rule editor and the dry run.
WARNING_NEEDS_RULE_SCHEDULE = "event_schedule_needs_rule_schedule"
WARNING_ORPHAN_CLEANUP_NONE = "event_schedule_orphan_cleanup_none"


def event_schedule_warnings(
    window: Optional[EventDateWindow], *, orphan_action: Optional[str]
) -> list[dict]:
    """What the operator must know about a scheduled window.

    Policy: ECM does not run rules at event times, so the
    rule needs its own schedule; removal follows Orphan Cleanup, so 'none'
    removes nothing. Empty for an unscheduled (0008) window.
    """
    if window is None or not window.scheduled:
        return []
    offsets = [
        value for value in (window.show_before_minutes, window.remove_after_minutes)
        if value
    ]
    cadence = (
        f"every {min(offsets)} minutes or more often" if offsets
        else "every few minutes"
    )
    warnings = [{
        "code": WARNING_NEEDS_RULE_SCHEDULE,
        "message": (
            "ECM does not run rules at event times: an event channel appears or "
            "is removed only when this rule runs. Give the rule its own schedule "
            "(Settings > Scheduled Tasks > Auto-Create Channels, with this rule "
            f"selected) that runs {cadence}."
        ),
    }]
    if window.remove_after_minutes is not None and (orphan_action or "delete") == "none":
        warnings.append({
            "code": WARNING_ORPHAN_CLEANUP_NONE,
            "message": (
                "Orphan Cleanup is None: channels whose event ended are kept. "
                "Nothing will be removed until Orphan Cleanup is set to delete "
                "or move."
            ),
        })
    return warnings


def departure_text(verdict: EventWindowVerdict) -> str:
    """Why Pass 4 removes (or keeps) a scheduled event's channel.

    ``verdict`` is the skip verdict of the channel's stream this run.
    """
    if verdict.reason == REASON_NOT_YET_OPEN:
        return (
            f"event moved later (it now starts {_clock_text(verdict.event_start)}; "
            f"the channel returns at {_clock_text(verdict.opens_at)})"
        )
    if verdict.ends_at is not None:
        end = "end of day" if verdict.scheduled and not verdict.time_read else "assumed end"
        return (
            f"event ended ({end} {_clock_text(verdict.ends_at)}, removal "
            f"time {_clock_text(verdict.closes_at)})"
        )
    return f"event ended (its window closed at {_clock_text(verdict.closes_at)})"

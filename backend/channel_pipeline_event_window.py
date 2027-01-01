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

from channel_pipeline_action_shape import flatten_action
from date_placeholders import MAX_DATE_RANGE_DAYS

MINUTES_PER_DAY = 24 * 60
DEFAULT_EVENT_LOOKAHEAD_MINUTES = MAX_DATE_RANGE_DAYS * MINUTES_PER_DAY
EVENT_LOOKAHEAD_MAX_MINUTES = 3650 * MINUTES_PER_DAY
DEFAULT_AFTER_START_MINUTES = 2 * MINUTES_PER_DAY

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


@dataclass(frozen=True)
class EventDateReading:
    """One reading of a date found in a stream name: an inclusive day range."""
    first: date
    last: date
    text: str


@dataclass(frozen=True)
class EventDateWindow:
    """A rule's window, as offsets in minutes from the event's start."""
    before_start_minutes: int = DEFAULT_EVENT_LOOKAHEAD_MINUTES
    after_start_minutes: int = DEFAULT_AFTER_START_MINUTES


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

    @property
    def skip(self) -> bool:
        return self.status in (STATUS_BEFORE_WINDOW, STATUS_AFTER_WINDOW)

    def as_dict(self) -> dict:
        def iso(value):
            return value.isoformat() if value else None
        return {
            "status": self.status,
            "now": iso(self.now),
            "event_start": iso(self.event_start),
            "opens_at": iso(self.opens_at),
            "closes_at": iso(self.closes_at),
            "date_text": self.date_text,
        }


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


def _single(found: Optional[date], text: str) -> list[EventDateReading]:
    return [EventDateReading(found, found, text)] if found else []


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
            _day(int(m["year"]), int(m["month"]), int(m["day"]), today), m.group(0)
        )

    for pattern in (_MONTH_DAY_RE, _DAY_MONTH_RE):
        m = pattern.search(name)
        if m:
            year = int(m["year"]) if m["year"] else None
            month = _MONTHS[m["month"].lower()]
            return _single(_day(year, month, int(m["day"]), today), m.group(0).strip())

    for pattern in (_NUMERIC_YEAR_RE, _NUMERIC_TIME_RE):
        m = pattern.search(name)
        if m:
            year = int(m["year"]) if "year" in pattern.groupindex else None
            a, b = int(m["a"]), int(m["b"])
            readings: list[EventDateReading] = []
            # Month-first (a = month), then day-first (a = day).
            for month, day in ((a, b), (b, a)):
                if not 1 <= month <= 12:
                    continue
                found = _day(year, month, day, today)
                if found and all(r.first != found for r in readings):
                    readings.append(EventDateReading(found, found, m.group(0)))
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


def evaluate_event_window(
    name: str, *, now: datetime, window: EventDateWindow
) -> EventWindowVerdict:
    """The window verdict for one stream name at the aware instant ``now``.

    Dates are placed in ``now``'s timezone. Skipped (``before_window`` /
    ``after_window``) only when every reading is outside on the same side;
    readings that disagree are ``ambiguous`` and admitted.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    tz = now.tzinfo
    readings = find_event_dates(name, today=now.date())
    if not readings:
        return EventWindowVerdict(status=STATUS_NO_DATE, now=now)

    computed = []
    for reading in readings:
        start = _start_of(reading.first, tz)
        opens_at = start - timedelta(minutes=window.before_start_minutes)
        closes_at = _start_of(reading.last, tz) + timedelta(minutes=window.after_start_minutes)
        computed.append((reading, start, opens_at, closes_at, _status(now, opens_at, closes_at)))

    statuses = {item[4] for item in computed}
    reading, start, opens_at, closes_at, status = computed[0]
    if len(statuses) > 1:
        status = STATUS_AMBIGUOUS
    description = (
        _describe(status, reading, now, window)
        if status in (STATUS_BEFORE_WINDOW, STATUS_AFTER_WINDOW)
        else None
    )
    return EventWindowVerdict(
        status=status,
        now=now,
        event_start=start,
        opens_at=opens_at,
        closes_at=closes_at,
        date_text=reading.text,
        description=description,
    )


def _valid_lookahead(value) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, int)
        and 0 <= value <= EVENT_LOOKAHEAD_MAX_MINUTES
    )


def event_date_window_for_actions(actions: Iterable[dict]) -> Optional[EventDateWindow]:
    """The window of a rule's first ``create_channel`` action, or ``None``.

    ``None`` when the rule has no ``create_channel`` action or that action
    sets ``event_date_window: false``. Values are validated at save time
    (``Action.validate``); anything unusable here falls back to the default.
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
        return EventDateWindow(before_start_minutes=lookahead)
    return None


def validate_create_channel_window_params(params: dict) -> list[str]:
    """Save-time validation of the two window params on ``create_channel``."""
    errors: list[str] = []
    if "event_date_window" in params and not isinstance(params["event_date_window"], bool):
        errors.append("create_channel.event_date_window must be true or false")
    lookahead = params.get("event_lookahead_minutes")
    if lookahead is not None and not _valid_lookahead(lookahead):
        errors.append(
            "create_channel.event_lookahead_minutes must be a whole number of minutes "
            f"from 0 to {EVENT_LOOKAHEAD_MAX_MINUTES} (3650 days)"
        )
    return errors

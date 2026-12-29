/**
 * The operator's local calendar day, for Channel Pipeline and Event Sync rule
 * active windows (bead oo2mx).
 *
 * `active_from` / `active_until` are inclusive calendar days in the Settings
 * `user_timezone` (an IANA name). Unset means UTC, and so does a name the
 * browser does not recognise, matching the backend's fallback in
 * `backend/operator_time.py`. Uses only `Intl`; no date library.
 */

import { userTimezoneLabel } from '../constants/userTimezones';

const formatters = new Map<string, Intl.DateTimeFormat>();

/** The zone to use: the configured IANA name, or `'UTC'` when unset or invalid. */
export function resolveOperatorTimeZone(userTimezone: string | null | undefined): string {
  if (!userTimezone) return 'UTC';
  try {
    wallClockFormatter(userTimezone);
    return userTimezone;
  } catch {
    return 'UTC';
  }
}

function wallClockFormatter(timeZone: string): Intl.DateTimeFormat {
  let formatter = formatters.get(timeZone);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat('en-US', {
      timeZone,
      hourCycle: 'h23',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
    formatters.set(timeZone, formatter);
  }
  return formatter;
}

interface WallClock {
  year: number;
  month: number;
  day: number;
  hour: number;
  minute: number;
  second: number;
}

function wallClock(timeZone: string, now: Date): WallClock {
  const parts: Record<string, number> = {};
  for (const part of wallClockFormatter(resolveOperatorTimeZone(timeZone)).formatToParts(now)) {
    if (part.type !== 'literal') parts[part.type] = Number(part.value);
  }
  return {
    year: parts.year,
    month: parts.month,
    day: parts.day,
    // Some engines have reported midnight as hour 24 despite h23.
    hour: parts.hour % 24,
    minute: parts.minute,
    second: parts.second,
  };
}

/** The zone's UTC offset at `instant`, in milliseconds (positive east of UTC). */
function offsetAt(timeZone: string, instant: number): number {
  const w = wallClock(timeZone, new Date(instant));
  const wallAsUtc = Date.UTC(w.year, w.month - 1, w.day, w.hour, w.minute, w.second,
    new Date(instant).getUTCMilliseconds());
  return wallAsUtc - instant;
}

/** Today's date in `timeZone`, as `YYYY-MM-DD` (the shape rule dates use). */
export function operatorToday(timeZone: string, now: Date = new Date()): string {
  const { year, month, day } = wallClock(timeZone, now);
  return [
    String(year).padStart(4, '0'),
    String(month).padStart(2, '0'),
    String(day).padStart(2, '0'),
  ].join('-');
}

/** The shortest delay `msUntilNextOperatorMidnight` returns, so a timer cannot spin. */
export const MIN_RESCHEDULE_MS = 1000;

/**
 * Milliseconds from `now` to the first instant of the next calendar day in
 * `timeZone`, never less than `MIN_RESCHEDULE_MS`.
 *
 * Usually that is 00:00 local. Across daylight-saving changes the offset is
 * read again at the candidate instant, so a 23- or 25-hour day still lands on
 * local midnight. Where spring-forward skips midnight itself (00:00 -> 01:00,
 * e.g. America/Santiago, America/Havana, Asia/Beirut), 00:00 does not exist
 * and the new day starts at 01:00; that instant is returned instead of a
 * same-day (or past) one, which would make every reschedule return <= 0.
 */
export function msUntilNextOperatorMidnight(timeZone: string, now: Date = new Date()): number {
  const nowMs = now.getTime();
  const today = operatorToday(timeZone, now);
  const { year, month, day } = wallClock(timeZone, now);
  const nextMidnightWallAsUtc = Date.UTC(year, month - 1, day + 1);
  // `first` reads midnight with today's offset; `exact` re-reads the offset
  // there. One of them is the first instant of the next day.
  const first = nextMidnightWallAsUtc - offsetAt(timeZone, nowMs);
  const exact = nextMidnightWallAsUtc - offsetAt(timeZone, first);
  const startsNextDay = (instant: number) =>
    instant > nowMs && operatorToday(timeZone, new Date(instant)) !== today;
  const target = [Math.min(exact, first), Math.max(exact, first)].find(startsNextDay) ?? first;
  return Math.max(target - nowMs, MIN_RESCHEDULE_MS);
}

/**
 * How the rule date-window UI names the operator's zone: the friendly label
 * Settings shows (e.g. "US: Central Time (CT)"), the raw IANA name for a zone
 * not in that list, or "UTC" when unset or invalid.
 */
export function operatorZoneLabel(userTimezone: string | null | undefined): string {
  return userTimezoneLabel(resolveOperatorTimeZone(userTimezone));
}

/**
 * The first sentence of the rule editors' active-window hint: which days the
 * dates mean, and that the zone comes from Settings → General → Timezone.
 */
export function activeWindowZoneHint(userTimezone: string | null | undefined): string {
  const zone = resolveOperatorTimeZone(userTimezone);
  return zone === userTimezone
    ? `Dates are inclusive calendar days in ${userTimezoneLabel(zone)}, the timezone set in Settings → General → Timezone.`
    : 'Dates are inclusive calendar days in UTC. To use your local days, choose a timezone in Settings → General → Timezone.';
}

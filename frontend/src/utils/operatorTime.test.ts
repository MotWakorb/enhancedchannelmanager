/**
 * Rule active dates are operator-local days (bead oo2mx): the Settings
 * `user_timezone` (IANA name), UTC when unset or not a zone the browser
 * knows. Every case passes an explicit instant, so results do not depend on
 * the host's timezone or the hour the suite runs.
 */
import { describe, expect, it } from 'vitest';
import {
  msUntilNextOperatorMidnight,
  operatorToday,
  resolveOperatorTimeZone,
} from './operatorTime';

const HOUR = 60 * 60 * 1000;

describe('resolveOperatorTimeZone', () => {
  it('reads unset as UTC', () => {
    expect(resolveOperatorTimeZone('')).toBe('UTC');
    expect(resolveOperatorTimeZone(undefined)).toBe('UTC');
    expect(resolveOperatorTimeZone(null)).toBe('UTC');
  });

  it('keeps a valid IANA name', () => {
    expect(resolveOperatorTimeZone('America/Chicago')).toBe('America/Chicago');
    expect(resolveOperatorTimeZone('Asia/Tokyo')).toBe('Asia/Tokyo');
  });

  it('reads an invalid name as UTC', () => {
    expect(resolveOperatorTimeZone('Not/AZone')).toBe('UTC');
  });
});

describe('operatorToday', () => {
  it('is the UTC date for UTC', () => {
    expect(operatorToday('UTC', new Date('2026-03-15T04:30:00Z'))).toBe('2026-03-15');
  });

  it('is a day behind UTC late in the evening west of UTC', () => {
    // 23:30 on 14 March in US Central (CDT, UTC-5).
    expect(operatorToday('America/Chicago', new Date('2026-03-15T04:30:00Z'))).toBe('2026-03-14');
    // 00:30 on 15 March in US Central.
    expect(operatorToday('America/Chicago', new Date('2026-03-15T05:30:00Z'))).toBe('2026-03-15');
  });

  it('is a day ahead of UTC just after midnight east of UTC', () => {
    // 23:30 on 14 March in Tokyo (JST, UTC+9).
    expect(operatorToday('Asia/Tokyo', new Date('2026-03-14T14:30:00Z'))).toBe('2026-03-14');
    // 00:30 on 15 March in Tokyo.
    expect(operatorToday('Asia/Tokyo', new Date('2026-03-14T15:30:00Z'))).toBe('2026-03-15');
  });

  it('falls back to the UTC date for an invalid zone', () => {
    expect(operatorToday('Not/AZone', new Date('2026-03-14T15:30:00Z'))).toBe('2026-03-14');
  });
});

describe('msUntilNextOperatorMidnight', () => {
  it('counts to UTC midnight for UTC', () => {
    expect(msUntilNextOperatorMidnight('UTC', new Date('2026-03-15T22:30:00Z'))).toBe(1.5 * HOUR);
  });

  it('counts to local midnight west of UTC', () => {
    // 23:30 CDT -> 00:00 CDT is 30 minutes, though UTC midnight is 19.5 h away.
    expect(msUntilNextOperatorMidnight('America/Chicago', new Date('2026-03-15T04:30:00Z'))).toBe(0.5 * HOUR);
  });

  it('counts to local midnight east of UTC', () => {
    // 00:30 JST -> next 00:00 JST is 23.5 hours.
    expect(msUntilNextOperatorMidnight('Asia/Tokyo', new Date('2026-03-14T15:30:00Z'))).toBe(23.5 * HOUR);
  });

  it('keeps millisecond precision', () => {
    expect(msUntilNextOperatorMidnight('Asia/Tokyo', new Date('2026-03-14T14:59:59.250Z'))).toBe(750);
  });

  it('lands exactly on local midnight across a spring-forward day (23 h)', () => {
    // 00:30 CST on 8 March 2026; clocks skip 02:00 -> 03:00 that night.
    const now = new Date('2026-03-08T06:30:00Z');
    const delay = msUntilNextOperatorMidnight('America/Chicago', now);
    expect(delay).toBe(22.5 * HOUR);
    expect(new Date(now.getTime() + delay).toISOString()).toBe('2026-03-09T05:00:00.000Z');
  });

  it('lands exactly on local midnight across a fall-back day (25 h)', () => {
    // 00:30 CDT on 1 November 2026; clocks repeat 01:00-02:00 that night.
    const now = new Date('2026-11-01T05:30:00Z');
    const delay = msUntilNextOperatorMidnight('America/Chicago', now);
    expect(delay).toBe(24.5 * HOUR);
    expect(new Date(now.getTime() + delay).toISOString()).toBe('2026-11-02T06:00:00.000Z');
  });

  it('falls back to UTC midnight for an invalid zone', () => {
    expect(msUntilNextOperatorMidnight('Not/AZone', new Date('2026-03-15T22:30:00Z'))).toBe(1.5 * HOUR);
  });
});

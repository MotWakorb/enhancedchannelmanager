/**
 * Refresh-all completion tracking (bead enhancedchannelmanager-hmr0e).
 *
 * The tracker decides when one Refresh All request has really finished and
 * what to say about it. Its hard case is the stale reading: right after the
 * click, a row can still report the PREVIOUS run's `success`. That must not
 * count as done until the row has been seen refreshing or its `updated_at`
 * has moved. It also owns the request's deadline, so the wording of a
 * timed-out toast never depends on some other poller giving up first.
 */
import { describe, it, expect } from 'vitest';
import {
  createRefreshAllTracker,
  formatElapsed,
  refreshAllToast,
  type RefreshRow,
} from './refreshAllTracker';

const NOUN = { one: 'EPG source', many: 'EPG sources' };
const TEN_MINUTES = 600_000;

function row(id: number, status: string, updated_at: string | null = 't0', name = `Source ${id}`): RefreshRow {
  return { id, name, status, updated_at };
}

function tracker(rows: RefreshRow[], startedAt = 0) {
  return createRefreshAllTracker(rows, { timeoutMs: TEN_MINUTES, startedAt });
}

describe('createRefreshAllTracker', () => {
  it('does not settle on the stale pre-click success', () => {
    const t = tracker([row(1, 'success'), row(2, 'success')]);

    expect(t.observe([row(1, 'success'), row(2, 'success')])).toBe(false);
    expect(t.summary().pending).toEqual(['Source 1', 'Source 2']);
  });

  it('settles once every row was seen refreshing and then finished', () => {
    const t = tracker([row(1, 'success'), row(2, 'success')]);

    expect(t.observe([row(1, 'fetching'), row(2, 'parsing')])).toBe(false);
    expect(t.observe([row(1, 'success'), row(2, 'parsing')])).toBe(false);
    expect(t.observe([row(1, 'success'), row(2, 'error')])).toBe(true);
    expect(t.summary()).toEqual({
      total: 2, succeeded: ['Source 1'], failed: ['Source 2'], pending: [], removed: 0,
    });
  });

  it('accepts a moved updated_at as a fresh result without a refreshing reading', () => {
    const t = tracker([row(1, 'success', 't0')]);

    expect(t.observe([row(1, 'success', 't1')])).toBe(true);
    expect(t.summary().succeeded).toEqual(['Source 1']);
  });

  it.each(['idle', 'disabled', 'pending_setup'])(
    'treats a fresh %s reading as still pending, not failed',
    (status) => {
      const t = tracker([row(1, 'success', 't0')]);

      expect(t.observe([row(1, 'fetching')])).toBe(false);
      expect(t.observe([row(1, status, 't1')])).toBe(false);
      expect(t.summary()).toMatchObject({ failed: [], pending: ['Source 1'] });
    },
  );

  it('counts a row that disappeared as removed, not refreshed and not pending', () => {
    const t = tracker([row(1, 'success'), row(2, 'success')]);

    expect(t.observe([row(1, 'fetching')])).toBe(false);
    expect(t.observe([row(1, 'success')])).toBe(true);
    expect(t.summary()).toEqual({
      total: 1, succeeded: ['Source 1'], failed: [], pending: [], removed: 1,
    });
  });

  it('ignores rows that were not part of the request', () => {
    const t = tracker([row(1, 'success')]);

    expect(t.observe([row(1, 'fetching'), row(9, 'fetching')])).toBe(false);
    expect(t.observe([row(1, 'success'), row(9, 'fetching')])).toBe(true);
    expect(t.summary().total).toBe(1);
  });

  it('is settled immediately for an empty request', () => {
    const t = tracker([]);

    expect(t.observe([])).toBe(true);
    expect(t.summary().total).toBe(0);
  });

  it('owns its deadline and reports the real elapsed time', () => {
    const t = tracker([row(1, 'success')], 1_000);

    expect(t.timedOut(1_000 + TEN_MINUTES - 1)).toBe(false);
    expect(t.timedOut(1_000 + TEN_MINUTES)).toBe(true);
    expect(t.elapsedLabel(1_000 + TEN_MINUTES + 2_000)).toBe('10 minutes');
  });
});

describe('formatElapsed', () => {
  it.each([
    [45_000, '45 seconds'],
    [60_000, '1 minute'],
    [299_000, '4 minutes'],
    [300_000, '5 minutes'],
  ])('%i ms reads %s', (ms, label) => {
    expect(formatElapsed(ms)).toBe(label);
  });
});

describe('refreshAllToast', () => {
  const empty = { removed: 0 };

  it('reports every row refreshed as a success with the count', () => {
    expect(refreshAllToast(NOUN, { ...empty, total: 3, succeeded: ['A', 'B', 'C'], failed: [], pending: [] }))
      .toEqual({ type: 'success', message: 'Refreshed all 3 EPG sources.' });
  });

  it('uses the singular noun for one row', () => {
    expect(refreshAllToast(NOUN, { ...empty, total: 1, succeeded: ['A'], failed: [], pending: [] }))
      .toEqual({ type: 'success', message: 'Refreshed 1 EPG source.' });
  });

  it('names the failures alongside the refreshed count', () => {
    expect(refreshAllToast(NOUN, { ...empty, total: 3, succeeded: ['A', 'B'], failed: ['C'], pending: [] }))
      .toEqual({ type: 'warning', message: 'Refreshed 2 of 3 EPG sources. Failed: C.' });
  });

  it('names rows still running when the wait timed out', () => {
    expect(
      refreshAllToast(NOUN, { ...empty, total: 3, succeeded: ['A'], failed: ['B'], pending: ['C'] }, '10 minutes'),
    ).toEqual({
      type: 'warning',
      message: 'Refreshed 1 of 3 EPG sources. Failed: B. Still refreshing after 10 minutes: C.',
    });
  });

  it('caps a long name list', () => {
    const failed = ['A', 'B', 'C', 'D', 'E'];
    expect(refreshAllToast(NOUN, { ...empty, total: 5, succeeded: [], failed, pending: [] }).message)
      .toBe('Refreshed 0 of 5 EPG sources. Failed: A, B, C and 2 more.');
  });

  it('says when there was nothing to refresh', () => {
    expect(refreshAllToast(NOUN, { ...empty, total: 0, succeeded: [], failed: [], pending: [] }))
      .toEqual({ type: 'info', message: 'No active EPG sources to refresh.' });
  });

  it('says when every row being refreshed was deleted', () => {
    expect(refreshAllToast(NOUN, { total: 0, succeeded: [], failed: [], pending: [], removed: 2 }))
      .toEqual({ type: 'info', message: 'The 2 EPG sources being refreshed were deleted before they finished.' });
    expect(refreshAllToast(NOUN, { total: 0, succeeded: [], failed: [], pending: [], removed: 1 }))
      .toEqual({ type: 'info', message: 'The EPG source being refreshed was deleted before it finished.' });
  });
});

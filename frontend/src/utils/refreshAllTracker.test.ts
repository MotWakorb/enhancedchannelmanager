/**
 * Refresh-all completion tracking (bead enhancedchannelmanager-hmr0e).
 *
 * The tracker decides when one Refresh All request has really finished and
 * what to say about it. Its hard case is the stale reading: right after the
 * click, a row can still report the PREVIOUS run's `success`. That must not
 * count as done until the row has been seen refreshing or its `updated_at`
 * has moved.
 */
import { describe, it, expect } from 'vitest';
import { createRefreshAllTracker, refreshAllToast, type RefreshRow } from './refreshAllTracker';

const NOUN = { one: 'EPG source', many: 'EPG sources' };

function row(id: number, status: string, updated_at: string | null = 't0', name = `Source ${id}`): RefreshRow {
  return { id, name, status, updated_at };
}

describe('createRefreshAllTracker', () => {
  it('does not settle on the stale pre-click success', () => {
    const tracker = createRefreshAllTracker([row(1, 'success'), row(2, 'success')]);

    expect(tracker.observe([row(1, 'success'), row(2, 'success')])).toBe(false);
    expect(tracker.summary().pending).toEqual(['Source 1', 'Source 2']);
  });

  it('settles once every row was seen refreshing and then finished', () => {
    const tracker = createRefreshAllTracker([row(1, 'success'), row(2, 'success')]);

    expect(tracker.observe([row(1, 'fetching'), row(2, 'parsing')])).toBe(false);
    expect(tracker.observe([row(1, 'success'), row(2, 'parsing')])).toBe(false);
    expect(tracker.observe([row(1, 'success'), row(2, 'error')])).toBe(true);
    expect(tracker.summary()).toEqual({
      total: 2, succeeded: ['Source 1'], failed: ['Source 2'], pending: [],
    });
  });

  it('accepts a moved updated_at as a fresh result without a refreshing reading', () => {
    // A fast refresh can start and finish between two polls.
    const tracker = createRefreshAllTracker([row(1, 'success', 't0')]);

    expect(tracker.observe([row(1, 'success', 't1')])).toBe(true);
    expect(tracker.summary().succeeded).toEqual(['Source 1']);
  });

  it('counts a row that disappeared as no longer pending, and not as refreshed', () => {
    const tracker = createRefreshAllTracker([row(1, 'success'), row(2, 'success')]);

    expect(tracker.observe([row(1, 'fetching')])).toBe(false);
    expect(tracker.observe([row(1, 'success')])).toBe(true);
    expect(tracker.summary()).toEqual({
      total: 1, succeeded: ['Source 1'], failed: [], pending: [],
    });
  });

  it('ignores rows that were not part of the request', () => {
    const tracker = createRefreshAllTracker([row(1, 'success')]);

    expect(tracker.observe([row(1, 'fetching'), row(9, 'fetching')])).toBe(false);
    expect(tracker.observe([row(1, 'success'), row(9, 'fetching')])).toBe(true);
    expect(tracker.summary().total).toBe(1);
  });

  it('is settled immediately for an empty request', () => {
    const tracker = createRefreshAllTracker([]);

    expect(tracker.observe([])).toBe(true);
    expect(tracker.summary().total).toBe(0);
  });
});

describe('refreshAllToast', () => {
  it('reports every row refreshed as a success with the count', () => {
    expect(refreshAllToast(NOUN, { total: 3, succeeded: ['A', 'B', 'C'], failed: [], pending: [] }))
      .toEqual({ type: 'success', message: 'Refreshed all 3 EPG sources.' });
  });

  it('uses the singular noun for one row', () => {
    expect(refreshAllToast(NOUN, { total: 1, succeeded: ['A'], failed: [], pending: [] }))
      .toEqual({ type: 'success', message: 'Refreshed 1 EPG source.' });
  });

  it('names the failures alongside the refreshed count', () => {
    expect(refreshAllToast(NOUN, { total: 3, succeeded: ['A', 'B'], failed: ['C'], pending: [] }))
      .toEqual({ type: 'warning', message: 'Refreshed 2 of 3 EPG sources. Failed: C.' });
  });

  it('names rows still running when the wait timed out', () => {
    expect(
      refreshAllToast(NOUN, { total: 3, succeeded: ['A'], failed: ['B'], pending: ['C'] }, '10 minutes'),
    ).toEqual({
      type: 'warning',
      message: 'Refreshed 1 of 3 EPG sources. Failed: B. Still refreshing after 10 minutes: C.',
    });
  });

  it('caps a long name list', () => {
    const failed = ['A', 'B', 'C', 'D', 'E'];
    expect(refreshAllToast(NOUN, { total: 5, succeeded: [], failed, pending: [] }).message)
      .toBe('Refreshed 0 of 5 EPG sources. Failed: A, B, C and 2 more.');
  });

  it('says when there was nothing to refresh', () => {
    expect(refreshAllToast(NOUN, { total: 0, succeeded: [], failed: [], pending: [] }))
      .toEqual({ type: 'info', message: 'No active EPG sources to refresh.' });
  });
});

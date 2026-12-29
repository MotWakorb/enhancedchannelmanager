/**
 * Bead enhancedchannelmanager-3p7jg: an ECM-started M3U refresh is visible
 * while it runs, and the stream data is reloaded once when it ends.
 */
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { M3UAccount } from '../types';
import { isRefreshingM3UAccount, useM3URefreshWatch } from './useM3URefreshWatch';

const account = (name: string, status: string, extra: Partial<M3UAccount> = {}) =>
  ({ id: name.length, name, status, is_active: true, ...extra }) as unknown as M3UAccount;

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe('isRefreshingM3UAccount', () => {
  it.each(['fetching', 'parsing'])('is true for an active account that is %s', (status) => {
    expect(isRefreshingM3UAccount(account('Infinity', status))).toBe(true);
  });

  it.each(['success', 'error', 'idle'])('is false once the account is %s', (status) => {
    expect(isRefreshingM3UAccount(account('Infinity', status))).toBe(false);
  });

  it('ignores inactive accounts and the hidden "custom" account', () => {
    expect(isRefreshingM3UAccount(account('Infinity', 'parsing', { is_active: false }))).toBe(false);
    expect(isRefreshingM3UAccount(account('custom', 'parsing'))).toBe(false);
  });
});

describe('useM3URefreshWatch', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    // A stubbed clock must be in effect, or the watch's elapsed-time checks
    // would read the real clock (style guide: timer stubs assert installation).
    expect(vi.isFakeTimers()).toBe(true);
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('does nothing until a refresh is expected', async () => {
    const fetchAccounts = vi.fn().mockResolvedValue([account('Infinity', 'parsing')]);
    const onSettled = vi.fn();
    renderHook(() => useM3URefreshWatch(fetchAccounts, onSettled, { intervalMs: 1000 }));

    await advance(10_000);

    expect(fetchAccounts).not.toHaveBeenCalled();
    expect(onSettled).not.toHaveBeenCalled();
  });

  it('names the refreshing accounts while they run and settles once when they finish', async () => {
    const fetchAccounts = vi.fn()
      .mockResolvedValueOnce([account('Infinity', 'success')]) // not started yet
      .mockResolvedValueOnce([account('Infinity', 'fetching'), account('Other', 'success')])
      .mockResolvedValueOnce([account('Infinity', 'parsing')])
      .mockResolvedValue([account('Infinity', 'success')]);
    const onSettled = vi.fn();
    const { result } = renderHook(() => useM3URefreshWatch(fetchAccounts, onSettled, { intervalMs: 1000 }));

    act(() => result.current.expectRefresh());
    await advance(1000);
    expect(result.current.refreshingNames).toEqual([]);
    expect(onSettled).not.toHaveBeenCalled();

    await advance(1000);
    expect(result.current.refreshingNames).toEqual(['Infinity']);
    await advance(1000);
    expect(result.current.refreshingNames).toEqual(['Infinity']);
    expect(onSettled).not.toHaveBeenCalled();

    await advance(1000);
    expect(result.current.refreshingNames).toEqual([]);
    expect(onSettled).toHaveBeenCalledTimes(1);

    await advance(10_000);
    expect(fetchAccounts).toHaveBeenCalledTimes(4);
  });

  it('still settles after the start grace when the refresh was never seen running', async () => {
    const fetchAccounts = vi.fn().mockResolvedValue([account('Infinity', 'success')]);
    const onSettled = vi.fn();
    const { result } = renderHook(() => useM3URefreshWatch(fetchAccounts, onSettled, { intervalMs: 1000, startGraceMs: 5000 }));

    act(() => result.current.expectRefresh());
    await advance(4000);
    expect(onSettled).not.toHaveBeenCalled();
    await advance(1000);
    expect(onSettled).toHaveBeenCalledTimes(1);
  });

  it('gives up at the maximum wait and still settles', async () => {
    const fetchAccounts = vi.fn().mockResolvedValue([account('Infinity', 'parsing')]);
    const onSettled = vi.fn();
    const { result } = renderHook(() => useM3URefreshWatch(fetchAccounts, onSettled, { intervalMs: 1000, maxWaitMs: 5000 }));

    act(() => result.current.expectRefresh());
    await advance(4000);
    expect(result.current.refreshingNames).toEqual(['Infinity']);
    expect(onSettled).not.toHaveBeenCalled();
    await advance(1000);
    expect(onSettled).toHaveBeenCalledTimes(1);
    expect(result.current.refreshingNames).toEqual([]);
  });

  it('keeps watching through a failed poll', async () => {
    const fetchAccounts = vi.fn()
      .mockResolvedValueOnce([account('Infinity', 'parsing')])
      .mockRejectedValueOnce(new Error('network'))
      .mockResolvedValue([account('Infinity', 'success')]);
    const onSettled = vi.fn();
    const { result } = renderHook(() => useM3URefreshWatch(fetchAccounts, onSettled, { intervalMs: 1000 }));

    act(() => result.current.expectRefresh());
    await advance(2000);
    expect(onSettled).not.toHaveBeenCalled();
    expect(result.current.refreshingNames).toEqual(['Infinity']);
    await advance(1000);
    expect(onSettled).toHaveBeenCalledTimes(1);
  });

  it('stops polling when unmounted', async () => {
    const fetchAccounts = vi.fn().mockResolvedValue([account('Infinity', 'parsing')]);
    const onSettled = vi.fn();
    const { result, unmount } = renderHook(() => useM3URefreshWatch(fetchAccounts, onSettled, { intervalMs: 1000 }));

    act(() => result.current.expectRefresh());
    await advance(1000);
    unmount();
    await advance(10_000);

    expect(fetchAccounts).toHaveBeenCalledTimes(1);
    expect(onSettled).not.toHaveBeenCalled();
  });
});

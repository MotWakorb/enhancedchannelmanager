/**
 * Watch an M3U refresh that ECM itself started, so the Channel Manager can
 * say it is in flight and reload its stream data when it finishes
 * (bead enhancedchannelmanager-3p7jg).
 *
 * Without this, Save & Refresh on a group selection reloaded the stream
 * metadata once, immediately, before Dispatcharr had re-imported anything,
 * and nothing reloaded it again. The Streams panel kept the pre-refresh
 * inventory with no sign that work was still outstanding.
 *
 * The watch polls the account list while any active, displayable account is
 * `fetching` or `parsing`. It ends, calling `onSettled` once, when:
 * - a refresh was seen running and none is running now;
 * - none was ever seen running within `startGraceMs` (the refresh may have
 *   finished between two polls, so the reload still happens); or
 * - `maxWaitMs` has passed, matching the backend poller's own bound.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import type { M3UAccount } from '../types';
import { isActiveDisplayableM3UAccount } from '../utils/m3uAccountVisibility';

const IN_PROGRESS = new Set(['fetching', 'parsing']);

/** True while Dispatcharr is still importing this account's playlist. */
export function isRefreshingM3UAccount(account: M3UAccount): boolean {
  return isActiveDisplayableM3UAccount(account) && IN_PROGRESS.has(account.status);
}

export interface M3URefreshWatchOptions {
  intervalMs?: number;
  startGraceMs?: number;
  maxWaitMs?: number;
}

export function useM3URefreshWatch(
  fetchAccounts: () => Promise<M3UAccount[]>,
  onSettled: () => void,
  // maxWaitMs matches M3U_REFRESH_MAX_WAIT_SECONDS in backend/routers/m3u.py.
  { intervalMs = 3000, startGraceMs = 30_000, maxWaitMs = 900_000 }: M3URefreshWatchOptions = {},
) {
  const [refreshingNames, setRefreshingNames] = useState<string[]>([]);
  // Each expectRefresh() call starts (or restarts) one watch.
  const [watchId, setWatchId] = useState(0);
  const callbacks = useRef({ fetchAccounts, onSettled });
  useEffect(() => {
    callbacks.current = { fetchAccounts, onSettled };
  });

  const expectRefresh = useCallback(() => setWatchId((id) => id + 1), []);

  useEffect(() => {
    if (watchId === 0) return undefined;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const started = Date.now();
    let sawRunning = false;

    const finish = () => {
      setRefreshingNames([]);
      callbacks.current.onSettled();
    };

    const tick = async () => {
      let accounts: M3UAccount[] | null = null;
      try {
        accounts = await callbacks.current.fetchAccounts();
      } catch {
        // A failed poll is not evidence either way; try again next tick.
      }
      if (cancelled) return;
      const elapsed = Date.now() - started;
      if (accounts) {
        const running = accounts.filter(isRefreshingM3UAccount);
        setRefreshingNames(running.map((account) => account.name));
        if (running.length > 0) sawRunning = true;
        else if (sawRunning || elapsed >= startGraceMs) {
          finish();
          return;
        }
      }
      if (elapsed >= maxWaitMs) {
        finish();
        return;
      }
      timer = setTimeout(() => { void tick(); }, intervalMs);
    };

    timer = setTimeout(() => { void tick(); }, intervalMs);
    return () => {
      cancelled = true;
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [watchId, intervalMs, startGraceMs, maxWaitMs]);

  return { refreshingNames, expectRefresh };
}

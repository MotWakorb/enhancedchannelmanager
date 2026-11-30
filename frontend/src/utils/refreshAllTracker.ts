/**
 * Completion tracking for one "Refresh All" request in EPG Manager or M3U
 * Manager (bead enhancedchannelmanager-hmr0e).
 *
 * Both refreshes are asynchronous: the click only queues work in Dispatcharr,
 * and the tabs poll the rows' `status` afterwards. A row counts as finished
 * only on a FRESH `success` or `error` reading: it has been seen
 * fetching/parsing since the click, or its `updated_at` has moved. A status
 * test alone is not enough, because the first poll after the click can still
 * carry the previous run's `success` (the same rule `services/epgGuideWatch.ts`
 * applies to guide downloads). Any other status (`idle`, `disabled`,
 * `pending_setup`) leaves the row pending.
 *
 * The tracker owns the request's deadline. The tabs ask it whether the
 * request has timed out rather than inferring that from another poller
 * stopping, so a timed-out toast always carries the real elapsed time.
 *
 * The result feeds one completion toast through the existing notification
 * system, so the quantity reported is what the polls actually saw.
 */

/** The fields of an EPG source or M3U account row the tracker reads. */
export interface RefreshRow {
  id: number;
  name: string;
  status: string;
  updated_at?: string | null;
}

export interface RefreshAllSummary {
  /** Rows in the request that still exist. */
  total: number;
  succeeded: string[];
  failed: string[];
  /** Rows with no fresh terminal reading yet. */
  pending: string[];
  /** Rows deleted while the request was running. */
  removed: number;
}

export interface RefreshAllTracker {
  /** Feed a poll's rows. Returns true once every tracked row has finished. */
  observe(rows: RefreshRow[]): boolean;
  /** Whether the request's own deadline has passed at `now`. */
  timedOut(now: number): boolean;
  /** Time since the request started, for the toast ("10 minutes"). */
  elapsedLabel(now: number): string;
  summary(): RefreshAllSummary;
}

export interface RefreshAllTrackerOptions {
  timeoutMs: number;
  startedAt?: number;
}

type Outcome = 'pending' | 'success' | 'failed' | 'removed';

interface Tracked {
  name: string;
  initialUpdatedAt: string | null;
  sawRefreshing: boolean;
  outcome: Outcome;
}

function isRefreshing(status: string): boolean {
  return status === 'fetching' || status === 'parsing';
}

/** "45 seconds", "1 minute", "4 minutes" (whole minutes, rounded down). */
export function formatElapsed(ms: number): string {
  const seconds = Math.floor(ms / 1000);
  if (seconds < 60) return `${seconds} ${seconds === 1 ? 'second' : 'seconds'}`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes} ${minutes === 1 ? 'minute' : 'minutes'}`;
}

/** Start tracking the rows one Refresh All request asked to refresh. */
export function createRefreshAllTracker(
  requested: RefreshRow[],
  { timeoutMs, startedAt = Date.now() }: RefreshAllTrackerOptions,
): RefreshAllTracker {
  const tracked = new Map<number, Tracked>();
  for (const row of requested) {
    tracked.set(row.id, {
      name: row.name,
      initialUpdatedAt: row.updated_at ?? null,
      sawRefreshing: false,
      outcome: 'pending',
    });
  }

  const isSettled = () => [...tracked.values()].every(t => t.outcome !== 'pending');

  return {
    observe(rows) {
      const byId = new Map(rows.map(r => [r.id, r]));
      for (const [id, t] of tracked) {
        if (t.outcome !== 'pending') continue;
        const current = byId.get(id);
        if (!current) {
          // Deleted while refreshing: nothing left to report on.
          t.outcome = 'removed';
          continue;
        }
        t.name = current.name;
        if (isRefreshing(current.status)) {
          t.sawRefreshing = true;
          continue;
        }
        if (current.status !== 'success' && current.status !== 'error') continue;
        const fresh = t.sawRefreshing || (current.updated_at ?? null) !== t.initialUpdatedAt;
        if (!fresh) continue;
        t.outcome = current.status === 'success' ? 'success' : 'failed';
      }
      return isSettled();
    },
    timedOut(now) {
      return now - startedAt >= timeoutMs;
    },
    elapsedLabel(now) {
      return formatElapsed(now - startedAt);
    },
    summary() {
      const summary: RefreshAllSummary = { total: 0, succeeded: [], failed: [], pending: [], removed: 0 };
      for (const t of tracked.values()) {
        if (t.outcome === 'removed') {
          summary.removed += 1;
          continue;
        }
        summary.total += 1;
        if (t.outcome === 'success') summary.succeeded.push(t.name);
        else if (t.outcome === 'failed') summary.failed.push(t.name);
        else summary.pending.push(t.name);
      }
      return summary;
    },
  };
}

const MAX_NAMES = 3;

function nameList(names: string[]): string {
  if (names.length <= MAX_NAMES) return names.join(', ');
  return `${names.slice(0, MAX_NAMES).join(', ')} and ${names.length - MAX_NAMES} more`;
}

/**
 * The completion toast for a summary. Success only when every row refreshed;
 * anything else is a warning that names what failed or is still running.
 * Both types announce politely through the existing Toast.
 */
export function refreshAllToast(
  noun: { one: string; many: string },
  summary: RefreshAllSummary,
  timedOutAfter?: string,
): { type: 'success' | 'warning' | 'info'; message: string } {
  const { total, succeeded, failed, pending, removed } = summary;
  if (total === 0 && removed > 0) {
    return {
      type: 'info',
      message: removed === 1
        ? `The ${noun.one} being refreshed was deleted before it finished.`
        : `The ${removed} ${noun.many} being refreshed were deleted before they finished.`,
    };
  }
  if (total === 0) {
    return { type: 'info', message: `No active ${noun.many} to refresh.` };
  }
  if (succeeded.length === total) {
    return {
      type: 'success',
      message: total === 1 ? `Refreshed 1 ${noun.one}.` : `Refreshed all ${total} ${noun.many}.`,
    };
  }
  const parts = [`Refreshed ${succeeded.length} of ${total} ${total === 1 ? noun.one : noun.many}.`];
  if (failed.length > 0) parts.push(`Failed: ${nameList(failed)}.`);
  if (pending.length > 0) {
    const after = timedOutAfter ? ` after ${timedOutAfter}` : '';
    parts.push(`Still refreshing${after}: ${nameList(pending)}.`);
  }
  return { type: 'warning', message: parts.join(' ') };
}

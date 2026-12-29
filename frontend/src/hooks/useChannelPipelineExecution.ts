/**
 * Hook for managing channel pipeline execution state.
 *
 * Provides run, rollback, and execution history operations.
 */
import { useState, useCallback, useEffect, useRef } from 'react';
import type {
  ChannelPipelineExecution,
  ExecutionStatus,
  RunPipelineResponse,
  RollbackResponse,
} from '../types/channelPipeline';
import * as api from '../services/channelPipelineApi';

// ExecutionStatus is referenced both at value-position (the TERMINAL list
// inside pollExecutionUntilTerminal) and at type-position; keeping a single
// type-only import is fine because TS erases the array element type at runtime.

/**
 * Statuses of an execute-mode run that the UI offers to revert (Rollback on a
 * no-snapshot run, Undo / Recover from snapshot on a snapshot-backed one).
 *
 * - completed_with_errors (y3m6o.1): some actions succeeded and mutated channels.
 * - capped: the run created channels up to the cap and recorded them (and any
 *   it modified) like a completed run, so a rollback has them to revert.
 * - abandoned (hjtln.25 / DI22-1): a run killed mid-flight, moved here by the
 *   startup reaper. "Restart, then roll back the abandoned run" is the
 *   documented escape for a run stuck 'running' (hjtln.22), so the UI must
 *   offer it. Its created/modified entities are written only with a terminal
 *   status, so it never has any: only its snapshot can restore it, and the
 *   legacy per-run Rollback is not offered (LEGACY_ROLLBACK_STATUSES, DI25-4).
 * - interrupted (GH #1206): the same cut-off run, recorded by a graceful
 *   shutdown instead of the crash reaper. Same recovery rules as abandoned.
 *
 * 'failed' is revertible only through its snapshot (see ChannelPipelineTab).
 */
export const REVERTIBLE_EXECUTION_STATUSES: readonly ExecutionStatus[] = [
  'completed', 'completed_with_errors', 'capped', 'abandoned', 'interrupted',
];

/** Statuses whose run recorded the entities the legacy (no-snapshot) Rollback reverts. */
export const LEGACY_ROLLBACK_STATUSES: readonly ExecutionStatus[] = [
  'completed', 'completed_with_errors', 'capped',
];

export interface UseChannelPipelineExecutionOptions {
  /** Auto-refresh interval in milliseconds (0 to disable) */
  autoRefreshInterval?: number;
}

export interface UseChannelPipelineExecutionResult {
  /** List of executions */
  executions: ChannelPipelineExecution[];
  /** Total number of executions (for pagination) */
  total: number;
  /** Currently selected execution */
  currentExecution: ChannelPipelineExecution | null;
  /** Loading state */
  loading: boolean;
  /** Error message */
  error: string | null;
  /** Pipeline is currently running */
  isRunning: boolean;
  /** Fetch execution history */
  fetchExecutions: (params?: { limit?: number; offset?: number; status?: string }) => Promise<void>;
  /** Get a single execution by ID */
  getExecution: (id: number) => Promise<ChannelPipelineExecution | undefined>;
  /** Run the pipeline */
  runPipeline: (options?: { dryRun?: boolean; ruleIds?: number[]; selected?: boolean; previewTrigger?: 'm3u_refresh' }) => Promise<RunPipelineResponse | undefined>;
  /** Rollback an execution */
  rollback: (id: number, confirm?: boolean) => Promise<RollbackResponse | undefined>;
  /** Get the most recent execution */
  getLatestExecution: () => ChannelPipelineExecution | undefined;
  /** Get executions filtered by status */
  getExecutionsByStatus: (status: ExecutionStatus) => ChannelPipelineExecution[];
  /** Clear the current execution selection */
  clearCurrentExecution: () => void;
  /** Check if an execution can be rolled back */
  canRollback: (id: number) => boolean;
  /** Get total channels created across all executions */
  getTotalChannelsCreated: () => number;
  /** Get total streams matched across all executions */
  getTotalStreamsMatched: () => number;
  /** Set error manually */
  setError: (error: string | null) => void;
  /** Clear error */
  clearError: () => void;
  /** Start auto-refresh */
  startAutoRefresh: () => void;
  /** Stop auto-refresh */
  stopAutoRefresh: () => void;
}

export function useChannelPipelineExecution(
  options: UseChannelPipelineExecutionOptions = {}
): UseChannelPipelineExecutionResult {
  const { autoRefreshInterval = 0 } = options;

  const [executions, setExecutions] = useState<ChannelPipelineExecution[]>([]);
  const [total, setTotal] = useState(0);
  const [currentExecution, setCurrentExecution] = useState<ChannelPipelineExecution | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [isRunning, setIsRunning] = useState(false);

  const refreshIntervalRef = useRef<number | null>(null);

  /** One controller per in-flight runPipeline; unmount aborts them all (bead 7vyvv). */
  const runControllersRef = useRef(new Set<AbortController>());
  useEffect(() => {
    const controllers = runControllersRef.current;
    return () => {
      controllers.forEach(controller => controller.abort());
      controllers.clear();
    };
  }, []);

  // Track whether we've done the initial fetch
  const hasFetchedRef = useRef(false);

  const fetchExecutions = useCallback(async (params?: {
    limit?: number;
    offset?: number;
    status?: string;
  }): Promise<void> => {
    // Only show loading spinner on initial fetch (no data yet)
    if (!hasFetchedRef.current) {
      setLoading(true);
    }
    setError(null);
    try {
      const response = await api.getChannelPipelineExecutions(params);
      setExecutions(response.executions);
      setTotal(response.total);
      hasFetchedRef.current = true;
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to fetch executions');
    } finally {
      setLoading(false);
    }
  }, []);

  const getExecution = useCallback(async (id: number): Promise<ChannelPipelineExecution | undefined> => {
    setLoading(true);
    setError(null);
    try {
      const execution = await api.getChannelPipelineExecution(id);
      setCurrentExecution(execution);
      return execution;
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to fetch execution');
      return undefined;
    } finally {
      setLoading(false);
    }
  }, []);

  /**
   * Poll the executions endpoint until the run reaches a terminal status
   * (bd-enfsy: 202 + poll background-task pattern). On every poll we also
   * splice the latest snapshot into the executions list so the UI updates
   * incrementally without waiting for the final fetchExecutions() call.
   *
   * Cancellation: runPipeline passes the signal its hook aborts on unmount.
   * It is honoured before each fetch, by the fetch itself, after each fetch
   * (a late answer is discarded) and inside the inter-poll sleep.
   */
  const pollExecutionUntilTerminal = useCallback(async (
    executionId: number,
    signal?: AbortSignal,
  ): Promise<ChannelPipelineExecution | undefined> => {
    // Tunables — small and steady; backend status writes are cheap GETs.
    const POLL_INTERVAL_MS = 1000;
    const MAX_POLL_DURATION_MS = 30 * 60 * 1000; // 30 minutes safety cap
    const TERMINAL: ExecutionStatus[] = ['completed', 'completed_with_errors', 'failed', 'rolled_back', 'capped', 'abandoned', 'interrupted'];
    const startedAt = Date.now();

    while (true) {
      if (signal?.aborted) return undefined;
      let snapshot: ChannelPipelineExecution | undefined;
      try {
        snapshot = await api.getChannelPipelineExecution(executionId, signal);
      } catch {
        // Transient fetch failure — fall through to retry until cap.
        snapshot = undefined;
      }
      // An answer that arrives after the abort belongs to nobody (bead 7vyvv).
      if (signal?.aborted) return undefined;
      if (snapshot) {
        // Splice into list so the UI sees the row update without a full refetch.
        setExecutions(prev => {
          const idx = prev.findIndex(e => e.id === snapshot!.id);
          if (idx === -1) return [snapshot!, ...prev];
          const next = prev.slice();
          next[idx] = snapshot!;
          return next;
        });
        if (TERMINAL.includes(snapshot.status)) {
          return snapshot;
        }
      }
      if (Date.now() - startedAt > MAX_POLL_DURATION_MS) {
        // Safety break — return the last snapshot we have (status still
        // 'running' / 'pending'); caller can surface a stale-poll warning.
        return snapshot;
      }
      await new Promise<void>((resolve) => {
        const onAbort = () => {
          window.clearTimeout(t);
          resolve();
        };
        // Detach on the timer path too, or every poll leaves a listener behind.
        const t = window.setTimeout(() => {
          signal?.removeEventListener('abort', onAbort);
          resolve();
        }, POLL_INTERVAL_MS);
        signal?.addEventListener('abort', onAbort, { once: true });
      });
    }
  }, []);

  const runPipeline = useCallback(async (options?: {
    dryRun?: boolean;
    ruleIds?: number[];
    selected?: boolean;
    previewTrigger?: 'm3u_refresh';
  }): Promise<RunPipelineResponse | undefined> => {
    // Unmounting aborts this (see the effect below): the enqueue request and
    // the poll stop, and the run resolves undefined without touching state.
    // It stops the client watching; a run the server queued still runs.
    const controller = new AbortController();
    const { signal } = controller;
    runControllersRef.current.add(controller);
    setIsRunning(true);
    setError(null);
    let pipelineError: string | null = null;
    try {
      // bd-enfsy: backend returns 202 with execution_id and runs the pipeline
      // in a supervised background task. Poll until terminal so the caller
      // (and the existing isRunning UI flag) still sees a "done" signal.
      const enqueued = options?.selected
        ? await api.runSelectedChannelPipelineRules({
            dryRun: options.dryRun,
            ruleIds: options.ruleIds ?? [],
            signal,
          })
        : await api.runChannelPipeline({
            dryRun: options?.dryRun,
            ruleIds: options?.ruleIds,
            previewTrigger: options?.previewTrigger,
            signal,
          });
      if (signal.aborted) return undefined;
      const terminal = await pollExecutionUntilTerminal(enqueued.execution_id, signal);
      return signal.aborted ? undefined : terminal;
    } catch (err) {
      if (signal.aborted) return undefined;
      pipelineError = err instanceof Error ? err.message : 'Failed to run pipeline';
      setError(pipelineError);
      return undefined;
    } finally {
      runControllersRef.current.delete(controller);
      // An unmounted hook has no list to refresh and no state to set.
      if (!signal.aborted) {
        // Always refetch — both on success and on error — so the UI list is
        // never stale after a POST attempt (bd-enfsy fix: previously only
        // refetched inside the try block, leaving the list stale on 504/500
        // until the user manually reloaded the browser). fetchExecutions
        // internally clears the hook's error state, so re-apply our pipeline
        // error after the refresh succeeds — otherwise the user's visible
        // error message disappears the instant the refetch completes.
        try {
          await fetchExecutions();
        } catch {
          // Ignore: already in finally, don't shadow the original error.
        }
        if (pipelineError) {
          setError(pipelineError);
        }
        setIsRunning(false);
      }
    }
  }, [fetchExecutions, pollExecutionUntilTerminal]);

  const rollback = useCallback(async (id: number, confirm = false): Promise<RollbackResponse | undefined> => {
    setError(null);
    try {
      const response = await api.rollbackChannelPipelineExecution(id, confirm);
      // Refresh executions to update status
      await fetchExecutions();
      return response;
    } catch (err) {
      // A refused rollback can still have flagged the run (bead hjtln.34), so
      // refresh first; setting the error after the refresh keeps it from
      // being cleared by that refresh (bead i98yv).
      await fetchExecutions();
      setError(err instanceof Error ? err.message : 'Failed to rollback execution');
      return undefined;
    }
  }, [fetchExecutions]);

  const getLatestExecution = useCallback((): ChannelPipelineExecution | undefined => {
    if (executions.length === 0) return undefined;
    return [...executions].sort((a, b) =>
      new Date(b.started_at).getTime() - new Date(a.started_at).getTime()
    )[0];
  }, [executions]);

  const getExecutionsByStatus = useCallback((status: ExecutionStatus): ChannelPipelineExecution[] => {
    return executions.filter(e => e.status === status);
  }, [executions]);

  const clearCurrentExecution = useCallback(() => {
    setCurrentExecution(null);
  }, []);

  const canRollback = useCallback((id: number): boolean => {
    const execution = executions.find(e => e.id === id);
    if (!execution) return false;
    // Matches the rollback button gating in ChannelPipelineTab.
    return (
      execution.mode === 'execute' &&
      (execution.has_snapshot ? REVERTIBLE_EXECUTION_STATUSES : LEGACY_ROLLBACK_STATUSES)
        .includes(execution.status)
    );
  }, [executions]);

  const getTotalChannelsCreated = useCallback((): number => {
    return executions.reduce((sum, e) => sum + e.channels_created, 0);
  }, [executions]);

  const getTotalStreamsMatched = useCallback((): number => {
    return executions.reduce((sum, e) => sum + e.streams_matched, 0);
  }, [executions]);

  const clearError = useCallback(() => {
    setError(null);
  }, []);

  const startAutoRefresh = useCallback(() => {
    if (autoRefreshInterval > 0 && !refreshIntervalRef.current) {
      refreshIntervalRef.current = window.setInterval(() => {
        fetchExecutions();
      }, autoRefreshInterval);
    }
  }, [autoRefreshInterval, fetchExecutions]);

  const stopAutoRefresh = useCallback(() => {
    if (refreshIntervalRef.current) {
      window.clearInterval(refreshIntervalRef.current);
      refreshIntervalRef.current = null;
    }
  }, []);

  // Setup auto-refresh
  useEffect(() => {
    if (autoRefreshInterval > 0) {
      startAutoRefresh();
    }
    return () => {
      stopAutoRefresh();
    };
  }, [autoRefreshInterval, startAutoRefresh, stopAutoRefresh]);

  return {
    executions,
    total,
    currentExecution,
    loading,
    error,
    isRunning,
    fetchExecutions,
    getExecution,
    runPipeline,
    rollback,
    getLatestExecution,
    getExecutionsByStatus,
    clearCurrentExecution,
    canRollback,
    getTotalChannelsCreated,
    getTotalStreamsMatched,
    setError,
    clearError,
    startAutoRefresh,
    stopAutoRefresh,
  };
}

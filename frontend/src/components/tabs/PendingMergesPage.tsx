/**
 * PendingMergesPage — operator-facing queue view for stream-to-channel
 * deduplication candidates (BD-J / bd-gfxrz, ADR-008 §D1).
 *
 * Where it lives: this page is a SUB-VIEW of the Channel Manager tab, not a
 * new top-level tab. The top tab bar is already at 10 entries, and the UX-
 * ratified spec in the parent epic (bd-1v4ht) places this surface in the
 * Channel Manager subnav with a count badge that appears only when there is
 * something to act on (or when the operator is already on this page).
 *
 * Data source:
 *   GET  /api/channel-merges?status=pending&page=1&page_size=50  (BD-E list)
 *   POST /api/channel-merges/{id}/accept                         (BD-E merge)
 *   POST /api/channel-merges/{id}/dismiss                        (BD-E dismiss)
 *
 * Per-row affordances:
 *   - "Merge" — accept the candidate. Idempotent on the backend per ADR-008
 *     §D1; when it APPLIES we optimistically remove the row from the local
 *     list. When ECM could not apply it upstream the backend deliberately
 *     leaves the row in `pending` with an `unapplied_reason`, so the row stays
 *     here too, flagged in place and retryable (bead
 *     enhancedchannelmanager-i5ic0, policy decision of 2026-08-16). Removing it would
 *     put this list out of step with the queue and take the retry away.
 *   - "Create New" — dismiss the candidate (the actual channel-creation path
 *     is the operator's next trigger — drag-drop, Add Stream, or the next
 *     M3U refresh — and `dismiss` is a pure ECM-side state flip plus audit
 *     row per ADR-008 §D6). Always terminal, so always an optimistic remove.
 *
 * On error, the backend's `detail` string is surfaced verbatim in an inline
 * banner (matching the bd-7j6v1 / bd-9q9z0 pattern); the row stays in place
 * so the operator can retry or pick the other action.
 *
 * Bulk actions (GH #642 / bead enhancedchannelmanager-ixcf1) reuse those same
 * endpoints sequentially. Sequential execution prevents a bulk click from
 * amplifying concurrent Dispatcharr mutations; failures do not stop later
 * rows, and a row is removed only when its outcome actually resolved it.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import * as api from '../../services/api';
import type { PendingMergeRecord } from '../../services/api';
import { logger } from '../../utils/logger';
import { ModalOverlay } from '../ModalOverlay';
import './PendingMergesPage.css';

const PAGE_SIZE = 50;
const MAX_RENDERED_ROWS = 200;
const EXACT_MATCH_THRESHOLD = 1.0;
type BulkScope = 'all' | 'selected';
type BulkOperation = 'Merge' | 'Clear';

interface BulkIntent {
  scope: BulkScope;
  operation: BulkOperation;
  targets: PendingMergeRecord[];
}

interface BulkProgress {
  scope: BulkScope;
  operation: BulkOperation;
  completed: number;
  total: number;
  failures: number;
  /**
   * Accepts that SUCCEEDED and left Dispatcharr untouched. Counted apart from
   * `failures` because nothing failed — the request returned 200 and the queue
   * row resolved — and apart from the plain completed count because the
   * operator has work left to do (bead enhancedchannelmanager-i5ic0).
   */
  unapplied: number;
  /**
   * Accepts that obtained NO EVIDENCE about Dispatcharr — an idempotent replay
   * of a merge an earlier request already resolved. Counted apart from
   * `unapplied` because ECM is not saying the upstream write did not happen;
   * it is saying this request cannot tell. Folding the two together would put
   * a certainty on the screen that nothing established.
   */
  unknown: number;
  phase: 'running' | 'stopping' | 'stopped' | 'completed';
}

/**
 * What an accept established about Dispatcharr, when it was not a plain apply.
 *
 * `dispatcharr_updated` is THREE values and each needs its own destination
 * (bead enhancedchannelmanager-i5ic0, fix round):
 *
 * - `true`  — applied. No notice; there is nothing for the operator to do.
 * - `false` — recorded and NOT applied upstream. `kind: 'unapplied'`.
 * - `null`  — an idempotent replay, which made no Dispatcharr call and has no
 *   evidence about what the original one did. `kind: 'unknown'`. Round 1
 *   tested `!== false` and so consumed this through the success path: the row
 *   was removed with no explanation and a bulk run counted it as a clean
 *   apply, which is the only outcome that says "ECM does not know" being shown
 *   as the one thing it is not.
 *
 * Held at page level because a `kind: 'unknown'` replay DOES remove its row —
 * that row is terminal and a `status=pending` reload would not return it — so
 * the notice is the only place its explanation can live.
 *
 * `kind: 'unapplied'` also keeps its notice, but it is no longer the only
 * signal: since the policy decision of 2026-08-16 that row STAYS in the queue
 * carrying `unapplied_reason`, flagged in place and retryable (bead
 * enhancedchannelmanager-i5ic0). The notice is the summary of what a click or
 * a bulk run just did; the row badge is where the operator finds it afterwards.
 */
interface AcceptOutcomeNotice {
  rowId: number;
  streamName: string;
  reason: string;
  kind: 'unapplied' | 'unknown';
}

/** What an accept established, and the prose that goes with it. */
interface AcceptClassification {
  kind: 'applied' | 'unapplied' | 'unknown';
  reason: string | null;
}

/** Format a 0.0–1.0 confidence as an integer-percent badge string. */
function formatConfidencePercent(confidence: number): string {
  return `${Math.round(confidence * 100)}%`;
}

interface PendingMergesPageProps {
  groupId?: number;
}

export function PendingMergesPage({ groupId }: PendingMergesPageProps = {}) {
  const [rows, setRows] = useState<PendingMergeRecord[]>([]);
  const [totalRows, setTotalRows] = useState(0);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  // Per-row in-flight + error tracking — the operator may have multiple
  // rows in different action states, so we key by row id rather than a
  // single page-wide "submitting" flag.
  const [rowErrors, setRowErrors] = useState<Record<number, string>>({});
  const [rowBusy, setRowBusy] = useState<Record<number, boolean>>({});
  const [outcomeNotices, setOutcomeNotices] = useState<AcceptOutcomeNotice[]>([]);
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  const selectedIdsRef = useRef(selectedIds);
  const rowsRef = useRef(rows);
  const activeGroupIdRef = useRef(groupId);
  activeGroupIdRef.current = groupId;
  const loadRequestTokenRef = useRef(0);
  const snapshotRequestTokenRef = useRef(0);
  const previousGroupIdRef = useRef(groupId);
  const [snapshotAction, setSnapshotAction] = useState<BulkOperation | 'Select' | null>(
    null,
  );
  const [renderPage, setRenderPage] = useState(0);
  const [bulkIntent, setBulkIntent] = useState<BulkIntent | null>(null);
  const [bulkProgress, setBulkProgress] = useState<BulkProgress | null>(null);
  const bulkLockRef = useRef(false);
  const confirmingRef = useRef(false);
  const stopRequestedRef = useRef(false);
  const bulkTriggerRef = useRef<HTMLButtonElement | null>(null);
  const bulkDialogRef = useRef<HTMLDivElement | null>(null);
  const bulkCancelRef = useRef<HTMLButtonElement | null>(null);
  const restoreBulkFocusRef = useRef(false);
  /**
   * What the list looked like before an all-scope confirmation replaced it with
   * the server snapshot, so Cancel can put it back.
   *
   * `materializedRows` is the ARRAY IDENTITY handed to `setRows`, not a joined
   * list of ids, and it is compared against the RENDERED `rows` rather than
   * `rowsRef`. Both of those are the fix for bead enhancedchannelmanager-5dckk.
   * `rowsRef` is written by an effect, so it trails the commit the operator is
   * looking at by however long React takes to flush passive effects — under
   * load that can be past the click. The old id-string comparison against it
   * therefore reported "the view moved on" when nothing had moved at all, and
   * Cancel silently declined to restore: the operator kept the materialized
   * queue-wide list, and the test that pins the restore waited for a
   * restoration that was never coming until the test timeout killed it.
   *
   * Identity is an exact test and needs no effect to settle: `setRows(targets)`
   * puts that very array into state, and every other writer here builds a new
   * one (`map`, `filter`, spread, or a fresh response), so `rows === targets`
   * is true exactly while the materialized view is still what is on screen.
   */
  const preConfirmViewRef = useRef<{
    rows: PendingMergeRecord[];
    total: number;
    materializedRows: PendingMergeRecord[];
  } | null>(null);

  useEffect(() => {
    selectedIdsRef.current = selectedIds;
  }, [selectedIds]);
  useEffect(() => {
    rowsRef.current = rows;
  }, [rows]);
  useEffect(() => {
    if (previousGroupIdRef.current === groupId) return;
    previousGroupIdRef.current = groupId;
    // Invalidate snapshot work from the previous scope and clear only its
    // progress label. A snapshot started after this effect owns a newer token.
    snapshotRequestTokenRef.current += 1;
    setSnapshotAction(null);
    // A confirmation belongs to the scope that produced its targets. Cancel
    // any still-unconfirmed intent without restoring the previous scope's
    // materialized rows or focus over the new scope's load.
    setBulkIntent(null);
    preConfirmViewRef.current = null;
    restoreBulkFocusRef.current = false;
    bulkTriggerRef.current = null;
    bulkLockRef.current = false;
  }, [groupId]);

  const loadRows = useCallback(async () => {
    const requestToken = ++loadRequestTokenRef.current;
    const requestGroupId = groupId;
    setLoading(true);
    setLoadError(null);
    try {
      // A refresh while records are selected must reconcile those selections
      // against one coherent snapshot. Do not mix its rows with a separately
      // timed paginated total.
      const response =
        selectedIdsRef.current.size > 0
          ? await api.getPendingMergesSnapshot({ groupId })
          : await api.getPendingMerges({
              status: 'pending',
              groupId,
              page: 1,
              pageSize: PAGE_SIZE,
            });
      if (
        requestToken !== loadRequestTokenRef.current ||
        requestGroupId !== activeGroupIdRef.current
      ) {
        return;
      }
      const refreshedRows = response.merges;
      setRows(refreshedRows);
      setTotalRows(response.total);
      const loadedIds = new Set(refreshedRows.map((row) => row.id));
      setSelectedIds((previous) => {
        const next = new Set([...previous].filter((id) => loadedIds.has(id)));
        return next.size === previous.size ? previous : next;
      });
    } catch (err) {
      if (
        requestToken !== loadRequestTokenRef.current ||
        requestGroupId !== activeGroupIdRef.current
      ) {
        return;
      }
      const detail = err instanceof Error ? err.message : 'Failed to load pending merges';
      logger.error('PendingMergesPage: failed to load queue', err);
      setLoadError(detail);
    } finally {
      if (
        requestToken === loadRequestTokenRef.current &&
        requestGroupId === activeGroupIdRef.current
      ) {
        setLoading(false);
      }
    }
  }, [groupId]);

  useEffect(() => {
    loadRows();
  }, [loadRows]);

  /**
   * Classify what an accept established about Dispatcharr, and record it.
   *
   * A non-throwing response used to be taken as proof the merge had been
   * applied. It is not: `status: 'merged'` describes the QUEUE ROW, and the
   * backend says separately whether the upstream write happened (bead
   * enhancedchannelmanager-i5ic0). Round 1 replaced "did not throw" with
   * `!== false`, which is the same mistake with one value carved out: it left
   * `null` — the replay that obtained no evidence — on the success path.
   *
   * The three values map onto three returns, so every caller has to decide
   * what to do with each rather than inheriting a default. `undefined` is a
   * fourth thing and deliberately NOT one of them: a dismiss outcome carries
   * no such field, because dismissal makes no claim about Dispatcharr.
   */
  const noteAcceptOutcome = useCallback(
    (
      row: { id: number; stream_name: string },
      outcome: unknown,
    ): AcceptClassification => {
      const result = outcome as Partial<api.AcceptMergeOutcome> | undefined;
      if (!result) return { kind: 'applied', reason: null };
      const updated = result.dispatcharr_updated;
      if (updated !== false && updated !== null) {
        return { kind: 'applied', reason: null };
      }
      const kind = updated === false ? 'unapplied' : 'unknown';
      const reason =
        result.unapplied_reason ??
        (kind === 'unapplied'
          ? 'ECM recorded this merge but did not update Dispatcharr.'
          : 'This merge was already resolved by an earlier request, so this ' +
            'one obtained no evidence about whether Dispatcharr was updated.');
      setOutcomeNotices((previous) =>
        previous.some((entry) => entry.rowId === row.id)
          ? previous
          : [
              ...previous,
              { rowId: row.id, streamName: row.stream_name, reason, kind },
            ],
      );
      logger.warn(
        'PendingMergesPage: merge %s returned outcome "%s": %s',
        row.id,
        kind,
        reason,
      );
      return { kind, reason };
    },
    [],
  );

  /**
   * Apply one accept outcome to the list.
   *
   * `unapplied` is the one outcome that KEEPS its row. The row never left
   * `pending` server-side — that is the policy decision this implements — so
   * removing it here would put the list out of step with the queue and lose
   * the retry affordance the decision exists to provide. It is flagged in
   * place with the reason the backend just gave, which is also what a reload
   * would return on the row itself.
   */
  const applyOutcomeToRows = useCallback(
    (rowId: number, classification: AcceptClassification) => {
      if (classification.kind === 'unapplied') {
        setRows((previous) =>
          previous.map((item) =>
            item.id === rowId
              ? { ...item, unapplied_reason: classification.reason }
              : item,
          ),
        );
        return;
      }
      setRows((previous) => previous.filter((item) => item.id !== rowId));
      setTotalRows((previous) => Math.max(0, previous - 1));
      setSelectedIds((previous) => {
        if (!previous.has(rowId)) return previous;
        const next = new Set(previous);
        next.delete(rowId);
        return next;
      });
    },
    [],
  );

  const handleAction = useCallback(
    async (
      rowId: number,
      action: (id: number) => Promise<unknown>,
      operationLabel: string,
    ) => {
      setRowErrors((prev) => {
        const next = { ...prev };
        delete next[rowId];
        return next;
      });
      setRowBusy((prev) => ({ ...prev, [rowId]: true }));
      try {
        const outcome = await action(rowId);
        const acted = rowsRef.current.find((item) => item.id === rowId);
        // Optimistic update — the backend has already decided this row's fate
        // and the list endpoint defaults to status='pending', so this mirrors
        // what the next reload would return without a round-trip or a flash.
        // A dismiss carries no outcome fields, so it classifies as `applied`
        // and removes, which is correct: dismissal IS terminal.
        applyOutcomeToRows(
          rowId,
          acted ? noteAcceptOutcome(acted, outcome)
                : { kind: 'applied', reason: null },
        );
      } catch (err) {
        const detail =
          err instanceof Error ? err.message : `${operationLabel} failed`;
        logger.error('PendingMergesPage: %s failed for row %s', operationLabel, rowId, err);
        setRowErrors((prev) => ({ ...prev, [rowId]: detail }));
      } finally {
        setRowBusy((prev) => {
          const next = { ...prev };
          delete next[rowId];
          return next;
        });
      }
    },
    [applyOutcomeToRows, noteAcceptOutcome],
  );

  const handleMerge = useCallback(
    (rowId: number) => handleAction(rowId, api.acceptPendingMerge, 'Merge'),
    [handleAction],
  );

  const handleCreateNew = useCallback(
    (rowId: number) => handleAction(rowId, api.dismissPendingMerge, 'Dismiss'),
    [handleAction],
  );

  // One state list, two notices. Derived rather than stored twice so a notice
  // cannot end up in both, or in neither.
  const unappliedNotices = outcomeNotices.filter(
    (entry) => entry.kind === 'unapplied',
  );
  const unknownNotices = outcomeNotices.filter(
    (entry) => entry.kind === 'unknown',
  );
  const dismissNotices = useCallback((kind: AcceptOutcomeNotice['kind']) => {
    setOutcomeNotices((previous) =>
      previous.filter((entry) => entry.kind !== kind),
    );
  }, []);

  const bulkBusy =
    bulkProgress?.phase === 'running' || bulkProgress?.phase === 'stopping';
  const anyRowBusy = Object.keys(rowBusy).length > 0;
  const actionsDisabled = loading || bulkBusy || bulkIntent !== null || anyRowBusy;
  // Keep the complete coherent snapshot in state for targeting and progress,
  // but bound DOM work at the server safety ceiling. As successful leading
  // rows are removed, later records naturally move into this visible window;
  // failed records remain in rows and therefore become reachable for retry.
  const renderPageCount = Math.max(1, Math.ceil(rows.length / MAX_RENDERED_ROWS));
  const boundedRenderPage = Math.min(renderPage, renderPageCount - 1);
  const renderStart = boundedRenderPage * MAX_RENDERED_ROWS;
  const renderedRows = rows.slice(renderStart, renderStart + MAX_RENDERED_ROWS);

  useEffect(() => {
    if (renderPage >= renderPageCount) {
      setRenderPage(renderPageCount - 1);
    }
  }, [renderPage, renderPageCount]);

  const toggleSelected = useCallback((rowId: number) => {
    setSelectedIds((previous) => {
      const next = new Set(previous);
      if (next.has(rowId)) next.delete(rowId);
      else next.add(rowId);
      return next;
    });
  }, []);

  const handleSelectAll = useCallback(async () => {
    if (actionsDisabled) return;
    const requestToken = ++snapshotRequestTokenRef.current;
    const requestGroupId = groupId;
    setLoading(true);
    setSnapshotAction('Select');
    setLoadError(null);
    try {
      const { merges: allRows, total } = await api.getPendingMergesSnapshot({
        groupId: requestGroupId,
      });
      if (
        requestToken !== snapshotRequestTokenRef.current ||
        requestGroupId !== activeGroupIdRef.current
      ) {
        return;
      }
      setRows(allRows);
      setTotalRows(total);
      setSelectedIds(new Set(allRows.map((row) => row.id)));
    } catch (err) {
      if (
        requestToken !== snapshotRequestTokenRef.current ||
        requestGroupId !== activeGroupIdRef.current
      ) {
        return;
      }
      const detail =
        err instanceof Error ? err.message : 'Failed to load all pending merges';
      logger.error('PendingMergesPage: failed to select whole queue', err);
      setLoadError(detail);
    } finally {
      if (
        requestToken === snapshotRequestTokenRef.current &&
        requestGroupId === activeGroupIdRef.current
      ) {
        setLoading(false);
        setSnapshotAction(null);
      }
    }
  }, [actionsDisabled, groupId]);

  const requestBulkAction = useCallback(
    async (
      scope: BulkScope,
      operation: BulkOperation,
      trigger?: HTMLButtonElement,
    ) => {
      if (bulkLockRef.current || bulkBusy || anyRowBusy) return;
      bulkLockRef.current = true;
      bulkTriggerRef.current = trigger ?? null;
      setBulkProgress(null);
      const requestGroupId = groupId;
      const requestToken =
        scope === 'all' ? ++snapshotRequestTokenRef.current : null;

      try {
        let targets =
          scope === 'selected'
            ? rows.filter((row) => selectedIds.has(row.id))
            : rows;
        if (scope === 'all') {
          setLoading(true);
          setSnapshotAction(operation);
          const snapshot = await api.getPendingMergesSnapshot({
            groupId: requestGroupId,
          });
          if (
            requestToken !== snapshotRequestTokenRef.current ||
            requestGroupId !== activeGroupIdRef.current
          ) {
            bulkLockRef.current = false;
            return;
          }
          targets = snapshot.merges;
        }
        if (targets.length === 0) {
          bulkLockRef.current = false;
          return;
        }
        if (scope === 'all') {
          // The server snapshot precedes confirmation so the irreversible
          // target count and records are one coherent, reviewable set.
          //
          // `rows` is the rendered list this click was dispatched against —
          // taken from the render closure rather than `rowsRef`, which an
          // effect may not have caught up to yet (see `preConfirmViewRef`).
          preConfirmViewRef.current = {
            rows,
            total: totalRows,
            materializedRows: targets,
          };
          setRows(targets);
          setTotalRows(targets.length);
        }
        setBulkIntent({ scope, operation, targets });
      } catch (err) {
        if (
          requestToken !== null &&
          (requestToken !== snapshotRequestTokenRef.current ||
            requestGroupId !== activeGroupIdRef.current)
        ) {
          bulkLockRef.current = false;
          return;
        }
        const detail =
          err instanceof Error ? err.message : 'Failed to load all pending merges';
        logger.error('PendingMergesPage: failed to prepare bulk action', err);
        setLoadError(detail);
        bulkLockRef.current = false;
      } finally {
        if (
          (requestToken === null ||
            requestToken === snapshotRequestTokenRef.current) &&
          requestGroupId === activeGroupIdRef.current
        ) {
          setLoading(false);
          setSnapshotAction(null);
        }
      }
    },
    [anyRowBusy, bulkBusy, groupId, rows, selectedIds, totalRows],
  );

  useEffect(() => {
    if (!bulkIntent) {
      if (restoreBulkFocusRef.current) {
        restoreBulkFocusRef.current = false;
        bulkTriggerRef.current?.focus();
      }
      return;
    }
    bulkCancelRef.current?.focus();

    const handleTab = (event: KeyboardEvent) => {
      if (event.key !== 'Tab') return;
      const dialog = bulkDialogRef.current;
      if (!dialog) return;
      const focusable = Array.from(
        dialog.querySelectorAll<HTMLElement>(
          'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      );
      if (focusable.length === 0) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener('keydown', handleTab);
    return () => document.removeEventListener('keydown', handleTab);
  }, [bulkIntent]);

  const runConfirmedBulkAction = useCallback(async (intent: BulkIntent) => {
    if (confirmingRef.current) return;
    confirmingRef.current = true;
    stopRequestedRef.current = false;
    setBulkIntent(null);
    preConfirmViewRef.current = null;
    const { scope, operation, targets } = intent;
    const count = targets.length;
    let completed = 0;
    let failures = 0;
    let unappliedCount = 0;
    let unknownCount = 0;
    setBulkProgress({
      scope,
      operation,
      completed,
      total: count,
      failures,
      unapplied: unappliedCount,
      unknown: unknownCount,
      phase: 'running',
    });
      setRowErrors((previous) => {
        const next = { ...previous };
        targets.forEach((row) => delete next[row.id]);
        return next;
      });
      setRowBusy((previous) => ({
        ...previous,
        ...Object.fromEntries(targets.map((row) => [row.id, true])),
      }));

    try {
      for (let index = 0; index < targets.length; index += 1) {
        if (stopRequestedRef.current) break;
        const row = targets[index];
        try {
          const action =
            operation === 'Merge'
              ? api.acceptPendingMerge
              : api.dismissPendingMerge;
          const outcome = await action(row.id);
          // Three outcomes, three counters. A replay is not a failure and not
          // a skip — it is the request that cannot say — so it gets counted
          // where it can be reported as itself.
          const classified = noteAcceptOutcome(row, outcome);
          if (classified.kind === 'unapplied') unappliedCount += 1;
          else if (classified.kind === 'unknown') unknownCount += 1;
          // Same rule as the single-row path, and it has to be the same rule:
          // a bulk run that dropped the unapplied rows would leave the
          // operator with a count and nothing to retry.
          applyOutcomeToRows(row.id, classified);
        } catch (err) {
          failures += 1;
          const detail =
            err instanceof Error ? err.message : `${operation} failed`;
          logger.error(
            'PendingMergesPage: bulk %s failed for row %s',
            operation,
            row.id,
            err,
          );
          setRowErrors((previous) => ({ ...previous, [row.id]: detail }));
          setSelectedIds((previous) => new Set(previous).add(row.id));
          // All-queue snapshots may contain records that were never on the
          // visible first page. Pin a failed record into the rendered list so
          // its verbatim error and per-row retry controls remain reachable.
          setRows((previous) =>
            previous.some((item) => item.id === row.id)
              ? previous
              : [...previous, row],
          );
        }
        completed += 1;
        setBulkProgress({
          scope,
          operation,
          completed,
          total: count,
          failures,
          unapplied: unappliedCount,
          unknown: unknownCount,
          phase: stopRequestedRef.current ? 'stopping' : 'running',
        });
      }

      const stopped = stopRequestedRef.current && completed < count;
      if (stopped) {
        const unprocessedIds = targets
          .slice(completed)
          .map((row) => row.id);
        setSelectedIds((previous) => new Set([...previous, ...unprocessedIds]));
      }
      setRowBusy((previous) => {
        const next = { ...previous };
        targets.forEach((row) => delete next[row.id]);
        return next;
      });
      setBulkProgress({
        scope,
        operation,
        completed,
        total: count,
        failures,
        unapplied: unappliedCount,
        unknown: unknownCount,
        phase: stopped ? 'stopped' : 'completed',
      });
    } finally {
      confirmingRef.current = false;
      bulkLockRef.current = false;
    }
  }, [applyOutcomeToRows, noteAcceptOutcome]);

  const cancelBulkIntent = useCallback(() => {
    const previousView = preConfirmViewRef.current;
    // `rows` is what this render put on screen, so the comparison is a fact
    // about the view the operator just cancelled — not about how far an effect
    // has got. Restoring and closing land in the same commit, which is why the
    // test asserts them without waiting.
    if (previousView && rows === previousView.materializedRows) {
      setRows(previousView.rows);
      setTotalRows(previousView.total);
    }
    preConfirmViewRef.current = null;
    restoreBulkFocusRef.current = true;
    setBulkIntent(null);
    bulkLockRef.current = false;
  }, [rows]);

  const stopBulkAction = useCallback(() => {
    stopRequestedRef.current = true;
    setBulkProgress((previous) =>
      previous && previous.phase === 'running'
        ? { ...previous, phase: 'stopping' }
        : previous,
    );
  }, []);

  return (
    <div className="pending-merges-page">
      <div className="pending-merges-header">
        <h2>Pending Merges</h2>
        <button
          type="button"
          className="btn-secondary"
          onClick={loadRows}
          disabled={actionsDisabled}
          title="Reload pending merges"
        >
          <span className={`material-icons ${loading ? 'spinning-cw' : ''}`}>refresh</span>
          Refresh
        </button>
      </div>

      {rows.length > 0 && (
        <div className="pending-merges-bulk-toolbar" aria-label="Bulk actions">
          <span className="pending-merges-selection-count" aria-live="polite">
            {selectedIds.size > 0 ? `${selectedIds.size} selected` : 'Select pending merges'}
          </span>
          <div className="pending-merges-bulk-buttons">
            <button
              type="button"
              className="btn-secondary"
              onClick={handleSelectAll}
              disabled={
                actionsDisabled ||
                (selectedIds.size === totalRows && rows.length >= totalRows)
              }
            >
              {snapshotAction === 'Select' ? 'Loading all…' : 'Select all'}
            </button>
            <button
              type="button"
              className="btn-secondary"
              onClick={() => setSelectedIds(new Set())}
              disabled={actionsDisabled || selectedIds.size === 0}
            >
              Deselect all
            </button>
            <button
              type="button"
              className="btn-secondary"
              onClick={(event) =>
                requestBulkAction('selected', 'Clear', event.currentTarget)
              }
              disabled={actionsDisabled || selectedIds.size === 0}
            >
              Clear selected
            </button>
            <button
              type="button"
              className="btn-primary"
              onClick={(event) =>
                requestBulkAction('selected', 'Merge', event.currentTarget)
              }
              disabled={actionsDisabled || selectedIds.size === 0}
            >
              Merge selected
            </button>
            <button
              type="button"
              className="btn-secondary"
              onClick={(event) =>
                requestBulkAction('all', 'Clear', event.currentTarget)
              }
              disabled={actionsDisabled}
            >
              {snapshotAction === 'Clear' ? 'Loading all…' : 'Clear all'}
            </button>
            <button
              type="button"
              className="btn-primary"
              onClick={(event) =>
                requestBulkAction('all', 'Merge', event.currentTarget)
              }
              disabled={actionsDisabled}
            >
              {snapshotAction === 'Merge' ? 'Loading all…' : 'Merge all'}
            </button>
          </div>
        </div>
      )}

      {bulkProgress && (
        <div
          className={`pending-merges-bulk-progress pending-merges-bulk-progress-${bulkProgress.phase}`}
          role="status"
          aria-live="polite"
          aria-label="Bulk action progress"
        >
          <span className="material-icons" aria-hidden="true">
            {bulkProgress.phase === 'completed'
              ? bulkProgress.failures > 0
                ? 'warning'
                : 'check_circle'
              : bulkProgress.phase === 'stopped'
                ? 'pause_circle'
                : 'sync'}
          </span>
          <span>
            {bulkProgress.phase === 'running' &&
              `${bulkProgress.operation === 'Merge' ? 'Merged' : 'Cleared'} ${bulkProgress.completed} of ${bulkProgress.total}`}
            {bulkProgress.phase === 'stopping' &&
              `Stopping after the current item… ${bulkProgress.completed} of ${bulkProgress.total} processed.`}
            {bulkProgress.phase === 'stopped' &&
              `Stopped after ${bulkProgress.completed} of ${bulkProgress.total}${bulkProgress.failures ? ` with ${bulkProgress.failures} failures` : ''}${bulkProgress.unapplied ? ` and ${bulkProgress.unapplied} not applied to Dispatcharr` : ''}${bulkProgress.unknown ? ` and ${bulkProgress.unknown} already resolved by an earlier request` : ''}. ${bulkProgress.total - bulkProgress.completed} remaining.`}
            {bulkProgress.phase === 'completed' &&
              `Completed ${bulkProgress.completed} of ${bulkProgress.total}${bulkProgress.failures ? ` with ${bulkProgress.failures} failures` : ''}${bulkProgress.unapplied ? ` and ${bulkProgress.unapplied} not applied to Dispatcharr` : ''}${bulkProgress.unknown ? ` and ${bulkProgress.unknown} already resolved by an earlier request` : ''}.`}
          </span>
          {(bulkProgress.phase === 'running' ||
            bulkProgress.phase === 'stopping') && (
            <button
              type="button"
              className="btn-secondary"
              onClick={stopBulkAction}
              disabled={bulkProgress.phase === 'stopping'}
            >
              Stop
            </button>
          )}
        </div>
      )}

      {loadError && (
        <div className="error-banner" role="alert">
          <span className="material-icons">error</span>
          <span>{loadError}</span>
        </div>
      )}

      {/* Merges the backend recorded WITHOUT updating Dispatcharr. A warning
          rather than an error banner, and `role="status"` rather than
          `role="alert"`: nothing failed — the request succeeded and was
          recorded — so an error banner would misdescribe it. What is true is
          that the upstream write did not happen and the merge is still
          outstanding. The rows stay in the list flagged as not applied (PO
          decision 2026-08-16); this notice is the summary of what the last
          click or bulk run did, and names the streams so a bulk run of 200 is
          readable without hunting for the flagged rows (bead
          enhancedchannelmanager-i5ic0). */}
      {unappliedNotices.length > 0 && (
        <div
          className="pending-merges-unapplied"
          role="status"
          aria-live="polite"
          data-testid="pending-merges-unapplied"
        >
          <span className="material-icons" aria-hidden="true">warning</span>
          <div className="pending-merges-unapplied-body">
            <p className="pending-merges-unapplied-heading">
              {unappliedNotices.length === 1
                ? '1 merge was recorded but not applied to Dispatcharr.'
                : `${unappliedNotices.length} merges were recorded but not applied to Dispatcharr.`}{' '}
              They stay in the list below, flagged as not applied — retry them
              once the cause has cleared. They are also in the Journal under
              “Merge Not Applied”.
            </p>
            <ul className="pending-merges-unapplied-list">
              {unappliedNotices.map((entry) => (
                <li key={entry.rowId}>
                  <strong>{entry.streamName}</strong>: {entry.reason}
                </li>
              ))}
            </ul>
            <button
              type="button"
              className="btn-secondary"
              onClick={() => dismissNotices('unapplied')}
            >
              Dismiss
            </button>
          </div>
        </div>
      )}

      {/* Merges an EARLIER request already resolved, replayed by this one.
          Deliberately NOT folded into the notice above: that one states the
          upstream write did not happen, and this request established no such
          thing — it made no Dispatcharr call at all. Saying "not applied" here
          would send the operator to add a stream that may already be on the
          channel, which is the same false certainty the bead is about pointing
          the other way (bead enhancedchannelmanager-i5ic0, fix round). */}
      {unknownNotices.length > 0 && (
        <div
          className="pending-merges-unapplied pending-merges-unknown"
          role="status"
          aria-live="polite"
          data-testid="pending-merges-unknown"
        >
          <span className="material-icons" aria-hidden="true">help</span>
          <div className="pending-merges-unapplied-body">
            <p className="pending-merges-unapplied-heading">
              {unknownNotices.length === 1
                ? '1 merge was already resolved by an earlier request, so this one could not tell whether Dispatcharr was updated.'
                : `${unknownNotices.length} merges were already resolved by earlier requests, so this run could not tell whether Dispatcharr was updated.`}{' '}
              The Journal against each channel records what the original
              request did.
            </p>
            <ul className="pending-merges-unapplied-list">
              {unknownNotices.map((entry) => (
                <li key={entry.rowId}>
                  <strong>{entry.streamName}</strong>: {entry.reason}
                </li>
              ))}
            </ul>
            <button
              type="button"
              className="btn-secondary"
              onClick={() => dismissNotices('unknown')}
            >
              Dismiss
            </button>
          </div>
        </div>
      )}

      {!loading && rows.length === 0 && totalRows === 0 && !loadError && (
        <div className="empty-state">
          <span className="material-icons">inbox</span>
          <h3>No pending merges</h3>
          <p>
            Pending Merges will appear here after an M3U refresh detects potential
            duplicates.
          </p>
        </div>
      )}

      {rows.length > 0 && (
        <>
        {renderPageCount > 1 && (
          <nav
            className="pending-merges-window-nav"
            aria-label="Pending merges queue pages"
          >
            <button
              type="button"
              className="btn-secondary"
              onClick={() => setRenderPage((page) => Math.max(0, page - 1))}
              disabled={boundedRenderPage === 0}
            >
              Previous rows
            </button>
            <span role="status" aria-live="polite">
              Rows {renderStart + 1}–
              {Math.min(renderStart + MAX_RENDERED_ROWS, rows.length)} of{' '}
              {rows.length}
            </span>
            <button
              type="button"
              className="btn-secondary"
              onClick={() =>
                setRenderPage((page) => Math.min(renderPageCount - 1, page + 1))
              }
              disabled={boundedRenderPage >= renderPageCount - 1}
            >
              Next rows
            </button>
          </nav>
        )}
        <ul className="pending-merges-list" aria-label="Pending merges">
          {renderedRows.map((row) => {
            const isExact = row.confidence >= EXACT_MATCH_THRESHOLD;
            const busy = !!rowBusy[row.id];
            const rowError = rowErrors[row.id];
            return (
              <li key={row.id} className="pending-merges-row">
                <div className="pending-merges-row-main">
                  {/* The label is the row's first grid cell, stretched, so the
                      pointer target is that cell and not the 16px box (WCAG
                      2.5.8; bead enhancedchannelmanager-m26f8). It holds no
                      text — the name is already on the input, and it names the
                      stream rather than the two caption words beside it. */}
                  <label className="pending-merges-select-target">
                    <input
                      type="checkbox"
                      className="pending-merges-select"
                      checked={selectedIds.has(row.id)}
                      onChange={() => toggleSelected(row.id)}
                      disabled={actionsDisabled}
                      aria-label={`Select ${row.stream_name}`}
                    />
                  </label>
                  <div className="pending-merges-stream">
                    <label className="pending-merges-label">Incoming stream</label>
                    <span className="pending-merges-stream-name">{row.stream_name}</span>
                  </div>
                  <div className="pending-merges-candidate">
                    <label className="pending-merges-label">Candidate channel</label>
                    <span className="pending-merges-candidate-row">
                      {row.candidate_channel_name ? (
                        <span className="pending-merges-candidate-identity">
                          <span
                            className="pending-merges-candidate-name"
                            data-testid="pending-merges-candidate-name"
                          >
                            {row.candidate_channel_number != null &&
                              `#${row.candidate_channel_number} `}
                            {row.candidate_channel_name}
                          </span>
                          {row.candidate_channel_group_name && (
                            <span className="pending-merges-candidate-group">
                              {row.candidate_channel_group_name}
                            </span>
                          )}
                          <span
                            className="pending-merges-candidate-id"
                            title={`Dispatcharr channel id ${row.candidate_channel_id}`}
                          >
                            id {row.candidate_channel_id}
                          </span>
                        </span>
                      ) : (
                        <span
                          className="pending-merges-candidate-missing"
                          role="status"
                        >
                          Channel no longer exists (id {row.candidate_channel_id})
                        </span>
                      )}
                      {isExact ? (
                        <span
                          className="confidence-badge pending-merges-exact-badge"
                          aria-label="Exact match"
                        >
                          Exact match
                        </span>
                      ) : (
                        <span
                          className="confidence-badge pending-merges-confidence-badge"
                          aria-label={`Confidence: ${Math.round(row.confidence * 100)} percent`}
                        >
                          {formatConfidencePercent(row.confidence)} match
                        </span>
                      )}
                      {/* An accept the operator already made that ECM could
                          not carry out. The row is still queued on purpose —
                          this badge is what stops it reading as one nobody has
                          touched (bead enhancedchannelmanager-i5ic0). */}
                      {row.unapplied_reason && (
                        <span
                          className="confidence-badge pending-merges-unapplied-badge"
                          data-testid="pending-merges-row-unapplied"
                        >
                          Not applied
                        </span>
                      )}
                    </span>
                  </div>
                  <div className="pending-merges-actions">
                    <button
                      type="button"
                      className="btn-secondary"
                      onClick={() => handleCreateNew(row.id)}
                      disabled={busy || actionsDisabled}
                    >
                      Create New
                    </button>
                    <button
                      type="button"
                      className={
                        isExact
                          ? 'btn-primary pending-merges-merge-btn'
                          : 'btn-secondary pending-merges-merge-btn'
                      }
                      onClick={() => handleMerge(row.id)}
                      disabled={busy || actionsDisabled}
                    >
                      {busy ? 'Working...' : 'Merge'}
                    </button>
                  </div>
                </div>
                {/* The reason travels WITH the row, so it survives a reload,
                    a page change and this session. `role="status"`, not
                    `role="alert"`: the accept succeeded and was recorded; what
                    is outstanding is the upstream write. */}
                {row.unapplied_reason && (
                  <div
                    className="pending-merges-row-unapplied-reason"
                    role="status"
                  >
                    <span className="material-icons" aria-hidden="true">
                      warning
                    </span>
                    <span>
                      {row.unapplied_reason} Retry the merge once that has
                      cleared.
                    </span>
                  </div>
                )}
                {rowError && (
                  <div
                    className="error-banner pending-merges-row-error"
                    role="alert"
                  >
                    <span className="material-icons">error</span>
                    <span>{rowError}</span>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
        </>
      )}

      {bulkIntent && (
        <ModalOverlay
          onClose={cancelBulkIntent}
          role="dialog"
          aria-modal="true"
          aria-labelledby="pending-merges-bulk-confirm-title"
        >
          <div ref={bulkDialogRef} className="modal-container modal-sm pending-merge-bulk-confirm">
            <div className="modal-header">
              <h2 id="pending-merges-bulk-confirm-title">Confirm bulk action</h2>
              <button
                type="button"
                className="modal-close-btn"
                onClick={cancelBulkIntent}
                aria-label="Close"
              >
                <span className="material-icons">close</span>
              </button>
            </div>
            <div className="modal-body">
              <p>
                This will {bulkIntent.operation === 'Merge' ? 'merge' : 'clear'}{' '}
                <strong>
                  {bulkIntent.targets.length} pending{' '}
                  {bulkIntent.targets.length === 1 ? 'merge' : 'merges'}
                </strong>
                {bulkIntent.scope === 'selected' ? ' currently selected' : ''}.
              </p>
              <p>
                {bulkIntent.operation === 'Merge'
                  ? 'Each incoming stream will be attached to its candidate channel.'
                  : 'These candidates will be dismissed so the streams can create new channels on a future trigger.'}
              </p>
              <p className="pending-merges-confirm-warning">
                This action cannot be undone.
              </p>
            </div>
            <div className="modal-footer">
              <button
                ref={bulkCancelRef}
                type="button"
                className="modal-btn modal-btn-secondary"
                onClick={cancelBulkIntent}
              >
                Cancel
              </button>
              <button
                type="button"
                className="modal-btn modal-btn-danger"
                onClick={() => runConfirmedBulkAction(bulkIntent)}
              >
                Confirm {bulkIntent.operation.toLowerCase()}
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}
    </div>
  );
}

export default PendingMergesPage;

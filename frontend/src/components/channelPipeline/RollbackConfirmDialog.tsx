/**
 * Confirmation for the legacy (no-snapshot) per-run rollback.
 *
 * Bead hjtln.30: rolling back a run (since bead rmjpm, whether or not it
 * merged streams) puts the logo, TVG-ID, EPG and stream-profile values it
 * wrote back to their pre-run values, even over a change somebody made
 * after the run; since bead 96wbv its channel numbers too. Before the operator confirms, the dialog reads
 * the read-only rollback preview and lists every such later change it would
 * overwrite, every field it cannot restore, and every restored number
 * another channel already uses (a warning: Dispatcharr allows it). With
 * nothing to list, it is the plain confirmation it always was.
 *
 * The Rollback button is `aria-disabled` (still focusable, its reason
 * announced) until the preview answers, fails, or times out; a failed or
 * timed-out check says so, offers Retry, and lets the rollback go ahead.
 * An always-mounted polite status region announces the preview's one-line
 * summary, which is also the dialog's description.
 */
import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { ModalOverlay } from '../ModalOverlay';
import { useOwnedDialog } from '../../hooks/useOwnedDialog';
import * as channelPipelineApi from '../../services/channelPipelineApi';
import type { ChannelPipelineExecution, RollbackPreviewResponse } from '../../types/channelPipeline';
import {
  RollbackCollisionTable,
  RollbackOverwriteTable,
  RollbackSkippedTable,
  RollbackStreamListTable,
} from './RollbackFieldTables';
import {
  COLLISION_EXPLANATION,
  COLLISIONS_UNCHECKED,
  collisionHeading,
  previewSummary,
} from './rollbackFieldText';
import '../ModalBase.css';

/** How long the preview may take before the dialog stops waiting for it. */
export const ROLLBACK_PREVIEW_TIMEOUT_MS = 15_000;

type PreviewState =
  | { status: 'loading' }
  | { status: 'failed' }
  | { status: 'loaded'; preview: RollbackPreviewResponse };

interface RollbackConfirmDialogProps {
  execution: ChannelPipelineExecution;
  onCancel: () => void;
  onConfirm: () => void;
  /** Overridable for tests; defaults to {@link ROLLBACK_PREVIEW_TIMEOUT_MS}. */
  previewTimeoutMs?: number;
  /**
   * Retry of an incomplete surgical Event Sync revert on a snapshot run
   * (bead hjtln.19). The rollback removes only the streams the run added and
   * restores no fields, so there is nothing to preview.
   */
  surgicalRetry?: boolean;
}

const NO_PREVIEW = (executionId: number): RollbackPreviewResponse => ({
  success: true,
  execution_id: executionId,
  field_restores_checked: false,
  overwritten_field_changes: [],
  skipped_field_restores: [],
});

export function RollbackConfirmDialog({
  execution,
  onCancel,
  onConfirm,
  previewTimeoutMs = ROLLBACK_PREVIEW_TIMEOUT_MS,
  surgicalRetry = false,
}: RollbackConfirmDialogProps) {
  const { titleId, containerRef } = useOwnedDialog();
  const statusId = useId();
  const overwritesHeadingId = useId();
  const skippedHeadingId = useId();
  const collisionsHeadingId = useId();
  const streamsHeadingId = useId();
  const [state, setState] = useState<PreviewState>({ status: 'loading' });
  const [attempt, setAttempt] = useState(0);
  const confirmRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    let settled = false;
    const settle = (next: PreviewState) => {
      if (settled) return;
      settled = true;
      setState(next);
    };
    if (surgicalRetry) {
      setState({ status: 'loaded', preview: NO_PREVIEW(execution.id) });
      return undefined;
    }
    setState({ status: 'loading' });
    const timer = window.setTimeout(() => settle({ status: 'failed' }), previewTimeoutMs);
    channelPipelineApi
      .previewChannelPipelineRollback(execution.id)
      .then((preview) => settle({ status: 'loaded', preview }))
      .catch(() => settle({ status: 'failed' }));
    return () => {
      settled = true;
      window.clearTimeout(timer);
    };
  }, [execution.id, previewTimeoutMs, attempt, surgicalRetry]);

  const loading = state.status === 'loading';
  const overwrites = state.status === 'loaded' ? state.preview.overwritten_field_changes ?? [] : [];
  const skipped = state.status === 'loaded' ? state.preview.skipped_field_restores ?? [] : [];
  const fieldsChecked = state.status === 'loaded' && state.preview.field_restores_checked;
  const collisions = fieldsChecked ? state.preview.number_collisions ?? [] : [];
  // Review M1 (round 1): stream lists written back over a changed list.
  const streamLists = fieldsChecked ? state.preview.stream_list_changes ?? [] : [];
  // Bead 96wbv: the channel list could not be read, so restored numbers
  // were not checked against the other channels.
  const collisionsUnchecked = fieldsChecked && state.preview.number_collisions_checked === false;
  const hasLists = overwrites.length > 0 || skipped.length > 0 || collisions.length > 0
    || streamLists.length > 0;

  let summary = '';
  if (loading) summary = 'Checking for changes made after this run…';
  // A failed check is announced once, by the alert banner below (UX review
  // M2), so the status line stays empty then.
  else if (fieldsChecked) {
    summary = previewSummary(overwrites, skipped, collisions, streamLists);
    if (collisionsUnchecked) summary = `${summary} ${COLLISIONS_UNCHECKED}`;
  }

  const handleConfirm = useCallback(() => {
    if (!loading) onConfirm();
  }, [loading, onConfirm]);

  return (
    <ModalOverlay
      onClose={onCancel}
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      aria-describedby={summary ? statusId : undefined}
    >
      <div
        className={`modal-container ${hasLists ? 'modal-lg' : 'modal-sm'} pipeline-rollback-confirm`}
        ref={containerRef}
      >
        <div className="modal-header">
          <h2 id={titleId}>{surgicalRetry ? 'Retry Rollback' : 'Confirm Rollback'}</h2>
        </div>
        <div className="modal-body">
          {surgicalRetry ? (
            <>
              <p>
                This retries the rollback that was left incomplete. On each channel's
                current stream list it takes off only the streams this run added and puts
                back the streams this run removed, so other changes made since are kept.
              </p>
              <p className="revert-warning-detail">
                If ECM can no longer match this run's changes in its journal, the retry falls
                back to the full snapshot restore, which overwrites changes made since the run.
              </p>
            </>
          ) : (
          <>
          <p>
            This is the legacy per-run undo: it deletes the{' '}
            <strong>{execution.channels_created}</strong> channel(s) this run
            created and reverts any channels it modified, using this run's own recorded
            changes.
          </p>
          <p className="revert-warning-detail">
            This run has <strong>no pre-run snapshot</strong>, so this legacy rollback is
            the only restore available for it.
          </p>
          </>
          )}
          {execution.has_non_reversible_profile_changes && (
            <p className="revert-warning-detail" data-testid="rollback-profile-disclosure">
              <span className="material-icons revert-warning-icon" aria-hidden="true">warning</span>{' '}
              This run changed <strong>channel-profile membership</strong>, which has no
              reversible previous state. Rollback will <strong>not</strong> restore it —
              only the stream and field changes this run made are reverted. Profile
              membership must be corrected manually.
            </p>
          )}
          {/* Always mounted, so screen readers announce each change of state. */}
          <p className="revert-warning-detail rollback-preview-status" id={statusId} role="status" aria-live="polite">
            {summary}
          </p>
          {state.status === 'failed' && (
            <div className="revert-warning-banner" role="alert">
              <span className="material-icons revert-warning-icon" aria-hidden="true">warning</span>
              <div className="rollback-field-section">
                <p>
                  <strong>Could not check.</strong> If you continue, later edits to logo, TVG-ID,
                  EPG or stream profile may be replaced, and so may later channel numbers and
                  stream lists. A restored channel number may already be used by another channel.
                </p>
                <button
                  type="button"
                  className="btn-secondary btn-small rollback-preview-retry"
                  onClick={() => {
                    // The banner, and this button, unmount as the check
                    // restarts; keep focus in the dialog, on Rollback, whose
                    // description is the "Checking…" line (UX review M3).
                    confirmRef.current?.focus();
                    setAttempt((n) => n + 1);
                  }}
                >
                  Retry check
                </button>
              </div>
            </div>
          )}
          {skipped.length > 0 && (
            <div className="revert-warning-banner rollback-field-danger">
              <span className="material-icons revert-warning-icon" aria-hidden="true">error</span>
              <div className="rollback-field-section">
                <h3 id={skippedHeadingId} className="rollback-field-warning-heading">
                  Cannot be restored ({skipped.length})
                </h3>
                <p>Rollback will leave these fields as they are now.</p>
                <RollbackSkippedTable items={skipped} labelledBy={skippedHeadingId} />
              </div>
            </div>
          )}
          {overwrites.length > 0 && (
            <div className="revert-warning-banner">
              <span className="material-icons revert-warning-icon" aria-hidden="true">warning</span>
              <div className="rollback-field-section">
                <h3 id={overwritesHeadingId} className="rollback-field-warning-heading">
                  Changed after this run ({overwrites.length})
                </h3>
                <p>
                  Rollback puts these fields back to their values before the run,{' '}
                  <strong>replacing the later change</strong>.
                </p>
                <RollbackOverwriteTable items={overwrites} labelledBy={overwritesHeadingId} mode="preview" />
              </div>
            </div>
          )}
          {streamLists.length > 0 && (
            <div className="revert-warning-banner">
              <span className="material-icons revert-warning-icon" aria-hidden="true">warning</span>
              <div className="rollback-field-section">
                <h3 id={streamsHeadingId} className="rollback-field-warning-heading">
                  Stream lists replaced ({streamLists.length})
                </h3>
                <p>
                  Rollback writes back the stream list recorded before the run,{' '}
                  <strong>undoing streams added or removed since</strong>.
                </p>
                <RollbackStreamListTable items={streamLists} labelledBy={streamsHeadingId} mode="preview" />
              </div>
            </div>
          )}
          {collisions.length > 0 && (
            <div className="revert-warning-banner">
              <span className="material-icons revert-warning-icon" aria-hidden="true">warning</span>
              <div className="rollback-field-section">
                <h3 id={collisionsHeadingId} className="rollback-field-warning-heading">
                  {collisionHeading(collisions)}
                </h3>
                <p>{COLLISION_EXPLANATION}</p>
                <RollbackCollisionTable items={collisions} labelledBy={collisionsHeadingId} />
              </div>
            </div>
          )}
          {collisionsUnchecked && (
            // Review round 1 (UX5): a visible cue. The status line above
            // already announces it, so this copy is hidden from screen readers.
            <p className="revert-warning-detail" data-testid="rollback-collisions-unchecked" aria-hidden="true">
              <span className="material-icons revert-warning-icon" aria-hidden="true">warning</span>{' '}
              {COLLISIONS_UNCHECKED}
            </p>
          )}

        </div>
        <div className="modal-footer">
          <button className="btn-secondary" onClick={onCancel}>
            Cancel
          </button>
          <button
            ref={confirmRef}
            className="btn-danger"
            onClick={handleConfirm}
            aria-disabled={loading}
            aria-describedby={loading ? statusId : undefined}
          >
            {surgicalRetry ? 'Retry rollback' : 'Rollback'}
          </button>
        </div>
      </div>
    </ModalOverlay>
  );
}

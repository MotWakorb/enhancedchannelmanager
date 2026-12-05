/**
 * Confirmation for the legacy (no-snapshot) per-run rollback.
 *
 * Bead hjtln.30: rolling back a run that merged streams puts the logo,
 * tvg_id, EPG and stream-profile values it wrote back to their pre-run
 * values, even over a change somebody made after the run. Before the
 * operator confirms, the dialog reads the read-only rollback preview and
 * lists every such later change it would overwrite, and every field it
 * cannot restore. With nothing to list, it is the plain confirmation it
 * always was. The Rollback button stays disabled until the preview has
 * answered (or failed), so the warning is seen before the confirm.
 */
import { useEffect, useId, useState } from 'react';
import { ModalOverlay } from '../ModalOverlay';
import { useOwnedDialog } from '../../hooks/useOwnedDialog';
import * as channelPipelineApi from '../../services/channelPipelineApi';
import type { ChannelPipelineExecution, RollbackPreviewResponse } from '../../types/channelPipeline';
import { describePreviewOverwrite, describeSkippedFieldRestore } from './rollbackFieldText';
import '../ModalBase.css';

type PreviewState =
  | { status: 'loading' }
  | { status: 'failed' }
  | { status: 'loaded'; preview: RollbackPreviewResponse };

interface RollbackConfirmDialogProps {
  execution: ChannelPipelineExecution;
  onCancel: () => void;
  onConfirm: () => void;
}

export function RollbackConfirmDialog({ execution, onCancel, onConfirm }: RollbackConfirmDialogProps) {
  const { titleId, containerRef } = useOwnedDialog();
  const warningId = useId();
  const overwritesHeadingId = useId();
  const skippedHeadingId = useId();
  const [state, setState] = useState<PreviewState>({ status: 'loading' });

  useEffect(() => {
    let cancelled = false;
    channelPipelineApi
      .previewChannelPipelineRollback(execution.id)
      .then((preview) => {
        if (!cancelled) setState({ status: 'loaded', preview });
      })
      .catch(() => {
        if (!cancelled) setState({ status: 'failed' });
      });
    return () => {
      cancelled = true;
    };
  }, [execution.id]);

  const overwrites = state.status === 'loaded' ? state.preview.overwritten_field_changes ?? [] : [];
  const skipped = state.status === 'loaded' ? state.preview.skipped_field_restores ?? [] : [];
  const hasWarning = overwrites.length > 0 || skipped.length > 0;

  return (
    <ModalOverlay
      onClose={onCancel}
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      aria-describedby={hasWarning ? warningId : undefined}
    >
      <div className="modal-container modal-sm pipeline-rollback-confirm" ref={containerRef}>
        <div className="modal-header">
          <h2 id={titleId}>Confirm Rollback</h2>
        </div>
        <div className="modal-body">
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
          {execution.has_non_reversible_profile_changes && (
            <p className="revert-warning-detail" data-testid="rollback-profile-disclosure">
              <span className="material-icons revert-warning-icon" aria-hidden="true">warning</span>{' '}
              This run changed <strong>channel-profile membership</strong>, which has no
              reversible previous state. Rollback will <strong>not</strong> restore it —
              only the stream and field changes this run made are reverted. Profile
              membership must be corrected manually.
            </p>
          )}
          {state.status === 'loading' && (
            <p className="revert-warning-detail" role="status">
              Checking for changes made after this run…
            </p>
          )}
          {state.status === 'failed' && (
            <p className="revert-warning-detail" role="status">
              Could not check for changes made after this run. The rollback result will
              list any later change it overwrote.
            </p>
          )}
          {hasWarning && (
            <div className="rollback-field-warning" id={warningId} data-testid="rollback-field-warning">
              {overwrites.length > 0 && (
                <div className="revert-warning-banner">
                  <span className="material-icons revert-warning-icon" aria-hidden="true">warning</span>
                  <div>
                    <h3 id={overwritesHeadingId} className="rollback-field-warning-heading">
                      Changed after this run
                    </h3>
                    <p>
                      Rollback puts these fields back to their values before the run,{' '}
                      <strong>replacing the later change</strong>:
                    </p>
                    <ul aria-labelledby={overwritesHeadingId} className="rollback-field-list">
                      {overwrites.map((item) => (
                        <li key={`${item.channelId}-${item.field}`}>{describePreviewOverwrite(item)}</li>
                      ))}
                    </ul>
                  </div>
                </div>
              )}
              {skipped.length > 0 && (
                <div className="revert-warning-banner">
                  <span className="material-icons revert-warning-icon" aria-hidden="true">info</span>
                  <div>
                    <h3 id={skippedHeadingId} className="rollback-field-warning-heading">
                      Cannot be restored
                    </h3>
                    <ul aria-labelledby={skippedHeadingId} className="rollback-field-list">
                      {skipped.map((item) => (
                        <li key={`${item.channelId}-${item.field}`}>{describeSkippedFieldRestore(item)}</li>
                      ))}
                    </ul>
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
        <div className="modal-footer">
          <button className="btn-secondary" onClick={onCancel}>
            Cancel
          </button>
          <button
            className="btn-danger"
            onClick={onConfirm}
            disabled={state.status === 'loading'}
            aria-label="Confirm"
          >
            Rollback
          </button>
        </div>
      </div>
    </ModalOverlay>
  );
}

/**
 * What a finished rollback did to channel fields (bead hjtln.30, UX review).
 *
 * Opened after a rollback whose result lists a field it restored over a
 * later change or a field it could not restore. It stays until the operator
 * closes it, so neither list depends on a toast; fields not restored come
 * first. The toast that accompanies it is a one-line summary.
 */
import { useId } from 'react';
import { ModalOverlay } from '../ModalOverlay';
import { useOwnedDialog } from '../../hooks/useOwnedDialog';
import type { OverwrittenFieldChange, SkippedFieldRestore } from '../../types/channelPipeline';
import { RollbackOverwriteTable, RollbackSkippedTable } from './RollbackFieldTables';
import '../ModalBase.css';

interface RollbackFieldsResultDialogProps {
  overwritten: OverwrittenFieldChange[];
  skipped: SkippedFieldRestore[];
  /** False when the rollback was left incomplete and must be retried. */
  rolledBack: boolean;
  onClose: () => void;
}

export function RollbackFieldsResultDialog({
  overwritten,
  skipped,
  rolledBack,
  onClose,
}: RollbackFieldsResultDialogProps) {
  const { titleId, containerRef } = useOwnedDialog();
  const skippedHeadingId = useId();
  const overwritesHeadingId = useId();
  return (
    <ModalOverlay onClose={onClose} role="dialog" aria-modal="true" aria-labelledby={titleId}>
      <div className="modal-container modal-lg pipeline-rollback-confirm" ref={containerRef}>
        <div className="modal-header">
          <h2 id={titleId}>Rollback Results</h2>
        </div>
        <div className="modal-body">
          <p>
            {rolledBack
              ? 'The run was rolled back. These channel fields need your attention.'
              : 'The rollback is incomplete: run Rollback again to retry. These channel fields need your attention.'}
          </p>
          {skipped.length > 0 && (
            <div className="revert-warning-banner rollback-field-danger">
              <span className="material-icons revert-warning-icon" aria-hidden="true">error</span>
              <div className="rollback-field-section">
                <h3 id={skippedHeadingId} className="rollback-field-warning-heading">
                  Not restored ({skipped.length})
                </h3>
                <p>These fields still have the value they had before the rollback.</p>
                <RollbackSkippedTable items={skipped} labelledBy={skippedHeadingId} />
              </div>
            </div>
          )}
          {overwritten.length > 0 && (
            <div className="revert-warning-banner">
              <span className="material-icons revert-warning-icon" aria-hidden="true">warning</span>
              <div className="rollback-field-section">
                <h3 id={overwritesHeadingId} className="rollback-field-warning-heading">
                  Restored over a later change ({overwritten.length})
                </h3>
                <p>These fields had been changed after the run; the later value was replaced.</p>
                <RollbackOverwriteTable items={overwritten} labelledBy={overwritesHeadingId} mode="result" />
              </div>
            </div>
          )}
        </div>
        <div className="modal-footer">
          <button className="btn-primary" onClick={onClose}>
            Close
          </button>
        </div>
      </div>
    </ModalOverlay>
  );
}

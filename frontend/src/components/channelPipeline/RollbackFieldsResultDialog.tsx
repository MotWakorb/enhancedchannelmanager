/**
 * What a finished rollback did to channel fields (bead hjtln.30, UX review).
 *
 * Opened after a rollback whose result lists a field it restored over a
 * later change or a field it could not restore. It stays until the operator
 * closes it, so neither list depends on a toast; fields not restored come
 * first. The toast that accompanies it is a one-line summary. Since bead
 * 96wbv it also lists restored channel numbers another channel uses.
 */
import { useId } from 'react';
import { ModalOverlay } from '../ModalOverlay';
import { useOwnedDialog } from '../../hooks/useOwnedDialog';
import type {
  NumberCollision,
  OverwrittenFieldChange,
  SkippedFieldRestore,
} from '../../types/channelPipeline';
import {
  RollbackCollisionTable,
  RollbackOverwriteTable,
  RollbackSkippedTable,
} from './RollbackFieldTables';
import { COLLISION_EXPLANATION, COLLISIONS_UNCHECKED } from './rollbackFieldText';
import '../ModalBase.css';

interface RollbackFieldsResultDialogProps {
  overwritten: OverwrittenFieldChange[];
  skipped: SkippedFieldRestore[];
  /** Restored numbers another channel uses (bead 96wbv). */
  collisions?: NumberCollision[];
  /** True when the channel list could not be read to check for collisions. */
  collisionsUnchecked?: boolean;
  /** False when the rollback was left incomplete and must be retried. */
  rolledBack: boolean;
  onClose: () => void;
}

export function RollbackFieldsResultDialog({
  overwritten,
  skipped,
  collisions = [],
  collisionsUnchecked = false,
  rolledBack,
  onClose,
}: RollbackFieldsResultDialogProps) {
  const { titleId, containerRef } = useOwnedDialog();
  const skippedHeadingId = useId();
  const overwritesHeadingId = useId();
  const collisionsHeadingId = useId();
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
          {collisions.length > 0 && (
            <div className="revert-warning-banner">
              <span className="material-icons revert-warning-icon" aria-hidden="true">warning</span>
              <div className="rollback-field-section">
                <h3 id={collisionsHeadingId} className="rollback-field-warning-heading">
                  Number already in use ({new Set(collisions.map((item) => item.channelId)).size})
                </h3>
                <p>{COLLISION_EXPLANATION}</p>
                <RollbackCollisionTable items={collisions} labelledBy={collisionsHeadingId} />
              </div>
            </div>
          )}
          {collisionsUnchecked && <p className="revert-warning-detail">{COLLISIONS_UNCHECKED}</p>}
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

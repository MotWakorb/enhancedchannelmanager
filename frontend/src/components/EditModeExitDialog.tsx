import { useState, useEffect } from 'react';
import type { EditModeExitDialogProps } from '../types';
import './EditMode.css';

export function EditModeExitDialog({
  isOpen,
  summary,
  onApply,
  onDiscard,
  onKeepEditing,
  isCommitting = false,
  commitProgress = null,
  commitFailure = null,
  onAcknowledgeFailure,
  onApplyWithoutDispatcharrBackup,
}: EditModeExitDialogProps) {
  const [showDetails, setShowDetails] = useState(false);

  useEffect(() => {
    if (!isOpen || isCommitting || commitFailure) return;
    const handler = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        onKeepEditing();
      }
    };
    document.addEventListener('keydown', handler);
    return () => document.removeEventListener('keydown', handler);
  }, [isOpen, isCommitting, commitFailure, onKeepEditing]);

  if (!isOpen) return null;

  // A commit that did not fully apply takes over the dialog: the operator has
  // to read and acknowledge it before Edit Mode closes. Escape does not
  // dismiss it (bead enhancedchannelmanager-udq1j).
  // Bead ppx8o: nothing was applied because the Dispatcharr backup taken
  // before a bulk edit of 50 or more channels failed. Say why and offer the
  // one explicit way on.
  const backupFailure = commitFailure?.dispatcharrBackupFailure;
  if (commitFailure && backupFailure) {
    return (
      <div className="edit-mode-dialog-overlay">
        <div className="edit-mode-dialog" onClick={(e) => e.stopPropagation()}>
          <div className="edit-mode-dialog-header">
            <h2>Changes Were Not Applied</h2>
          </div>
          <div className="edit-mode-dialog-content">
            <p className="edit-mode-dialog-commit-failure-intro" role="alert">
              <span className="material-icons" aria-hidden="true">error_outline</span>
              {backupFailure.message}
            </p>
            <p className="edit-mode-dialog-question">
              Nothing was changed and your changes are still staged. You can fix the cause and
              Apply again, or Apply now with no Dispatcharr backup to fall back on. Applying without
              a backup is recorded in the journal.
            </p>
          </div>
          <div className="edit-mode-dialog-actions">
            {onApplyWithoutDispatcharrBackup && (
              <button
                className="edit-mode-dialog-btn secondary"
                onClick={onApplyWithoutDispatcharrBackup}
              >
                Apply without a Dispatcharr backup
              </button>
            )}
            <button
              className="edit-mode-dialog-btn primary"
              onClick={onAcknowledgeFailure}
              autoFocus
            >
              Keep editing
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (commitFailure) {
    return (
      <div className="edit-mode-dialog-overlay">
        <div className="edit-mode-dialog" onClick={(e) => e.stopPropagation()}>
          <div className="edit-mode-dialog-header">
            <h2>
              {commitFailure.applied > 0 ? 'Some Changes Were Not Applied' : 'Changes Were Not Applied'}
            </h2>
          </div>

          <div className="edit-mode-dialog-content">
            <p className="edit-mode-dialog-commit-failure-intro" role="alert">
              <span className="material-icons" aria-hidden="true">error_outline</span>
              {commitFailure.applied} operation{commitFailure.applied !== 1 ? 's' : ''} applied,{' '}
              <strong>
                {commitFailure.failed} failed
              </strong>
              .
            </p>
            {commitFailure.messages.length > 0 && (
              <ul className="edit-mode-dialog-commit-failure-list">
                {commitFailure.messages.map((message) => (
                  <li key={message}>{message}</li>
                ))}
              </ul>
            )}
            <p className="edit-mode-dialog-question">
              {/* Bead hjtln.3: a partial Apply that keeps Edit Mode open says
                  what is still staged and that a retry sends only that. */}
              {/* Review S4: after a thrown error the last request's outcome is
                  unknown, so do not promise a retry sends only the remainder. */}
              {commitFailure.keepEditing && commitFailure.outcomeUnknown
                ? 'Apply stopped before ECM heard back about its last request, so the outcome of that request is unknown: some of the changes still staged may already have landed. Edit Mode stays open with them staged. Check the channel list and Dispatcharr before you Apply again.'
                : commitFailure.keepEditing
                ? commitFailure.applied > 0
                  ? `The changes that did not apply are still staged, and Edit Mode stays open. Apply again sends only those; the ${commitFailure.applied} that applied are not sent again. Check the channel list before you do.`
                  : 'The changes that did not apply are still staged, and Edit Mode stays open. Check the channel list before trying Apply again.'
                : 'Check the channel list before making further changes — the failed operations were not retried.'}
            </p>
          </div>

          <div className="edit-mode-dialog-actions">
            <button
              className="edit-mode-dialog-btn primary"
              onClick={onAcknowledgeFailure}
              autoFocus
            >
              Close
            </button>
          </div>
        </div>
      </div>
    );
  }

  const hasChanges = summary.totalChanges > 0;

  // Calculate progress percentage
  const progressPercent = commitProgress
    ? Math.round((commitProgress.current / commitProgress.total) * 100)
    : 0;

  return (
    <div className="edit-mode-dialog-overlay">
      <div className="edit-mode-dialog" onClick={(e) => e.stopPropagation()}>
        <div className="edit-mode-dialog-header">
          <h2>{isCommitting ? 'Applying Changes' : 'Exit Edit Mode'}</h2>
        </div>

        <div className="edit-mode-dialog-content">
          {isCommitting && commitProgress ? (
            <div className="commit-progress-section">
              <div className="commit-progress-bar-container">
                <div
                  className="commit-progress-bar"
                  style={{ width: `${progressPercent}%` }}
                />
              </div>
              <div className="commit-progress-info">
                <span className="commit-progress-count">
                  {commitProgress.current} / {commitProgress.total}
                </span>
                <span className="commit-progress-percent">{progressPercent}%</span>
              </div>
              <div className="commit-progress-operation">
                {commitProgress.currentOperation}
              </div>
            </div>
          ) : hasChanges ? (
            <>
              <p className="edit-mode-dialog-summary-intro">
                You have {summary.totalChanges} pending change{summary.totalChanges !== 1 ? 's' : ''}:
              </p>
              <ul className="edit-mode-dialog-summary">
                {summary.channelNumberChanges > 0 && (
                  <li>
                    {summary.channelNumberChanges} channel number change{summary.channelNumberChanges !== 1 ? 's' : ''}
                  </li>
                )}
                {summary.channelNameChanges > 0 && (
                  <li>
                    {summary.channelNameChanges} channel name change{summary.channelNameChanges !== 1 ? 's' : ''}
                  </li>
                )}
                {summary.streamsAdded > 0 && (
                  <li>
                    {summary.streamsAdded} stream{summary.streamsAdded !== 1 ? 's' : ''} added
                  </li>
                )}
                {summary.streamsRemoved > 0 && (
                  <li>
                    {summary.streamsRemoved} stream{summary.streamsRemoved !== 1 ? 's' : ''} removed
                  </li>
                )}
                {summary.streamsReordered > 0 && (
                  <li>
                    {summary.streamsReordered} stream reorder{summary.streamsReordered !== 1 ? 's' : ''}
                  </li>
                )}
                {summary.epgChanges > 0 && (
                  <li>
                    {summary.epgChanges} EPG assignment{summary.epgChanges !== 1 ? 's' : ''}
                  </li>
                )}
                {summary.gracenoteIdChanges > 0 && (
                  <li>
                    {summary.gracenoteIdChanges} Gracenote ID{summary.gracenoteIdChanges !== 1 ? 's' : ''} assigned
                  </li>
                )}
                {summary.logoChanges > 0 && (
                  <li>
                    {summary.logoChanges} logo change{summary.logoChanges !== 1 ? 's' : ''}
                  </li>
                )}
                {summary.streamProfileChanges > 0 && (
                  <li>
                    {summary.streamProfileChanges} stream profile change{summary.streamProfileChanges !== 1 ? 's' : ''}
                  </li>
                )}
                {summary.groupMoves > 0 && (
                  <li>
                    {summary.groupMoves} channel{summary.groupMoves !== 1 ? 's' : ''} moved to another group
                  </li>
                )}
                {summary.otherChannelChanges > 0 && (
                  <li>
                    {summary.otherChannelChanges} other channel change{summary.otherChannelChanges !== 1 ? 's' : ''}
                  </li>
                )}
                {summary.newChannels > 0 && (
                  <li>
                    {summary.newChannels} new channel{summary.newChannels !== 1 ? 's' : ''} created
                  </li>
                )}
                {summary.newGroups > 0 && (
                  <li>
                    {summary.newGroups} new group{summary.newGroups !== 1 ? 's' : ''} created
                  </li>
                )}
                {summary.deletedChannels > 0 && (
                  <li>
                    {summary.deletedChannels} channel{summary.deletedChannels !== 1 ? 's' : ''} deleted
                  </li>
                )}
                {summary.deletedGroups > 0 && (
                  <li>
                    {summary.deletedGroups} group{summary.deletedGroups !== 1 ? 's' : ''} deleted
                  </li>
                )}
                {summary.renamedGroups > 0 && (
                  <li>
                    {summary.renamedGroups} group{summary.renamedGroups !== 1 ? 's' : ''} renamed
                  </li>
                )}
                {/* The actions that used to bypass this dialog entirely, because
                    they had already been applied by the time it opened
                    (bead enhancedchannelmanager-kz089). `totalChanges` sums
                    every bucket, so a line missing here is a headline that
                    disagrees with its own list. */}
                {summary.profileVisibilityChanges > 0 && (
                  <li>
                    {summary.profileVisibilityChanges} profile visibility change
                    {summary.profileVisibilityChanges !== 1 ? 's' : ''}
                  </li>
                )}
                {summary.restoredGroups > 0 && (
                  <li>
                    {summary.restoredGroups} hidden group{summary.restoredGroups !== 1 ? 's' : ''} restored
                  </li>
                )}
                {summary.clearedStreamStats > 0 && (
                  <li>
                    Probe stats cleared for {summary.clearedStreamStats} stream
                    {summary.clearedStreamStats !== 1 ? 's' : ''}
                  </li>
                )}
              </ul>

              {/* Renames nobody typed (bead enhancedchannelmanager-ic884.5).
                  These are already counted above under channel name changes;
                  this block does not add to `totalChanges`, it explains part
                  of it. A count alone is not actionable — an operator asked to
                  approve a name change they did not make needs the before and
                  the after, so both are shown rather than summarised. */}
              {summary.automaticRenames.length > 0 && (
                <div className="edit-mode-dialog-auto-renames" data-testid="automatic-rename-preview">
                  <p className="edit-mode-dialog-auto-renames-intro">
                    {summary.automaticRenames.length} channel name
                    {summary.automaticRenames.length !== 1 ? 's' : ''} will also be rewritten because
                    the number changed:
                  </p>
                  <ul className="edit-mode-dialog-auto-renames-list">
                    {summary.automaticRenames.map((rename) => (
                      <li key={rename.channelId}>
                        <span className="auto-rename-from">{rename.from}</span>
                        <span className="material-icons auto-rename-arrow">arrow_forward</span>
                        <span className="auto-rename-to">{rename.to}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Toggle for detailed change list */}
              <button
                className="edit-mode-dialog-toggle"
                onClick={() => setShowDetails(!showDetails)}
                type="button"
              >
                <span className="material-icons toggle-icon">
                  {showDetails ? 'expand_less' : 'expand_more'}
                </span>
                {showDetails ? 'Hide details' : 'Show details'}
              </button>

              {/* Detailed change list */}
              {showDetails && summary.operationDetails && (
                <div className="edit-mode-dialog-details">
                  {summary.operationDetails.map((op, index) => (
                    <div key={op.id} className="operation-detail">
                      <span className="operation-number">{index + 1}.</span>
                      <span className="operation-description">{op.description}</span>
                    </div>
                  ))}
                </div>
              )}

              <p className="edit-mode-dialog-question">
                Would you like to apply these changes?
              </p>
            </>
          ) : (
            <p className="edit-mode-dialog-no-changes">
              No changes were made during this edit session.
            </p>
          )}
        </div>

        {!isCommitting && (
          <div className="edit-mode-dialog-actions">
            <button
              className="edit-mode-dialog-btn secondary"
              onClick={onKeepEditing}
            >
              Keep Editing
            </button>
            <button
              className="edit-mode-dialog-btn danger"
              onClick={onDiscard}
            >
              Discard
            </button>
            {hasChanges && (
              <button
                className="edit-mode-dialog-btn primary"
                onClick={onApply}
              >
                Apply All
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

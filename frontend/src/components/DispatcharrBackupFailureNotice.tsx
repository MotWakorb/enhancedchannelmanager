import type { DispatcharrBackupFailure } from '../services/api';

/**
 * Bead ppx8o. A risky operation (a DBAS restore apply, a bulk channel edit of
 * 50 or more channels) was NOT started because ECM could not take the
 * Dispatcharr backup it takes first. Says why, and offers the one explicit
 * way on: go ahead without a backup. That choice is journaled server-side.
 */
export function DispatcharrBackupFailureNotice({
  failure,
  proceedLabel,
  busy,
  onProceed,
}: {
  failure: DispatcharrBackupFailure;
  proceedLabel: string;
  busy?: boolean;
  onProceed: () => void;
}) {
  return (
    <div className="modal-error-banner dispatcharr-backup-failure" role="alert">
      <span className="material-icons" aria-hidden="true">error</span>
      <div>
        <p className="modal-description">{failure.message}</p>
        <p className="modal-description">
          Nothing was changed. You can fix the cause and try again, or go ahead with no
          Dispatcharr backup to fall back on. Going ahead without one is recorded in the
          journal.
        </p>
        <button type="button" className="btn-secondary" disabled={busy} onClick={onProceed}>
          {proceedLabel}
        </button>
      </div>
    </div>
  );
}

/**
 * Bead ppx8o. A risky operation (a DBAS restore apply, a bulk channel edit of
 * 50 or more channels) answers 409 with this detail when the Dispatcharr
 * backup ECM takes first could not be taken. Nothing was changed.
 *
 * Kept out of services/api.ts so components whose tests mock the api module
 * still recognise the refusal.
 */
import { HttpError } from '../services/httpClient';

/** The 409 `detail.code` an operation answers when its Dispatcharr backup failed. */
export const DISPATCHARR_BACKUP_FAILED_CODE = 'dispatcharr_backup_failed';

/** The refusal a risky operation answers when its Dispatcharr backup could not be taken. */
export interface DispatcharrBackupFailure {
  code: typeof DISPATCHARR_BACKUP_FAILED_CODE;
  /** The whole operator-facing sentence: what was not started, why, what to do. */
  message: string;
  /** Why the backup could not be taken. */
  reason: string;
  /** The request field that proceeds without a backup. */
  override: string;
}

/** The backup refusal carried by `err`, or null when `err` is anything else. */
export function dispatcharrBackupFailure(err: unknown): DispatcharrBackupFailure | null {
  if (!(err instanceof HttpError) || err.status !== 409) return null;
  const detail = err.detail as Partial<DispatcharrBackupFailure> | null | undefined;
  if (!detail || typeof detail !== 'object' || detail.code !== DISPATCHARR_BACKUP_FAILED_CODE) return null;
  return {
    code: DISPATCHARR_BACKUP_FAILED_CODE,
    message: typeof detail.message === 'string' ? detail.message : err.message,
    reason: typeof detail.reason === 'string' ? detail.reason : '',
    override: typeof detail.override === 'string' ? detail.override : '',
  };
}

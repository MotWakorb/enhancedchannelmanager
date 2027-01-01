/**
 * Bead ppx8o: the refusal a risky operation answers when the Dispatcharr
 * backup ECM takes first failed, told apart from every other error.
 */
import { describe, expect, it } from 'vitest';
import { HttpError } from '../services/httpClient';
import { dispatcharrBackupFailure } from './dispatcharrBackupFailure';

const DETAIL = {
  code: 'dispatcharr_backup_failed',
  message: 'The bulk channel edit (60 channels) was not started: ECM could not take a Dispatcharr backup first.',
  reason: 'Dispatcharr reported that the backup failed.',
  override: 'proceedWithoutDispatcharrBackup',
};

describe('dispatcharrBackupFailure', () => {
  it('reads the 409 detail', () => {
    expect(dispatcharrBackupFailure(new HttpError(DETAIL.message, 409, DETAIL))).toEqual(DETAIL);
  });

  it('ignores any other 409', () => {
    expect(dispatcharrBackupFailure(new HttpError('busy', 409, 'A restore is already running.'))).toBeNull();
    expect(dispatcharrBackupFailure(new HttpError('x', 409, { code: 'something_else' }))).toBeNull();
  });

  it('ignores other statuses and plain errors', () => {
    expect(dispatcharrBackupFailure(new HttpError('x', 502, DETAIL))).toBeNull();
    expect(dispatcharrBackupFailure(new Error('x'))).toBeNull();
    expect(dispatcharrBackupFailure(undefined)).toBeNull();
  });
});

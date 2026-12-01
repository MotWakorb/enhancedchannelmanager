import { describe, expect, it } from 'vitest';
import { HttpError } from '../services/httpClient';
import { configWriteErrorMessage } from './adminAccessError';

describe('configWriteErrorMessage', () => {
  it('names the missing role on a 403', () => {
    const err = new HttpError('Admin access required', 403, 'Admin access required');
    expect(configWriteErrorMessage(err, 'Failed to create tag group')).toBe(
      'Failed to create tag group: administrator access is required',
    );
  });

  it('keeps the fallback for any other HTTP failure', () => {
    const err = new HttpError('Internal server error', 500, 'Internal server error');
    expect(configWriteErrorMessage(err, 'Failed to delete tag')).toBe('Failed to delete tag');
  });

  it('keeps the fallback for a 401, which the session layer handles', () => {
    const err = new HttpError('Not authenticated', 401, 'Not authenticated');
    expect(configWriteErrorMessage(err, 'Failed to delete tag')).toBe('Failed to delete tag');
  });

  it('keeps the fallback for a non-HTTP error', () => {
    expect(configWriteErrorMessage(new Error('network down'), 'Failed to update tag')).toBe(
      'Failed to update tag',
    );
  });
});

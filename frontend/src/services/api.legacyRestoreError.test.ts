/**
 * A failed legacy restore must reach the operator with a reason (bead
 * enhancedchannelmanager-lqfds.1).
 *
 * The backend answers a failed legacy restore with a JSON `detail`; that text is
 * what the Backup & Restore page shows. A 500 whose body is not JSON (a proxy
 * error page, or an older backend's plain "Internal Server Error") used to
 * become a bare "Restore failed" with nothing to act on. Only `fetch` is
 * stubbed, so the real exported API functions run.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import * as api from './api';

function response(status: number, body: string, contentType: string) {
  return new Response(body, { status, headers: { 'Content-Type': contentType } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

const file = new File(['zip'], 'ecm-backup-2026-12-13_201421.zip', { type: 'application/zip' });

describe.each([
  ['restoreBackup', () => api.restoreBackup(file)],
  ['restoreBackupInitial', () => api.restoreBackupInitial(file)],
])('%s', (_name, call) => {
  it('throws the server detail when the 500 carries one', async () => {
    const detail = 'The backup could not be restored. Nothing was changed.';
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      response(500, JSON.stringify({ detail }), 'application/json'),
    ));

    await expect(call()).rejects.toThrow(detail);
  });

  it('names the HTTP status and where to look when the body is not JSON', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      response(500, 'Internal Server Error', 'text/plain'),
    ));

    await expect(call()).rejects.toThrow(
      'The backup could not be restored (HTTP 500). The ECM log gives the reason on the lines that start with [BACKUP].',
    );
  });
});

/**
 * bead enhancedchannelmanager-iyl5r: checkSavedBackupDownload asks the server
 * whether a saved backup can be downloaded, without reading the file body, so
 * a refusal can be shown in the UI instead of as raw JSON in the browser.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { checkSavedBackupDownload } from './api';

afterEach(() => {
  vi.restoreAllMocks();
});

describe('checkSavedBackupDownload', () => {
  it('rejects with the server detail on a refusal', async () => {
    const detail = "'a.zip' in the backups folder is a symbolic link, not a saved backup file. Nothing was downloaded.";
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ detail }), {
      status: 400, headers: { 'Content-Type': 'application/json' },
    }));
    await expect(checkSavedBackupDownload('a.zip')).rejects.toThrow(detail);
  });

  it('falls back to a plain message when the refusal has no readable detail', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('<html>bad gateway</html>', { status: 502 }));
    await expect(checkSavedBackupDownload('a.zip')).rejects.toThrow(/could not be downloaded/i);
  });

  it('resolves on success without reading the body, and cancels it', async () => {
    const cancelled = vi.fn();
    const body = new ReadableStream({ cancel: cancelled });
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(body, { status: 200 }));
    await expect(checkSavedBackupDownload('a b.zip')).resolves.toBeUndefined();
    expect(fetchSpy).toHaveBeenCalledWith('/api/backup/saved/a%20b.zip', expect.objectContaining({ credentials: 'include' }));
    expect(cancelled).toHaveBeenCalled();
  });
});

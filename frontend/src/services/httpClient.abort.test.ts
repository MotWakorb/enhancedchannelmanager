/**
 * bead enhancedchannelmanager-4x5c9: an aborted request (unmount, a cancelled
 * run) is expected, not a failure. The shared client must not log it as an
 * error, and the caller must still see the rejection.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { fetchJson, fetchText } from './httpClient';
import { logger } from '../utils/logger';

afterEach(() => {
  vi.restoreAllMocks();
});

function abortingFetch() {
  return vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => new Promise((_resolve, reject) => {
    init?.signal?.addEventListener('abort', () => reject(init.signal!.reason), { once: true });
  }));
}

describe.each([
  ['fetchJson', fetchJson],
  ['fetchText', fetchText],
] as const)('%s on an aborted request', (_name, fn) => {
  it('rejects with the AbortError and does not log an error', async () => {
    abortingFetch();
    const exception = vi.spyOn(logger, 'exception');
    const error = vi.spyOn(logger, 'error');
    const controller = new AbortController();
    const pending = fn('/api/thing', { signal: controller.signal });
    controller.abort();
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
    expect(exception).not.toHaveBeenCalled();
    expect(error).not.toHaveBeenCalled();
  });

  it('treats an abort with a custom reason as expected too', async () => {
    abortingFetch();
    const exception = vi.spyOn(logger, 'exception');
    const controller = new AbortController();
    const pending = fn('/api/thing', { signal: controller.signal });
    controller.abort(new Error('component unmounted'));
    await expect(pending).rejects.toThrow('component unmounted');
    expect(exception).not.toHaveBeenCalled();
  });

  it('still logs a real network failure', async () => {
    vi.spyOn(globalThis, 'fetch').mockRejectedValue(new TypeError('Failed to fetch'));
    const exception = vi.spyOn(logger, 'exception').mockImplementation(() => {});
    await expect(fn('/api/thing')).rejects.toThrow('Failed to fetch');
    expect(exception).toHaveBeenCalledOnce();
  });
});

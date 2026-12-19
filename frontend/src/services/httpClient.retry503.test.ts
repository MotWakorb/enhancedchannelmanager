/**
 * Unit tests for fetchJsonRetrying503 (bead enhancedchannelmanager-3s8xh.2).
 *
 * GET /api/stats/providers/stream-usage and GET /api/streams/stale-ids answer
 * 503 + Retry-After while the server computes the first result. fetchJson
 * only retries 401, so callers used to show an error (or silently drop the
 * stale badges) on that 503. These pin: a 503 is retried after Retry-After
 * (clamped to 1..30s, 15s when absent or unparseable), at most 4 times; other
 * statuses are never retried; an abort stops the wait.
 */
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import {
  fetchJsonRetrying503,
  retryAfterDelayMs,
  HttpError,
  RETRY_503_MAX_RETRIES,
} from './httpClient';

function jsonResponse(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...headers },
  });
}

function busy(retryAfter?: string): Response {
  return jsonResponse(
    503,
    { detail: 'still computing' },
    retryAfter === undefined ? {} : { 'Retry-After': retryAfter },
  );
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('retryAfterDelayMs', () => {
  it.each([
    ['5', 5000],
    ['1', 1000],
    ['0', 1000],
    ['30', 30000],
    ['120', 30000],
    [null, 15000],
    ['', 15000],
    ['soon', 15000],
    ['Wed, 21 Oct 2026 07:28:00 GMT', 15000],
    ['-3', 15000],
  ])('Retry-After %j waits %i ms', (header, expected) => {
    expect(retryAfterDelayMs(header)).toBe(expected);
  });
});

describe('fetchJsonRetrying503', () => {
  it('retries a 503 and returns the later 200 body', async () => {
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(busy('2'))
      .mockResolvedValueOnce(jsonResponse(200, { ok: true }));

    const promise = fetchJsonRetrying503<{ ok: boolean }>('/api/x');
    await vi.advanceTimersByTimeAsync(1999);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    await expect(promise).resolves.toEqual({ ok: true });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('clamps a long Retry-After to 30 seconds', async () => {
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(busy('600'))
      .mockResolvedValueOnce(jsonResponse(200, { ok: true }));

    const promise = fetchJsonRetrying503('/api/x');
    await vi.advanceTimersByTimeAsync(29_999);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    await expect(promise).resolves.toEqual({ ok: true });
  });

  it('waits 15 seconds when Retry-After is missing', async () => {
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(busy())
      .mockResolvedValueOnce(jsonResponse(200, { ok: true }));

    const promise = fetchJsonRetrying503('/api/x');
    await vi.advanceTimersByTimeAsync(14_999);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    await expect(promise).resolves.toEqual({ ok: true });
  });

  it(`gives up after ${RETRY_503_MAX_RETRIES} retries and throws the 503`, async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => busy('1'));

    const promise = fetchJsonRetrying503('/api/x');
    const settled = promise.catch((e: unknown) => e);
    await vi.advanceTimersByTimeAsync(60_000);
    const error = await settled;

    expect(error).toBeInstanceOf(HttpError);
    expect((error as HttpError).status).toBe(503);
    expect(fetchMock).toHaveBeenCalledTimes(RETRY_503_MAX_RETRIES + 1);
  });

  it.each([500, 502, 504, 404])('does not retry a %i', async (status) => {
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValue(jsonResponse(status, { detail: 'nope' }, { 'Retry-After': '1' }));

    const promise = fetchJsonRetrying503('/api/x');
    const settled = promise.catch((e: unknown) => e);
    await vi.advanceTimersByTimeAsync(60_000);
    const error = await settled;

    expect((error as HttpError).status).toBe(status);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('stops waiting and does not refetch once aborted', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => busy('10'));
    const controller = new AbortController();

    const promise = fetchJsonRetrying503('/api/x', { signal: controller.signal });
    const settled = promise.catch((e: unknown) => e);
    await vi.advanceTimersByTimeAsync(1000);
    controller.abort();
    const error = await settled;
    await vi.advanceTimersByTimeAsync(60_000);

    expect((error as Error).name).toBe('AbortError');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

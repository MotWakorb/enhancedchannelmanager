/**
 * Unit tests for fetchRefusalDetail (bead enhancedchannelmanager-6z7ws).
 *
 * mpegts.js reports a failed preview request by HTTP status alone, so the
 * preview modal could not say why the server refused it (for example the
 * named public-to-LAN redirect refusal from 7zp2t). The player now asks the
 * same URL again for the error body. These pin what it may take from that
 * body: the `detail` string and nothing else, trimmed and bounded, and that
 * a success response is abandoned rather than read.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { fetchRefusalDetail, REFUSAL_DETAIL_MAX_LENGTH } from './httpClient';

const URL = 'http://ecm.test/api/stream-preview/7';

function respond(response: Response) {
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    void input;
    void init;
    return Promise.resolve(response);
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

function json(status: number, body: unknown, contentType = 'application/json'): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': contentType } });
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('fetchRefusalDetail', () => {
  it('returns the server detail of a refusal, asking the same URL with credentials', async () => {
    const fetchMock = respond(json(403, { detail: 'The stream redirected to a local network address.' }));

    await expect(fetchRefusalDetail(URL)).resolves.toBe('The stream redirected to a local network address.');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(URL);
    expect(fetchMock.mock.calls[0][1]).toMatchObject({ credentials: 'include' });
  });

  it('abandons a success response without reading it', async () => {
    const response = new Response('binary stream bytes', { status: 200, headers: { 'Content-Type': 'video/mp2t' } });
    const fetchMock = respond(response);

    await expect(fetchRefusalDetail(URL)).resolves.toBeNull();
    const signal = fetchMock.mock.calls[0][1]?.signal;
    expect(signal?.aborted).toBe(true);
    expect(response.bodyUsed).toBe(false);
  });

  it.each([
    ['a non-JSON body', new Response('<html>Forbidden</html>', { status: 403, headers: { 'Content-Type': 'text/html' } })],
    ['JSON without detail', json(403, { message: 'not the field' })],
    ['a non-string detail', json(422, { detail: [{ msg: 'field required', loc: ['url'] }] })],
    ['an empty detail', json(403, { detail: '   ' })],
    ['malformed JSON', new Response('{"detail": ', { status: 403, headers: { 'Content-Type': 'application/json' } })],
  ])('returns null for %s', async (_label, response) => {
    respond(response);

    await expect(fetchRefusalDetail(URL)).resolves.toBeNull();
  });

  it('returns null when the request itself fails', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new TypeError('network down'))));

    await expect(fetchRefusalDetail(URL)).resolves.toBeNull();
  });

  it('bounds a long detail', async () => {
    respond(json(403, { detail: 'x'.repeat(REFUSAL_DETAIL_MAX_LENGTH * 3) }));

    const detail = await fetchRefusalDetail(URL);

    expect(detail).toHaveLength(REFUSAL_DETAIL_MAX_LENGTH);
    expect(detail?.endsWith('…')).toBe(true);
  });

  it('does not parse a body past the read limit', async () => {
    // A detail well past the byte cap cannot parse once cut, so nothing shows.
    respond(json(403, { detail: 'y'.repeat(64 * 1024) }));

    await expect(fetchRefusalDetail(URL)).resolves.toBeNull();
  });

  it('flattens control characters to spaces', async () => {
    respond(json(403, { detail: 'line one\nline\u0000two\tend' }));

    await expect(fetchRefusalDetail(URL)).resolves.toBe('line one line two end');
  });
});

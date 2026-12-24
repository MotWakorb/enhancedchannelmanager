/**
 * Bead enhancedchannelmanager-6z7ws. The preview endpoints refuse with a
 * named, operator-safe message (`{"detail": ...}`), but mpegts.js reports a
 * failed request by its HTTP status alone, so the preview modal showed
 * "HttpStatusCodeInvalid" and never said why. On an HTTP status failure the
 * player now fetches the error body (fetchRefusalDetail) and shows the
 * server's message, as text.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, act } from '@testing-library/react';
import { VideoPlayer } from './VideoPlayer';

type ErrorHandler = (type: string, detail: string, info: { code?: number; msg?: string }) => void;

const handlers: Record<string, ErrorHandler> = {};
const mockPlayer = {
  attachMediaElement: vi.fn(),
  load: vi.fn(),
  play: vi.fn().mockResolvedValue(undefined),
  pause: vi.fn(),
  unload: vi.fn(),
  detachMediaElement: vi.fn(),
  destroy: vi.fn(),
  on: vi.fn((event: string, handler: ErrorHandler) => {
    handlers[event] = handler;
  }),
};

vi.mock('mpegts.js', () => ({
  default: {
    isSupported: vi.fn(() => true),
    createPlayer: vi.fn(() => mockPlayer),
    Events: { ERROR: 'error', LOADING_COMPLETE: 'loading_complete', MEDIA_INFO: 'media_info' },
  },
}));

vi.mock('../services/httpClient', () => ({
  fetchRefusalDetail: vi.fn(),
}));

import { fetchRefusalDetail } from '../services/httpClient';

const SRC = 'http://ecm.test/api/stream-preview/7';
const REFUSAL =
  'The stream redirected to a local network address from a public address, so ECM did not follow it.';

function failWithStatus(code: number) {
  act(() => {
    handlers.error('NetworkError', 'HttpStatusCodeInvalid', { code, msg: 'Forbidden' });
  });
}

describe('VideoPlayer: server refusal detail', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    for (const key of Object.keys(handlers)) delete handlers[key];
  });

  it('shows the server message of a refused request', async () => {
    vi.mocked(fetchRefusalDetail).mockResolvedValue(REFUSAL);
    const onError = vi.fn();
    render(<VideoPlayer src={SRC} onError={onError} />);

    failWithStatus(403);

    expect(await screen.findByText(REFUSAL)).toBeInTheDocument();
    expect(fetchRefusalDetail).toHaveBeenCalledWith(SRC);
    expect(onError).toHaveBeenLastCalledWith({ code: 'HTTP_403', message: REFUSAL, details: 'HTTP 403' });
    expect(screen.queryByText('HttpStatusCodeInvalid')).not.toBeInTheDocument();
  });

  it('renders the message as text, never as markup', async () => {
    const markup = '<img src=x onerror="alert(1)"><b>bold</b>';
    vi.mocked(fetchRefusalDetail).mockResolvedValue(markup);
    const { container } = render(<VideoPlayer src={SRC} />);

    failWithStatus(403);

    expect(await screen.findByText(markup)).toBeInTheDocument();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
  });

  it('keeps the status when the server gives no message', async () => {
    vi.mocked(fetchRefusalDetail).mockResolvedValue(null);
    const onError = vi.fn();
    render(<VideoPlayer src={SRC} onError={onError} />);

    failWithStatus(502);

    await waitFor(() => expect(fetchRefusalDetail).toHaveBeenCalledTimes(1));
    expect(screen.getByText('Preview request failed (HTTP 502)')).toBeInTheDocument();
    expect(onError).toHaveBeenLastCalledWith({
      code: 'HTTP_502',
      message: 'Preview request failed (HTTP 502)',
      details: 'HTTP 502',
    });
  });

  it('does not ask the server again for a media error', () => {
    render(<VideoPlayer src={SRC} />);

    act(() => {
      handlers.error('MediaError', 'FormatUnsupported', { msg: 'bad data' });
    });

    expect(fetchRefusalDetail).not.toHaveBeenCalled();
    expect(screen.getByText('FormatUnsupported')).toBeInTheDocument();
  });

  it('drops a detail that arrives after the player is gone', async () => {
    let resolve: (value: string | null) => void = () => {};
    vi.mocked(fetchRefusalDetail).mockReturnValue(new Promise((r) => { resolve = r; }));
    const onError = vi.fn();
    const { unmount } = render(<VideoPlayer src={SRC} onError={onError} />);

    failWithStatus(403);
    const callsBefore = onError.mock.calls.length;
    unmount();
    await act(async () => {
      resolve(REFUSAL);
    });

    expect(onError).toHaveBeenCalledTimes(callsBefore);
  });
});

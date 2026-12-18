/**
 * ProviderStreamUsagePanel while the server is still computing (bead
 * enhancedchannelmanager-3s8xh.2). The endpoint answers 503 + Retry-After on
 * a cold cache; the panel must keep showing its loading state and retry, not
 * show an error, and must stop retrying once unmounted.
 *
 * Unlike ProviderStreamUsagePanel.test.tsx this does not mock services/api:
 * the retry lives in the real API function, so fetch itself is stubbed.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import { ProviderStreamUsagePanel } from './ProviderStreamUsagePanel';

function jsonResponse(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...headers },
  });
}

const BUSY = () => jsonResponse(503, { detail: 'Provider stream usage is being computed; retry shortly' }, { 'Retry-After': '5' });
const READY = () =>
  jsonResponse(200, {
    data: [{
      provider_id: 1, provider_name: 'Provider A', total_streams: 10,
      assigned_streams: 4, total_assignments: 4, utilization_pct: 40.0,
    }],
    meta: { total_rows: 1 },
    pagination: null,
  });

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('ProviderStreamUsagePanel retry on 503', () => {
  it('keeps loading (no error) while retrying, then renders the data', async () => {
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(BUSY())
      .mockResolvedValueOnce(READY());

    render(<ProviderStreamUsagePanel />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByText('Loading…')).toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(screen.getByText('Provider A')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('stops retrying after unmount', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => BUSY());
    const errorSpy = vi.spyOn(console, 'error');

    const { unmount } = render(<ProviderStreamUsagePanel />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    unmount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(errorSpy).not.toHaveBeenCalledWith(expect.stringMatching(/unmounted component/));
  });
});

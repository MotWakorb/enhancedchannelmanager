/**
 * M3U Manager "Refresh All" completion toast (bead enhancedchannelmanager-hmr0e).
 *
 * Policy decision of 2026-08-19: completion goes through the EXISTING Toast (the
 * real NotificationProvider here), which is already a polite live region for
 * non-error types, so no second sr-only region is added. The toast carries
 * the number of accounts refreshed, fires only once every account the click
 * refreshed has a fresh terminal reading, and fires once.
 *
 * Layer: component wiring with the real provider and Toast rendering under
 * fake timers; only the API is mocked.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { M3UManagerTab } from './M3UManagerTab';
import { NotificationProvider } from '../../contexts/NotificationContext';
import type { M3UAccount } from '../../types';

vi.mock('../../services/api');

import * as api from '../../services/api';

function makeAccount(overrides: Partial<M3UAccount> = {}): M3UAccount {
  return {
    id: 1,
    name: 'Standard Playlist',
    server_url: 'http://example.com/playlist.m3u',
    file_path: null,
    server_group: null,
    max_streams: 5,
    is_active: true,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: 'T1',
    user_agent: null,
    profiles: [],
    locked: false,
    channel_groups: [],
    refresh_interval: 24,
    custom_properties: null,
    account_type: 'STD',
    username: null,
    password_configured: false,
    stale_stream_days: 0,
    priority: 0,
    status: 'success',
    last_message: null,
    enable_vod: false,
    auto_enable_new_groups_live: false,
    auto_enable_new_groups_vod: false,
    auto_enable_new_groups_series: false,
    ...overrides,
  };
}

/** What the next GET /m3u/accounts returns; tests move it between polls. */
let rows: M3UAccount[] = [];

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function completionToasts() {
  return screen
    .queryAllByRole('alert')
    .filter(el => el.textContent?.includes('M3U Manager'));
}

async function renderAndRefreshAll() {
  render(
    <NotificationProvider>
      <M3UManagerTab />
    </NotificationProvider>,
  );
  await screen.findByText('Provider A');
  fireEvent.click(screen.getByRole('button', { name: /Refresh All/ }));
  await advance(0);
}

describe('M3UManagerTab Refresh All completion toast', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(api.getM3UAccounts).mockImplementation(async () => rows);
    vi.mocked(api.getServerGroups).mockResolvedValue([]);
    vi.mocked(api.getSettings).mockResolvedValue({} as never);
    vi.mocked(api.getProviderCatchupStatus).mockResolvedValue({});
    vi.mocked(api.refreshM3UAccount).mockResolvedValue(undefined as never);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('announces the refreshed count politely once every account has finished', async () => {
    rows = [
      makeAccount({ id: 1, name: 'Provider A' }),
      makeAccount({ id: 2, name: 'Provider B' }),
    ];
    await renderAndRefreshAll();

    // Stale pre-click success on the first poll: not finished yet.
    await advance(2000);
    expect(completionToasts()).toHaveLength(0);

    rows = [
      makeAccount({ id: 1, name: 'Provider A', status: 'parsing' }),
      makeAccount({ id: 2, name: 'Provider B', status: 'fetching' }),
    ];
    await advance(2000);
    expect(completionToasts()).toHaveLength(0);

    rows = [
      makeAccount({ id: 1, name: 'Provider A', status: 'success', updated_at: 'T2' }),
      makeAccount({ id: 2, name: 'Provider B', status: 'success', updated_at: 'T2' }),
    ];
    await advance(2000);

    const toasts = completionToasts();
    expect(toasts).toHaveLength(1);
    expect(toasts[0]).toHaveTextContent('Refreshed all 2 M3U accounts.');
    expect(toasts[0]).toHaveAttribute('aria-live', 'polite');

    // The request is announced, so polling stands down: no further reads.
    const reads = vi.mocked(api.getM3UAccounts).mock.calls.length;
    await advance(6000);
    expect(vi.mocked(api.getM3UAccounts).mock.calls.length).toBe(reads);
  });

  it('keeps the button disabled until the completion toast fires', async () => {
    rows = [makeAccount({ id: 1, name: 'Provider A' })];
    await renderAndRefreshAll();

    // A stale success used to end the spinner on the first poll.
    await advance(2000);
    expect(screen.getByRole('button', { name: /Refreshing/ })).toBeDisabled();

    rows = [makeAccount({ id: 1, name: 'Provider A', status: 'error', updated_at: 'T2' })];
    await advance(2000);

    expect(completionToasts()[0]).toHaveTextContent('Refreshed 0 of 1 M3U account. Failed: Provider A.');
    expect(screen.getByRole('button', { name: /Refresh All/ })).not.toBeDisabled();
  });

  it('ignores a second click while the first request is still being sent', async () => {
    rows = [makeAccount({ id: 1, name: 'Provider A' })];
    let release!: () => void;
    vi.mocked(api.refreshM3UAccount).mockReturnValue(
      new Promise(resolve => { release = () => resolve(undefined as never); }),
    );
    render(
      <NotificationProvider>
        <M3UManagerTab />
      </NotificationProvider>,
    );
    await screen.findByText('Provider A');
    const button = screen.getByRole('button', { name: /Refresh All/ });
    fireEvent.click(button);
    fireEvent.click(button);
    await advance(0);

    expect(api.refreshM3UAccount).toHaveBeenCalledTimes(1);
    release();
    await advance(0);
  });

  it('says so when every account being refreshed was deleted', async () => {
    rows = [makeAccount({ id: 1, name: 'Provider A' })];
    await renderAndRefreshAll();
    rows = [];
    await advance(2000);

    expect(completionToasts()[0]).toHaveTextContent(
      'The M3U account being refreshed was deleted before it finished.',
    );
  });

  it('reports accounts still running after the 5-minute wait', async () => {
    rows = [
      makeAccount({ id: 1, name: 'Provider A' }),
      makeAccount({ id: 2, name: 'Provider B' }),
    ];
    await renderAndRefreshAll();
    rows = [
      makeAccount({ id: 1, name: 'Provider A', status: 'success', updated_at: 'T2' }),
      makeAccount({ id: 2, name: 'Provider B', status: 'fetching' }),
    ];
    await advance(5 * 60 * 1000 + 4000);

    const toasts = completionToasts();
    expect(toasts).toHaveLength(1);
    expect(toasts[0]).toHaveTextContent(
      'Refreshed 1 of 2 M3U accounts. Still refreshing after 5 minutes: Provider B.',
    );
  });
});

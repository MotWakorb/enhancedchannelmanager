/**
 * Bead enhancedchannelmanager-3p7jg: after M3U Manager reports a group-settings
 * save (which starts a refresh), App watches the refresh, tells the Channel
 * Manager it is in flight, and reloads stream data past the server cache once
 * it finishes. Before, App reloaded the stream metadata once, immediately,
 * and never again, so the Streams panel kept the pre-refresh inventory.
 *
 * Wiring layer: App's real hook and loaders, with the API module stubbed and
 * the two tabs replaced by prop-capturing doubles.
 */
import { act, render, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChannelManagerTabProps } from './components/tabs/ChannelManagerTab';
import * as api from './services/api';

const testState = vi.hoisted(() => ({
  channelManagerProps: null as Record<string, unknown> | null,
  m3uManagerProps: null as { onAccountsChange?: () => void } | null,
  status: 'success',
}));

vi.mock('./hooks/useAuth', () => ({
  useAuth: () => ({
    user: { id: 7, auth_provider: 'local', username: 'operator', is_admin: true },
    logout: vi.fn(),
  }),
  useAdminNavVisible: () => true,
}));

vi.mock('./components/tabs/ChannelManagerTab', () => ({
  ChannelManagerTab: (props: ChannelManagerTabProps) => {
    testState.channelManagerProps = props as unknown as Record<string, unknown>;
    return <div data-testid="channel-manager" />;
  },
}));

vi.mock('./components/tabs/M3UManagerTab', () => ({
  M3UManagerTab: (props: { onAccountsChange?: () => void }) => {
    testState.m3uManagerProps = props;
    return <div data-testid="m3u-manager" />;
  },
}));

vi.mock('./components/NotificationCenter', () => ({ NotificationCenter: () => null }));

vi.mock('./components', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./components')>();
  return {
    ...actual,
    SettingsModal: () => null,
    EditModeRestoreDialog: () => null,
    EditModeRestoredBadge: () => null,
    TabNavigation: () => null,
    UserMenu: () => null,
    PageHeader: ({ actions }: { actions?: ReactNode }) => <div>{actions}</div>,
    EditModeExitDialog: () => null,
  };
});

vi.mock('./services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./services/api')>();
  return {
    ...actual,
    getHealth: vi.fn().mockResolvedValue({ status: 'healthy', service: 'ECM' }),
    getSettings: vi.fn().mockResolvedValue({
      configured: true,
      default_channel_profile_ids: [],
      stream_sort_priority: [],
      stream_sort_enabled: {},
      m3u_account_priorities: {},
    }),
    getChannelGroups: vi.fn().mockResolvedValue([]),
    getChannels: vi.fn().mockResolvedValue({ results: [], count: 0, next: null }),
    getProviderGroupSettings: vi.fn().mockResolvedValue([]),
    getM3UAccounts: vi.fn().mockImplementation(async () => [
      { id: 3, name: 'Infinity', status: testState.status, is_active: true },
    ]),
    getStreamGroups: vi.fn().mockResolvedValue([]),
    getStreams: vi.fn().mockResolvedValue({ results: [], count: 0, next: null }),
    getAllLogos: vi.fn().mockResolvedValue([]),
    getStreamProfiles: vi.fn().mockResolvedValue([]),
    getChannelProfiles: vi.fn().mockResolvedValue([]),
    getProfileConflictReviews: vi.fn().mockResolvedValue({ reviews: [], total: 0 }),
    getEPGSources: vi.fn().mockResolvedValue([]),
    getEPGData: vi.fn().mockResolvedValue([]),
    getM3UStreamMetadata: vi.fn().mockResolvedValue({ count: 0, metadata: {} }),
  };
});

import App from './App';

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function goTo(hash: string) {
  act(() => {
    window.history.pushState({}, '', hash);
    window.dispatchEvent(new PopStateEvent('popstate'));
  });
}

const bypassedStreamGroupLoads = () =>
  vi.mocked(api.getStreamGroups).mock.calls.filter(([bypass]) => bypass === true).length;
const bypassedInventoryLoads = () =>
  vi.mocked(api.getStreams).mock.calls.filter(([params]) => params?.bypassCache === true).length;

describe('App watches an M3U refresh started by a group-settings save', () => {
  beforeEach(() => {
    sessionStorage.clear();
    testState.channelManagerProps = null;
    testState.m3uManagerProps = null;
    testState.status = 'success';
    vi.mocked(api.getStreamGroups).mockClear();
    vi.mocked(api.getStreams).mockClear();
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('shows the refresh as in flight, then reloads stream data past the cache when it finishes', async () => {
    window.history.replaceState({}, '', '#m3u-manager');
    render(<App />);
    await waitFor(() => expect(testState.m3uManagerProps?.onAccountsChange).toBeTypeOf('function'));
    await advance(0);

    act(() => testState.m3uManagerProps!.onAccountsChange!());
    testState.status = 'parsing';
    await advance(3000);

    goTo('#channel-manager');
    await waitFor(() => expect(testState.channelManagerProps).not.toBeNull());
    expect(testState.channelManagerProps!.pendingM3URefreshNames).toEqual(['Infinity']);
    expect(bypassedStreamGroupLoads()).toBe(0);

    testState.status = 'success';
    await advance(3000);

    expect(testState.channelManagerProps!.pendingM3URefreshNames).toEqual([]);
    expect(bypassedStreamGroupLoads()).toBe(1);
    expect(bypassedInventoryLoads()).toBe(1);
  });

  it('makes the Streams refresh button bypass the server cache, as its flag always asked', async () => {
    window.history.replaceState({}, '', '#channel-manager');
    render(<App />);
    await waitFor(() => expect(testState.channelManagerProps).not.toBeNull());
    await advance(0);
    expect(bypassedStreamGroupLoads()).toBe(0);

    act(() => (testState.channelManagerProps!.onRefreshStreams as () => void)());
    await advance(0);

    expect(bypassedStreamGroupLoads()).toBe(1);
  });
});

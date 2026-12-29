/**
 * Channel reloads through the App wiring: every caller shares loadChannels,
 * and only the newest reload may put its lineup on screen (bead 1d7g0).
 */
import type { ReactNode } from 'react';
import { act, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChannelManagerTabProps } from './components/tabs/ChannelManagerTab';
import type { Channel } from './types';
import * as api from './services/api';

const testState = vi.hoisted(() => ({
  channelManagerProps: null as ChannelManagerTabProps | null,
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
    testState.channelManagerProps = props;
    return <div data-testid="channel-manager" />;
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
    getChannels: vi.fn(),
    updateChannel: vi.fn(),
    getProviderGroupSettings: vi.fn().mockResolvedValue([]),
    getM3UAccounts: vi.fn().mockResolvedValue([]),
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

const ESPN: Channel = {
  id: 11,
  uuid: 'uuid-11',
  name: 'ESPN',
  channel_number: 5,
  channel_group_id: 1,
  streams: [1],
  tvg_id: 'espn.us',
  tvc_guide_stationid: null,
  epg_data_id: 3,
  stream_profile_id: null,
  logo_id: 40,
  auto_created: false,
  auto_created_by: null,
  auto_created_by_name: null,
};

function page(channels: Channel[]) {
  return { results: channels, count: channels.length, next: null } as unknown as
    Awaited<ReturnType<typeof api.getChannels>>;
}

const props = () => testState.channelManagerProps!;
const shownChannel = (id: number) => props().channels.find((channel) => channel.id === id);

async function mountApp() {
  window.history.replaceState({}, '', '#channel-manager');
  render(<App />);
  await waitFor(() => expect(shownChannel(ESPN.id)).toBeDefined());
  // Settle the first load, so its reload cannot land mid-test.
  await waitFor(() => expect(props().channelsLoading).toBe(false));
  await act(async () => {});
}

describe('App channel reloads', () => {
  beforeEach(() => {
    sessionStorage.clear();
    testState.channelManagerProps = null;
    vi.mocked(api.getChannels).mockReset().mockResolvedValue(page([ESPN]));
    vi.mocked(api.updateChannel).mockReset().mockResolvedValue({} as Channel);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('a channel reload that started first but finishes last does not paint over the newer one', async () => {
    // Bead 1d7g0, item 1. The 409 reloads, the history's reloads and every
    // other caller share loadChannels; only the newest one may land.
    await mountApp();
    const finish: ((channels: Channel[]) => void)[] = [];
    vi.mocked(api.getChannels).mockImplementation(() => new Promise((resolve) => {
      finish.push((channels) => resolve(page(channels)));
    }));

    let older!: Promise<void>;
    let newer!: Promise<void>;
    act(() => {
      older = props().onChannelsChange!();
      newer = props().onChannelsChange!();
    });
    expect(finish).toHaveLength(2);

    await act(async () => { finish[1]([{ ...ESPN, channel_number: 7 }]); await newer; });
    await act(async () => { finish[0]([{ ...ESPN, channel_number: 5 }]); await older; });

    expect(shownChannel(ESPN.id)?.channel_number).toBe(7);
    expect(props().channelsLoading).toBe(false);
  });
});

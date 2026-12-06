/**
 * Edit-mode refusals are informational notices, not connectivity errors
 * (bead enhancedchannelmanager-f3sz2).
 *
 * They used to go through `setError`, which only surfaces in the header's
 * service pill and turns it "Offline", while the service is healthy.
 */
import type { ReactNode } from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChannelManagerTabProps } from './components/tabs/ChannelManagerTab';
import type { Channel } from './types';
import * as api from './services/api';

const testState = vi.hoisted(() => ({
  channelManagerProps: null as ChannelManagerTabProps | null,
  exitDialogProps: null as Record<string, unknown> | null,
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
    EditModeExitDialog: (props: Record<string, unknown>) => {
      testState.exitDialogProps = props;
      if (!props.isOpen) return null;
      return (
        <div>
          <button onClick={() => void (props.onApply as () => Promise<void>)()}>Apply</button>
          <button onClick={() => (props.onDiscard as () => void)()}>Discard</button>
        </div>
      );
    },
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
    getChannel: vi.fn(),
    updateChannel: vi.fn(),
    addStreamToChannel: vi.fn(),
    removeStreamFromChannel: vi.fn(),
    reorderChannelStreams: vi.fn(),
    bulkCommit: vi.fn(),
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
  await waitFor(() => expect(props().channelsLoading).toBe(false));
  await act(async () => {});
}

describe('App: edit-mode refusals', () => {
  beforeEach(() => {
    sessionStorage.clear();
    testState.channelManagerProps = null;
    testState.exitDialogProps = null;
    vi.mocked(api.getChannels).mockReset().mockResolvedValue(page([ESPN]));
    vi.mocked(api.getChannel).mockReset().mockResolvedValue(ESPN);
    vi.mocked(api.updateChannel).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.addStreamToChannel).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.removeStreamFromChannel).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.reorderChannelStreams).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.bulkCommit).mockReset();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function expectPillOnline() {
    const pill = screen.getByText(/ECM service status/).closest('.service-status');
    expect(pill).toHaveClass('service-status-online');
    expect(pill).not.toHaveTextContent(/Offline/);
  }

  it('says a push-down needs edit mode without turning the service pill Offline', async () => {
    const alert = vi.fn();
    vi.stubGlobal('alert', alert);
    await mountApp();
    await act(async () => {
      await props().onCreateChannelManual!('New channel', 5, undefined, undefined, true);
    });
    expect(alert).toHaveBeenCalledTimes(1);
    expect(alert).toHaveBeenCalledWith('Pushing existing channels down requires edit mode');
    expectPillOnline();
  });

  it('says bulk creation needs edit mode without turning the service pill Offline', async () => {
    const alert = vi.fn();
    vi.stubGlobal('alert', alert);
    await mountApp();
    await act(async () => {
      await props().onBulkCreateFromGroup(
        [], 100, null, undefined, undefined, undefined, false, undefined,
        false, undefined, undefined, undefined, undefined, undefined, undefined,
        [], false, {} as never,
      );
    });
    expect(alert).toHaveBeenCalledTimes(1);
    expect(alert).toHaveBeenCalledWith('Bulk channel creation requires edit mode');
    expectPillOnline();
  });
});

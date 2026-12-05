/**
 * Dropping a staged renumbering when the operator takes the server's number
 * (bead enhancedchannelmanager-tmviz).
 *
 * The drop is an informational notice, not a connectivity error. It used to go
 * through `setError`, which only surfaces in the header's service pill and
 * turns it "Offline", while the service is healthy.
 */
import type { ReactNode } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChannelManagerTabProps } from './components/tabs/ChannelManagerTab';
import type { BulkCommitRequest } from './services/api';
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

async function enterEditMode() {
  const editButton = await screen.findByRole('button', { name: /edit mode/i });
  await waitFor(() => expect(editButton).toBeEnabled());
  fireEvent.click(editButton);
  await waitFor(() => expect(props().isEditMode).toBe(true));
}

describe('App: dropping a staged renumbering on take-theirs', () => {
  beforeEach(() => {
    sessionStorage.clear();
    testState.channelManagerProps = null;
    testState.exitDialogProps = null;
    // The server has moved ESPN to 9 since the session's baseline (5).
    vi.mocked(api.getChannels).mockReset().mockResolvedValue(page([{ ...ESPN, channel_number: 9 }]));
    vi.mocked(api.getChannel).mockReset().mockResolvedValue(ESPN);
    vi.mocked(api.updateChannel).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.addStreamToChannel).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.removeStreamFromChannel).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.reorderChannelStreams).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.bulkCommit).mockReset().mockImplementation(async (request: BulkCommitRequest) => ({
      success: true,
      operationsApplied: request.operations.length,
      operationsFailed: 0,
      errors: [],
      tempIdMap: {},
      groupIdMap: {},
    }));
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('says the change was dropped without turning the service pill Offline', async () => {
    const alert = vi.fn();
    vi.stubGlobal('alert', alert);
    await mountApp();
    // Mounted against the server's current lineup (ESPN on 9); the session's
    // baseline is captured when Edit Mode starts, so move the server on after.
    await enterEditMode();
    vi.mocked(api.getChannels).mockResolvedValue(page([{ ...ESPN, channel_number: 12 }]));
    act(() => props().onStageUpdateChannel(ESPN.id, { channel_number: 50 }, 'Renumber ESPN'));
    // A second, unrelated change: it survives the drop, so the re-Apply has
    // something to send and `bulkCommit` proves the re-Apply ran.
    act(() => props().onStageUpdateChannel(ESPN.id, { tvg_id: 'espn2.us' }, 'Change ESPN guide id'));

    fireEvent.click(screen.getByTitle('Apply changes'));
    fireEvent.click(await screen.findByRole('button', { name: 'Apply' }));
    fireEvent.click(await screen.findByLabelText(/Keep the server’s/));
    fireEvent.click(screen.getByRole('button', { name: 'Apply With These Choices' }));

    await waitFor(() => expect(alert).toHaveBeenCalledWith(
      expect.stringMatching(/^1 staged change was dropped so the server's channel numbers could be kept/),
    ));
    expect(alert).toHaveBeenCalledTimes(1);
    // The re-Apply still runs after the notice, with the surviving change only.
    await waitFor(() => expect(api.bulkCommit).toHaveBeenCalledTimes(1));
    expect(alert.mock.invocationCallOrder[0])
      .toBeLessThan(vi.mocked(api.bulkCommit).mock.invocationCallOrder[0]);
    const sent = vi.mocked(api.bulkCommit).mock.calls[0][0].operations;
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ data: { tvg_id: 'espn2.us' } });
    const pill = screen.getByText(/ECM service status/).closest('.service-status');
    expect(pill).toHaveClass('service-status-online');
    expect(pill).not.toHaveTextContent(/Offline/);
  });
});

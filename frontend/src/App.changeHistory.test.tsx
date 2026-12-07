/**
 * Undo and redo outside Edit Mode, through the App wiring: what
 * `handleChannelUpdate` records is what the history can later write back.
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
  // Settle the first load, so its reload cannot land mid-test. Taking the
  // history baseline no longer clears the stacks (bead hjtln.4).
  await waitFor(() => expect(props().channelsLoading).toBe(false));
  await act(async () => {});
}

describe('App undo of an Edit Channel modal change', () => {
  beforeEach(() => {
    sessionStorage.clear();
    testState.channelManagerProps = null;
    vi.mocked(api.getChannels).mockReset().mockResolvedValue(page([ESPN]));
    vi.mocked(api.updateChannel).mockReset().mockResolvedValue({} as Channel);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('writes back the logo and EPG the modal changed, and redo writes them again', async () => {
    await mountApp();
    const saved: Channel = { ...ESPN, logo_id: 41, epg_data_id: null };
    act(() => props().onChannelUpdate(saved, {
      type: 'channel_metadata_update',
      description: 'Updated ESPN: logo, removed EPG',
      changedFields: ['logo_id', 'epg_data_id'],
    }));

    await act(async () => { await props().onUndo!(); });
    expect(vi.mocked(api.updateChannel).mock.calls).toEqual([
      [ESPN.id, { logo_id: 40, epg_data_id: 3 }, undefined],
    ]);
    expect(shownChannel(ESPN.id)).toMatchObject({ logo_id: 40, epg_data_id: 3 });

    vi.mocked(api.updateChannel).mockClear();
    await act(async () => { await props().onRedo!(); });
    expect(vi.mocked(api.updateChannel).mock.calls).toEqual([
      [ESPN.id, { logo_id: 41, epg_data_id: null }, undefined],
    ]);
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

  // Bead hjtln.4. The history takes its baseline when the first channel load
  // finishes, and taking it must not throw away an entry recorded before then.
  // The lineup is put on screen early by a pipeline refresh, and the record is
  // made by calling onChannelUpdate directly. No UI path records outside Edit
  // Mode today, so this pins the App wiring, not an operator scenario.
  it('an edit saved before the first channel load finishes can still be undone', async () => {
    let finishFirstLoad: (() => void) | undefined;
    vi.mocked(api.getChannels).mockImplementation((params) => {
      // The mount load: the only read that sends a search key.
      if (params && 'search' in params && finishFirstLoad === undefined) {
        return new Promise((resolve) => {
          finishFirstLoad = () => resolve(page([{ ...ESPN, name: 'ESPN HD' }]));
        });
      }
      return Promise.resolve(page([ESPN]));
    });
    window.history.replaceState({}, '', '#channel-manager');
    render(<App />);
    await waitFor(() => expect(finishFirstLoad).toBeDefined());

    await act(async () => { window.dispatchEvent(new Event('channels-changed')); });
    await waitFor(() => expect(shownChannel(ESPN.id)).toBeDefined());
    expect(props().channelsLoading).toBe(true);

    act(() => props().onChannelUpdate({ ...ESPN, name: 'ESPN HD' }, {
      type: 'channel_name_update',
      description: 'Renamed ESPN to ESPN HD',
      changedFields: ['name'],
    }));
    await act(async () => { finishFirstLoad!(); });
    await waitFor(() => expect(props().channelsLoading).toBe(false));
    await act(async () => {});

    expect(props().canUndo).toBe(true);
    await act(async () => { await props().onUndo!(); });

    expect(vi.mocked(api.updateChannel).mock.calls).toEqual([[ESPN.id, { name: 'ESPN' }, undefined]]);
    expect(shownChannel(ESPN.id)?.name).toBe('ESPN');
  });

  it('a modal renumber is undone with the number it left the channel on as the baseline', async () => {
    await mountApp();
    act(() => props().onChannelUpdate({ ...ESPN, channel_number: 50 }, {
      type: 'channel_metadata_update',
      description: 'Updated ESPN: number to 50',
      changedFields: ['channel_number'],
    }));

    await act(async () => { await props().onUndo!(); });

    expect(vi.mocked(api.updateChannel).mock.calls).toEqual([
      [ESPN.id, { channel_number: 5 }, { expectedNumber: 50 }],
    ]);
  });

  // Review B1. The PATCH response is the server's whole channel, so it also
  // carries changes made since the list loaded. Undo must not take those back.
  it('undo of a logo edit leaves alone a number another caller moved after the list loaded', async () => {
    await mountApp();
    // MCP moved ESPN 5 -> 7; the list still shows 5. The operator sets a logo.
    act(() => props().onChannelUpdate({ ...ESPN, channel_number: 7, logo_id: 41 }, {
      type: 'channel_metadata_update',
      description: 'Updated ESPN: logo',
      changedFields: ['logo_id'],
    }));

    await act(async () => { await props().onUndo!(); });

    expect(vi.mocked(api.updateChannel).mock.calls).toEqual([[ESPN.id, { logo_id: 40 }, undefined]]);
  });

  it('undo of a TVG-ID edit leaves alone an EPG entry a task set after the list loaded', async () => {
    await mountApp();
    act(() => props().onChannelUpdate({ ...ESPN, tvg_id: 'espn.hd', epg_data_id: 99 }, {
      type: 'channel_metadata_update',
      description: 'Updated ESPN: TVG-ID',
      changedFields: ['tvg_id'],
    }));

    await act(async () => { await props().onUndo!(); });

    expect(vi.mocked(api.updateChannel).mock.calls).toEqual([[ESPN.id, { tvg_id: 'espn.us' }, undefined]]);
    expect(shownChannel(ESPN.id)).toMatchObject({ tvg_id: 'espn.us', epg_data_id: 99 });
  });

  // Review S3. A reload that read the lineup before an undo wrote must not
  // land after it and show the channel as it was before the undo.
  it('a reload in flight when an undo writes is not painted over the undo', async () => {
    await mountApp();
    act(() => props().onChannelUpdate({ ...ESPN, logo_id: 41 }, {
      type: 'channel_metadata_update',
      description: 'Updated ESPN: logo',
      changedFields: ['logo_id'],
    }));
    let finishReload!: () => void;
    vi.mocked(api.getChannels).mockImplementationOnce(() => new Promise((resolve) => {
      // Read before the undo: the logo the operator set is still on.
      finishReload = () => resolve(page([{ ...ESPN, logo_id: 41 }]));
    }));
    let reload!: Promise<void>;
    act(() => { reload = props().onChannelsChange!(); });

    await act(async () => { await props().onUndo!(); });
    expect(shownChannel(ESPN.id)?.logo_id).toBe(40);
    await act(async () => { finishReload(); await reload; });

    expect(shownChannel(ESPN.id)?.logo_id).toBe(40);
    expect(props().channelsLoading).toBe(false);
  });

  // Review S3-a. A search reload dropped because an undo wrote while it was
  // in flight must be run again once the undo settles, or the search results
  // never appear: the search effect already counts the term as loaded.
  it('a search reload dropped by an undo runs again once the undo settles', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await mountApp();
      act(() => props().onChannelUpdate({ ...ESPN, logo_id: 41 }, {
        type: 'channel_metadata_update',
        description: 'Updated ESPN: logo',
        changedFields: ['logo_id'],
      }));
      const HIT: Channel = { ...ESPN, id: 12, uuid: 'uuid-12', name: 'ESPN2', channel_number: 6 };
      let finishSearch: (() => void) | undefined;
      // Keyed to the search request, not to call order: App makes other
      // channel reads (the inventory total) whose timing the test does not own.
      vi.mocked(api.getChannels).mockImplementation((params) => {
        if (params?.search === 'espn' && finishSearch === undefined) {
          return new Promise((resolve) => {
            // Read before the undo wrote.
            finishSearch = () => resolve(page([{ ...ESPN, logo_id: 41 }, HIT]));
          });
        }
        return Promise.resolve(page(params?.search === 'espn' ? [ESPN, HIT] : [ESPN]));
      });
      let finishWrite!: () => void;
      vi.mocked(api.updateChannel).mockImplementationOnce(
        () => new Promise((resolve) => { finishWrite = () => resolve({} as Channel); }),
      );

      act(() => props().onChannelSearchChange('espn'));
      await act(async () => { await vi.advanceTimersByTimeAsync(600); });
      const searches = () => vi.mocked(api.getChannels).mock.calls.filter(([params]) => params?.search === 'espn');
      expect(searches()).toHaveLength(1);

      let undoing!: Promise<void>;
      act(() => { undoing = Promise.resolve(props().onUndo()); });
      expect(finishSearch).toBeDefined();
      await act(async () => { finishSearch!(); await vi.advanceTimersByTimeAsync(0); });
      // Dropped while the undo is still writing, and not yet run again.
      expect(shownChannel(HIT.id)).toBeUndefined();
      expect(searches()).toHaveLength(1);

      await act(async () => { finishWrite(); await undoing; await vi.advanceTimersByTimeAsync(0); });

      expect(searches()).toHaveLength(2);
      expect(shownChannel(HIT.id)).toBeDefined();
      expect(shownChannel(ESPN.id)?.logo_id).toBe(40);
      expect(props().channelsLoading).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });
});

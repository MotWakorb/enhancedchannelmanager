/**
 * Bead enhancedchannelmanager-r8wd3: excluded groups leave the
 * "channels without streams" warning.
 *
 * The count and the expand action skip channels in excluded groups, zero hides
 * the alert, the alert hints how many groups are excluded, and an excluded
 * row keeps its "0 streams" badge in a neutral style without the amber row
 * border. Ungrouped channels always count.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, waitFor, act } from '@testing-library/react';
import { ChannelsPane } from './ChannelsPane';
import { NotificationProvider } from '../contexts/NotificationContext';
import type { Channel, ChannelGroup, ChannelListFilterSettings } from '../types';
import { computeMissingStreamsWarning } from '../utils/missingStreamsWarning';

vi.mock('../services/api', async () => {
  const actual = await vi.importActual<typeof import('../services/api')>('../services/api');
  return { ...actual, getStreamWarningExclusions: vi.fn() };
});

import * as api from '../services/api';

const filters: ChannelListFilterSettings = {
  showEmptyGroups: true,
  showNewlyCreatedGroups: true,
  showProviderGroups: true,
  showManualGroups: true,
  showAutoChannelGroups: true,
};

const groups = [
  { id: 12, name: 'Synth Events', channel_count: 2 },
  { id: 13, name: 'Synth News', channel_count: 1 },
] as unknown as ChannelGroup[];

function channel(id: number, groupId: number | null, streams: number[] = []): Channel {
  return {
    id, name: `Synth ${id}`, channel_number: id, channel_group_id: groupId, streams,
    logo_id: null, tvg_id: null, epg_data_id: null, uuid: `uuid-${id}`,
  } as unknown as Channel;
}

const channels = [
  channel(1, 12), channel(2, 12), // excluded group, no streams
  channel(3, 13),                 // counted group, no streams
  channel(4, 13, [55]),           // has a stream
  channel(5, null),               // ungrouped, no streams: always counts
];

function renderPane(list: Channel[] = channels) {
  return render(
    <NotificationProvider>
      <ChannelsPane
        channelGroups={groups}
        channels={list}
        streams={[]}
        providers={[]}
        selectedChannelId={null}
        onChannelSelect={vi.fn()}
        onChannelDrop={vi.fn()}
        onBulkStreamDrop={vi.fn()}
        onDeleteChannel={vi.fn()}
        searchTerm=""
        onSearchChange={vi.fn()}
        selectedGroups={[]}
        onSelectedGroupsChange={vi.fn()}
        loading={false}
        autoRenameChannelNumber={false}
        channelListFilters={filters}
        onChannelListFiltersChange={vi.fn()}
      />
    </NotificationProvider>
  );
}

const alertButton = () => document.querySelector<HTMLButtonElement>('.missing-streams-alert');

beforeEach(() => {
  vi.mocked(api.getStreamWarningExclusions).mockReset();
});

describe('ChannelsPane channels-without-streams warning exclusions (r8wd3)', () => {
  it('counts every channel without streams when nothing is excluded', async () => {
    vi.mocked(api.getStreamWarningExclusions).mockResolvedValue({ groups: [], dropped: [] });
    renderPane();
    await waitFor(() => expect(api.getStreamWarningExclusions).toHaveBeenCalled());
    expect(alertButton()).toHaveTextContent(/^warning4$/);
    expect(alertButton()).not.toHaveTextContent(/excluded/);
  });

  it('skips excluded groups in the count and hints how many are excluded', async () => {
    vi.mocked(api.getStreamWarningExclusions).mockResolvedValue({
      groups: [{ id: 12, name: 'Synth Events' }], dropped: [],
    });
    renderPane();
    await waitFor(() => expect(alertButton()).toHaveTextContent('1 group excluded'));
    // Channels 3 and 5 (ungrouped) remain.
    expect(alertButton()?.textContent).toMatch(/^warning2/);
    expect(alertButton()).toHaveAttribute('title', expect.stringContaining('2 channels without streams (1 group excluded)'));
  });

  it('hides the alert when every channel without streams is excluded', async () => {
    vi.mocked(api.getStreamWarningExclusions).mockResolvedValue({
      groups: [{ id: 12, name: 'Synth Events' }], dropped: [],
    });
    renderPane([channel(1, 12), channel(2, 12), channel(4, 13, [55])]);
    await waitFor(() => expect(api.getStreamWarningExclusions).toHaveBeenCalled());
    await waitFor(() => expect(alertButton()).toBeNull());
  });

  it('re-reads the list when Settings saves it', async () => {
    vi.mocked(api.getStreamWarningExclusions)
      .mockResolvedValueOnce({ groups: [], dropped: [] })
      .mockResolvedValueOnce({ groups: [{ id: 12, name: 'Synth Events' }], dropped: [] });
    renderPane();
    await waitFor(() => expect(alertButton()?.textContent).toMatch(/^warning4$/));
    await act(async () => {
      window.dispatchEvent(new CustomEvent(api.STREAM_WARNING_EXCLUSIONS_CHANGED_EVENT));
    });
    await waitFor(() => expect(alertButton()).toHaveTextContent('1 group excluded'));
  });

  it('counts everything when the list cannot be read', async () => {
    vi.mocked(api.getStreamWarningExclusions).mockRejectedValue(new Error('503'));
    renderPane();
    await waitFor(() => expect(api.getStreamWarningExclusions).toHaveBeenCalled());
    expect(alertButton()?.textContent).toMatch(/^warning4$/);
  });
});

describe('computeMissingStreamsWarning', () => {
  it('counts and expands only the groups that still count', () => {
    const warning = computeMissingStreamsWarning(channels, new Set([12]));
    expect(warning.count).toBe(2);
    expect([...warning.groupIds]).toEqual([13]);
    expect(warning.hasUngrouped).toBe(true);
  });

  it('counts every channel without streams when nothing is excluded', () => {
    const warning = computeMissingStreamsWarning(channels, new Set());
    expect(warning.count).toBe(4);
    expect([...warning.groupIds].sort()).toEqual([12, 13]);
  });

  it('is zero when every channel without streams is excluded', () => {
    const warning = computeMissingStreamsWarning([channel(1, 12), channel(4, 13, [55])], new Set([12]));
    expect(warning).toEqual({ count: 0, groupIds: new Set(), hasUngrouped: false });
  });
});

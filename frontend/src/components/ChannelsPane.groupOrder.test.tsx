/**
 * Channel group order in the Channel Manager (bead enhancedchannelmanager-cajrr).
 *
 * PO decision 2026-12-30: every group move saves Dispatcharr's `sort_order`
 * (the category order IPTV apps show), and ECM lists groups in that order. A
 * failed save puts the previous order back. The renumber dialog stays as an
 * option after a drop. There is a keyboard alternative to dragging (Move Up /
 * Move Down in the group menu) and an explicit Reset. On a Dispatcharr without
 * the feature the controls are disabled with the reason.
 *
 * SCOPE NOTE: a @dnd-kit group drag needs real element rects jsdom does not
 * provide (see ChannelsPane.groupReorderCopy.test.tsx), so the save path is
 * driven here through the keyboard alternative, which shares the drag's save
 * handler (`saveGroupOrder` in ChannelsPane.tsx).
 */
import { afterEach, describe, it, expect, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ChannelsPane } from './ChannelsPane';
import { NotificationProvider } from '../contexts/NotificationContext';
import * as api from '../services/api';
import { HttpError } from '../services/httpClient';
import { compareGroupsForPane, moveGroupInOrder } from './channelGroupOrder';
import type { Channel, ChannelGroup, ChannelGroupCapabilities, ChannelListFilterSettings } from '../types';

const support = (supported: boolean) => ({
  supported,
  reason: supported ? null : 'Saving the channel group order needs Dispatcharr 0.35 or later; this Dispatcharr is 0.34.0.',
  dispatcharr_version: supported ? '0.35.1' : '0.34.0',
  min_dispatcharr_version: '0.35',
});
const SUPPORTED: ChannelGroupCapabilities = { custom_groups: support(true), group_order: support(true) };
const OLD: ChannelGroupCapabilities = { custom_groups: support(true), group_order: support(false) };

// Saved order: Kids (rank 0), News (rank 1), then Sports (unranked) although
// Sports has the lowest channel number.
const GROUPS: ChannelGroup[] = [
  { id: 1, name: 'Synth News', channel_count: 1, sort_order: 1 },
  { id: 2, name: 'Synth Sports', channel_count: 1, sort_order: null },
  { id: 3, name: 'Synth Kids', channel_count: 1, sort_order: 0 },
];

function makeChannel(id: number, number: number, groupId: number): Channel {
  return {
    id, channel_number: number, name: `Synthetic ${id}`, channel_group_id: groupId,
    tvg_id: null, tvc_guide_stationid: null, epg_data_id: null, streams: [],
    stream_profile_id: null, uuid: `uuid-${id}`, logo_id: null,
    auto_created: false, auto_created_by: null, auto_created_by_name: null,
  };
}

const CHANNELS = [makeChannel(11, 500, 1), makeChannel(12, 5, 2), makeChannel(13, 900, 3)];

function makeFilters(): ChannelListFilterSettings {
  return {
    showEmptyGroups: true, showNewlyCreatedGroups: true, showProviderGroups: true,
    showManualGroups: true, showAutoChannelGroups: true,
  };
}

function renderPane(overrides = {}) {
  return render(
    <NotificationProvider>
      <ChannelsPane
        channelGroups={GROUPS}
        channels={CHANNELS}
        streams={[]}
        providers={[]}
        selectedChannelId={null}
        onChannelSelect={vi.fn()}
        onChannelDrop={vi.fn()}
        onBulkStreamDrop={vi.fn()}
        onDeleteChannel={vi.fn()}
        searchTerm=""
        onSearchChange={vi.fn()}
        selectedGroups={[1, 2, 3]}
        onSelectedGroupsChange={vi.fn()}
        loading={false}
        autoRenameChannelNumber={false}
        isEditMode
        selectedChannelIds={new Set<number>()}
        onClearChannelSelection={vi.fn()}
        channelListFilters={makeFilters()}
        onChannelListFiltersChange={vi.fn()}
        {...overrides}
      />
    </NotificationProvider>,
  );
}

function shownOrder(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll('.group-header .group-name'))
    .map(n => n.textContent ?? '')
    .filter(name => name.startsWith('Synth'));
}

async function openMenuOf(container: HTMLElement, name: string) {
  const user = userEvent.setup();
  const header = Array.from(container.querySelectorAll<HTMLElement>('.group-header'))
    .find(h => h.querySelector('.group-name')?.textContent === name)!;
  await user.click(within(header).getByTitle(/group actions/i));
  return user;
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe('group order helpers', () => {
  it('orders by saved rank, then lowest channel number, then id', () => {
    const lowest = (g: ChannelGroup) => ({ 1: 500, 2: 5, 3: 900, 4: null } as Record<number, number | null>)[g.id];
    const groups = [...GROUPS, { id: 4, name: 'Synth Empty', channel_count: 0, sort_order: null }];
    expect([...groups].sort((a, b) => compareGroupsForPane(a, b, lowest)).map(g => g.id)).toEqual([3, 1, 2, 4]);
  });

  it('moves one place and stops at the ends', () => {
    expect(moveGroupInOrder([3, 1, 2], 1, 1)).toEqual([3, 2, 1]);
    expect(moveGroupInOrder([3, 1, 2], 3, -1)).toEqual([3, 1, 2]);
  });
});

describe('ChannelsPane group order', () => {
  it('lists groups in the saved order', () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(SUPPORTED);
    const { container } = renderPane();
    expect(shownOrder(container)).toEqual(['Synth Kids', 'Synth News', 'Synth Sports']);
  });

  it('saves a keyboard move as the shown order, and refreshes the groups', async () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(SUPPORTED);
    const save = vi.spyOn(api, 'saveChannelGroupOrder').mockResolvedValue({ status: 'saved', group_ids: [3, 2, 1] });
    const refresh = vi.fn();
    const { container } = renderPane({ onChannelGroupsChange: refresh });
    await waitFor(() => expect(api.getChannelGroupCapabilities).toHaveBeenCalled());
    const user = await openMenuOf(container, 'Synth News');
    const down = await screen.findByTestId('group-order-move-down');
    await waitFor(() => expect(down).toBeEnabled());
    expect(screen.getByTestId('group-order-immediate-note')).toBeInTheDocument();
    await user.click(down);
    expect(save).toHaveBeenCalledWith([3, 2, 1]);
    expect(shownOrder(container)).toEqual(['Synth Kids', 'Synth Sports', 'Synth News']);
    await waitFor(() => expect(refresh).toHaveBeenCalled());
  });

  it('puts the previous order back when the save fails', async () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(SUPPORTED);
    vi.spyOn(api, 'saveChannelGroupOrder').mockRejectedValue(
      new HttpError('Saving the channel group order needs Dispatcharr 0.35 or later.', 409),
    );
    const { container } = renderPane();
    await waitFor(() => expect(api.getChannelGroupCapabilities).toHaveBeenCalled());
    const user = await openMenuOf(container, 'Synth News');
    const up = await screen.findByTestId('group-order-move-up');
    await waitFor(() => expect(up).toBeEnabled());
    await user.click(up);
    await waitFor(() => expect(shownOrder(container)).toEqual(['Synth Kids', 'Synth News', 'Synth Sports']));
    expect(await screen.findByText(/needs Dispatcharr 0\.35/)).toBeInTheDocument();
  });

  it('disables the moves at the ends', async () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(SUPPORTED);
    const { container } = renderPane();
    await waitFor(() => expect(api.getChannelGroupCapabilities).toHaveBeenCalled());
    await openMenuOf(container, 'Synth Kids');
    await waitFor(() => expect(screen.getByTestId('group-order-move-down')).toBeEnabled());
    expect(screen.getByTestId('group-order-move-up')).toBeDisabled();
  });

  it('disables the order controls with the reason on an older Dispatcharr', async () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(OLD);
    const save = vi.spyOn(api, 'saveChannelGroupOrder');
    const { container } = renderPane();
    await waitFor(() => expect(api.getChannelGroupCapabilities).toHaveBeenCalled());
    await openMenuOf(container, 'Synth News');
    await waitFor(() => expect(screen.getByTestId('group-order-reason')).toHaveTextContent('needs Dispatcharr 0.35'));
    expect(screen.getByTestId('group-order-move-up')).toBeDisabled();
    expect(screen.getByTestId('group-order-move-down')).toBeDisabled();
    expect(screen.getByTestId('group-order-reset')).toBeDisabled();
    expect(save).not.toHaveBeenCalled();
  });

  it('resets the order only after a second, explicit confirmation', async () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(SUPPORTED);
    const reset = vi.spyOn(api, 'resetChannelGroupOrder').mockResolvedValue({ status: 'reset' });
    const refresh = vi.fn();
    const { container } = renderPane({ onChannelGroupsChange: refresh });
    await waitFor(() => expect(api.getChannelGroupCapabilities).toHaveBeenCalled());
    const user = await openMenuOf(container, 'Synth News');
    const first = await screen.findByTestId('group-order-reset');
    await waitFor(() => expect(first).toBeEnabled());
    await user.click(first);
    expect(reset).not.toHaveBeenCalled();
    expect(screen.getByTestId('group-order-reset-warning')).toHaveTextContent('lowest channel number');
    await user.click(screen.getByTestId('group-order-reset-confirm'));
    expect(reset).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(refresh).toHaveBeenCalled());
  });
});

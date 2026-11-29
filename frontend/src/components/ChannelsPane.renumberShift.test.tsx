/**
 * Shift & Renumber never places a displaced channel on a number another
 * channel already holds (bead `enhancedchannelmanager-v3wr1`, defect 2).
 *
 * Renumbering a selection onto a range that other channels occupy offers to
 * shift those channels past the end of the range. It used to shift them to
 * `end + 1, end + 2, ...` without looking at what already sat there, so a
 * routine renumber could manufacture a duplicate. Since the final-state
 * preflight (`ic884.2`) the operator then met it at Apply as a refused commit
 * for a conflict they never knowingly created.
 *
 * The invariant pinned here is not the reproduction: no shifted channel lands
 * on a number held by a channel that is not itself moving, whichever numbers
 * above the range are taken. A number the selection is VACATING is free,
 * because in the final state its holder sits inside the range.
 *
 * Layer: component wiring. The dialog is rendered and driven through its
 * buttons; what is asserted is what `onStageUpdateChannel` received.
 */
import { describe, it, expect, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ChannelsPane } from './ChannelsPane';
import { NotificationProvider } from '../contexts/NotificationContext';
import type { Channel, ChannelGroup, ChannelListFilterSettings } from '../types';

const GROUP_ID = 10;
const groups: ChannelGroup[] = [{ id: GROUP_ID, name: 'Sports', channel_count: 6 }];

function makeFilters(): ChannelListFilterSettings {
  return {
    showEmptyGroups: true,
    showNewlyCreatedGroups: true,
    showProviderGroups: true,
    showManualGroups: true,
    showAutoChannelGroups: true,
  };
}

function makeChannel(id: number, name: string, channelNumber: number): Channel {
  return {
    id,
    channel_number: channelNumber,
    name,
    channel_group_id: GROUP_ID,
    tvg_id: null,
    tvc_guide_stationid: null,
    epg_data_id: null,
    streams: [],
    stream_profile_id: null,
    uuid: `uuid-${id}`,
    logo_id: null,
    auto_created: false,
    auto_created_by: null,
    auto_created_by_name: null,
  };
}

function renderPane(channels: Channel[], selectedIds: number[]) {
  const staged: { channelId: number; data: Partial<Channel> }[] = [];
  render(
    <NotificationProvider>
      <ChannelsPane
        channelGroups={groups}
        channels={channels}
        streams={[]}
        providers={[]}
        selectedChannelId={null}
        onChannelSelect={vi.fn()}
        onChannelUpdate={vi.fn()}
        onChannelDrop={vi.fn()}
        onBulkStreamDrop={vi.fn()}
        onChannelReorder={vi.fn()}
        onCreateChannel={vi.fn()}
        onDeleteChannel={vi.fn()}
        searchTerm=""
        onSearchChange={vi.fn()}
        selectedGroups={[GROUP_ID]}
        onSelectedGroupsChange={vi.fn()}
        loading={false}
        autoRenameChannelNumber={false}
        isEditMode
        selectedChannelIds={new Set(selectedIds)}
        onClearChannelSelection={vi.fn()}
        onStartBatch={vi.fn()}
        onEndBatch={vi.fn()}
        onStageUpdateChannel={(channelId, data) => {
          staged.push({ channelId, data });
        }}
        channelListFilters={makeFilters()}
        onChannelListFiltersChange={vi.fn()}
      />
    </NotificationProvider>,
  );
  return staged;
}

async function shiftAndRenumber(user: ReturnType<typeof userEvent.setup>, start: string) {
  await user.click(screen.getByRole('button', { name: 'Renumber' }));
  const dialog = document.querySelector('.mass-renumber-dialog') as HTMLElement;
  const input = within(dialog).getByLabelText('Starting Channel Number') as HTMLInputElement;
  await user.clear(input);
  await user.type(input, start);
  await user.click(within(dialog).getByRole('button', { name: /Shift & Renumber/ }));
}

/** Final number of every channel: staged value if staged, otherwise its current one. */
function finalNumbers(channels: Channel[], staged: { channelId: number; data: Partial<Channel> }[]) {
  const finals = new Map(channels.map((ch) => [ch.id, ch.channel_number]));
  for (const { channelId, data } of staged) {
    if ('channel_number' in data) finals.set(channelId, data.channel_number ?? null);
  }
  return finals;
}

function duplicatesIn(finals: Map<number, number | null>) {
  const seen = new Map<number, number[]>();
  for (const [id, number] of finals) {
    if (number === null) continue;
    seen.set(number, [...(seen.get(number) ?? []), id]);
  }
  return [...seen.entries()].filter(([, ids]) => ids.length > 1);
}

describe('Shift & Renumber occupancy', () => {
  it('skips a number above the range that another channel already holds', async () => {
    // Renumber Alpha+Bravo onto 3-4. Charlie (3) is displaced; 5 is Delta's.
    const channels = [
      makeChannel(1, 'Alpha', 1),
      makeChannel(2, 'Bravo', 2),
      makeChannel(3, 'Charlie', 3),
      makeChannel(4, 'Delta', 5),
    ];
    const user = userEvent.setup();
    const staged = renderPane(channels, [1, 2]);
    await shiftAndRenumber(user, '3');

    const finals = finalNumbers(channels, staged);
    expect(duplicatesIn(finals)).toEqual([]);
    expect(finals.get(3)).toBe(6);
    expect(finals.get(4)).toBe(5);
    expect(staged.some((s) => s.channelId === 4)).toBe(false);
  });

  it('skips every held number in a run of them, keeping the displaced order', async () => {
    // Selection 1-2 onto 3-4 displaces Charlie (3) and Echo (4); 5 and 6 are held.
    const channels = [
      makeChannel(1, 'Alpha', 1),
      makeChannel(2, 'Bravo', 2),
      makeChannel(3, 'Charlie', 3),
      makeChannel(5, 'Echo', 4),
      makeChannel(4, 'Delta', 5),
      makeChannel(6, 'Foxtrot', 6),
    ];
    const user = userEvent.setup();
    const staged = renderPane(channels, [1, 2]);
    await shiftAndRenumber(user, '3');

    const finals = finalNumbers(channels, staged);
    expect(duplicatesIn(finals)).toEqual([]);
    expect(finals.get(3)).toBe(7);
    expect(finals.get(5)).toBe(8);
  });

  it('uses a number the selection is vacating', async () => {
    // Bravo sits on 5 and moves into the range, so 5 is free for Charlie.
    const channels = [
      makeChannel(1, 'Alpha', 1),
      makeChannel(2, 'Bravo', 5),
      makeChannel(3, 'Charlie', 3),
    ];
    const user = userEvent.setup();
    const staged = renderPane(channels, [1, 2]);
    await shiftAndRenumber(user, '3');

    const finals = finalNumbers(channels, staged);
    expect(duplicatesIn(finals)).toEqual([]);
    expect(finals.get(3)).toBe(5);
  });

  it.each([
    ['just below the start', 30.96, '31'],
    ['just above the end', 32.04, '31'],
  ])(
    'treats an off-grid channel %s as occupying its canonical number (review N1)',
    async (_where, offGrid, start) => {
      // Alpha+Bravo onto 31-32. The off-grid channel shares the tenths slot
      // of 31 or 32, so it is a conflict to shift, not a bystander to land on.
      const channels = [
        makeChannel(1, 'Alpha', 1),
        makeChannel(2, 'Bravo', 2),
        makeChannel(3, 'Charlie', offGrid),
      ];
      const user = userEvent.setup();
      const staged = renderPane(channels, [1, 2]);
      await shiftAndRenumber(user, start);

      const finals = finalNumbers(channels, staged);
      const slots = [...finals.values()]
        .filter((n): n is number => n !== null)
        .map((n) => Math.round(n * 10));
      expect(new Set(slots).size).toBe(slots.length);
      expect(finals.get(3)).toBe(33);
    },
  );

  it('still shifts to end + 1 when nothing holds it', async () => {
    const channels = [
      makeChannel(1, 'Alpha', 1),
      makeChannel(2, 'Bravo', 2),
      makeChannel(3, 'Charlie', 3),
    ];
    const user = userEvent.setup();
    const staged = renderPane(channels, [1, 2]);
    await shiftAndRenumber(user, '3');

    expect(finalNumbers(channels, staged).get(3)).toBe(5);
  });
});

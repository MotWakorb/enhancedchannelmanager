/**
 * Reorder Group applies the automatic rename like every other renumber path
 * (bead `enhancedchannelmanager-v3wr1`, defect 1).
 *
 * It was the ONE channel-number staging path that ignored the
 * `auto_rename_channel_number` setting, so reordering a group left channel
 * numbers and names out of step, silently and only on this route.
 *
 * Layer: pure logic, plus the Apply dialog's rename preview fed from the
 * operations this produces. The dialog itself is reachable only by a @dnd-kit
 * group drag that jsdom cannot drive, so `handleGroupReorderConfirm` calling
 * this helper is wiring no test here exercises; it is a direct call.
 */
import { describe, it, expect } from 'vitest';
import type { Channel, ChannelSnapshot } from '../types';
import type { StagedOperation } from '../types/editMode';
import { groupRenumberUpdates } from './groupReorderRenumber';
import { buildFinalNumberingPlan, deriveAutomaticRenames } from './channelNumberPlan';

function makeChannel(id: number, name: string, channelNumber: number | null): Channel {
  return {
    id,
    channel_number: channelNumber,
    name,
    channel_group_id: 10,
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

const GROUP = [
  makeChannel(1, '101 | ESPN', 101),
  makeChannel(2, '102 | ESPN2', 102),
  makeChannel(3, 'Fox Sports', 103),
];

describe('groupRenumberUpdates', () => {
  it('renames channels whose names carry their number when auto-rename is on', () => {
    expect(groupRenumberUpdates(GROUP, 200, true)).toEqual([
      {
        channelId: 1,
        updates: { channel_number: 200, name: '200 | ESPN' },
        description: 'Renumber "101 | ESPN" → "200 | ESPN" to 200',
      },
      {
        channelId: 2,
        updates: { channel_number: 201, name: '201 | ESPN2' },
        description: 'Renumber "102 | ESPN2" → "201 | ESPN2" to 201',
      },
      {
        // No number in the name: nothing to rewrite.
        channelId: 3,
        updates: { channel_number: 202 },
        description: 'Renumber "Fox Sports" to 202',
      },
    ]);
  });

  it('leaves every name alone when auto-rename is off', () => {
    const staged = groupRenumberUpdates(GROUP, 200, false);
    expect(staged.map((s) => s.updates)).toEqual([
      { channel_number: 200 },
      { channel_number: 201 },
      { channel_number: 202 },
    ]);
  });

  it('skips a channel already on its new number', () => {
    const staged = groupRenumberUpdates(GROUP, 101, true);
    expect(staged).toEqual([]);
  });

  it('lights up the Apply dialog rename preview with no preview change', () => {
    const snapshot = (ch: Channel): ChannelSnapshot => ({
      id: ch.id, channel_number: ch.channel_number, name: ch.name, channel_group_id: 10, streams: [],
    });
    const ops: StagedOperation[] = groupRenumberUpdates(GROUP, 200, true).map((s, i) => ({
      id: `op-${i}`,
      timestamp: 1_700_000_000_000 + i,
      description: s.description,
      apiCall: { type: 'updateChannel', channelId: s.channelId, data: s.updates },
      beforeSnapshot: [snapshot(GROUP.find((ch) => ch.id === s.channelId)!)],
      afterSnapshot: [],
    }));
    const renames = deriveAutomaticRenames(buildFinalNumberingPlan(GROUP, ops));
    expect(renames.map((r) => [r.from, r.to])).toEqual([
      ['101 | ESPN', '200 | ESPN'],
      ['102 | ESPN2', '201 | ESPN2'],
    ]);
  });
});

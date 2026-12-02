/**
 * Checkpoints inside Edit Mode (bead enhancedchannelmanager-62ja6).
 *
 * The History toolbar is rendered only in Edit Mode, and its Undo and Redo were
 * already swapped for staged variants there. "Revert to this checkpoint" was
 * not: it replayed the server history backwards with immediate API calls, so a
 * click in a mode whose whole promise is "nothing is real until Apply" wrote to
 * Dispatcharr, and Discard could not take it back.
 *
 * PO decision 2026-12-02, option (a): in Edit Mode a checkpoint is a snapshot
 * of the STAGED working copy, and reverting to it reverts only the staged
 * working copy. It is field-scoped (decision 2026-09-13): the captured name,
 * number, group and streams win for the captured channels, unrelated pending
 * work is preserved, and the whole reconciliation is one undoable local step.
 * Nothing reaches the server until Apply.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useEditMode } from './useEditMode';
import * as api from '../services/api';
import type { Channel } from '../types';

function makeChannel(id: number, name: string, streams: number[] = []): Channel {
  return {
    id,
    channel_number: id,
    name,
    channel_group_id: 1,
    tvg_id: null,
    tvc_guide_stationid: null,
    epg_data_id: null,
    streams,
    stream_profile_id: null,
    uuid: `uuid-${id}`,
    logo_id: null,
    auto_created: false,
    auto_created_by: null,
    auto_created_by_name: null,
  };
}

const CHANNELS = [makeChannel(1, 'Alpha', [11, 12]), makeChannel(2, 'Bravo', [21])];

/** The fields a checkpoint captures, per channel, in working-copy order. */
function captured(channels: Channel[]) {
  return channels.map(({ id, name, channel_number, channel_group_id, streams }) => ({
    id, name, channel_number, channel_group_id, streams: [...streams],
  }));
}

/**
 * Run bulk-commit operations, in the order sent, over a copy of `server`.
 * What the operator gets is the END state of the plan, so that is what the
 * Apply assertions check rather than the exact operation list.
 */
type WireOperation =
  | { type: 'updateChannel'; channelId: number; data: Partial<Channel> }
  | { type: 'addStreamToChannel' | 'removeStreamFromChannel'; channelId: number; streamId: number }
  | { type: 'reorderChannelStreams'; channelId: number; streamIds: number[] }
  | { type: 'deleteChannel'; channelId: number }
  | { type: 'other' };

function sentOperations(): WireOperation[] {
  return vi.mocked(api.bulkCommit).mock.calls.flatMap(
    ([request]) => request.operations as unknown as WireOperation[],
  );
}

function materialise(server: Channel[], operations: WireOperation[]): Channel[] {
  let channels = server.map((channel) => ({ ...channel, streams: [...channel.streams] }));
  for (const op of operations) {
    const touch = (channelId: number, change: (channel: Channel) => Channel) => {
      channels = channels.map((channel) => (channel.id === channelId ? change(channel) : channel));
    };
    switch (op.type) {
      case 'updateChannel':
        touch(op.channelId, (channel) => ({ ...channel, ...op.data }));
        break;
      case 'addStreamToChannel':
        touch(op.channelId, (channel) => (channel.streams.includes(op.streamId)
          ? channel
          : { ...channel, streams: [...channel.streams, op.streamId] }));
        break;
      case 'removeStreamFromChannel':
        touch(op.channelId, (channel) => ({
          ...channel, streams: channel.streams.filter((id) => id !== op.streamId),
        }));
        break;
      case 'reorderChannelStreams':
        touch(op.channelId, (channel) => ({ ...channel, streams: [...op.streamIds] }));
        break;
      case 'deleteChannel':
        channels = channels.filter((channel) => channel.id !== op.channelId);
        break;
      default:
        break;
    }
  }
  return channels;
}

function setup() {
  const view = renderHook(() =>
    useEditMode({ channels: CHANNELS, onChannelsChange: vi.fn(), operatorKey: 'test#1' }),
  );
  act(() => view.result.current.enterEditMode());
  return view;
}

type View = ReturnType<typeof setup>;

function savePointId(view: View, name: string): string {
  const savePoint = view.result.current.localSavePoints.find((sp) => sp.name === name);
  if (!savePoint) throw new Error(`no checkpoint named ${name}`);
  return savePoint.id;
}

/** Every call that would put something on the server. */
const writes = (): unknown[] => [
  ...vi.mocked(api.updateChannel).mock.calls,
  ...vi.mocked(api.addStreamToChannel).mock.calls,
  ...vi.mocked(api.removeStreamFromChannel).mock.calls,
  ...vi.mocked(api.reorderChannelStreams).mock.calls,
  ...vi.mocked(api.bulkCommit).mock.calls,
];

beforeEach(() => {
  vi.spyOn(api, 'updateChannel').mockResolvedValue({} as Channel);
  vi.spyOn(api, 'addStreamToChannel').mockResolvedValue({} as Channel);
  vi.spyOn(api, 'removeStreamFromChannel').mockResolvedValue({} as Channel);
  vi.spyOn(api, 'reorderChannelStreams').mockResolvedValue({} as Channel);
  vi.spyOn(api, 'bulkCommit').mockResolvedValue({
    success: true,
    operationsApplied: 0,
    operationsFailed: 0,
    errors: [],
    tempIdMap: {},
    groupIdMap: {},
  });
  vi.spyOn(api, 'getChannels').mockResolvedValue({
    results: CHANNELS, next: null, count: CHANNELS.length,
  } as unknown as Awaited<ReturnType<typeof api.getChannels>>);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('reverting to a checkpoint in Edit Mode', () => {
  it('puts the staged working copy back to the checkpoint and writes nothing', () => {
    const view = setup();
    act(() => view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha'));
    act(() => view.result.current.localCreateSavePoint('After rename'));
    const atCheckpoint = captured(view.result.current.displayChannels);

    act(() => {
      view.result.current.stageUpdateChannel(1, { name: 'Alpha 3', channel_number: 7 }, 'Rename and renumber');
      view.result.current.stageUpdateChannel(2, { channel_group_id: 4 }, 'Move Bravo');
      view.result.current.stageRemoveStream(1, 11, 'Remove stream 11');
      view.result.current.stageAddStream(1, 13, 'Add stream 13');
      view.result.current.stageReorderStreams(2, [21], 'Reorder Bravo');
    });
    expect(captured(view.result.current.displayChannels)).not.toEqual(atCheckpoint);

    act(() => { view.result.current.localRevertToSavePoint(savePointId(view, 'After rename')); });

    expect(captured(view.result.current.displayChannels)).toEqual(atCheckpoint);
    expect(writes()).toEqual([]);
  });

  it('is one undoable step, and redo puts the revert back', () => {
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => {
      view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha');
      view.result.current.stageRemoveStream(1, 12, 'Remove stream 12');
    });
    const beforeRevert = captured(view.result.current.displayChannels);
    const countBeforeRevert = view.result.current.stagedOperationCount;

    act(() => { view.result.current.localRevertToSavePoint(savePointId(view, 'Start')); });
    expect(captured(view.result.current.displayChannels)).toEqual(captured(CHANNELS));
    expect(view.result.current.stagedOperationCount).toBe(countBeforeRevert + 1);

    act(() => view.result.current.localUndo());
    expect(captured(view.result.current.displayChannels)).toEqual(beforeRevert);
    expect(view.result.current.stagedOperationCount).toBe(countBeforeRevert);

    act(() => view.result.current.localRedo());
    expect(captured(view.result.current.displayChannels)).toEqual(captured(CHANNELS));
    expect(writes()).toEqual([]);
  });

  it('leaves pending work the checkpoint did not capture alone', () => {
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    let tempId = 0;
    act(() => {
      view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha');
      tempId = view.result.current.stageCreateChannel('Charlie', 30);
      view.result.current.stageSetProfileMembership(5, [2], false, 'Hide Bravo in Kids');
    });

    act(() => { view.result.current.localRevertToSavePoint(savePointId(view, 'Start')); });

    const shown = view.result.current.displayChannels;
    expect(shown.find((channel) => channel.id === 1)?.name).toBe('Alpha');
    // Created after the checkpoint: not a captured channel, so it stays.
    expect(shown.find((channel) => channel.id === tempId)?.name).toBe('Charlie');
    // A staged side effect is not a captured field, so it stays too.
    expect(view.result.current.stagedSideEffects.profileMembership.get('5:2')).toBe(false);
  });

  it('cannot bring back a channel deleted since, says so, and still reverts the rest', () => {
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => {
      view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha');
      view.result.current.stageDeleteChannel(2, 'Delete Bravo');
    });

    let outcome: ReturnType<typeof view.result.current.localRevertToSavePoint> = null;
    act(() => { outcome = view.result.current.localRevertToSavePoint(savePointId(view, 'Start')); });

    expect(outcome).toEqual({ channelsReverted: 1, missingChannelIds: [2] });
    expect(view.result.current.displayChannels.find((channel) => channel.id === 1)?.name).toBe('Alpha');
    expect(view.result.current.displayChannels.some((channel) => channel.id === 2)).toBe(false);
  });

  it('does not point a channel back at a staged group that is no longer staged', () => {
    const view = setup();
    let sportsId = 0;
    act(() => { sportsId = view.result.current.stageCreateGroup('Sports'); });
    act(() => view.result.current.stageUpdateChannel(1, { channel_group_id: sportsId }, 'Move Alpha to Sports'));
    act(() => view.result.current.localCreateSavePoint('In Sports'));
    act(() => view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha'));
    // Undo all three: the rename, the move, and the group itself.
    act(() => view.result.current.localUndo());
    act(() => view.result.current.localUndo());
    act(() => view.result.current.localUndo());
    act(() => view.result.current.stageUpdateChannel(1, { name: 'Alpha 3' }, 'Rename Alpha again'));

    act(() => { view.result.current.localRevertToSavePoint(savePointId(view, 'In Sports')); });

    const alpha = view.result.current.displayChannels.find((channel) => channel.id === 1);
    expect(alpha).toMatchObject({ name: 'Alpha', channel_group_id: 1 });
  });

  it('stages nothing when the working copy already matches the checkpoint', () => {
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    const count = view.result.current.stagedOperationCount;

    let outcome: ReturnType<typeof view.result.current.localRevertToSavePoint> = null;
    act(() => { outcome = view.result.current.localRevertToSavePoint(savePointId(view, 'Start')); });

    expect(outcome).toEqual({ channelsReverted: 0, missingChannelIds: [] });
    expect(view.result.current.stagedOperationCount).toBe(count);
  });

  it('ignores a checkpoint id this session does not hold', () => {
    const view = setup();
    act(() => view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha'));

    let outcome: ReturnType<typeof view.result.current.localRevertToSavePoint> = null;
    act(() => { outcome = view.result.current.localRevertToSavePoint('not-a-checkpoint'); });

    expect(outcome).toBeNull();
    expect(view.result.current.displayChannels.find((channel) => channel.id === 1)?.name).toBe('Alpha 2');
  });
});

describe('Apply and Discard after a checkpoint revert', () => {
  it('Apply sends a plan whose end state is the checkpoint', async () => {
    const view = setup();
    act(() => view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha'));
    act(() => view.result.current.localCreateSavePoint('After rename'));
    const atCheckpoint = captured(view.result.current.displayChannels);
    act(() => {
      view.result.current.stageUpdateChannel(1, { name: 'Alpha 3', channel_number: 7 }, 'Rename and renumber');
      view.result.current.stageRemoveStream(1, 11, 'Remove stream 11');
      view.result.current.stageAddStream(1, 13, 'Add stream 13');
      view.result.current.stageUpdateChannel(2, { channel_group_id: 4 }, 'Move Bravo');
    });
    act(() => { view.result.current.localRevertToSavePoint(savePointId(view, 'After rename')); });
    expect(writes()).toEqual([]);

    await act(async () => { await view.result.current.commit(); });

    const sent = sentOperations();
    expect(sent.length).toBeGreaterThan(0);
    expect(captured(materialise(CHANNELS, sent))).toEqual(atCheckpoint);
    // Nothing went upstream by any route other than the Apply.
    expect(api.updateChannel).not.toHaveBeenCalled();
    expect(api.addStreamToChannel).not.toHaveBeenCalled();
    expect(api.removeStreamFromChannel).not.toHaveBeenCalled();
    expect(api.reorderChannelStreams).not.toHaveBeenCalled();
  });

  it('Discard after a revert leaves the server untouched', () => {
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha'));
    act(() => { view.result.current.localRevertToSavePoint(savePointId(view, 'Start')); });

    act(() => view.result.current.discard());

    expect(writes()).toEqual([]);
    expect(view.result.current.stagedOperationCount).toBe(0);
    expect(view.result.current.localSavePoints).toEqual([]);
  });
});

describe('checkpoint bookkeeping in Edit Mode', () => {
  it('a checkpoint belongs to the session: entering again starts with none', () => {
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    expect(view.result.current.localSavePoints.map((sp) => sp.name)).toEqual(['Start']);

    act(() => view.result.current.exitEditMode());
    act(() => view.result.current.enterEditMode());

    expect(view.result.current.localSavePoints).toEqual([]);
  });

  it('deleting a checkpoint removes it without touching the staged work', () => {
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha'));

    act(() => view.result.current.localDeleteSavePoint(savePointId(view, 'Start')));

    expect(view.result.current.localSavePoints).toEqual([]);
    expect(view.result.current.stagedOperationCount).toBe(1);
  });

  it('flags staged changes made since the latest checkpoint', () => {
    const view = setup();
    expect(view.result.current.localHasChangesSinceSavePoint).toBe(false);
    act(() => view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha'));
    expect(view.result.current.localHasChangesSinceSavePoint).toBe(true);
    act(() => view.result.current.localCreateSavePoint('After rename'));
    expect(view.result.current.localHasChangesSinceSavePoint).toBe(false);
    act(() => view.result.current.stageUpdateChannel(2, { name: 'Bravo 2' }, 'Rename Bravo'));
    expect(view.result.current.localHasChangesSinceSavePoint).toBe(true);
    act(() => view.result.current.localUndo());
    expect(view.result.current.localHasChangesSinceSavePoint).toBe(false);
  });

  it('a revert restores a number the operator had acknowledged as a duplicate with that consent', async () => {
    const view = setup();
    const acknowledgement = { number: 2, occupantChannelIds: [2] };
    act(() => view.result.current.stageUpdateChannel(
      1, { channel_number: 2 }, 'Share 2 with Bravo', { acknowledgedDuplicate: acknowledgement },
    ));
    act(() => view.result.current.localCreateSavePoint('Shared'));
    act(() => view.result.current.stageUpdateChannel(1, { channel_number: 9 }, 'Move Alpha to 9'));

    act(() => { view.result.current.localRevertToSavePoint(savePointId(view, 'Shared')); });
    await act(async () => { await view.result.current.commit(); });

    const numberWrites = sentOperations().filter(
      (op) => op.type === 'updateChannel' && op.channelId === 1 && op.data.channel_number !== undefined,
    );
    expect(numberWrites[numberWrites.length - 1]).toMatchObject({
      data: { channel_number: 2 }, acknowledgedDuplicate: acknowledgement,
    });
  });
});

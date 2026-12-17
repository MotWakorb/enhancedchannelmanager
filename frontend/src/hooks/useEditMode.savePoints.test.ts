/**
 * Checkpoints inside Edit Mode (bead enhancedchannelmanager-62ja6).
 *
 * The History toolbar is rendered only in Edit Mode, and its Undo and Redo were
 * already swapped for staged variants there. "Revert to this checkpoint" was
 * not: it replayed the server history backwards with immediate API calls, so a
 * click in a mode whose whole promise is "nothing is real until Apply" wrote to
 * Dispatcharr, and Discard could not take it back.
 *
 * Policy decision of 2026-12-02, option (a): in Edit Mode a checkpoint is a snapshot
 * of the STAGED working copy, and reverting to it reverts only the staged
 * working copy. It is field-scoped (decision 2026-09-13): the captured name,
 * number, group and streams win for the captured channels, unrelated pending
 * work is preserved, and the whole reconciliation is one undoable local step.
 * Nothing reaches the server until Apply.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act, waitFor } from '@testing-library/react';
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

function setup(onSavePointsDropped?: (count: number) => void) {
  const view = renderHook(() =>
    useEditMode({ channels: CHANNELS, onChannelsChange: vi.fn(), operatorKey: 'test#1', onSavePointsDropped }),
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

    expect(outcome).toEqual({ channelsReverted: 1, missingChannelIds: [2], undoneCreateChannelIds: [], undoneDeleteChannelIds: [], skippedGroupChannelIds: [] });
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

    let outcome: ReturnType<typeof view.result.current.localRevertToSavePoint> = null;
    act(() => { outcome = view.result.current.localRevertToSavePoint(savePointId(view, 'In Sports')); });

    const alpha = view.result.current.displayChannels.find((channel) => channel.id === 1);
    expect(alpha).toMatchObject({ name: 'Alpha', channel_group_id: 1 });
    // Said, not silent (review finding 3).
    expect(outcome).toMatchObject({ skippedGroupChannelIds: [1] });
  });

  it('does not point a channel back at a real group staged for deletion, and says so', async () => {
    // Review finding 2 (probe B). The backend runs the group delete before the
    // channel move, so the move would fail half-way through Apply.
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => view.result.current.stageUpdateChannel(1, { channel_group_id: 2 }, 'Move Alpha to 2'));
    act(() => view.result.current.stageDeleteChannelGroup(1, 'Delete group 1'));

    let outcome: ReturnType<typeof view.result.current.localRevertToSavePoint> = null;
    act(() => { outcome = view.result.current.localRevertToSavePoint(savePointId(view, 'Start')); });
    await act(async () => { await view.result.current.commit(); });

    expect(outcome).toEqual({ channelsReverted: 0, missingChannelIds: [], undoneCreateChannelIds: [], undoneDeleteChannelIds: [], skippedGroupChannelIds: [1] });
    expect(sentOperations().filter((op) => op.type === 'updateChannel')).toEqual([
      expect.objectContaining({ type: 'updateChannel', channelId: 1, data: { channel_group_id: 2 } }),
    ]);
  });

  it('puts back only fields staged since the checkpoint; a stream removal alone needs no reorder', async () => {
    // Mutant M6: dropping the removals must fail this.
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => view.result.current.stageAddStream(1, 13, 'Add stream 13'));

    act(() => { view.result.current.localRevertToSavePoint(savePointId(view, 'Start')); });
    await act(async () => { await view.result.current.commit(); });

    expect(sentOperations()).toEqual([
      { type: 'addStreamToChannel', channelId: 1, streamId: 13 },
      { type: 'removeStreamFromChannel', channelId: 1, streamId: 13 },
    ]);
  });

  it('two reverts in one render stage the compensation once', async () => {
    // Review finding 4 (probe C).
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => view.result.current.stageRemoveStream(1, 11, 'Remove stream 11'));
    const id = savePointId(view, 'Start');

    act(() => {
      view.result.current.localRevertToSavePoint(id);
      view.result.current.localRevertToSavePoint(id);
    });
    expect(view.result.current.stagedOperationCount).toBe(2);
    await act(async () => { await view.result.current.commit(); });

    expect(sentOperations().filter((op) => op.type === 'addStreamToChannel')).toEqual([
      { type: 'addStreamToChannel', channelId: 1, streamId: 11 },
    ]);
  });

  it('stages nothing when the working copy already matches the checkpoint', () => {
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    const count = view.result.current.stagedOperationCount;

    let outcome: ReturnType<typeof view.result.current.localRevertToSavePoint> = null;
    act(() => { outcome = view.result.current.localRevertToSavePoint(savePointId(view, 'Start')); });

    expect(outcome).toEqual({ channelsReverted: 0, missingChannelIds: [], undoneCreateChannelIds: [], undoneDeleteChannelIds: [], skippedGroupChannelIds: [] });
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

  it('does not carry consent given to a different number', async () => {
    // Mutant M21: the consent for 3 must not ride on the write that restores 2.
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => view.result.current.stageUpdateChannel(
      1, { channel_number: 3 }, 'Share 3', { acknowledgedDuplicate: { number: 3, occupantChannelIds: [3] } },
    ));
    act(() => { view.result.current.localRevertToSavePoint(savePointId(view, 'Start')); });

    const staged = view.result.current.displayChannels.find((channel) => channel.id === 1);
    expect(staged?.channel_number).toBe(1);
    await act(async () => { await view.result.current.commit(); });
    const numberWrites = sentOperations().filter(
      (op) => op.type === 'updateChannel' && op.channelId === 1 && op.data.channel_number !== undefined,
    );
    const last = numberWrites[numberWrites.length - 1] as Record<string, unknown>;
    expect(last).toMatchObject({ data: { channel_number: 1 } });
    expect(last.acknowledgedDuplicate).toBeUndefined();
  });
});

describe('only what this session staged since the checkpoint is put back (review finding 1)', () => {
  it('a channel removed on the server, which nothing staged touched, is not reported missing', () => {
    const view = renderHook(
      ({ channels }) => useEditMode({ channels, onChannelsChange: vi.fn(), operatorKey: 'test#1' }),
      { initialProps: { channels: CHANNELS } },
    );
    act(() => view.result.current.enterEditMode());
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha'));
    // Bravo is deleted upstream; the working-copy sync drops it.
    view.rerender({ channels: [CHANNELS[0]] });
    expect(view.result.current.displayChannels.some((channel) => channel.id === 2)).toBe(false);

    let outcome: ReturnType<typeof view.result.current.localRevertToSavePoint> = null;
    act(() => { outcome = view.result.current.localRevertToSavePoint(view.result.current.localSavePoints[0].id); });

    expect(outcome).toEqual({ channelsReverted: 1, missingChannelIds: [], undoneCreateChannelIds: [], undoneDeleteChannelIds: [], skippedGroupChannelIds: [] });
  });

  it('a take-theirs reconcile drops the checkpoints, tells the caller, and Apply sends nothing', async () => {
    // The reviewer's probe A: before the fix a revert here sent
    // updateChannel 1 {channel_number: 1}, updateChannel 2 {name: "Bravo"},
    // removeStream 2 22 and addStream 2 21, overwriting another operator.
    const dropped = vi.fn();
    const view = setup(dropped);
    act(() => view.result.current.localCreateSavePoint('Start'));
    const id = savePointId(view, 'Start');
    act(() => view.result.current.stageUpdateChannel(1, { channel_number: 7 }, 'Move Alpha'));
    const server = [{ ...CHANNELS[0], channel_number: 8 }, { ...CHANNELS[1], name: 'Bravo (theirs)', streams: [22] }];
    vi.mocked(api.getChannels).mockResolvedValue({
      results: server, next: null, count: server.length,
    } as unknown as Awaited<ReturnType<typeof api.getChannels>>);
    act(() => { view.result.current.reconcileNumberingConflicts(
      [{ channelId: 1, choice: 'take-theirs', baselineNumber: 1, serverNumber: 8 }], server); });

    expect(view.result.current.localSavePoints).toEqual([]);
    expect(dropped).toHaveBeenCalledWith(1);
    let outcome: ReturnType<typeof view.result.current.localRevertToSavePoint> = { channelsReverted: -1, missingChannelIds: [], undoneCreateChannelIds: [], undoneDeleteChannelIds: [], skippedGroupChannelIds: [] };
    act(() => { outcome = view.result.current.localRevertToSavePoint(id); });
    expect(outcome).toBeNull();

    await act(async () => { await view.result.current.commit(); });
    expect(sentOperations()).toEqual([]);
  });

  it('a keep-mine reconcile drops the checkpoints too, so Apply sends only the kept change', async () => {
    const dropped = vi.fn();
    const view = setup(dropped);
    act(() => view.result.current.localCreateSavePoint('Start'));
    const id = savePointId(view, 'Start');
    act(() => view.result.current.stageUpdateChannel(1, { channel_number: 7 }, 'Move Alpha'));
    const server = [{ ...CHANNELS[0], channel_number: 8 }, { ...CHANNELS[1], name: 'Bravo (theirs)', streams: [22] }];
    vi.mocked(api.getChannels).mockResolvedValue({
      results: server, next: null, count: server.length,
    } as unknown as Awaited<ReturnType<typeof api.getChannels>>);
    act(() => { view.result.current.reconcileNumberingConflicts(
      [{ channelId: 1, choice: 'keep-mine', baselineNumber: 1, serverNumber: 8 }], server); });
    act(() => { view.result.current.localRevertToSavePoint(id); });

    expect(dropped).toHaveBeenCalledWith(1);
    await act(async () => { await view.result.current.commit(); });
    expect(sentOperations()).toEqual([
      expect.objectContaining({ type: 'updateChannel', channelId: 1, data: { channel_number: 7 } }),
    ]);
  });

  it('a partial Apply drops the checkpoints and tells the caller', async () => {
    const dropped = vi.fn();
    const view = setup(dropped);
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => {
      view.result.current.stageCreateChannel('Charlie', 30);
      view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha');
    });
    vi.mocked(api.bulkCommit).mockImplementation(async (request: api.BulkCommitRequest) => {
      const creates = request.operations.filter((op) => op.type === 'createChannel');
      if (creates.length > 0) {
        return {
          success: true, operationsApplied: creates.length, operationsFailed: 0, errors: [],
          tempIdMap: Object.fromEntries(creates.map((op, index) => [op.tempId as number, 500 + index])),
          groupIdMap: {},
        };
      }
      return {
        success: false, operationsApplied: 0, operationsFailed: request.operations.length,
        errors: [{ operationId: 'op-0-updateChannel', operationType: 'updateChannel', error: 'refused' }],
        tempIdMap: {}, groupIdMap: {}, settledOperationIndexes: [],
      };
    });

    await act(async () => { await view.result.current.commit(); });

    expect(view.result.current.isEditMode).toBe(true);
    expect(view.result.current.localSavePoints).toEqual([]);
    expect(dropped).toHaveBeenCalledWith(1);
  });
});

describe('checkpoint-revert hygiene (bead enhancedchannelmanager-0m06f.3.5)', () => {
  it('reports a channel whose create was undone past the checkpoint (L1)', () => {
    const view = setup();
    let tempId = 0;
    act(() => { tempId = view.result.current.stageCreateChannel('Charlie', 30); });
    act(() => view.result.current.localCreateSavePoint('With Charlie'));
    act(() => view.result.current.localUndo());
    expect(view.result.current.displayChannels.some((channel) => channel.id === tempId)).toBe(false);

    let outcome: ReturnType<typeof view.result.current.localRevertToSavePoint> = null;
    act(() => { outcome = view.result.current.localRevertToSavePoint(savePointId(view, 'With Charlie')); });

    expect(outcome).toEqual({
      channelsReverted: 0,
      missingChannelIds: [],
      undoneCreateChannelIds: [tempId],
      undoneDeleteChannelIds: [],
      skippedGroupChannelIds: [],
    });
  });

  it('reports a channel whose deletion was undone past the checkpoint, and leaves it (L1 mirror)', () => {
    const view = setup();
    act(() => view.result.current.stageDeleteChannel(2, 'Delete Bravo'));
    act(() => view.result.current.localCreateSavePoint('Bravo deleted'));
    act(() => view.result.current.localUndo());

    let outcome: ReturnType<typeof view.result.current.localRevertToSavePoint> = null;
    act(() => { outcome = view.result.current.localRevertToSavePoint(savePointId(view, 'Bravo deleted')); });

    expect(outcome).toMatchObject({ missingChannelIds: [], undoneCreateChannelIds: [], undoneDeleteChannelIds: [2] });
    expect(view.result.current.displayChannels.some((channel) => channel.id === 2)).toBe(true);
  });

  it('keeps duplicate-number consent when the write that gave it was undone past the checkpoint (L2)', async () => {
    const view = setup();
    const acknowledgement = { number: 2, occupantChannelIds: [2] };
    act(() => view.result.current.stageUpdateChannel(
      1, { channel_number: 2 }, 'Share 2 with Bravo', { acknowledgedDuplicate: acknowledgement },
    ));
    act(() => view.result.current.localCreateSavePoint('Shared'));
    act(() => view.result.current.localUndo());
    expect(view.result.current.displayChannels.find((channel) => channel.id === 1)?.channel_number).toBe(1);

    act(() => { view.result.current.localRevertToSavePoint(savePointId(view, 'Shared')); });
    expect(view.result.current.displayChannels.find((channel) => channel.id === 1)?.channel_number).toBe(2);
    await act(async () => { await view.result.current.commit(); });

    const numberWrites = sentOperations().filter(
      (op) => op.type === 'updateChannel' && op.channelId === 1 && op.data.channel_number !== undefined,
    );
    expect(numberWrites[numberWrites.length - 1]).toMatchObject({
      data: { channel_number: 2 }, acknowledgedDuplicate: acknowledgement,
    });
  });

  it('puts back numbers a bulk renumber changed since the checkpoint (mutant M30)', () => {
    const view = setup();
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => view.result.current.stageBulkAssignNumbers([1, 2], 50, 'Renumber from 50'));
    expect(view.result.current.displayChannels.map((channel) => channel.channel_number)).toEqual([50, 51]);

    act(() => { view.result.current.localRevertToSavePoint(savePointId(view, 'Start')); });

    expect(view.result.current.displayChannels.map((channel) => channel.channel_number)).toEqual([1, 2]);
  });

  it('flags a different change made after undoing past the checkpoint, same count (mutant M31)', () => {
    const view = setup();
    act(() => view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha'));
    act(() => view.result.current.localCreateSavePoint('After rename'));
    act(() => view.result.current.localUndo());
    act(() => view.result.current.stageUpdateChannel(2, { name: 'Bravo 2' }, 'Rename Bravo'));

    // One operation staged, as at the checkpoint, but not the same one.
    expect(view.result.current.localHasChangesSinceSavePoint).toBe(true);
  });

  it('an Apply that completes says nothing about the checkpoints it ended (mutant M25)', async () => {
    // The create phase re-bases mid-Apply and drops the checkpoints; the whole
    // Apply then lands and ends the session, so there is nothing to tell.
    const dropped = vi.fn();
    const view = setup(dropped);
    act(() => view.result.current.localCreateSavePoint('Start'));
    act(() => {
      view.result.current.stageCreateChannel('Charlie', 30);
      view.result.current.stageUpdateChannel(1, { name: 'Alpha 2' }, 'Rename Alpha');
    });
    let releaseBatch: () => void = () => {};
    vi.mocked(api.bulkCommit).mockImplementation(async (request: api.BulkCommitRequest) => {
      const creates = request.operations.filter((op) => op.type === 'createChannel');
      if (creates.length > 0) {
        return {
          success: true, operationsApplied: creates.length, operationsFailed: 0, errors: [],
          tempIdMap: Object.fromEntries(creates.map((op, index) => [op.tempId as number, 500 + index])),
          groupIdMap: {}, settledOperationIndexes: creates.map((_, index) => index),
        };
      }
      // Hold the second batch, so the dropped checkpoints are visible to
      // effects while the Apply is still running.
      await new Promise<void>((resolve) => { releaseBatch = resolve; });
      return {
        success: true, operationsApplied: request.operations.length, operationsFailed: 0, errors: [],
        tempIdMap: {}, groupIdMap: {}, settledOperationIndexes: request.operations.map((_, index) => index),
      };
    });

    let applied: Promise<unknown> = Promise.resolve();
    act(() => { applied = view.result.current.commit(); });
    await waitFor(() => expect(view.result.current.localSavePoints).toEqual([]));
    expect(view.result.current.isCommitting).toBe(true);
    await act(async () => { releaseBatch(); await applied; });

    expect(view.result.current.isEditMode).toBe(false);
    expect(dropped).not.toHaveBeenCalled();
  });
});

/**
 * "Also delete the N channels" must not delete channels for a group that will
 * only be hidden (bead `enhancedchannelmanager-hjtln.14`).
 *
 * The Delete Group dialog decides whether a group can be deleted from the M3U
 * settings it loaded when the page opened. An M3U refresh during the editing
 * session can associate the group with an account. ECM then only HIDES the
 * group, and Apply All used to delete its channels anyway.
 *
 * The channel deletes are staged with `withGroupId`, and Apply All asks the
 * server's own association check (a validate-only bulk commit of those
 * operations) before it writes anything. Layer: hook + mocked API module.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useEditMode } from './useEditMode';
import * as api from '../services/api';
import type { Channel } from '../types';

function makeChannel(id: number, name: string, groupId: number | null): Channel {
  return {
    id,
    channel_number: id,
    name,
    channel_group_id: groupId,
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

const SPORTS = 10;
const OTHER = 20;
const CHANNELS = [
  makeChannel(1, 'ESPN', SPORTS),
  makeChannel(2, 'TNT', SPORTS),
  makeChannel(3, 'AMC', OTHER),
];

const HIDE_MESSAGE =
  "Channel group 'Sports' (10) is now associated with M3U account 'Provider', " +
  'so ECM would only hide it, not delete it. Its channels were not deleted.';

type BulkRequest = Parameters<typeof api.bulkCommit>[0];
let bulkCommit: ReturnType<typeof vi.spyOn>;
let wouldHide: boolean;

beforeEach(() => {
  wouldHide = false;
  vi.spyOn(api, 'getChannels').mockResolvedValue({
    results: CHANNELS,
    next: null,
    count: CHANNELS.length,
  } as unknown as Awaited<ReturnType<typeof api.getChannels>>);
  bulkCommit = vi.spyOn(api, 'bulkCommit').mockImplementation(async (request: BulkRequest) => {
    if (request.validateOnly) {
      return {
        success: !wouldHide,
        operationsApplied: 0,
        operationsFailed: 0,
        errors: [],
        tempIdMap: {},
        groupIdMap: {},
        validationPassed: !wouldHide,
        validationIssues: wouldHide
          ? [{ type: 'group_delete_would_hide', severity: 'error', message: HIDE_MESSAGE }]
          : [],
      } as unknown as Awaited<ReturnType<typeof api.bulkCommit>>;
    }
    return {
      success: true,
      operationsApplied: request.operations.length,
      operationsFailed: 0,
      errors: [],
      tempIdMap: {},
      groupIdMap: {},
    } as unknown as Awaited<ReturnType<typeof api.bulkCommit>>;
  });
});

afterEach(() => {
  vi.restoreAllMocks();
});

function setup(onError = vi.fn()) {
  const view = renderHook(() =>
    useEditMode({
      channels: CHANNELS,
      onChannelsChange: vi.fn(),
      onError,
      operatorKey: 'test#1',
    }),
  );
  act(() => view.result.current.enterEditMode());
  return { view, onError };
}

/** What ChannelsPane stages for Delete Group + "Also delete the 2 channels". */
function stageGroupDeleteWithChannels(view: ReturnType<typeof setup>['view']) {
  act(() => {
    view.result.current.startBatch('Delete group "Sports" and 2 channels');
    view.result.current.stageDeleteChannel(1, 'Delete channel "ESPN"', { withGroupId: SPORTS });
    view.result.current.stageDeleteChannel(2, 'Delete channel "TNT"', { withGroupId: SPORTS });
    view.result.current.stageDeleteChannelGroup(SPORTS, 'Delete group "Sports"');
    view.result.current.endBatch();
  });
}

function writeRequests(): BulkRequest[] {
  return bulkCommit.mock.calls
    .map((call: unknown[]) => call[0] as BulkRequest)
    .filter((request: BulkRequest) => !request.validateOnly);
}

function preflightRequests(): BulkRequest[] {
  return bulkCommit.mock.calls
    .map((call: unknown[]) => call[0] as BulkRequest)
    .filter((request: BulkRequest) => request.validateOnly);
}

describe('Edit Mode group delete with its channels', () => {
  it('writes nothing when the group became M3U-associated during the session', async () => {
    const { view, onError } = setup();
    stageGroupDeleteWithChannels(view);
    // An unrelated edit staged alongside.
    act(() => view.result.current.stageUpdateChannel(3, { name: 'AMC HD' }, 'Rename AMC'));
    wouldHide = true;

    let outcome: Awaited<ReturnType<typeof view.result.current.commit>> | undefined;
    await act(async () => {
      outcome = await view.result.current.commit();
    });

    // No channel delete, and nothing else either, was sent for execution.
    expect(writeRequests()).toEqual([]);
    expect(outcome!.success).toBe(false);
    expect(outcome!.operationsApplied).toBe(0);
    expect(outcome!.validationPassed).toBe(false);
    expect(outcome!.validationIssues?.[0].message).toContain("'Sports'");
    expect(outcome!.keepEditing).toBe(true);
    expect(onError).toHaveBeenCalledTimes(1);
    const message = onError.mock.calls[0][0] as string;
    expect(message).toContain('Nothing was applied');
    expect(message).toContain("'Sports'");
    expect(message).toContain('still pending');
    // Every staged change, the unrelated rename included, is still staged:
    // two undo steps (the group delete with its channels, and the rename),
    // and a later Apply sends all four operations.
    expect(view.result.current.isEditMode).toBe(true);
    expect(view.result.current.stagedOperationCount).toBe(2);

    wouldHide = false;
    await act(async () => {
      outcome = await view.result.current.commit();
    });
    expect(outcome!.success).toBe(true);
    const sent = writeRequests().flatMap((request) => request.operations);
    expect(sent).toHaveLength(4);
  });

  it('asks the server about exactly the tagged channel deletes and their group', async () => {
    const { view } = setup();
    stageGroupDeleteWithChannels(view);
    act(() => view.result.current.stageUpdateChannel(3, { name: 'AMC HD' }, 'Rename AMC'));
    wouldHide = true;
    await act(async () => {
      await view.result.current.commit();
    });

    const preflight = preflightRequests();
    expect(preflight).toHaveLength(1);
    expect(preflight[0].operations).toEqual([
      { type: 'deleteChannel', channelId: 1, withGroupId: SPORTS },
      { type: 'deleteChannel', channelId: 2, withGroupId: SPORTS },
      { type: 'deleteChannelGroup', groupId: SPORTS },
    ]);
  });

  it('deletes the channels and the group when the group can still be deleted', async () => {
    const { view } = setup();
    stageGroupDeleteWithChannels(view);
    act(() => view.result.current.stageUpdateChannel(3, { name: 'AMC HD' }, 'Rename AMC'));

    let outcome: Awaited<ReturnType<typeof view.result.current.commit>> | undefined;
    await act(async () => {
      outcome = await view.result.current.commit();
    });

    expect(outcome!.success).toBe(true);
    expect(preflightRequests()).toHaveLength(1);
    const sent = writeRequests().flatMap((request) => request.operations);
    expect(sent).toEqual(expect.arrayContaining([
      { type: 'deleteChannel', channelId: 1, withGroupId: SPORTS },
      { type: 'deleteChannel', channelId: 2, withGroupId: SPORTS },
      { type: 'deleteChannelGroup', groupId: SPORTS },
      expect.objectContaining({ type: 'updateChannel', channelId: 3 }),
    ]));
  });

  it('refuses to apply when the check itself could not run', async () => {
    const { view, onError } = setup();
    stageGroupDeleteWithChannels(view);
    bulkCommit.mockImplementation(async (request: BulkRequest) => {
      if (request.validateOnly) throw new Error('Network down');
      throw new Error('must not be reached');
    });

    let outcome: Awaited<ReturnType<typeof view.result.current.commit>> | undefined;
    await act(async () => {
      outcome = await view.result.current.commit();
    });

    expect(writeRequests()).toEqual([]);
    expect(outcome!.success).toBe(false);
    expect(outcome!.operationsApplied).toBe(0);
    expect(onError.mock.calls[0][0]).toContain('Nothing was applied');
    expect(onError.mock.calls[0][0]).toContain('could not');
    expect(outcome!.keepEditing).toBe(true);
    expect(view.result.current.stagedOperationCount).toBe(1);
  });

  it('makes no extra request when no channel delete rides on a group delete', async () => {
    const { view } = setup();
    act(() => {
      view.result.current.stageDeleteChannel(1, 'Delete channel "ESPN"');
      view.result.current.stageDeleteChannelGroup(SPORTS, 'Delete group "Sports"');
    });
    await act(async () => {
      await view.result.current.commit();
    });
    expect(preflightRequests()).toEqual([]);
    const sent = writeRequests().flatMap((request) => request.operations);
    expect(sent).toContainEqual({ type: 'deleteChannel', channelId: 1 });
  });

  it('undoes and redoes the group delete and its channels as one step, keeping the tag', async () => {
    const { view } = setup();
    stageGroupDeleteWithChannels(view);
    expect(view.result.current.stagedOperationCount).toBe(1);
    expect(view.result.current.displayChannels.map((ch) => ch.id)).toEqual([3]);

    act(() => view.result.current.localUndo());
    expect(view.result.current.stagedOperationCount).toBe(0);
    expect(view.result.current.displayChannels.map((ch) => ch.id).sort()).toEqual([1, 2, 3]);

    act(() => view.result.current.localRedo());
    expect(view.result.current.stagedOperationCount).toBe(1);
    expect(view.result.current.displayChannels.map((ch) => ch.id)).toEqual([3]);

    await act(async () => {
      await view.result.current.commit();
    });
    expect(preflightRequests()).toHaveLength(1);
    const sent = writeRequests().flatMap((request) => request.operations);
    expect(sent).toContainEqual({ type: 'deleteChannel', channelId: 1, withGroupId: SPORTS });
  });
});

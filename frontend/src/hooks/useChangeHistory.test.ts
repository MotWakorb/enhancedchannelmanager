/**
 * Unit tests for useChangeHistory hook.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useChangeHistory } from './useChangeHistory';
import type { Channel, ChangedField, ChannelSnapshot, NewChangeRecord } from '../types';
import { HttpError } from '../services/httpClient';

// Mock the API module
vi.mock('../services/api', () => ({
  updateChannel: vi.fn().mockResolvedValue({}),
  getChannel: vi.fn(),
  addStreamToChannel: vi.fn().mockResolvedValue({}),
  removeStreamFromChannel: vi.fn().mockResolvedValue({}),
  reorderChannelStreams: vi.fn().mockResolvedValue({}),
}));

// Mock ID generator for predictable IDs
vi.mock('../utils/idGenerator', () => ({
  generateId: vi.fn(() => `test-id-${Math.random().toString(36).substr(2, 9)}`),
}));

describe('useChangeHistory', () => {
  const mockChannels: Channel[] = [
    {
      id: 1,
      uuid: 'uuid-1',
      name: 'Channel 1',
      channel_number: 100,
      channel_group_id: 1,
      streams: [1, 2, 3],
      tvg_id: null,
      epg_data_id: null,
      tvc_guide_stationid: null,
      stream_profile_id: null,
      logo_id: null,
      auto_created: false,
      auto_created_by: null,
      auto_created_by_name: null,
    },
    {
      id: 2,
      uuid: 'uuid-2',
      name: 'Channel 2',
      channel_number: 200,
      channel_group_id: 1,
      streams: [4, 5],
      tvg_id: null,
      epg_data_id: null,
      tvc_guide_stationid: null,
      stream_profile_id: null,
      logo_id: null,
      auto_created: false,
      auto_created_by: null,
      auto_created_by_name: null,
    },
  ];

  const mockOnChannelsRestore = vi.fn();
  const mockOnError = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
  });

  describe('initial state', () => {
    it('starts with empty history', () => {
      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );

      expect(result.current.canUndo).toBe(false);
      expect(result.current.canRedo).toBe(false);
      expect(result.current.undoCount).toBe(0);
      expect(result.current.redoCount).toBe(0);
      expect(result.current.hasUnsavedChanges).toBe(false);
      expect(result.current.lastChange).toBeNull();
    });
  });

  describe('initializeBaseline', () => {
    it('sets baseline from channels', () => {
      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );

      act(() => {
        result.current.initializeBaseline(mockChannels);
      });

      // After initialization, history should still be empty
      expect(result.current.undoCount).toBe(0);
      expect(result.current.hasUnsavedChanges).toBe(false);
    });

    // Bead hjtln.4. The baseline is taken once the first channel load has
    // finished, but an operator can already save an edit before then. That
    // edit is on the server, so its entry must stay undoable.
    it('keeps changes and save points recorded before the baseline was taken', async () => {
      const { updateChannel } = await import('../services/api');
      vi.mocked(updateChannel).mockReset().mockResolvedValue({} as Channel);
      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );
      act(() => result.current.createSavePoint('early'));
      act(() => result.current.recordChange({
        type: 'channel_name_update',
        changedFields: ['name'],
        description: 'Renamed during load',
        channelIds: [1],
        before: [{ id: 1, channel_number: 100, name: 'Channel 1', channel_group_id: 1, streams: [] }],
        after: [{ id: 1, channel_number: 100, name: 'Renamed', channel_group_id: 1, streams: [] }],
      }));

      act(() => result.current.initializeBaseline(mockChannels));

      expect(result.current.undoCount).toBe(1);
      expect(result.current.lastChange?.description).toBe('Renamed during load');
      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['early']);
      expect(result.current.hasUnsavedChanges).toBe(true);

      await act(async () => { await result.current.undo(); });
      expect(vi.mocked(updateChannel).mock.calls).toEqual([[1, { name: 'Channel 1' }, undefined]]);
    });
  });

  describe('recordChange', () => {
    it('records a change to history', () => {
      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );

      act(() => {
        result.current.recordChange({
          type: 'channel_name_update',
          changedFields: ['channel_number', 'name'],
          description: 'Changed channel name',
          channelIds: [1],
          before: [{ id: 1, channel_number: 100, name: 'Old Name', channel_group_id: 1, streams: [1, 2, 3] }],
          after: [{ id: 1, channel_number: 100, name: 'New Name', channel_group_id: 1, streams: [1, 2, 3] }],
        });
      });

      expect(result.current.canUndo).toBe(true);
      expect(result.current.undoCount).toBe(1);
      expect(result.current.hasUnsavedChanges).toBe(true);
      expect(result.current.lastChange?.type).toBe('channel_name_update');
    });

    it('clears redo stack on new change', () => {
      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );

      // Record first change
      act(() => {
        result.current.recordChange({
          type: 'channel_name_update',
          changedFields: ['channel_number', 'name'],
          description: 'First change',
          channelIds: [1],
          before: [{ id: 1, channel_number: 100, name: 'Old', channel_group_id: 1, streams: [] }],
          after: [{ id: 1, channel_number: 100, name: 'New', channel_group_id: 1, streams: [] }],
        });
      });

      // Note: Full undo/redo testing would require more complex setup with API mocks
      // For now, we verify the basic recording functionality
      expect(result.current.undoCount).toBe(1);
      expect(result.current.redoCount).toBe(0);
    });

    it('trims history when exceeding max size', () => {
      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );

      // Record more than MAX_HISTORY_SIZE (100) changes
      act(() => {
        for (let i = 0; i < 110; i++) {
          result.current.recordChange({
            type: 'channel_name_update',
            changedFields: ['channel_number', 'name'],
            description: `Change ${i}`,
            channelIds: [1],
            before: [{ id: 1, channel_number: 100, name: `Name ${i}`, channel_group_id: 1, streams: [] }],
            after: [{ id: 1, channel_number: 100, name: `Name ${i + 1}`, channel_group_id: 1, streams: [] }],
          });
        }
      });

      expect(result.current.undoCount).toBe(100);
    });
  });

  describe('createSavePoint', () => {
    it('creates a save point', () => {
      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );

      act(() => {
        result.current.createSavePoint('My Checkpoint');
      });

      expect(result.current.savePoints).toHaveLength(1);
      expect(result.current.savePoints[0].name).toBe('My Checkpoint');
    });

    it('auto-generates name if not provided', () => {
      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );

      act(() => {
        result.current.createSavePoint();
      });

      expect(result.current.savePoints[0].name).toContain('Checkpoint');
    });

    it('marks changes as saved', () => {
      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );

      // Record a change
      act(() => {
        result.current.recordChange({
          type: 'channel_name_update',
          changedFields: ['channel_number', 'name'],
          description: 'Change',
          channelIds: [1],
          before: [{ id: 1, channel_number: 100, name: 'Old', channel_group_id: 1, streams: [] }],
          after: [{ id: 1, channel_number: 100, name: 'New', channel_group_id: 1, streams: [] }],
        });
      });

      expect(result.current.hasUnsavedChanges).toBe(true);

      // Create save point
      act(() => {
        result.current.createSavePoint();
      });

      expect(result.current.hasUnsavedChanges).toBe(false);
    });
  });

  describe('deleteSavePoint', () => {
    it('removes a save point', () => {
      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );

      act(() => {
        result.current.createSavePoint('Test');
      });

      const savePointId = result.current.savePoints[0].id;

      act(() => {
        result.current.deleteSavePoint(savePointId);
      });

      expect(result.current.savePoints).toHaveLength(0);
    });
  });

  describe('clearHistory', () => {
    it('clears all history', () => {
      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );

      // Record changes and create save point
      act(() => {
        result.current.recordChange({
          type: 'channel_name_update',
          changedFields: ['channel_number', 'name'],
          description: 'Change',
          channelIds: [1],
          before: [{ id: 1, channel_number: 100, name: 'Old', channel_group_id: 1, streams: [] }],
          after: [{ id: 1, channel_number: 100, name: 'New', channel_group_id: 1, streams: [] }],
        });
        result.current.createSavePoint();
      });

      // Clear history
      act(() => {
        result.current.clearHistory();
      });

      expect(result.current.undoCount).toBe(0);
      expect(result.current.redoCount).toBe(0);
      expect(result.current.savePoints).toHaveLength(0);
      expect(result.current.hasUnsavedChanges).toBe(false);
    });
  });

  describe('isOperationPending', () => {
    it('flips to true during undo and back to false when settled', async () => {
      const { updateChannel } = await import('../services/api');

      // Slow the API call so we can observe the in-flight state
      let resolveUpdate!: () => void;
      vi.mocked(updateChannel).mockImplementation(
        () => new Promise((resolve) => { resolveUpdate = resolve as () => void; })
      );

      const { result } = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
        })
      );

      // Record a channel_name_update change so undo has something to reverse
      act(() => {
        result.current.recordChange({
          type: 'channel_name_update',
          changedFields: ['channel_number', 'name'],
          description: 'Name change',
          channelIds: [1],
          before: [{ id: 1, channel_number: 100, name: 'Old', channel_group_id: 1, streams: [] }],
          after: [{ id: 1, channel_number: 100, name: 'New', channel_group_id: 1, streams: [] }],
        });
      });

      expect(result.current.isOperationPending).toBe(false);

      // Start the undo without awaiting — observe in-flight state
      act(() => {
        result.current.undo();
      });

      expect(result.current.isOperationPending).toBe(true);

      // Settle the API call and confirm pending clears
      await act(async () => {
        resolveUpdate();
        await Promise.resolve();
      });

      expect(result.current.isOperationPending).toBe(false);
    });
  });
  describe('numbering baselines on undo and redo', () => {
    const conflictMessage = 'Channel was not renumbered: channel 1 is on channel number 150, '
      + 'and this request expected 300. Somebody else changed it.';

    const conflict = () => new HttpError(conflictMessage, 409, {
      message: conflictMessage,
      concurrentNumberChanges: [{ channelId: 1, baselineNumber: 300, serverNumber: 150 }],
    });

    function renumberRecord(): NewChangeRecord {
      return {
        type: 'channel_number_update',
        changedFields: ['channel_number', 'name'],
        description: 'Changed channel number from 100 to 300',
        channelIds: [1],
        before: [{ id: 1, channel_number: 100, name: 'Channel 1', channel_group_id: 1, streams: [] }],
        after: [{ id: 1, channel_number: 300, name: 'Channel 1', channel_group_id: 1, streams: [] }],
      };
    }

    function reorderRecord(): NewChangeRecord {
      return {
        type: 'channel_reorder',
        description: 'Reordered 2 channels starting at 500',
        channelIds: [1, 2],
        before: [
          { id: 1, channel_number: 100, name: 'Channel 1', channel_group_id: 1, streams: [] },
          { id: 2, channel_number: null, name: 'Channel 2', channel_group_id: 1, streams: [] },
        ],
        after: [
          { id: 1, channel_number: 500, name: 'Channel 1', channel_group_id: 1, streams: [] },
          { id: 2, channel_number: 501, name: 'Channel 2', channel_group_id: 1, streams: [] },
        ],
      };
    }

    function renderHistory(onServerChanged = vi.fn()) {
      const rendered = renderHook(() =>
        useChangeHistory({
          channels: mockChannels,
          onChannelsRestore: mockOnChannelsRestore,
          onError: mockOnError,
          onServerChanged,
        })
      );
      return { ...rendered, onServerChanged };
    }

    // What the server holds, read by getChannel and moved by updateChannel.
    let server: Map<number, number | null>;

    beforeEach(async () => {
      const { updateChannel, getChannel } = await import('../services/api');
      server = new Map([[1, 300], [2, 200]]);
      vi.mocked(updateChannel).mockReset().mockImplementation(async (id, data) => {
        if ('channel_number' in data) server.set(id, data.channel_number ?? null);
        return {} as Channel;
      });
      vi.mocked(getChannel).mockReset().mockImplementation(async (id) => (
        { id, channel_number: server.get(id) ?? null } as Channel
      ));
    });

    it('undo of a renumber expects the number the change put the channel on', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(renumberRecord()));

      await act(async () => { await result.current.undo(); });

      expect(updateChannel).toHaveBeenCalledWith(
        1, { channel_number: 100, name: 'Channel 1' }, { expectedNumber: 300 },
      );
    });

    it('redo of a renumber expects the number undo put back', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(renumberRecord()));
      await act(async () => { await result.current.undo(); });
      vi.mocked(updateChannel).mockClear();

      await act(async () => { await result.current.redo(); });

      expect(updateChannel).toHaveBeenCalledWith(
        1, { channel_number: 300, name: 'Channel 1' }, { expectedNumber: 100 },
      );
    });

    function renameRecord(beforeNumber: number, afterNumber: number): NewChangeRecord {
      return {
        type: 'channel_name_update',
        changedFields: ['channel_number', 'name'],
        description: 'Renamed',
        channelIds: [1],
        before: [{ id: 1, channel_number: beforeNumber, name: 'Old', channel_group_id: 1, streams: [] }],
        after: [{ id: 1, channel_number: afterNumber, name: 'New', channel_group_id: 1, streams: [] }],
      };
    }

    it('undo and redo of a pure rename send only the name, so a renumber since cannot block them', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(renameRecord(100, 100)));

      await act(async () => { await result.current.undo(); });
      await act(async () => { await result.current.redo(); });

      expect(vi.mocked(updateChannel).mock.calls).toEqual([
        [1, { name: 'Old' }, undefined],
        [1, { name: 'New' }, undefined],
      ]);
    });

    it('undo of a rename that also moved the number still carries a baseline', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(renameRecord(100, 300)));

      await act(async () => { await result.current.undo(); });

      expect(updateChannel).toHaveBeenCalledWith(
        1, { channel_number: 100, name: 'Old' }, { expectedNumber: 300 },
      );
    });

    it('undo and redo of a range reorder carry each channel\'s recorded number', async () => {
      const { updateChannel } = await import('../services/api');
      server = new Map([[1, 500], [2, 501]]);
      const { result } = renderHistory();
      act(() => result.current.recordChange(reorderRecord()));

      await act(async () => { await result.current.undo(); });
      expect(vi.mocked(updateChannel).mock.calls).toEqual([
        [1, { channel_number: 100 }, { expectedNumber: 500 }],
        [2, { channel_number: null }, { expectedNumber: 501 }],
      ]);

      vi.mocked(updateChannel).mockClear();
      await act(async () => { await result.current.redo(); });
      expect(vi.mocked(updateChannel).mock.calls).toEqual([
        [1, { channel_number: 500 }, { expectedNumber: 100 }],
        [2, { channel_number: 501 }, { expectedNumber: null }],
      ]);
    });

    it('a multi-channel undo reads every channel before it writes any', async () => {
      const { updateChannel, getChannel } = await import('../services/api');
      server = new Map([[1, 500], [2, 501]]);
      const { result } = renderHistory();
      act(() => result.current.recordChange(reorderRecord()));

      await act(async () => { await result.current.undo(); });

      expect(vi.mocked(getChannel).mock.calls.map(([id]) => id)).toEqual([1, 2]);
      const lastRead = Math.max(...vi.mocked(getChannel).mock.invocationCallOrder);
      const firstWrite = Math.min(...vi.mocked(updateChannel).mock.invocationCallOrder);
      expect(lastRead).toBeLessThan(firstWrite);
    });

    it('a multi-channel undo with one moved channel writes nothing and drops the entry', async () => {
      const { updateChannel } = await import('../services/api');
      server = new Map([[1, 500], [2, 777]]);
      const { result, onServerChanged } = renderHistory();
      act(() => result.current.recordChange(reorderRecord()));

      await act(async () => { await result.current.undo(); });

      expect(updateChannel).not.toHaveBeenCalled();
      expect(mockOnError).toHaveBeenCalledWith(expect.stringMatching(
        /channel 2 is on channel number 777, and this step expected 501\. Somebody else changed it/,
      ));
      expect(result.current.undoCount).toBe(0);
      expect(result.current.redoCount).toBe(0);
      expect(onServerChanged).toHaveBeenCalledTimes(1);
    });

    it('a multi-channel redo with one moved channel writes nothing and drops the entry', async () => {
      const { updateChannel } = await import('../services/api');
      server = new Map([[1, 500], [2, 501]]);
      const { result, onServerChanged } = renderHistory();
      act(() => result.current.recordChange(reorderRecord()));
      await act(async () => { await result.current.undo(); });
      server.set(2, 9);
      vi.mocked(updateChannel).mockClear();

      await act(async () => { await result.current.redo(); });

      expect(updateChannel).not.toHaveBeenCalled();
      expect(mockOnError).toHaveBeenCalledWith(expect.stringMatching(
        /channel 2 is on channel number 9, and this step expected no number/,
      ));
      expect(result.current.redoCount).toBe(0);
      expect(onServerChanged).toHaveBeenCalledTimes(1);
    });

    function wideReorder(count: number): NewChangeRecord {
      const ids = Array.from({ length: count }, (_, index) => index + 1);
      return {
        type: 'channel_reorder',
        description: `Reordered ${count} channels`,
        channelIds: ids,
        before: ids.map((id) => ({ id, channel_number: id, name: `Channel ${id}`, channel_group_id: 1, streams: [] })),
        after: ids.map((id) => ({ id, channel_number: 1000 + id, name: `Channel ${id}`, channel_group_id: 1, streams: [] })),
      };
    }

    it('the pre-read runs in parallel, at most eight at a time', async () => {
      const { getChannel } = await import('../services/api');
      const ids = Array.from({ length: 12 }, (_, index) => index + 1);
      server = new Map(ids.map((id) => [id, 1000 + id]));
      let inFlight = 0;
      let mostInFlight = 0;
      vi.mocked(getChannel).mockImplementation(async (id) => {
        inFlight += 1;
        mostInFlight = Math.max(mostInFlight, inFlight);
        await new Promise((resolve) => setTimeout(resolve, 0));
        inFlight -= 1;
        return { id, channel_number: server.get(id) ?? null } as Channel;
      });
      const channels = ids.map((id) => ({ ...mockChannels[0], id, uuid: `uuid-${id}` }));
      const { result } = renderHook(() => useChangeHistory({
        channels, onChannelsRestore: mockOnChannelsRestore, onError: mockOnError,
      }));
      act(() => result.current.recordChange(wideReorder(12)));

      await act(async () => { await result.current.undo(); });

      expect(getChannel).toHaveBeenCalledTimes(12);
      expect(mostInFlight).toBe(8);
    });

    it('a multi-channel step whose channel was deleted upstream writes nothing and drops the entry', async () => {
      const { updateChannel, getChannel } = await import('../services/api');
      server = new Map([[1, 500], [2, 501]]);
      vi.mocked(getChannel).mockImplementation(async (id) => {
        if (id === 2) throw new HttpError('Not found.', 404, 'Not found.');
        return { id, channel_number: server.get(id) ?? null } as Channel;
      });
      const { result, onServerChanged } = renderHistory();
      act(() => result.current.recordChange(reorderRecord()));

      await act(async () => { await result.current.undo(); });

      expect(updateChannel).not.toHaveBeenCalled();
      expect(mockOnError).toHaveBeenCalledWith(expect.stringContaining('channel 2 no longer exists'));
      expect(result.current.undoCount).toBe(0);
      expect(result.current.redoCount).toBe(0);
      expect(onServerChanged).toHaveBeenCalledTimes(1);
    });

    it('the pre-read compares on-grid numbers on the tenths grid, as the server does', async () => {
      const { updateChannel } = await import('../services/api');
      // 500.0 is 500; 501 plus float dust is still the channel number 501.
      server = new Map([[1, 500.0], [2, 501 + 1e-12]]);
      const { result } = renderHistory();
      act(() => result.current.recordChange(reorderRecord()));

      await act(async () => { await result.current.undo(); });

      expect(updateChannel).toHaveBeenCalledTimes(2);
    });

    it('the pre-read compares an off-grid server number exactly, as the server does', async () => {
      // Bead caulm. This used to pass the pre-read (501.04 shares tick 5010
      // with 501) while the server's own check, now exact off the grid, would
      // refuse it. 501.04 is a real two-decimal number someone else set.
      const { updateChannel } = await import('../services/api');
      server = new Map([[1, 500.0], [2, 501.04]]);
      const { result } = renderHistory();
      act(() => result.current.recordChange(reorderRecord()));

      await act(async () => { await result.current.undo(); });

      expect(updateChannel).not.toHaveBeenCalled();
      expect(mockOnError).toHaveBeenCalledWith(expect.stringContaining('channel 2 is on channel number 501.04'));
    });

    it('a single-channel undo leaves the check to the server and makes no read', async () => {
      const { getChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(renumberRecord()));

      await act(async () => { await result.current.undo(); });

      expect(getChannel).not.toHaveBeenCalled();
    });

    it('a dropped undo invalidates every save point taken at or after the dropped entry', async () => {
      // A checkpoint taken just before the dropped entry holds that entry's
      // channel at a number the server no longer has, and reverting to it
      // would undo nothing and then show that number anyway.
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(renumberRecord()));
      act(() => result.current.createSavePoint('after first'));
      act(() => result.current.recordChange(renumberRecord()));
      act(() => result.current.createSavePoint('after second'));
      act(() => result.current.recordChange(renumberRecord()));
      vi.mocked(updateChannel).mockRejectedValueOnce(conflict());

      await act(async () => { await result.current.undo(); });

      expect(result.current.undoCount).toBe(2);
      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['after first']);
      expect(result.current.hasUnsavedChanges).toBe(true);

      vi.mocked(updateChannel).mockRejectedValueOnce(conflict());
      await act(async () => { await result.current.undo(); });

      expect(result.current.undoCount).toBe(1);
      expect(result.current.savePoints).toEqual([]);
      expect(result.current.hasUnsavedChanges).toBe(true);
    });

    it('a successful checkpoint revert restores only the channels it reverted, then reloads', async () => {
      // Channel 2 moved outside this history, so the checkpoint's copy of it
      // is not what the server holds and must not be shown.
      const { updateChannel } = await import('../services/api');
      server = new Map([[1, 300], [2, 250]]);
      const onServerChanged = vi.fn();
      const onChannelsRestore = vi.fn();
      const { result, rerender } = renderHook(
        ({ channels }) => useChangeHistory({ channels, onChannelsRestore, onError: mockOnError, onServerChanged }),
        { initialProps: { channels: mockChannels } },
      );
      act(() => result.current.createSavePoint('start'));
      act(() => result.current.recordChange(renumberRecord()));
      rerender({ channels: [
        { ...mockChannels[0], channel_number: 300 },
        { ...mockChannels[1], channel_number: 250 },
      ] });

      await act(async () => {
        await result.current.revertToSavePoint(result.current.savePoints[0].id);
      });

      expect(updateChannel).toHaveBeenCalledTimes(1);
      const restored = onChannelsRestore.mock.calls[onChannelsRestore.mock.calls.length - 1][0] as Channel[];
      expect(restored.map((ch) => [ch.id, ch.channel_number])).toEqual([[1, 100], [2, 250]]);
      expect(onServerChanged).toHaveBeenCalledTimes(1);
    });

    it('a refused undo shows the server\'s reason, drops the entry, and reloads', async () => {
      const { updateChannel } = await import('../services/api');
      const { result, onServerChanged } = renderHistory();
      act(() => result.current.recordChange(renumberRecord()));
      act(() => result.current.recordChange(renumberRecord()));
      vi.mocked(updateChannel).mockRejectedValueOnce(conflict());

      await act(async () => { await result.current.undo(); });

      expect(mockOnError).toHaveBeenCalledWith(expect.stringContaining(conflictMessage));
      // Neither replayable as recorded nor done: off the undo stack, not on redo.
      expect(result.current.undoCount).toBe(1);
      expect(result.current.redoCount).toBe(0);
      expect(onServerChanged).toHaveBeenCalledTimes(1);
      expect(result.current.isOperationPending).toBe(false);
    });

    it('a refused redo shows the server\'s reason and drops the entry from redo only', async () => {
      const { updateChannel } = await import('../services/api');
      const { result, onServerChanged } = renderHistory();
      act(() => result.current.recordChange(renumberRecord()));
      await act(async () => { await result.current.undo(); });
      vi.mocked(updateChannel).mockRejectedValueOnce(conflict());

      await act(async () => { await result.current.redo(); });

      expect(mockOnError).toHaveBeenCalledWith(expect.stringContaining(conflictMessage));
      expect(result.current.undoCount).toBe(0);
      expect(result.current.redoCount).toBe(0);
      expect(onServerChanged).toHaveBeenCalledTimes(1);
    });

    it('any other undo failure keeps the entry where it was', async () => {
      const { updateChannel } = await import('../services/api');
      const { result, onServerChanged } = renderHistory();
      act(() => result.current.recordChange(renumberRecord()));
      vi.mocked(updateChannel).mockRejectedValueOnce(new HttpError('Internal server error', 500));

      await act(async () => { await result.current.undo(); });

      expect(mockOnError).toHaveBeenCalledWith('Failed to undo: Changed channel number from 100 to 300');
      expect(result.current.undoCount).toBe(1);
      expect(result.current.redoCount).toBe(0);
      expect(onServerChanged).not.toHaveBeenCalled();
    });

    it('a 409 that is not a numbering refusal keeps the entry where it was', async () => {
      const { updateChannel } = await import('../services/api');
      const { result, onServerChanged } = renderHistory();
      act(() => result.current.recordChange(renumberRecord()));
      vi.mocked(updateChannel).mockRejectedValueOnce(new HttpError('Conflict upstream', 409, 'Conflict upstream'));

      await act(async () => { await result.current.undo(); });

      expect(result.current.undoCount).toBe(1);
      expect(onServerChanged).not.toHaveBeenCalled();
    });

    it('a refused checkpoint revert shows the server\'s reason and reloads', async () => {
      const { updateChannel } = await import('../services/api');
      const { result, onServerChanged } = renderHistory();
      act(() => result.current.createSavePoint('start'));
      act(() => result.current.recordChange(renumberRecord()));
      vi.mocked(updateChannel).mockRejectedValueOnce(conflict());

      await act(async () => {
        await result.current.revertToSavePoint(result.current.savePoints[0].id);
      });

      expect(mockOnError).toHaveBeenCalledWith(expect.stringContaining(conflictMessage));
      expect(onServerChanged).toHaveBeenCalledTimes(1);
    });

    function renumberOf(id: number, from: number, to: number): NewChangeRecord {
      return {
        type: 'channel_number_update',
        changedFields: ['channel_number', 'name'],
        description: `Changed channel ${id} from ${from} to ${to}`,
        channelIds: [id],
        before: [{ id, channel_number: from, name: `Channel ${id}`, channel_group_id: 1, streams: [] }],
        after: [{ id, channel_number: to, name: `Channel ${id}`, channel_group_id: 1, streams: [] }],
      };
    }

    it('a checkpoint revert refused partway trims the entries it reverted and the refused one', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(renumberOf(1, 100, 110)));
      act(() => result.current.createSavePoint('one'));
      act(() => result.current.recordChange(renumberOf(1, 110, 120)));
      act(() => result.current.recordChange(renumberOf(2, 200, 210)));
      act(() => result.current.createSavePoint('three'));
      act(() => result.current.recordChange(renumberOf(2, 210, 220)));
      // Reverting to 'one' undoes the last three: 220 -> 210 lands, then the
      // undo of 200 -> 210 is refused, and 110 -> 120 is never attempted.
      vi.mocked(updateChannel)
        .mockImplementationOnce(async () => ({} as Channel))
        .mockRejectedValueOnce(conflict());

      await act(async () => {
        await result.current.revertToSavePoint(result.current.savePoints[0].id);
      });

      expect(vi.mocked(updateChannel).mock.calls.map(([id, data]) => [id, data.channel_number])).toEqual([
        [2, 210], [2, 200],
      ]);
      expect(result.current.undoCount).toBe(2);
      expect(result.current.lastChange?.description).toBe('Changed channel 1 from 110 to 120');
      expect(result.current.redoCount).toBe(0);
      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['one']);
      expect(result.current.hasUnsavedChanges).toBe(true);
    });

    it('a refused revert also invalidates a save point taken just before the refused entry', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(renumberOf(1, 100, 110)));
      act(() => result.current.createSavePoint('one'));
      act(() => result.current.recordChange(renumberOf(1, 110, 120)));
      act(() => result.current.createSavePoint('two'));
      act(() => result.current.recordChange(renumberOf(2, 200, 210)));
      act(() => result.current.recordChange(renumberOf(2, 210, 220)));
      // Reverting to 'one': 220 -> 210 lands, the undo of 200 -> 210 (index 2,
      // taken right after 'two') is refused.
      vi.mocked(updateChannel)
        .mockImplementationOnce(async () => ({} as Channel))
        .mockRejectedValueOnce(conflict());

      await act(async () => {
        await result.current.revertToSavePoint(result.current.savePoints[0].id);
      });

      expect(result.current.undoCount).toBe(2);
      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['one']);
    });

    it('a checkpoint revert refused on its first entry leaves the earlier entries alone', async () => {
      const { updateChannel } = await import('../services/api');
      const { result, onServerChanged } = renderHistory();
      act(() => result.current.createSavePoint('start'));
      act(() => result.current.recordChange(renumberOf(1, 100, 110)));
      act(() => result.current.recordChange(renumberOf(2, 200, 210)));
      vi.mocked(updateChannel).mockRejectedValueOnce(conflict());

      await act(async () => {
        await result.current.revertToSavePoint(result.current.savePoints[0].id);
      });

      expect(result.current.undoCount).toBe(1);
      expect(result.current.lastChange?.description).toBe('Changed channel 1 from 100 to 110');
      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['start']);
      expect(result.current.hasUnsavedChanges).toBe(true);
      expect(onServerChanged).toHaveBeenCalledTimes(1);
    });

    // Bead 1d7g0, item 1: a reload this hook asked for must land before the
    // next step's write, or it can paint the lineup from before that write.
    it('a refused undo stays pending until the reload it asked for has finished', async () => {
      const { updateChannel } = await import('../services/api');
      let finishReload!: () => void;
      const onServerChanged = vi.fn(() => new Promise<void>((resolve) => { finishReload = resolve; }));
      const { result } = renderHistory(onServerChanged);
      act(() => result.current.recordChange(renumberOf(1, 100, 110)));
      act(() => result.current.recordChange(renumberOf(2, 200, 210)));
      vi.mocked(updateChannel).mockRejectedValueOnce(conflict());

      let refused!: Promise<void>;
      act(() => { refused = result.current.undo(); });
      await act(async () => { await vi.waitFor(() => expect(onServerChanged).toHaveBeenCalledTimes(1)); });

      expect(result.current.isOperationPending).toBe(true);
      await act(async () => { await result.current.undo(); });
      expect(updateChannel).toHaveBeenCalledTimes(1);

      await act(async () => { finishReload(); await refused; });
      expect(result.current.isOperationPending).toBe(false);
    });

    it('a successful checkpoint revert stays pending until its reload has finished', async () => {
      let finishReload!: () => void;
      const onServerChanged = vi.fn(() => new Promise<void>((resolve) => { finishReload = resolve; }));
      const { result } = renderHistory(onServerChanged);
      act(() => result.current.createSavePoint('start'));
      act(() => result.current.recordChange(renumberRecord()));

      let reverting!: Promise<void>;
      act(() => { reverting = result.current.revertToSavePoint(result.current.savePoints[0].id); });
      await act(async () => { await vi.waitFor(() => expect(onServerChanged).toHaveBeenCalledTimes(1)); });
      expect(result.current.isOperationPending).toBe(true);

      await act(async () => { finishReload(); await reverting; });
      expect(result.current.isOperationPending).toBe(false);
    });

    // Item 2: a successful revert shows only what the reverted entries wrote,
    // as the oldest of them recorded it, and leaves every other field alone.
    it('a successful revert shows each written field as the oldest reverted entry recorded it', async () => {
      const onChannelsRestore = vi.fn();
      // Channel 1 sat on 100 when the checkpoint was taken; something outside
      // this history moved it to 105, renamed it and regrouped it before the
      // entry below was recorded.
      const { result, rerender } = renderHook(
        ({ channels }) => useChangeHistory({ channels, onChannelsRestore, onError: mockOnError }),
        { initialProps: { channels: mockChannels } },
      );
      act(() => result.current.createSavePoint('start'));
      act(() => result.current.recordChange({
        type: 'channel_reorder',
        description: 'Reordered',
        channelIds: [1],
        before: [{ id: 1, channel_number: 105, name: 'Elsewhere', channel_group_id: 7, streams: [] }],
        after: [{ id: 1, channel_number: 110, name: 'Elsewhere', channel_group_id: 7, streams: [] }],
      }));
      rerender({ channels: [
        { ...mockChannels[0], channel_number: 110, name: 'Elsewhere', channel_group_id: 7 },
        mockChannels[1],
      ] });
      server.set(1, 110);

      await act(async () => {
        await result.current.revertToSavePoint(result.current.savePoints[0].id);
      });

      const restored = onChannelsRestore.mock.calls[onChannelsRestore.mock.calls.length - 1][0] as Channel[];
      expect(restored[0]).toMatchObject({
        id: 1, channel_number: 105, name: 'Elsewhere', channel_group_id: 7, streams: [1, 2, 3],
      });
    });

    // Item 3: once one read has failed the step is lost, so the rest of the
    // pre-read is wasted traffic.
    it('the pre-read stops issuing reads after one fails for a reason other than 404', async () => {
      const { getChannel, updateChannel } = await import('../services/api');
      const ids = Array.from({ length: 12 }, (_, index) => index + 1);
      const pending: (() => void)[] = [];
      vi.mocked(getChannel).mockImplementation((id) => {
        if (id === 1) return Promise.reject(new HttpError('Internal server error', 500));
        return new Promise((resolve) => {
          pending.push(() => resolve({ id, channel_number: 1000 + id } as Channel));
        });
      });
      const channels = ids.map((id) => ({ ...mockChannels[0], id, uuid: `uuid-${id}` }));
      const { result } = renderHook(() => useChangeHistory({
        channels, onChannelsRestore: mockOnChannelsRestore, onError: mockOnError,
      }));
      act(() => result.current.recordChange(wideReorder(12)));

      await act(async () => { await result.current.undo(); });
      // Let every read still in flight finish, and every worker run on.
      await act(async () => {
        pending.splice(0).forEach((resolve) => resolve());
        await new Promise((resolve) => setTimeout(resolve, 0));
      });

      expect(getChannel).toHaveBeenCalledTimes(8);
      expect(updateChannel).not.toHaveBeenCalled();
      expect(result.current.undoCount).toBe(1);
    });

    // Item 4: a channel deleted upstream can never take the step, so the
    // entry must not stay and fail on every press.
    it('a single-channel undo whose channel was deleted upstream drops the entry and reloads', async () => {
      const { updateChannel } = await import('../services/api');
      const { result, onServerChanged } = renderHistory();
      act(() => result.current.recordChange(renumberRecord()));
      vi.mocked(updateChannel).mockRejectedValueOnce(new HttpError('Not found.', 404, 'Not found.'));

      await act(async () => { await result.current.undo(); });

      expect(mockOnError).toHaveBeenCalledWith(expect.stringContaining('no longer exists'));
      expect(result.current.undoCount).toBe(0);
      expect(result.current.redoCount).toBe(0);
      expect(onServerChanged).toHaveBeenCalledTimes(1);
    });

    it('a single-channel redo whose channel was deleted upstream drops the entry from redo', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(renumberRecord()));
      await act(async () => { await result.current.undo(); });
      vi.mocked(updateChannel).mockRejectedValueOnce(new HttpError('Not found.', 404, 'Not found.'));

      await act(async () => { await result.current.redo(); });

      expect(result.current.redoCount).toBe(0);
      expect(result.current.undoCount).toBe(0);
    });

    // Item 5: a save point above the revert target has nothing left to go
    // back to, and must not look valid again once history grows past it.
    it('a successful revert drops every save point above its target', async () => {
      const { result } = renderHistory();
      act(() => result.current.createSavePoint('start'));
      act(() => result.current.recordChange(renumberOf(1, 300, 310)));
      act(() => result.current.createSavePoint('above'));
      act(() => result.current.recordChange(renumberOf(1, 310, 320)));
      server.set(1, 320);

      await act(async () => {
        await result.current.revertToSavePoint(result.current.savePoints[0].id);
      });
      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['start']);
      expect(result.current.hasUnsavedChanges).toBe(false);

      act(() => result.current.recordChange(renumberOf(2, 200, 210)));
      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['start']);
    });
  });

  // Bead hjtln.2. A save point is a position in the undo stack. Once a new
  // change is recorded after an undo, the positions above the old head belong
  // to a line of history that no longer exists, and must not look valid again
  // when the new line grows back past them.
  describe('save points when history branches', () => {
    function renderHistory() {
      return renderHook(() => useChangeHistory({
        channels: mockChannels,
        onChannelsRestore: mockOnChannelsRestore,
        onError: mockOnError,
        onServerChanged: vi.fn(),
      }));
    }

    function renumberOf(id: number, from: number, to: number): NewChangeRecord {
      return {
        type: 'channel_number_update',
        changedFields: ['channel_number', 'name'],
        description: `Changed channel ${id} from ${from} to ${to}`,
        channelIds: [id],
        before: [{ id, channel_number: from, name: `Channel ${id}`, channel_group_id: 1, streams: [] }],
        after: [{ id, channel_number: to, name: `Channel ${id}`, channel_group_id: 1, streams: [] }],
      };
    }

    // A bulk number assignment outside Edit Mode: one entry, several channels.
    function batchRecord(): NewChangeRecord {
      return {
        type: 'channel_reorder',
        description: 'Reordered 2 channels starting at 500',
        channelIds: [1, 2],
        before: [
          { id: 1, channel_number: 100, name: 'Channel 1', channel_group_id: 1, streams: [] },
          { id: 2, channel_number: 200, name: 'Channel 2', channel_group_id: 1, streams: [] },
        ],
        after: [
          { id: 1, channel_number: 500, name: 'Channel 1', channel_group_id: 1, streams: [] },
          { id: 2, channel_number: 501, name: 'Channel 2', channel_group_id: 1, streams: [] },
        ],
      };
    }

    let server: Map<number, number | null>;

    beforeEach(async () => {
      const { updateChannel, getChannel } = await import('../services/api');
      server = new Map([[1, 100], [2, 200]]);
      vi.mocked(updateChannel).mockReset().mockImplementation(async (id, data) => {
        if ('channel_number' in data) server.set(id, data.channel_number ?? null);
        return {} as Channel;
      });
      vi.mocked(getChannel).mockReset().mockImplementation(async (id) => (
        { id, channel_number: server.get(id) ?? null } as Channel
      ));
    });

    /** 'start' at 0, 'after first' at 1, 'after second' at 2; head at 2. */
    function buildTwoCheckpoints(result: { current: ReturnType<typeof useChangeHistory> }) {
      act(() => result.current.createSavePoint('start'));
      act(() => result.current.recordChange(renumberOf(1, 100, 110)));
      act(() => result.current.createSavePoint('after first'));
      act(() => result.current.recordChange(renumberOf(1, 110, 120)));
      act(() => result.current.createSavePoint('after second'));
      server.set(1, 120);
    }

    it('undo then redo, with no new change, keeps every save point', async () => {
      const { result } = renderHistory();
      buildTwoCheckpoints(result);

      await act(async () => { await result.current.undo(); });
      await act(async () => { await result.current.undo(); });
      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['start', 'after first', 'after second']);

      await act(async () => { await result.current.redo(); });
      await act(async () => { await result.current.redo(); });
      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['start', 'after first', 'after second']);
      expect(result.current.hasUnsavedChanges).toBe(false);
    });

    it('undo onto a save point reads as no changes since it', async () => {
      const { result } = renderHistory();
      buildTwoCheckpoints(result);

      await act(async () => { await result.current.undo(); });

      expect(result.current.undoCount).toBe(1);
      expect(result.current.hasUnsavedChanges).toBe(false);
    });

    it('the save point that counts is the highest one at or below the head, not the newest', async () => {
      // A save point created after an undo is appended out of position order.
      const { result } = renderHistory();
      buildTwoCheckpoints(result);
      await act(async () => { await result.current.undo(); });
      act(() => result.current.createSavePoint('again at first'));

      await act(async () => { await result.current.redo(); });

      expect(result.current.undoCount).toBe(2);
      expect(result.current.hasUnsavedChanges).toBe(false);
    });

    it.each([
      ['a single edit', () => renumberOf(2, 200, 210)],
      ['a multi-channel batch', batchRecord],
    ])('undo past save points then %s drops every save point above the new branch', async (_label, record) => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      buildTwoCheckpoints(result);
      await act(async () => { await result.current.undo(); });
      await act(async () => { await result.current.undo(); });

      act(() => result.current.recordChange(record()));
      for (const snapshot of record().after) server.set(snapshot.id, snapshot.channel_number ?? null);

      expect(result.current.undoCount).toBe(1);
      expect(result.current.redoCount).toBe(0);
      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['start']);
      expect(result.current.hasUnsavedChanges).toBe(true);

      // The surviving checkpoint still means what it says: reverting to it
      // undoes exactly the new change.
      vi.mocked(updateChannel).mockClear();
      await act(async () => {
        await result.current.revertToSavePoint(result.current.savePoints[0].id);
      });
      expect(result.current.undoCount).toBe(0);
      expect(vi.mocked(updateChannel).mock.calls.map(([id]) => id).sort()).toEqual(
        record().channelIds.slice().sort(),
      );
    });

    it('a save point at the new head survives the branch; only the ones above it go', async () => {
      const { result } = renderHistory();
      buildTwoCheckpoints(result);
      await act(async () => { await result.current.undo(); });

      act(() => result.current.recordChange(renumberOf(2, 200, 210)));

      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['start', 'after first']);
      expect(result.current.hasUnsavedChanges).toBe(true);
    });

    it('a save point dropped by a branch does not come back as history grows past it', async () => {
      const { result } = renderHistory();
      buildTwoCheckpoints(result);
      await act(async () => { await result.current.undo(); });
      await act(async () => { await result.current.undo(); });

      act(() => result.current.recordChange(renumberOf(2, 200, 210)));
      act(() => result.current.recordChange(renumberOf(2, 210, 220)));
      act(() => result.current.recordChange(renumberOf(2, 220, 230)));

      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['start']);
    });

    it('a change recorded while an undo is in flight drops the save points that held the undone entry', async () => {
      // The history now reads [first, meanwhile]. 'after second' was taken
      // when position 2 held the second change, which is undone.
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      buildTwoCheckpoints(result);
      let finishWrite!: () => void;
      vi.mocked(updateChannel).mockImplementationOnce(
        () => new Promise((resolve) => { finishWrite = () => resolve({} as Channel); }),
      );

      let undoing!: Promise<void>;
      act(() => { undoing = result.current.undo(); });
      act(() => result.current.recordChange(renumberOf(2, 200, 210)));
      await act(async () => { finishWrite(); await undoing; });

      expect(result.current.undoCount).toBe(2);
      expect(result.current.savePoints.map((sp) => sp.name)).toEqual(['start', 'after first']);
      expect(result.current.hasUnsavedChanges).toBe(true);
    });
  });

  describe('Edit Channel modal changes (channel_metadata_update)', () => {
    const modalBefore: ChannelSnapshot = {
      id: 1, channel_number: 100, name: 'Channel 1', channel_group_id: 1, streams: [1, 2, 3],
      logo_id: 4, tvg_id: 'old.tvg', tvc_guide_stationid: null, epg_data_id: 9, stream_profile_id: null,
    };

    /**
     * A modal save. `after` is what the PATCH response holds; `submitted` is
     * what the operator changed, and defaults to every field `after` sets.
     */
    function modalRecord(
      after: Partial<ChannelSnapshot>,
      submitted: ChangedField[] = Object.keys(after) as ChangedField[],
    ): NewChangeRecord {
      return {
        type: 'channel_metadata_update',
        description: 'Updated Channel 1',
        channelIds: [1],
        changedFields: submitted,
        before: [modalBefore],
        after: [{ ...modalBefore, ...after }],
      };
    }

    function renderHistory() {
      return renderHook(() => useChangeHistory({
        channels: mockChannels,
        onChannelsRestore: mockOnChannelsRestore,
        onError: mockOnError,
      }));
    }

    beforeEach(async () => {
      const { updateChannel } = await import('../services/api');
      vi.mocked(updateChannel).mockReset().mockResolvedValue({} as Channel);
    });

    it('undo writes back only the fields the modal changed, with no baseline when the number stayed', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(modalRecord({ logo_id: 5, tvg_id: 'new.tvg' })));

      await act(async () => { await result.current.undo(); });

      expect(vi.mocked(updateChannel).mock.calls).toEqual([
        [1, { logo_id: 4, tvg_id: 'old.tvg' }, undefined],
      ]);
      expect(result.current.undoCount).toBe(0);
      expect(result.current.redoCount).toBe(1);
    });

    it('redo writes the changed fields forward again', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(modalRecord({ epg_data_id: null, stream_profile_id: 3 })));
      await act(async () => { await result.current.undo(); });
      vi.mocked(updateChannel).mockClear();

      await act(async () => { await result.current.redo(); });

      expect(vi.mocked(updateChannel).mock.calls).toEqual([
        [1, { epg_data_id: null, stream_profile_id: 3 }, undefined],
      ]);
    });

    it('undo of a modal change that moved the number carries the number the change left it on', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(modalRecord({ channel_number: 250, name: 'Renamed' })));

      await act(async () => { await result.current.undo(); });

      expect(updateChannel).toHaveBeenCalledWith(
        1, { channel_number: 100, name: 'Channel 1' }, { expectedNumber: 250 },
      );
    });

    it('a refused undo of a modal renumber drops the entry like any refused numbering undo', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(modalRecord({ channel_number: 250 })));
      vi.mocked(updateChannel).mockRejectedValueOnce(new HttpError('moved', 409, {
        message: 'moved',
        concurrentNumberChanges: [{ channelId: 1, baselineNumber: 250, serverNumber: 7 }],
      }));

      await act(async () => { await result.current.undo(); });

      expect(result.current.undoCount).toBe(0);
      expect(result.current.redoCount).toBe(0);
    });

    it('the optimistic undo view shows the modal fields put back', async () => {
      const { result } = renderHistory();
      act(() => result.current.recordChange(modalRecord({ logo_id: 5 })));

      await act(async () => { await result.current.undo(); });

      const shown = mockOnChannelsRestore.mock.calls[0][0] as Channel[];
      expect(shown[0]).toMatchObject({ id: 1, logo_id: 4 });
    });

    // Review B1. `after` is the PATCH response, so it also carries whatever
    // changed on the server since the list loaded. Only what the operator
    // submitted is theirs to undo.
    it('undo leaves a number the server changed alone when the operator edited only the logo', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(modalRecord({ logo_id: 5, channel_number: 107 }, ['logo_id'])));

      await act(async () => { await result.current.undo(); });

      expect(vi.mocked(updateChannel).mock.calls).toEqual([[1, { logo_id: 4 }, undefined]]);
      const shown = mockOnChannelsRestore.mock.calls[0][0] as Channel[];
      expect(shown[0].channel_number).toBe(100);
    });

    it('redo writes only the submitted fields too', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(modalRecord({ tvg_id: 'new.tvg', epg_data_id: 31 }, ['tvg_id'])));
      await act(async () => { await result.current.undo(); });
      vi.mocked(updateChannel).mockClear();

      await act(async () => { await result.current.redo(); });

      expect(vi.mocked(updateChannel).mock.calls).toEqual([[1, { tvg_id: 'new.tvg' }, undefined]]);
    });

    it('a modal entry that did not record what was submitted writes nothing and keeps the entry', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      // The types require changedFields on a modal entry; this builds one
      // without it anyway, to pin the runtime guard behind that rule.
      const { changedFields: _submitted, ...record } = modalRecord({ logo_id: 5 });
      expect(_submitted).toEqual(['logo_id']);
      act(() => result.current.recordChange(record as unknown as NewChangeRecord));

      await act(async () => { await result.current.undo(); });

      expect(updateChannel).not.toHaveBeenCalled();
      expect(mockOnError).toHaveBeenCalledWith('Failed to undo: Updated Channel 1');
      expect(result.current.undoCount).toBe(1);
    });

    // Review S1. A logo, EPG entry or profile deleted since cannot be put
    // back, and the entry must not fail on every press.
    it('undo whose logo was deleted upstream drops the entry and names the logo', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(modalRecord({ logo_id: 5 })));
      vi.mocked(updateChannel).mockRejectedValueOnce(new HttpError(
        'logo_id: Invalid pk "4" - object does not exist.', 400,
        'logo_id: Invalid pk "4" - object does not exist.',
      ));

      await act(async () => { await result.current.undo(); });

      expect(mockOnError).toHaveBeenCalledWith(
        'Could not undo "Updated Channel 1": The logo it restores no longer exists. It was removed from the undo history.',
      );
      expect(result.current.undoCount).toBe(0);
      expect(result.current.redoCount).toBe(0);
    });

    it('redo whose EPG entry was deleted upstream drops the entry and names the EPG entry', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(modalRecord({ epg_data_id: 31 })));
      await act(async () => { await result.current.undo(); });
      vi.mocked(updateChannel).mockRejectedValueOnce(new HttpError(
        'epg_data_id: Invalid pk "31" - object does not exist.', 400,
        'epg_data_id: Invalid pk "31" - object does not exist.',
      ));

      await act(async () => { await result.current.redo(); });

      expect(mockOnError).toHaveBeenCalledWith(expect.stringContaining('The EPG entry it applies no longer exists.'));
      expect(result.current.redoCount).toBe(0);
    });

    it('a 400 that names a field this step did not write keeps the entry', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(modalRecord({ logo_id: 5 })));
      vi.mocked(updateChannel).mockRejectedValueOnce(new HttpError(
        'stream_profile_id: Invalid pk "2" - object does not exist.', 400,
        'stream_profile_id: Invalid pk "2" - object does not exist.',
      ));

      await act(async () => { await result.current.undo(); });

      expect(mockOnError).toHaveBeenCalledWith('Failed to undo: Updated Channel 1');
      expect(result.current.undoCount).toBe(1);
    });
  });

  describe('refusals and in-flight records (review S2, N1)', () => {
    function renderHistory(onServerChanged = vi.fn()) {
      const rendered = renderHook(() => useChangeHistory({
        channels: mockChannels,
        onChannelsRestore: mockOnChannelsRestore,
        onError: mockOnError,
        onServerChanged,
      }));
      return { ...rendered, onServerChanged };
    }

    const rename: NewChangeRecord = {
      type: 'channel_name_update',
      description: 'Renamed',
      channelIds: [1],
      changedFields: ['name'],
      before: [{ id: 1, channel_number: 100, name: 'Old', channel_group_id: 1, streams: [] }],
      after: [{ id: 1, channel_number: 100, name: 'New', channel_group_id: 1, streams: [] }],
    };

    beforeEach(async () => {
      const api = await import('../services/api');
      vi.mocked(api.updateChannel).mockReset().mockResolvedValue({} as Channel);
      vi.mocked(api.removeStreamFromChannel).mockReset().mockResolvedValue({} as Channel);
    });

    it('undo of an inline rename leaves a number the server moved since alone', async () => {
      // Review B1 for the inline editor: the response carries a renumber
      // somebody else made after the list loaded. The operator only renamed.
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange({
        ...rename,
        after: [{ ...rename.after[0], channel_number: 107 }],
      }));

      await act(async () => { await result.current.undo(); });

      expect(vi.mocked(updateChannel).mock.calls).toEqual([[1, { name: 'Old' }, undefined]]);
    });

    it('a bare proxy 404 is an ordinary failure: the entry stays and nothing reloads', async () => {
      const { updateChannel } = await import('../services/api');
      const { result, onServerChanged } = renderHistory();
      act(() => result.current.recordChange(rename));
      // What `httpClient` builds from a non-JSON 404 body: no detail.
      vi.mocked(updateChannel).mockRejectedValueOnce(new HttpError('Not Found', 404));

      await act(async () => { await result.current.undo(); });

      expect(mockOnError).toHaveBeenCalledWith('Failed to undo: Renamed');
      expect(result.current.undoCount).toBe(1);
      expect(onServerChanged).not.toHaveBeenCalled();
    });

    it('a stream step refused partway says part of it may already have been applied', async () => {
      const { removeStreamFromChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange({
        type: 'stream_add',
        description: 'Added streams to 2 channels',
        channelIds: [1, 2],
        before: [
          { id: 1, channel_number: 100, name: 'Channel 1', channel_group_id: 1, streams: [] },
          { id: 2, channel_number: 200, name: 'Channel 2', channel_group_id: 1, streams: [] },
        ],
        after: [
          { id: 1, channel_number: 100, name: 'Channel 1', channel_group_id: 1, streams: [9] },
          { id: 2, channel_number: 200, name: 'Channel 2', channel_group_id: 1, streams: [8] },
        ],
      }));
      vi.mocked(removeStreamFromChannel)
        .mockResolvedValueOnce({} as Channel)
        .mockRejectedValueOnce(new HttpError('Not found.', 404, 'Not found.'));

      await act(async () => { await result.current.undo(); });

      expect(removeStreamFromChannel).toHaveBeenCalledTimes(2);
      expect(mockOnError).toHaveBeenCalledWith(
        'Could not undo "Added streams to 2 channels": A channel or stream it changes no longer exists. '
        + 'Part of it may already have been applied. It was removed from the undo history.',
      );
      expect(result.current.undoCount).toBe(0);
    });

    it('a change recorded while an undo is in flight survives that undo', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(rename));
      let finishWrite!: () => void;
      vi.mocked(updateChannel).mockImplementationOnce(
        () => new Promise((resolve) => { finishWrite = () => resolve({} as Channel); }),
      );

      let undoing!: Promise<void>;
      act(() => { undoing = result.current.undo(); });
      act(() => result.current.recordChange({ ...rename, description: 'Recorded meanwhile' }));
      await act(async () => { finishWrite(); await undoing; });

      expect(result.current.undoCount).toBe(1);
      expect(result.current.lastChange?.description).toBe('Recorded meanwhile');
      // A newer change ends the redo line, as recording one always does.
      expect(result.current.redoCount).toBe(0);
    });

    it('a change recorded while a redo is in flight survives that redo', async () => {
      const { updateChannel } = await import('../services/api');
      const { result } = renderHistory();
      act(() => result.current.recordChange(rename));
      await act(async () => { await result.current.undo(); });
      let finishWrite!: () => void;
      vi.mocked(updateChannel).mockImplementationOnce(
        () => new Promise((resolve) => { finishWrite = () => resolve({} as Channel); }),
      );

      let redoing!: Promise<void>;
      act(() => { redoing = result.current.redo(); });
      act(() => result.current.recordChange({ ...rename, description: 'Recorded meanwhile' }));
      await act(async () => { finishWrite(); await redoing; });

      expect(result.current.undoCount).toBe(2);
      // The redo's write landed last, so it is the newest entry.
      expect(result.current.lastChange?.description).toBe('Renamed');
      expect(result.current.redoCount).toBe(0);
    });
  });
});

/**
 * Bead ppx8o: Apply All and the Dispatcharr backup taken before a bulk edit of
 * 50 or more channels.
 *
 *   - Every request of one Apply All carries the whole session's channel
 *     count, so the backend takes one backup for the session even when the
 *     first request is small.
 *   - The override is sent only when the operator chose it.
 *   - A backup refusal leaves everything staged and is told apart from an
 *     ordinary failure.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useEditMode } from './useEditMode';
import * as api from '../services/api';
import { HttpError } from '../services/httpClient';
import type { Channel } from '../types';

function makeChannel(id: number): Channel {
  return {
    id, channel_number: id, name: `Synthetic ${id}`, channel_group_id: null, tvg_id: null,
    tvc_guide_stationid: null, epg_data_id: null, streams: [], stream_profile_id: null,
    uuid: `uuid-${id}`, logo_id: null, auto_created: false, auto_created_by: null, auto_created_by_name: null,
  };
}

const CHANNELS = Array.from({ length: 3 }, (_, i) => makeChannel(i + 1));
const CLEAN = {
  success: true, operationsApplied: 3, operationsFailed: 0, partial: false,
  errors: [], tempIdMap: {}, groupIdMap: {},
} as unknown as Awaited<ReturnType<typeof api.bulkCommit>>;

beforeEach(() => {
  vi.spyOn(api, 'getChannels').mockResolvedValue({
    results: CHANNELS, next: null, count: CHANNELS.length,
  } as unknown as Awaited<ReturnType<typeof api.getChannels>>);
});

afterEach(() => {
  vi.restoreAllMocks();
});

function setupWithEdits() {
  const view = renderHook(() =>
    useEditMode({ channels: CHANNELS, onChannelsChange: vi.fn(), operatorKey: 'test#1' }),
  );
  act(() => view.result.current.enterEditMode());
  act(() => {
    for (const channel of CHANNELS) {
      view.result.current.stageUpdateChannel(channel.id, { name: `Renamed ${channel.id}` }, 'Rename');
    }
  });
  return view;
}

describe('Apply All and the Dispatcharr backup', () => {
  it('sends the session channel count and no override by default', async () => {
    const spy = vi.spyOn(api, 'bulkCommit').mockResolvedValue(CLEAN);
    const view = setupWithEdits();
    await act(async () => {
      await view.result.current.commit();
    });
    const body = spy.mock.calls[0][0];
    expect(body.sessionChannelCount).toBe(3);
    expect(body).not.toHaveProperty('proceedWithoutDispatcharrBackup');
  });

  it('sends the override only when asked', async () => {
    const spy = vi.spyOn(api, 'bulkCommit').mockResolvedValue(CLEAN);
    const view = setupWithEdits();
    await act(async () => {
      await view.result.current.commit(undefined, { proceedWithoutDispatcharrBackup: true });
    });
    expect(spy.mock.calls[0][0].proceedWithoutDispatcharrBackup).toBe(true);
  });

  it('a failed backup leaves everything staged and says why', async () => {
    const detail = {
      code: 'dispatcharr_backup_failed',
      message: 'The bulk channel edit (60 channels) was not started: ECM could not take a Dispatcharr backup first.',
      reason: 'Dispatcharr reported that the backup failed.',
      override: 'proceedWithoutDispatcharrBackup',
    };
    vi.spyOn(api, 'bulkCommit').mockRejectedValue(new HttpError(detail.message, 409, detail));
    const view = setupWithEdits();
    let outcome: Awaited<ReturnType<typeof view.result.current.commit>> | undefined;
    await act(async () => {
      outcome = await view.result.current.commit();
    });
    expect(outcome!.success).toBe(false);
    expect(outcome!.keepEditing).toBe(true);
    expect(outcome!.outcomeUnknown).toBeFalsy();
    expect(outcome!.dispatcharrBackupFailure).toEqual({ message: detail.message, reason: detail.reason });
    expect(view.result.current.stagedOperationCount).toBe(3);
  });
});

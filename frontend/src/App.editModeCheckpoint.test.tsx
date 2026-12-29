/**
 * "Revert to this checkpoint" through the App wiring (bead
 * enhancedchannelmanager-62ja6).
 *
 * The History toolbar is rendered only in Edit Mode. Undo and Redo there were
 * already the staged `localUndo` / `localRedo`; the checkpoint controls were
 * still the server history's, so Revert replayed recorded changes backwards
 * with immediate PATCHes underneath staged work. Policy decision of 2026-12-02: in
 * Edit Mode the checkpoint controls act on the staged working copy only, and
 * nothing reaches the server until Apply.
 */
import type { ReactNode } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChannelManagerTabProps } from './components/tabs/ChannelManagerTab';
import type { BulkCommitRequest } from './services/api';
import type { Channel } from './types';
import * as api from './services/api';

const testState = vi.hoisted(() => ({
  channelManagerProps: null as ChannelManagerTabProps | null,
  exitDialogProps: null as Record<string, unknown> | null,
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
    EditModeExitDialog: (props: Record<string, unknown>) => {
      testState.exitDialogProps = props;
      if (!props.isOpen) return null;
      return (
        <div>
          <button onClick={() => void (props.onApply as () => Promise<void>)()}>Apply</button>
          <button onClick={() => (props.onDiscard as () => void)()}>Discard</button>
        </div>
      );
    },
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
    getChannel: vi.fn(),
    updateChannel: vi.fn(),
    addStreamToChannel: vi.fn(),
    removeStreamFromChannel: vi.fn(),
    reorderChannelStreams: vi.fn(),
    bulkCommit: vi.fn(),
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

/** Every call that would put something on the server. */
const upstreamWrites = (): unknown[] => [
  ...vi.mocked(api.updateChannel).mock.calls,
  ...vi.mocked(api.addStreamToChannel).mock.calls,
  ...vi.mocked(api.removeStreamFromChannel).mock.calls,
  ...vi.mocked(api.reorderChannelStreams).mock.calls,
  ...vi.mocked(api.bulkCommit).mock.calls,
];

async function mountApp() {
  window.history.replaceState({}, '', '#channel-manager');
  render(<App />);
  await waitFor(() => expect(shownChannel(ESPN.id)).toBeDefined());
  await waitFor(() => expect(props().channelsLoading).toBe(false));
  await act(async () => {});
}

async function enterEditMode() {
  const editButton = await screen.findByRole('button', { name: /edit mode/i });
  await waitFor(() => expect(editButton).toBeEnabled());
  fireEvent.click(editButton);
  await waitFor(() => expect(props().isEditMode).toBe(true));
}

/** The alerts that said checkpoints were removed. */
function checkpointAlerts(alert: ReturnType<typeof vi.fn>): string[] {
  return alert.mock.calls.map(([message]) => String(message)).filter((message) => /checkpoints? (was|were) removed/.test(message));
}

function checkpointId(name: string): string {
  const checkpoint = props().savePoints.find((sp) => sp.name === name);
  if (!checkpoint) throw new Error(`no checkpoint named ${name}`);
  return checkpoint.id;
}

describe('App: Revert to this checkpoint in Edit Mode', () => {
  beforeEach(() => {
    sessionStorage.clear();
    testState.channelManagerProps = null;
    testState.exitDialogProps = null;
    vi.mocked(api.getChannels).mockReset().mockResolvedValue(page([ESPN]));
    vi.mocked(api.getChannel).mockReset().mockResolvedValue(ESPN);
    vi.mocked(api.updateChannel).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.addStreamToChannel).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.removeStreamFromChannel).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.reorderChannelStreams).mockReset().mockResolvedValue({} as Channel);
    vi.mocked(api.bulkCommit).mockReset().mockImplementation(async (request: BulkCommitRequest) => ({
      success: true,
      operationsApplied: request.operations.length,
      operationsFailed: 0,
      errors: [],
      tempIdMap: {},
      groupIdMap: {},
    }));
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('reverts the staged working copy and writes nothing to the server', async () => {
    await mountApp();
    await enterEditMode();

    act(() => props().onCreateSavePoint('Before rename'));
    act(() => props().onStageUpdateChannel(ESPN.id, { name: 'ESPN HD', channel_number: 50 }, 'Rename ESPN'));
    expect(shownChannel(ESPN.id)).toMatchObject({ name: 'ESPN HD', channel_number: 50 });

    await act(async () => { await props().onRevertToSavePoint(checkpointId('Before rename')); });

    expect(shownChannel(ESPN.id)).toMatchObject({ name: 'ESPN', channel_number: 5 });
    expect(upstreamWrites()).toEqual([]);
  });

  it('Apply after a revert sends the checkpoint state, and nothing was written before it', async () => {
    await mountApp();
    await enterEditMode();
    act(() => props().onStageUpdateChannel(ESPN.id, { name: 'ESPN 2' }, 'Rename ESPN'));
    act(() => props().onCreateSavePoint('Renamed'));
    act(() => props().onStageUpdateChannel(ESPN.id, { name: 'ESPN 3' }, 'Rename ESPN again'));
    await act(async () => { await props().onRevertToSavePoint(checkpointId('Renamed')); });
    expect(upstreamWrites()).toEqual([]);

    fireEvent.click(screen.getByTitle('Apply changes'));
    fireEvent.click(await screen.findByRole('button', { name: 'Apply' }));
    await waitFor(() => expect(api.bulkCommit).toHaveBeenCalled());

    const updates = vi.mocked(api.bulkCommit).mock.calls
      .flatMap(([request]) => request.operations)
      .filter((op) => op.type === 'updateChannel' && op.channelId === ESPN.id);
    expect(updates[updates.length - 1]).toMatchObject({ data: { name: 'ESPN 2' } });
    expect(api.updateChannel).not.toHaveBeenCalled();
  });

  it('Discard after a revert leaves the server untouched', async () => {
    await mountApp();
    await enterEditMode();
    act(() => props().onCreateSavePoint('Start'));
    act(() => props().onStageUpdateChannel(ESPN.id, { name: 'ESPN HD' }, 'Rename ESPN'));
    await act(async () => { await props().onRevertToSavePoint(checkpointId('Start')); });

    fireEvent.click(screen.getByTitle('Apply changes'));
    fireEvent.click(await screen.findByRole('button', { name: 'Discard' }));
    await waitFor(() => expect(props().isEditMode).toBe(false));

    expect(upstreamWrites()).toEqual([]);
  });

  it('says so when a channel in the checkpoint has been staged for deletion since', async () => {
    const alert = vi.fn();
    vi.stubGlobal('alert', alert);
    await mountApp();
    await enterEditMode();
    act(() => props().onCreateSavePoint('Start'));
    act(() => props().onStageDeleteChannel(ESPN.id, 'Delete ESPN'));

    await act(async () => { await props().onRevertToSavePoint(checkpointId('Start')); });

    expect(alert).toHaveBeenCalledWith(
      expect.stringMatching(/^1 channel in this checkpoint is no longer in the staged lineup/),
    );
    expect(upstreamWrites()).toEqual([]);
  });

  it('says so when a channel cannot go back to a group staged for deletion', async () => {
    const alert = vi.fn();
    vi.stubGlobal('alert', alert);
    await mountApp();
    await enterEditMode();
    act(() => props().onCreateSavePoint('Start'));
    act(() => props().onStageUpdateChannel(ESPN.id, { channel_group_id: 2 }, 'Move ESPN'));
    act(() => props().onStageDeleteChannelGroup(1, 'Delete group 1'));

    await act(async () => { await props().onRevertToSavePoint(checkpointId('Start')); });

    expect(alert).toHaveBeenCalledWith(expect.stringMatching(/1 channel was left in its current group/));
    expect(upstreamWrites()).toEqual([]);
  });

  it('tells the operator to Redo a create that was undone past the checkpoint (bead 0m06f.3.5, L1)', async () => {
    const alert = vi.fn();
    vi.stubGlobal('alert', alert);
    await mountApp();
    await enterEditMode();
    await act(async () => { await props().onCreateChannelManual?.('Charlie', 30); });
    act(() => props().onCreateSavePoint('With Charlie'));
    act(() => props().onUndo());

    await act(async () => { await props().onRevertToSavePoint(checkpointId('With Charlie')); });

    expect(alert).toHaveBeenCalledTimes(1);
    expect(alert).toHaveBeenCalledWith(expect.stringMatching(
      /^1 new channel in this checkpoint could not be brought back, because creating it was undone after the checkpoint\. Redo the creation/,
    ));
    expect(upstreamWrites()).toEqual([]);
  });

  it('tells the operator a deletion undone past the checkpoint was left, and to Redo it (L1 mirror)', async () => {
    const alert = vi.fn();
    vi.stubGlobal('alert', alert);
    await mountApp();
    await enterEditMode();
    act(() => props().onStageDeleteChannel(ESPN.id, 'Delete ESPN'));
    act(() => props().onCreateSavePoint('ESPN deleted'));
    act(() => props().onUndo());

    await act(async () => { await props().onRevertToSavePoint(checkpointId('ESPN deleted')); });

    expect(alert).toHaveBeenCalledTimes(1);
    expect(alert).toHaveBeenCalledWith(expect.stringMatching(
      /^1 channel staged for deletion in this checkpoint is still in the staged lineup.*Redo the deletion/,
    ));
    expect(shownChannel(ESPN.id)).toBeDefined();
    expect(upstreamWrites()).toEqual([]);
  });

  it('says once that a partial Apply removed the checkpoints (mutants M35, M25b)', async () => {
    const alert = vi.fn();
    vi.stubGlobal('alert', alert);
    vi.mocked(api.bulkCommit).mockImplementation(async (request: BulkCommitRequest) => {
      const creates = request.operations.filter((op) => op.type === 'createChannel');
      if (creates.length > 0) {
        return {
          success: true, operationsApplied: creates.length, operationsFailed: 0, errors: [],
          tempIdMap: Object.fromEntries(creates.map((op, index) => [op.tempId as number, 500 + index])),
          groupIdMap: {}, settledOperationIndexes: creates.map((_, index) => index),
        };
      }
      return {
        success: false, operationsApplied: 0, operationsFailed: request.operations.length,
        errors: [{ operationId: 'op-0-updateChannel', operationType: 'updateChannel', error: 'refused' }],
        tempIdMap: {}, groupIdMap: {}, settledOperationIndexes: [],
      };
    });
    await mountApp();
    await enterEditMode();
    act(() => props().onCreateSavePoint('Start'));
    await act(async () => { await props().onCreateChannelManual?.('Charlie', 30); });
    act(() => props().onStageUpdateChannel(ESPN.id, { name: 'ESPN HD' }, 'Rename ESPN'));

    fireEvent.click(screen.getByTitle('Apply changes'));
    fireEvent.click(await screen.findByRole('button', { name: 'Apply' }));
    await waitFor(() => expect(props().savePoints).toEqual([]));
    await waitFor(() => expect(checkpointAlerts(alert)).toHaveLength(1));
    expect(props().isEditMode).toBe(true);
    expect(checkpointAlerts(alert)[0]).toBe(
      '1 checkpoint was removed because the staged changes were checked against the server again. '
      + 'Your staged changes are kept. Create a new checkpoint to mark this point.',
    );

    // More renders must not say it again.
    act(() => props().onStageUpdateChannel(ESPN.id, { name: 'ESPN 4K' }, 'Rename ESPN again'));
    act(() => props().onCreateSavePoint('Later'));
    await act(async () => {});
    expect(checkpointAlerts(alert)).toHaveLength(1);
  });

  it('Delete checkpoint in Edit Mode removes the staged checkpoint (mutant M4)', async () => {
    await mountApp();
    await enterEditMode();
    act(() => props().onCreateSavePoint('Start'));
    expect(props().savePoints.map((sp) => sp.name)).toEqual(['Start']);

    act(() => props().onDeleteSavePoint(checkpointId('Start')));

    expect(props().savePoints).toEqual([]);
  });

  it('the unsaved-changes marker in Edit Mode follows the staged work (mutant M5)', async () => {
    await mountApp();
    await enterEditMode();
    expect(props().hasUnsavedChanges).toBe(false);
    act(() => props().onStageUpdateChannel(ESPN.id, { name: 'ESPN HD' }, 'Rename ESPN'));
    expect(props().hasUnsavedChanges).toBe(true);
    act(() => props().onCreateSavePoint('Renamed'));
    expect(props().hasUnsavedChanges).toBe(false);
  });

  it('a checkpoint left over from an earlier Edit Mode session cannot write upstream', async () => {
    // A checkpoint taken in one Edit Mode session, then Edit Mode is left
    // and entered again, and the operator reverts to the old checkpoint.
    await mountApp();
    await enterEditMode();
    act(() => props().onCreateSavePoint('Earlier session'));
    const earlierId = checkpointId('Earlier session');
    fireEvent.click(screen.getByTitle('Apply changes'));
    await waitFor(() => expect(props().isEditMode).toBe(false));

    vi.mocked(api.updateChannel).mockClear();

    await enterEditMode();
    await act(async () => { await props().onRevertToSavePoint(earlierId); });

    expect(upstreamWrites()).toEqual([]);
    // Edit Mode lists only its own session's checkpoints.
    expect(props().savePoints).toEqual([]);
  });
});

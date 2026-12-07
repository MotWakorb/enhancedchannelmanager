/**
 * Group-header "Group actions" menu tests (bead enhancedchannelmanager-o88e9).
 *
 * The three-dot menu is the only place ECM offers Rename Group and Delete
 * Group. It used to be gated on the group having channels, so an empty group
 * (including one ECM itself had just created) could not be renamed or
 * deleted without leaving for Dispatcharr's UI.
 *
 * These tests pin the split: the menu is available for an empty group and
 * carries the member-independent actions, while the member-dependent actions
 * (Probe Group, Sort Streams, Sort & Renumber) stay out of it. They also pin
 * that a provider-backed group never offers Delete Group, empty or not.
 *
 * Like the other ChannelsPane suites, this renders the pane directly with the
 * minimal prop set. ChannelsPane has no general-purpose test suite.
 */
import { describe, it, expect, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ChannelsPane } from './ChannelsPane';
import { NotificationProvider } from '../contexts/NotificationContext';
import * as api from '../services/api';
import type {
  Channel,
  ChannelGroup,
  ChannelListFilterSettings,
  M3UGroupSetting,
} from '../types';

const MANUAL_GROUP_ID = 10;
const PROVIDER_GROUP_ID = 20;

function makeFilters(): ChannelListFilterSettings {
  return {
    showEmptyGroups: true,
    showNewlyCreatedGroups: true,
    showProviderGroups: true,
    showManualGroups: true,
    showAutoChannelGroups: true,
  };
}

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

const groups: ChannelGroup[] = [
  { id: MANUAL_GROUP_ID, name: 'Drill Empty', channel_count: 0 },
  { id: PROVIDER_GROUP_ID, name: 'Provider Empty', channel_count: 0 },
];

function renderPane(
  paneOverrides: Partial<React.ComponentProps<typeof ChannelsPane>> = {},
) {
  return render(
    <NotificationProvider>
      <ChannelsPane
        channelGroups={groups}
        channels={[]}
        streams={[]}
        providers={[]}
        selectedChannelId={null}
        onChannelSelect={vi.fn()}
        onChannelUpdate={vi.fn()}
        onChannelDrop={vi.fn()}
        onBulkStreamDrop={vi.fn()}
        onChannelReorder={vi.fn()}
        onDeleteChannel={vi.fn()}
        searchTerm=""
        onSearchChange={vi.fn()}
        selectedGroups={[MANUAL_GROUP_ID]}
        onSelectedGroupsChange={vi.fn()}
        loading={false}
        autoRenameChannelNumber={false}
        isEditMode
        selectedChannelIds={new Set<number>()}
        onClearChannelSelection={vi.fn()}
        channelListFilters={makeFilters()}
        onChannelListFiltersChange={vi.fn()}
        {...paneOverrides}
      />
    </NotificationProvider>,
  );
}

/** Open the Group actions menu on the group header whose name matches. */
async function openGroupMenu(container: HTMLElement, groupName: string) {
  const user = userEvent.setup();
  const header = Array.from(container.querySelectorAll('.group-header')).find((el) =>
    el.querySelector('.group-name')?.textContent?.includes(groupName),
  );
  expect(header, `no group header for "${groupName}"`).toBeTruthy();
  const trigger = header!.querySelector<HTMLButtonElement>('.group-menu-btn');
  expect(trigger, `no Group actions button on "${groupName}"`).toBeTruthy();
  await user.click(trigger!);
  const dropdown = document.querySelector('.group-menu-dropdown');
  expect(dropdown).not.toBeNull();
  return Array.from(dropdown!.querySelectorAll('.group-menu-item')).map(
    (el) => el.textContent ?? '',
  );
}

describe('ChannelsPane group actions menu', () => {
  it('exposes Group actions on an empty group in edit mode', () => {
    const { container } = renderPane();

    const header = Array.from(container.querySelectorAll('.group-header')).find((el) =>
      el.querySelector('.group-name')?.textContent?.includes('Drill Empty'),
    );
    expect(header).toBeTruthy();
    expect(header!.querySelector('.group-empty-badge')).toHaveTextContent('Empty');
    const trigger = header!.querySelector('.group-menu-btn');
    expect(trigger).toHaveAttribute('aria-label', 'Group actions');
  });

  it('offers Rename Group and Delete Group on an empty manual group', async () => {
    const { container } = renderPane();

    const labels = await openGroupMenu(container, 'Drill Empty');
    expect(labels.some((l) => l.includes('Rename Group'))).toBe(true);
    expect(labels.some((l) => l.includes('Delete Group'))).toBe(true);
  });

  it('omits the member-dependent actions on an empty group', async () => {
    const { container } = renderPane();

    const labels = await openGroupMenu(container, 'Drill Empty');
    expect(labels.some((l) => l.includes('Probe Group'))).toBe(false);
    expect(labels.some((l) => l.includes('Sort Streams'))).toBe(false);
    expect(labels.some((l) => l.includes('Sort & Renumber'))).toBe(false);
  });

  it('opens the delete confirmation for an empty group', async () => {
    const user = userEvent.setup();
    const { container } = renderPane();

    await openGroupMenu(container, 'Drill Empty');
    await user.click(screen.getByText('Delete Group'));

    expect(screen.getByRole('heading', { name: 'Delete Group' })).toBeInTheDocument();
  });

  it('keeps the member-dependent actions on a populated group', async () => {
    const { container } = renderPane({
      channels: [makeChannel(1, 'Alpha', MANUAL_GROUP_ID)],
      channelGroups: [{ id: MANUAL_GROUP_ID, name: 'Drill Locals', channel_count: 1 }],
    });

    const labels = await openGroupMenu(container, 'Drill Locals');
    expect(labels.some((l) => l.includes('Probe Group'))).toBe(true);
    expect(labels.some((l) => l.includes('Sort Streams'))).toBe(true);
    expect(labels.some((l) => l.includes('Sort & Renumber'))).toBe(true);
    expect(labels.some((l) => l.includes('Rename Group'))).toBe(true);
    expect(labels.some((l) => l.includes('Delete Group'))).toBe(true);
  });

  it.each([
    ['already_running', 'A probe is already in progress; wait for it to finish.'],
    ['cancelled', 'Stream prober has been stopped'],
  ])('reports %s without claiming this group is being probed', async (status, message) => {
    const user = userEvent.setup();
    const start = vi.spyOn(api, 'probeAllStreams').mockResolvedValue({
      status, message,
    });
    const interval = vi.spyOn(globalThis, 'setInterval').mockReturnValue(
      123 as unknown as ReturnType<typeof setInterval>,
    );
    const { container } = renderPane({
      channels: [makeChannel(1, 'Alpha', MANUAL_GROUP_ID)],
      channelGroups: [{ id: MANUAL_GROUP_ID, name: 'Drill Locals', channel_count: 1 }],
    });

    await openGroupMenu(container, 'Drill Locals');
    await user.click(screen.getByRole('button', { name: /Probe Group/ }));
    expect(start).toHaveBeenCalledWith(['Drill Locals'], true);
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(interval).not.toHaveBeenCalledWith(expect.any(Function), 2000);
    await openGroupMenu(container, 'Drill Locals');
    expect(screen.getByRole('button', { name: /Probe Group/ })).toBeEnabled();
    expect(screen.queryByText('Probing...')).not.toBeInTheDocument();
  });

  it('keeps the probing indicator and polling when this group probe starts', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'probeAllStreams').mockResolvedValue({
      status: 'started', message: 'Background probe started',
    });
    const interval = vi.spyOn(globalThis, 'setInterval').mockReturnValue(
      123 as unknown as ReturnType<typeof setInterval>,
    );
    const { container } = renderPane({
      channels: [makeChannel(1, 'Alpha', MANUAL_GROUP_ID)],
      channelGroups: [{ id: MANUAL_GROUP_ID, name: 'Drill Locals', channel_count: 1 }],
    });

    await openGroupMenu(container, 'Drill Locals');
    await user.click(screen.getByRole('button', { name: /Probe Group/ }));
    expect(interval).toHaveBeenCalledWith(expect.any(Function), 2000);
    await openGroupMenu(container, 'Drill Locals');
    expect(screen.getByRole('button', { name: /Probing\.\.\./ })).toBeDisabled();
  });

  it('surfaces a terminal deferred reason and clears the group spinner', async () => {
    const user = userEvent.setup();
    const reason = 'Probe deferred: provider capacity is limited or unverified; shared viewer coordination is unavailable';
    vi.spyOn(api, 'probeAllStreams').mockResolvedValue({ status: 'started', message: 'Background probe started' });
    vi.spyOn(api, 'getProbeProgress').mockResolvedValue({
      in_progress: false, status: 'deferred', deferred_reason: reason, total: 1, current: 1,
      current_stream: '', success_count: 0, failed_count: 0, skipped_count: 1,
      black_screen_count: 0, low_fps_count: 0, percentage: 100,
    });
    const interval = vi.spyOn(globalThis, 'setInterval').mockReturnValue(123 as unknown as ReturnType<typeof setInterval>);
    const { container } = renderPane({
      channels: [makeChannel(1, 'Alpha', MANUAL_GROUP_ID)],
      channelGroups: [{ id: MANUAL_GROUP_ID, name: 'Drill Locals', channel_count: 1 }],
    });
    await openGroupMenu(container, 'Drill Locals');
    await user.click(screen.getByRole('button', { name: /Probe Group/ }));
    const poll = interval.mock.calls.find(([, delay]) => delay === 2000)![0] as () => Promise<void>;
    await act(async () => { await poll(); });
    expect(await screen.findByText(reason)).toBeVisible();
    await openGroupMenu(container, 'Drill Locals');
    expect(screen.getByRole('button', { name: /Probe Group/ })).toBeEnabled();
  });

  it('never offers Delete Group on a provider-backed group, empty or not', async () => {
    const providerGroupSettings = {
      [PROVIDER_GROUP_ID]: {
        enabled: true,
        auto_channel_sync: false,
      } as unknown as M3UGroupSetting,
    };
    const { container } = renderPane({
      selectedGroups: [PROVIDER_GROUP_ID],
      providerGroupSettings,
    });

    const labels = await openGroupMenu(container, 'Provider Empty');
    expect(labels.some((l) => l.includes('Delete Group'))).toBe(false);
    expect(labels.some((l) => l.includes('Rename Group'))).toBe(true);
  });

  it('keeps Group actions out of normal (non-edit) mode', () => {
    const { container } = renderPane({ isEditMode: false });

    expect(container.querySelector('.group-menu-btn')).toBeNull();
  });
});

/**
 * The Delete Group dialog names the destination it can actually deliver
 * (bead enhancedchannelmanager-ayfn9, live re-drive 2026-08-09).
 *
 * It used to promise "The channels will be moved to 'Ungrouped'". ECM cannot
 * write that state: a Dispatcharr channel row requires a group, and
 * `PATCH {"channel_group_id": null}` returns
 * `400 {"channel_group_id":["This field may not be null."]}` on 0.28.2. The move
 * targets Dispatcharr's baseline group, resolved by name, so the dialog names
 * that group — and when it is absent, says the move cannot happen instead of
 * promising it and failing at Apply All.
 */
describe('ChannelsPane Delete Group dialog — destination copy', () => {
  const POPULATED = { id: MANUAL_GROUP_ID, name: 'Drill17 PBS West', channel_count: 6 };

  async function openDeleteDialog(
    channelGroupsOverride: ChannelGroup[],
  ) {
    const user = userEvent.setup();
    const { container } = renderPane({
      channelGroups: channelGroupsOverride,
      channels: [makeChannel(1, 'Alpha', MANUAL_GROUP_ID)],
    });
    await openGroupMenu(container, POPULATED.name);
    await user.click(screen.getByText('Delete Group'));
    return document.querySelector('.delete-message') as HTMLElement;
  }

  it('names the real destination group rather than "Ungrouped"', async () => {
    const message = await openDeleteDialog([
      POPULATED,
      { id: 907, name: 'Default Group', channel_count: 0 },
    ]);

    expect(message.textContent).toContain('This group contains 6 channels');
    expect(message.textContent).toContain('will be moved to "Default Group"');
    expect(message.textContent).not.toContain('Ungrouped');
  });

  it('resolves the destination by name, not by the id it happens to have', async () => {
    const message = await openDeleteDialog([
      POPULATED,
      { id: 1, name: "Operator's Own Group", channel_count: 0 },
      { id: 907, name: '  default group  ', channel_count: 0 },
    ]);

    expect(message.textContent).toContain('will be moved to "  default group  "');
    expect(message.textContent).not.toContain("Operator's Own Group");
  });

  it('says the move cannot happen when there is no destination group', async () => {
    const message = await openDeleteDialog([POPULATED]);

    expect(message.textContent).toContain('ECM cannot move them');
    expect(message.textContent).toContain('cannot be left without a group');
    expect(message.textContent).not.toContain('will be moved to');
  });
});

/**
 * "Also delete the N channels" stages each channel delete tied to the group
 * delete it rides on (bead enhancedchannelmanager-hjtln.14), so Apply All can
 * refuse the channel deletes when the group would only be hidden. It never
 * deletes anything immediately.
 */
describe('ChannelsPane Delete Group dialog — also delete the channels', () => {
  const POPULATED = { id: MANUAL_GROUP_ID, name: 'Drill17 PBS West', channel_count: 2 };

  it('stages the channel deletes tagged with the group, then the group delete', async () => {
    const user = userEvent.setup();
    const onStageDeleteChannel = vi.fn();
    const onStageDeleteChannelGroup = vi.fn();
    const onStartBatch = vi.fn();
    const onEndBatch = vi.fn();
    const onDeleteChannel = vi.fn();
    const onDeleteChannelGroup = vi.fn();
    const { container } = renderPane({
      channelGroups: [POPULATED],
      channels: [
        makeChannel(1, 'Alpha', MANUAL_GROUP_ID),
        makeChannel(2, 'Beta', MANUAL_GROUP_ID),
        makeChannel(3, 'Elsewhere', PROVIDER_GROUP_ID),
      ],
      onStageDeleteChannel,
      onStageDeleteChannelGroup,
      onStartBatch,
      onEndBatch,
      onDeleteChannel,
      onDeleteChannelGroup,
    });
    await openGroupMenu(container, POPULATED.name);
    await user.click(screen.getByText('Delete Group'));
    await user.click(screen.getByLabelText(/Also delete the 2 channels/));
    await user.click(screen.getByRole('button', { name: 'Delete' }));

    expect(onStartBatch).toHaveBeenCalledTimes(1);
    expect(onStageDeleteChannel.mock.calls).toEqual([
      [1, 'Delete channel "Alpha"', { withGroupId: MANUAL_GROUP_ID }],
      [2, 'Delete channel "Beta"', { withGroupId: MANUAL_GROUP_ID }],
    ]);
    expect(onStageDeleteChannelGroup).toHaveBeenCalledWith(
      MANUAL_GROUP_ID, `Delete group "${POPULATED.name}"`,
    );
    expect(onEndBatch).toHaveBeenCalledTimes(1);
    expect(onDeleteChannel).not.toHaveBeenCalled();
    expect(onDeleteChannelGroup).not.toHaveBeenCalled();
  });
});

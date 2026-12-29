/**
 * bead enhancedchannelmanager-5k016: the Channels pane's channel group and
 * channel profile controls are disabled for a non-admin.
 *
 * Channel groups and channel profiles live in Dispatcharr and are shared by
 * every ECM user, so their writes are admin-only (bead vrjwg). A non-admin
 * gets the controls disabled or left out, instead of a refusal after the
 * click; the Channel Profiles modal still opens, read-only.
 *
 * Renders the pane directly with the minimal prop set, like the other
 * ChannelsPane suites.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ChannelsPane } from './ChannelsPane';
import { NotificationProvider } from '../contexts/NotificationContext';
import * as api from '../services/api';
import type { Channel, ChannelGroup, ChannelListFilterSettings, ChannelProfile } from '../types';

const GROUP_ID = 10;

function makeFilters(): ChannelListFilterSettings {
  return {
    showEmptyGroups: true,
    showNewlyCreatedGroups: true,
    showProviderGroups: true,
    showManualGroups: true,
    showAutoChannelGroups: true,
  };
}

function makeChannel(id: number, name: string): Channel {
  return {
    id, channel_number: id, name, channel_group_id: GROUP_ID, tvg_id: null,
    tvc_guide_stationid: null, epg_data_id: null, streams: [], stream_profile_id: null,
    uuid: `uuid-${id}`, logo_id: null, auto_created: false, auto_created_by: null,
    auto_created_by_name: null,
  };
}

const groups: ChannelGroup[] = [{ id: GROUP_ID, name: 'Drill Locals', channel_count: 1 }];
const profiles: ChannelProfile[] = [{ id: 3, name: 'Living Room', channels: [] }];

function renderPane(paneOverrides: Partial<React.ComponentProps<typeof ChannelsPane>> = {}) {
  return render(
    <NotificationProvider>
      <ChannelsPane
        channelGroups={groups}
        channels={[makeChannel(1, 'Alpha')]}
        streams={[]}
        providers={[]}
        selectedChannelId={null}
        onChannelSelect={vi.fn()}
        onChannelDrop={vi.fn()}
        onBulkStreamDrop={vi.fn()}
        onDeleteChannel={vi.fn()}
        searchTerm=""
        onSearchChange={vi.fn()}
        selectedGroups={[GROUP_ID]}
        onSelectedGroupsChange={vi.fn()}
        loading={false}
        autoRenameChannelNumber={false}
        isEditMode
        selectedChannelIds={new Set<number>()}
        onClearChannelSelection={vi.fn()}
        channelListFilters={makeFilters()}
        onChannelListFiltersChange={vi.fn()}
        channelProfiles={profiles}
        {...paneOverrides}
      />
    </NotificationProvider>,
  );
}

async function groupMenuLabels(container: HTMLElement) {
  const user = userEvent.setup();
  const trigger = container.querySelector<HTMLButtonElement>('.group-header .group-menu-btn');
  expect(trigger).toBeTruthy();
  await user.click(trigger!);
  return Array.from(document.querySelectorAll('.group-menu-dropdown .group-menu-item')).map(
    (el) => el.textContent ?? '',
  );
}

async function openPaneMenuItem(name: string) {
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: 'More actions' }));
  await user.click(screen.getByRole('menuitem', { name }));
}

/** Open the selection bar's More menu and its Move to group chooser. */
async function selectionMenuLabels() {
  const user = userEvent.setup();
  await user.click(screen.getAllByRole('button', { name: 'More selection actions' })[0]);
  await user.click(document.querySelector<HTMLButtonElement>('[data-submenu-trigger="move"]')!);
  return Array.from(document.querySelectorAll('.selection-bar-menu-item, .selection-bar-menu-section-label'))
    .map((el) => el.textContent ?? '');
}

describe('ChannelsPane — group and profile controls for a non-admin (5k016)', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(api, 'getChannelProfiles').mockResolvedValue(profiles);
    vi.spyOn(api, 'getHiddenChannelGroups').mockResolvedValue([
      { id: 77, name: 'Hidden Sports', hidden_at: '2026-12-01T00:00:00Z' },
    ] as Awaited<ReturnType<typeof api.getHiddenChannelGroups>>);
  });

  it('disables creating a channel group', () => {
    renderPane({ canChangeGroupsAndProfiles: false });
    expect(screen.getByRole('button', { name: 'Create new channel group' })).toBeDisabled();
  });

  it('leaves Rename Group and Delete Group out of the group menu', async () => {
    const { container } = renderPane({ canChangeGroupsAndProfiles: false });
    const labels = await groupMenuLabels(container);
    expect(labels.some((l) => l.includes('Rename Group'))).toBe(false);
    expect(labels.some((l) => l.includes('Delete Group'))).toBe(false);
  });

  it('disables restoring a hidden group', async () => {
    renderPane({ canChangeGroupsAndProfiles: false });
    await openPaneMenuItem('Hidden Groups');
    expect(await screen.findByText('Hidden Sports')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Restore' })).toBeDisabled();
  });

  it('opens Channel Profiles read-only', async () => {
    renderPane({ canChangeGroupsAndProfiles: false });
    await openPaneMenuItem('Channel Profiles');
    expect(await screen.findByTestId('channel-profiles-admin-only-notice')).toBeInTheDocument();
  });

  it('leaves New group and Profile visibility out of the selection menu', async () => {
    renderPane({ canChangeGroupsAndProfiles: false, selectedChannelIds: new Set([1]) });
    const labels = await selectionMenuLabels();
    expect(labels.some((l) => l.includes('Move to group'))).toBe(true);
    expect(labels.some((l) => l.includes('Drill Locals') || l.includes('Uncategorized'))).toBe(true);
    expect(labels.some((l) => l.includes('New group'))).toBe(false);
    expect(labels.some((l) => l.includes('Profiles'))).toBe(false);
  });

  it('keeps the controls for an admin', async () => {
    const { container } = renderPane();
    expect(screen.getByRole('button', { name: 'Create new channel group' })).not.toBeDisabled();
    const labels = await groupMenuLabels(container);
    expect(labels.some((l) => l.includes('Rename Group'))).toBe(true);
    expect(labels.some((l) => l.includes('Delete Group'))).toBe(true);
  });

  it('keeps Restore and the profile visibility menu for an admin', async () => {
    renderPane({ selectedChannelIds: new Set([1]) });
    const labels = await selectionMenuLabels();
    expect(labels.some((l) => l.includes('New group'))).toBe(true);
    expect(labels.some((l) => l.includes('Profiles'))).toBe(true);
    await userEvent.setup().keyboard('{Escape}');
    await openPaneMenuItem('Hidden Groups');
    expect(await screen.findByText('Hidden Sports')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Restore' })).not.toBeDisabled();
  });
});

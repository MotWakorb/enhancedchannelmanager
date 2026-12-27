/**
 * bead enhancedchannelmanager-n9vo6: the Channels pane's probe controls are
 * disabled for a non-admin. The probe routes (probe/bulk, probe/all) and the
 * stream-stats clear routes are admin-only on the server, so the group probe
 * button and menu entry are disabled, with the shared admin-only notice.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ChannelsPane } from './ChannelsPane';
import { NotificationProvider } from '../contexts/NotificationContext';
import * as api from '../services/api';
import type { Channel, ChannelGroup, ChannelListFilterSettings } from '../types';

const GROUP_ID = 10;

const filters: ChannelListFilterSettings = {
  showEmptyGroups: true,
  showNewlyCreatedGroups: true,
  showProviderGroups: true,
  showManualGroups: true,
  showAutoChannelGroups: true,
};

const channel: Channel = {
  id: 1, channel_number: 1, name: 'Alpha', channel_group_id: GROUP_ID, tvg_id: null,
  tvc_guide_stationid: null, epg_data_id: null, streams: [], stream_profile_id: null,
  uuid: 'uuid-1', logo_id: null, auto_created: false, auto_created_by: null,
  auto_created_by_name: null,
};

const groups: ChannelGroup[] = [{ id: GROUP_ID, name: 'Drill Locals', channel_count: 1 }];

function renderPane(overrides: Partial<React.ComponentProps<typeof ChannelsPane>> = {}) {
  return render(
    <NotificationProvider>
      <ChannelsPane
        channelGroups={groups}
        channels={[channel]}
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
        isEditMode={false}
        selectedChannelIds={new Set<number>()}
        onClearChannelSelection={vi.fn()}
        channelListFilters={filters}
        onChannelListFiltersChange={vi.fn()}
        channelProfiles={[]}
        {...overrides}
      />
    </NotificationProvider>,
  );
}

describe('ChannelsPane — probe controls for a non-admin (n9vo6)', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(api, 'getChannelProfiles').mockResolvedValue([]);
  });

  it('disables the group probe button and shows the admin-only notice', () => {
    renderPane({ isAdmin: false });
    expect(screen.getByRole('button', { name: 'Probe all streams in this group' })).toBeDisabled();
    const notice = screen.getByTestId('channels-probe-admin-only-notice');
    expect(notice).toHaveClass('admin-only-notice');
  });

  it('does not probe when the disabled group button is clicked', async () => {
    const probe = vi.spyOn(api, 'probeAllStreams');
    renderPane({ isAdmin: false });
    await userEvent.setup().click(screen.getByRole('button', { name: 'Probe all streams in this group' }));
    expect(probe).not.toHaveBeenCalled();
  });

  it('disables Probe Group in the Edit Mode group menu', async () => {
    const { container } = renderPane({ isAdmin: false, isEditMode: true });
    await userEvent.setup().click(container.querySelector<HTMLButtonElement>('.group-header .group-menu-btn')!);
    const item = Array.from(document.querySelectorAll<HTMLButtonElement>('.group-menu-dropdown .group-menu-item'))
      .find((el) => (el.textContent ?? '').includes('Probe Group'));
    expect(item).toBeTruthy();
    expect(item).toBeDisabled();
  });

  it('disables the selection bar Probe button', () => {
    renderPane({ isAdmin: false, isEditMode: true, selectedChannelIds: new Set([1]) });
    for (const btn of screen.getAllByRole('button', { name: /^Probe/ })) {
      if (btn.classList.contains('selection-bar-btn')) expect(btn).toBeDisabled();
    }
    expect(document.querySelector('.selection-bar-btn[title*="administrator"]')).toBeTruthy();
  });

  it('leaves everything enabled and shows no notice for an admin', () => {
    renderPane();
    expect(screen.getByRole('button', { name: 'Probe all streams in this group' })).toBeEnabled();
    expect(screen.queryByTestId('channels-probe-admin-only-notice')).not.toBeInTheDocument();
  });
});

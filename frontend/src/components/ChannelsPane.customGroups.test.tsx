/**
 * Custom channel groups in the Channel Manager (bead enhancedchannelmanager-7bn6e).
 *
 * PO decision 2026-12-30: show the custom badge on every custom group, worded by
 * effect ("Kept on M3U refresh"); claim in the group menu; release offered only
 * on empty groups, elsewhere disabled with the reason and the blocking channels
 * named. On a Dispatcharr without the feature, both are disabled with the
 * reason (never hidden, never a silent no-op). ECM's own manual-group concept is
 * left as it is: no second "manual" badge appears.
 */
import { afterEach, describe, it, expect, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ChannelsPane } from './ChannelsPane';
import { NotificationProvider } from '../contexts/NotificationContext';
import * as api from '../services/api';
import { HttpError } from '../services/httpClient';
import { customGroupAction, releaseBlockedReason } from './channelGroupCustom';
import type { Channel, ChannelGroup, ChannelGroupCapabilities, ChannelListFilterSettings } from '../types';

const GROUP_ID = 10;

const SUPPORTED: ChannelGroupCapabilities = {
  custom_groups: { supported: true, reason: null, dispatcharr_version: '0.35.1', min_dispatcharr_version: '0.33' },
};
const OLD: ChannelGroupCapabilities = {
  custom_groups: {
    supported: false,
    reason: 'Keeping a channel group on M3U refresh (custom groups) needs Dispatcharr 0.33 or later; this Dispatcharr is 0.28.2.',
    dispatcharr_version: '0.28.2',
    min_dispatcharr_version: '0.33',
  },
};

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

function renderPane(group: ChannelGroup, channels: Channel[] = [], overrides = {}) {
  return render(
    <NotificationProvider>
      <ChannelsPane
        channelGroups={[group]}
        channels={channels}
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
        {...overrides}
      />
    </NotificationProvider>,
  );
}

async function openMenu(container: HTMLElement) {
  const user = userEvent.setup();
  const trigger = container.querySelector<HTMLButtonElement>('.group-header .group-menu-btn');
  expect(trigger).toBeTruthy();
  await user.click(trigger!);
  return user;
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe('custom group helpers', () => {
  it('names the blocking channels, capped at ten, with the total', () => {
    const channels = Array.from({ length: 13 }, (_, i) => makeChannel(i + 1, `Synthetic ${i + 1}`, GROUP_ID));
    const reason = releaseBlockedReason('Synth Locals', channels)!;
    expect(reason).toContain("'Synth Locals' still has 13 channels");
    expect(reason).toContain("'Synthetic 10'");
    expect(reason).not.toContain("'Synthetic 11'");
    expect(reason).toContain('and 3 more');
  });

  it('offers release only on an empty group', () => {
    const group = { id: GROUP_ID, name: 'Synth', channel_count: 0, is_custom: true };
    expect(customGroupAction(group, [], SUPPORTED.custom_groups)).toEqual({
      kind: 'release', label: 'Release (stop keeping on M3U refresh)', disabledReason: null,
    });
    const counted = { ...group, channel_count: 2 };
    expect(customGroupAction(counted, [], SUPPORTED.custom_groups).disabledReason).toContain('Dispatcharr counts 2');
  });

  it('disables both actions with the reason when Dispatcharr cannot', () => {
    const group = { id: GROUP_ID, name: 'Synth', channel_count: 0, is_custom: false };
    expect(customGroupAction(group, [], OLD.custom_groups).disabledReason).toBe(OLD.custom_groups.reason);
    expect(customGroupAction(group, [], null).disabledReason).toContain('could not check');
  });
});

describe('ChannelsPane custom groups', () => {
  it('shows the badge worded by effect on a custom group, and no other manual badge', async () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(SUPPORTED);
    const { container } = renderPane({ id: GROUP_ID, name: 'Synth Locals', channel_count: 0, is_custom: true });
    const badge = container.querySelector('[data-testid="group-custom-badge"]');
    expect(badge).toHaveTextContent('Kept on M3U refresh');
    expect(container.querySelector('.group-header')!.textContent).not.toMatch(/manual/i);
  });

  it('shows no badge on a group that is not custom', () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(SUPPORTED);
    const { container } = renderPane({ id: GROUP_ID, name: 'Synth Provider', channel_count: 0, is_custom: false });
    expect(container.querySelector('[data-testid="group-custom-badge"]')).toBeNull();
  });

  it('claims from the group menu and refreshes the groups', async () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(SUPPORTED);
    const claim = vi.spyOn(api, 'claimCustomChannelGroup').mockResolvedValue(
      { id: GROUP_ID, name: 'Synth Provider', channel_count: 0, is_custom: true },
    );
    const refresh = vi.fn();
    const { container } = renderPane(
      { id: GROUP_ID, name: 'Synth Provider', channel_count: 0, is_custom: false }, [],
      { onChannelGroupsChange: refresh },
    );
    await waitFor(() => expect(api.getChannelGroupCapabilities).toHaveBeenCalled());
    const user = await openMenu(container);
    const item = await screen.findByTestId('group-custom-claim');
    await waitFor(() => expect(item).toBeEnabled());
    expect(item).toHaveTextContent('Keep on M3U refresh');
    expect(screen.getByTestId('custom-group-immediate-note')).toBeInTheDocument();
    await user.click(item);
    expect(claim).toHaveBeenCalledWith(GROUP_ID);
    await waitFor(() => expect(refresh).toHaveBeenCalled());
    expect(await screen.findByText("'Synth Provider' is kept on M3U refresh.")).toBeInTheDocument();
  });

  it('disables release on a populated group and names the channels', async () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(SUPPORTED);
    const release = vi.spyOn(api, 'releaseCustomChannelGroup');
    const { container } = renderPane(
      { id: GROUP_ID, name: 'Synth Locals', channel_count: 1, is_custom: true },
      [makeChannel(1, 'Alpha One', GROUP_ID)],
    );
    await waitFor(() => expect(api.getChannelGroupCapabilities).toHaveBeenCalled());
    await openMenu(container);
    const item = await screen.findByTestId('group-custom-release');
    expect(item).toBeDisabled();
    expect(screen.getByTestId('group-custom-reason')).toHaveTextContent(
      "Only an empty group can be released. 'Synth Locals' still has 1 channel: 'Alpha One'.",
    );
    expect(release).not.toHaveBeenCalled();
  });

  it('releases an empty custom group', async () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(SUPPORTED);
    const release = vi.spyOn(api, 'releaseCustomChannelGroup').mockResolvedValue(
      { id: GROUP_ID, name: 'Synth Empty', channel_count: 0, is_custom: false },
    );
    const { container } = renderPane({ id: GROUP_ID, name: 'Synth Empty', channel_count: 0, is_custom: true });
    await waitFor(() => expect(api.getChannelGroupCapabilities).toHaveBeenCalled());
    const user = await openMenu(container);
    const item = await screen.findByTestId('group-custom-release');
    await waitFor(() => expect(item).toBeEnabled());
    await user.click(item);
    expect(release).toHaveBeenCalledWith(GROUP_ID);
  });

  it('shows a refused release with the channels the backend named', async () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(SUPPORTED);
    const message = "'Synth Empty' still has 1 channel: 'Hidden One'. A group can be released only when it is empty; move or delete these first.";
    vi.spyOn(api, 'releaseCustomChannelGroup').mockRejectedValue(new HttpError(message, 409));
    const { container } = renderPane({ id: GROUP_ID, name: 'Synth Empty', channel_count: 0, is_custom: true });
    await waitFor(() => expect(api.getChannelGroupCapabilities).toHaveBeenCalled());
    const user = await openMenu(container);
    const item = await screen.findByTestId('group-custom-release');
    await waitFor(() => expect(item).toBeEnabled());
    await user.click(item);
    expect(await screen.findByText(message)).toBeInTheDocument();
  });

  it('disables the claim with the reason on an older Dispatcharr', async () => {
    vi.spyOn(api, 'getChannelGroupCapabilities').mockResolvedValue(OLD);
    const claim = vi.spyOn(api, 'claimCustomChannelGroup');
    const { container } = renderPane({ id: GROUP_ID, name: 'Synth Provider', channel_count: 0 });
    await waitFor(() => expect(api.getChannelGroupCapabilities).toHaveBeenCalled());
    await openMenu(container);
    const item = await screen.findByTestId('group-custom-claim');
    await waitFor(() => expect(screen.getByTestId('group-custom-reason')).toHaveTextContent('needs Dispatcharr 0.33'));
    expect(item).toBeDisabled();
    expect(claim).not.toHaveBeenCalled();
  });
});

/**
 * Dialogs opened in Edit Mode close when Edit Mode ends.
 *
 * Done with nothing staged ends Edit Mode without leaving the Channel Manager,
 * so the pane stays mounted. The header's Done button is reachable by keyboard
 * while a dialog is open. Before this, the Edit Channel modal and the
 * duplicate-number warning stayed open after Edit Mode ended, and saving from
 * them wrote straight to the server instead of staging.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { ChannelsPane } from './ChannelsPane';
import { NotificationProvider } from '../contexts/NotificationContext';
import * as api from '../services/api';
import type { Channel, ChannelGroup, ChannelListFilterSettings } from '../types';

function makeFilters(): ChannelListFilterSettings {
  return {
    showEmptyGroups: true,
    showNewlyCreatedGroups: true,
    showProviderGroups: true,
    showManualGroups: true,
    showAutoChannelGroups: true,
  };
}

function makeChannel(id: number, name: string, channelNumber: number | null): Channel {
  return {
    id,
    channel_number: channelNumber,
    name,
    channel_group_id: null,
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

const groups: ChannelGroup[] = [{ id: 10, name: 'News', channel_count: 0 }];
const channels = [makeChannel(1, 'Alpha', 4), makeChannel(2, 'Beta', 7)];

function renderInEditMode() {
  const onStageUpdateChannel = vi.fn();
  const pane = (isEditMode: boolean) => (
    <NotificationProvider>
      <ChannelsPane
        channelGroups={groups}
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
        selectedGroups={[]}
        onSelectedGroupsChange={vi.fn()}
        loading={false}
        autoRenameChannelNumber={false}
        isEditMode={isEditMode}
        onStageUpdateChannel={onStageUpdateChannel}
        selectedChannelIds={new Set<number>()}
        onClearChannelSelection={vi.fn()}
        channelListFilters={makeFilters()}
        onChannelListFiltersChange={vi.fn()}
        onChannelsChange={vi.fn()}
      />
    </NotificationProvider>
  );
  const { rerender } = render(pane(true));
  return {
    onStageUpdateChannel,
    endEditMode: () => rerender(pane(false)),
  };
}

function expandGroup() {
  fireEvent.click(document.querySelector('.group-header') as HTMLElement);
}

function numberCell(number: string): HTMLElement {
  return Array.from(document.querySelectorAll('.channel-number'))
    .find((cell) => cell.textContent?.trim() === number) as HTMLElement;
}

beforeEach(() => {
  vi.spyOn(api, 'updateChannel').mockImplementation(async (id, data) => ({
    ...makeChannel(id, 'Alpha', 4),
    ...(data as Partial<Channel>),
  }));
});

afterEach(() => vi.restoreAllMocks());

describe('ending Edit Mode', () => {
  it('closes an Edit Channel modal opened in Edit Mode, and nothing is written', async () => {
    const { onStageUpdateChannel, endEditMode } = renderInEditMode();
    expandGroup();
    fireEvent.click(screen.getAllByRole('button', { name: 'Channel actions' })[0]);
    fireEvent.click(screen.getByRole('menuitem', { name: /edit channel/i }));
    await waitFor(() => expect(document.querySelector('.edit-channel-number-input')).not.toBeNull());

    await act(async () => { endEditMode(); });

    expect(document.querySelector('.edit-channel-number-input')).toBeNull();
    expect(screen.queryByRole('button', { name: /save changes/i })).toBeNull();
    expect(api.updateChannel).not.toHaveBeenCalled();
    expect(onStageUpdateChannel).not.toHaveBeenCalled();
  });

  it('clears a duplicate-number warning raised in Edit Mode, and nothing is written', async () => {
    const { onStageUpdateChannel, endEditMode } = renderInEditMode();
    expandGroup();
    fireEvent.doubleClick(numberCell('4'));
    const input = document.querySelector('.channel-number-input') as HTMLInputElement;
    fireEvent.change(input, { target: { value: '7' } });
    await act(async () => { fireEvent.blur(input); });
    // The warning opens before anything is staged.
    expect(screen.getByRole('button', { name: 'Use It Anyway' })).toBeInTheDocument();
    expect(onStageUpdateChannel).not.toHaveBeenCalled();

    await act(async () => { endEditMode(); });

    expect(screen.queryByTestId('channel-number-confirm')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Use It Anyway' })).toBeNull();
    expect(api.updateChannel).not.toHaveBeenCalled();
    expect(onStageUpdateChannel).not.toHaveBeenCalled();
  });

  it('closes the inline number editor opened in Edit Mode, and nothing is written', async () => {
    const { onStageUpdateChannel, endEditMode } = renderInEditMode();
    expandGroup();
    fireEvent.doubleClick(numberCell('4'));
    expect(document.querySelector('.channel-number-input')).not.toBeNull();

    await act(async () => { endEditMode(); });

    expect(document.querySelector('.channel-number-input')).toBeNull();
    expect(api.updateChannel).not.toHaveBeenCalled();
    expect(onStageUpdateChannel).not.toHaveBeenCalled();
  });

  it('closes the inline name editor opened in Edit Mode, and nothing is written', async () => {
    const { onStageUpdateChannel, endEditMode } = renderInEditMode();
    expandGroup();
    const nameCell = Array.from(document.querySelectorAll('.channel-name'))
      .find((cell) => cell.textContent?.trim() === 'Alpha') as HTMLElement;
    fireEvent.doubleClick(nameCell);
    expect(document.querySelector('.channel-name-input')).not.toBeNull();

    await act(async () => { endEditMode(); });

    expect(document.querySelector('.channel-name-input')).toBeNull();
    expect(api.updateChannel).not.toHaveBeenCalled();
    expect(onStageUpdateChannel).not.toHaveBeenCalled();
  });
});

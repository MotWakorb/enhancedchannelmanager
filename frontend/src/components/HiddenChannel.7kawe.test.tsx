/**
 * Channels hidden in Dispatcharr (bead enhancedchannelmanager-7kawe).
 *
 * Dispatcharr 0.25+ can hide a channel from its downstream output (M3U, EPG,
 * HDHR, XC) with `hidden_from_output`. ECM now lists those channels, so the
 * Channels pane marks them with a "Hidden in Dispatcharr" badge: words, not
 * colour alone. The Guide follows Dispatcharr's own TV Guide and downstream
 * clients, which leave hidden channels out.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { DndContext } from '@dnd-kit/core';
import { SortableContext } from '@dnd-kit/sortable';
import { HiddenChannelBadge } from './HiddenChannelBadge';
import { ChannelListItem } from './ChannelListItem';
import { GuideTab } from './tabs/GuideTab';
import { NotificationProvider } from '../contexts/NotificationContext';
import type { Channel } from '../types';

vi.mock('../services/api');
vi.mock('./PrintGuideModal', () => ({ PrintGuideModal: () => null }));

import * as api from '../services/api';

function makeChannel(overrides: Partial<Channel> = {}): Channel {
  return {
    id: 42,
    channel_number: 702,
    name: 'Synth Hidden One',
    channel_group_id: null,
    tvg_id: null,
    tvc_guide_stationid: null,
    epg_data_id: null,
    streams: [],
    stream_profile_id: null,
    uuid: 'u-42',
    logo_id: null,
    auto_created: false,
    auto_created_by: null,
    auto_created_by_name: null,
    ...overrides,
  };
}

function renderRow(channel: Channel) {
  const props: React.ComponentProps<typeof ChannelListItem> = {
    channel,
    isSelected: false,
    isMultiSelected: false,
    isExpanded: false,
    isDragOver: false,
    isEditingNumber: false,
    isEditingName: false,
    isModified: false,
    isEditMode: false,
    editingNumber: '',
    editingName: '',
    logoUrl: null,
    multiSelectCount: 0,
    onEditingNumberChange: vi.fn(),
    onEditingNameChange: vi.fn(),
    onStartEditNumber: vi.fn(),
    onStartEditName: vi.fn(),
    onSaveNumber: vi.fn(),
    onSaveName: vi.fn(),
    onCancelEditNumber: vi.fn(),
    onCancelEditName: vi.fn(),
    onClick: vi.fn(),
    onToggleExpand: vi.fn(),
    onToggleSelect: vi.fn(),
    onStreamDragOver: vi.fn(),
    onStreamDragLeave: vi.fn(),
    onStreamDrop: vi.fn(),
    onDelete: vi.fn(),
    onEditChannel: vi.fn(),
  };
  return render(
    <DndContext>
      <SortableContext items={[channel.id]}>
        <ChannelListItem {...props} />
      </SortableContext>
    </DndContext>
  );
}

describe('HiddenChannelBadge', () => {
  it('shows the words "Hidden in Dispatcharr" with an explanation', () => {
    render(<HiddenChannelBadge hidden />);
    const badge = screen.getByText('Hidden in Dispatcharr');
    expect(badge).toBeVisible();
    const holder = badge.closest('.hidden-channel-badge');
    expect(holder).not.toBeNull();
    expect(holder).toHaveAttribute(
      'title',
      expect.stringContaining('M3U, EPG, HDHR and XC'),
    );
  });

  it('renders nothing unless hidden is true', () => {
    const { container, rerender } = render(<HiddenChannelBadge hidden={false} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<HiddenChannelBadge />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe('ChannelListItem hidden badge', () => {
  it('marks a channel hidden in Dispatcharr', () => {
    renderRow(makeChannel({ hidden_from_output: true }));
    expect(screen.getByText('Hidden in Dispatcharr')).toBeInTheDocument();
  });

  it('does not mark a visible channel', () => {
    renderRow(makeChannel({ hidden_from_output: false }));
    expect(screen.queryByText('Hidden in Dispatcharr')).not.toBeInTheDocument();
  });

  it('does not mark a channel from a Dispatcharr without the field', () => {
    renderRow(makeChannel());
    expect(screen.queryByText('Hidden in Dispatcharr')).not.toBeInTheDocument();
  });
});

describe('GuideTab leaves hidden channels out, as Dispatcharr output does', () => {
  beforeEach(() => {
    vi.mocked(api.getEPGGrid).mockResolvedValue([]);
    vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
    vi.mocked(api.getChannelGroups).mockResolvedValue([]);
    vi.mocked(api.getChannels).mockResolvedValue({ results: [], next: null } as never);
    vi.mocked(api.getLogos).mockResolvedValue({ results: [], next: null } as never);
  });

  it('counts and lists only the visible channel', async () => {
    render(
      <NotificationProvider>
        <GuideTab
          channels={[
            makeChannel({ id: 1, name: 'Synth Visible One', channel_number: 701, hidden_from_output: false }),
            makeChannel({ id: 2, name: 'Synth Hidden One', channel_number: 702, hidden_from_output: true }),
          ]}
          logos={[]}
        />
      </NotificationProvider>
    );
    await waitFor(() => expect(screen.getByText(/1 channels/)).toBeInTheDocument());
    expect(screen.queryByText('Synth Hidden One')).not.toBeInTheDocument();
    expect(screen.getByText('Synth Visible One')).toBeInTheDocument();
  });
});

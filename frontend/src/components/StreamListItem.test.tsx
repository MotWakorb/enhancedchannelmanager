/**
 * Unit tests for StreamListItem component.
 *
 * Focus: bead enhancedchannelmanager-po78p / GH #696 — stale-stream STALE
 * badge in the expanded channel stream list.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { DndContext } from '@dnd-kit/core';
import { SortableContext } from '@dnd-kit/sortable';
import { StreamListItem } from './StreamListItem';
import type { Stream } from '../types';

function renderItem(overrides: Partial<React.ComponentProps<typeof StreamListItem>> = {}) {
  const stream: Stream = {
    id: 10,
    name: 'ESPN Feed',
    url: 'http://example.com/stream.m3u8',
    m3u_account: 1,
    logo_url: null,
    tvg_id: null,
    channel_group: null,
    channel_group_name: null,
    is_custom: false,
  };

  const props: React.ComponentProps<typeof StreamListItem> = {
    stream,
    providerName: null,
    isEditMode: false,
    onRemove: vi.fn(),
    ...overrides,
  };

  return render(
    <DndContext>
      <SortableContext items={[10]}>
        <StreamListItem {...props} />
      </SortableContext>
    </DndContext>
  );
}

describe('StreamListItem — stale-stream badge (bead enhancedchannelmanager-po78p / GH #696)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('does not render the STALE badge when isStale is false/omitted', () => {
    renderItem();
    expect(screen.queryByText('STALE')).not.toBeInTheDocument();
  });

  it('renders the STALE badge when isStale is true', () => {
    renderItem({ isStale: true });
    const badge = screen.getByText('STALE');
    expect(badge.closest('.meta-tag')).toHaveClass('stream-stale');
  });

  it('shows a generic tooltip when the stream has no last_seen value', () => {
    renderItem({ isStale: true });
    const badge = screen.getByText('STALE').closest('.meta-tag');
    expect(badge).toHaveAttribute('title', 'No longer listed by provider (stale)');
  });

  it('includes the last-seen timestamp in the tooltip when available on the stream', () => {
    renderItem({
      isStale: true,
      stream: {
        id: 10,
        name: 'ESPN Feed',
        url: 'http://example.com/stream.m3u8',
        m3u_account: 1,
        logo_url: null,
        tvg_id: null,
        channel_group: null,
        channel_group_name: null,
        is_custom: false,
        is_stale: true,
        last_seen: '2026-06-15T12:00:00Z',
      },
    });
    const badge = screen.getByText('STALE').closest('.meta-tag');
    expect(badge).toHaveAttribute('title', 'No longer listed by provider — last seen 2026-06-15T12:00:00Z');
  });

  it('renders the STALE badge independent of streamStats (probe-failed and stale are distinct signals)', () => {
    renderItem({
      isStale: true,
      streamStats: {
        stream_id: 10,
        stream_name: 'ESPN Feed',
        resolution: null,
        fps: null,
        video_codec: null,
        audio_codec: null,
        audio_channels: null,
        stream_type: null,
        bitrate: null,
        video_bitrate: null,
        probe_status: 'failed',
        error_message: 'connection refused',
        last_probed: null,
        created_at: '2026-06-01T00:00:00Z',
        consecutive_failures: 0,
        is_black_screen: false,
        is_low_fps: false,
      },
    });
    expect(screen.getByText('STALE')).toBeInTheDocument();
    expect(screen.getByTitle('connection refused')).toBeInTheDocument();
  });
});

describe('StreamListItem — catch-up badge (bead enhancedchannelmanager-sy1sz)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('shows the catch-up badge when the stream is_catchup is true', () => {
    const { container } = renderItem({
      stream: {
        id: 10,
        name: 'ESPN Feed',
        url: 'http://example.com/stream.m3u8',
        m3u_account: 1,
        logo_url: null,
        tvg_id: null,
        channel_group: null,
        channel_group_name: null,
        is_custom: false,
        is_catchup: true,
        catchup_days: 7,
      },
    });
    const badge = container.querySelector('.catchup-badge');
    expect(badge).toBeInTheDocument();
    expect(badge?.getAttribute('title')).toBe('Catch-up: 7 days');
  });

  it('does not show the catch-up badge when the stream does not support catch-up', () => {
    const { container } = renderItem({
      stream: {
        id: 10,
        name: 'ESPN Feed',
        url: 'http://example.com/stream.m3u8',
        m3u_account: 1,
        logo_url: null,
        tvg_id: null,
        channel_group: null,
        channel_group_name: null,
        is_custom: false,
        is_catchup: false,
        catchup_days: 5,
      },
    });
    expect(container.querySelector('.catchup-badge')).not.toBeInTheDocument();
  });

  it('does not show the catch-up badge when the fields are absent', () => {
    const { container } = renderItem();
    expect(container.querySelector('.catchup-badge')).not.toBeInTheDocument();
  });
});

describe('StreamListItem — assigned stream row contract (enhancedchannelmanager-2896r.12)', () => {
  it('keeps the assigned-stream drag handle out of the DOM outside Edit Mode', () => {
    const { container } = renderItem({ isEditMode: false });
    expect(container.querySelector('.stream-drag-handle')).not.toBeInTheDocument();
  });

  it('uses the approved row affordance with accessible drag instructions in Edit Mode', () => {
    const { container } = renderItem({ isEditMode: true });
    const handle = container.querySelector('.stream-drag-handle');
    expect(handle).toHaveTextContent('⋮⋮');
    expect(handle).toHaveAttribute('aria-label', 'Drag assigned stream ESPN Feed to reorder');
    expect(handle).toHaveAttribute('title', 'Drag assigned stream ESPN Feed to reorder');
  });

  it('uses only the stream artwork, hides a broken image, and invents no fallback slot', () => {
    const { container, rerender } = renderItem();
    expect(container.querySelector('.stream-logo-small')).not.toBeInTheDocument();
    expect(container.querySelector('.stream-logo-placeholder')).not.toBeInTheDocument();

    const props = {
      stream: {
        id: 10, name: 'ESPN Feed', url: 'http://example.com/stream.m3u8',
        m3u_account: 1, logo_url: '/stream-logo.png', tvg_id: null,
        channel_group: null, channel_group_name: null, is_custom: false,
      },
      providerName: null, isEditMode: false, onRemove: vi.fn(),
    };
    rerender(<DndContext><SortableContext items={[10]}><StreamListItem {...props} /></SortableContext></DndContext>);
    const artwork = container.querySelector('.stream-logo-small') as HTMLImageElement;
    expect(artwork).toHaveAttribute('src', '/stream-logo.png');
    fireEvent.error(artwork);
    expect(artwork).toHaveStyle({ display: 'none' });
  });

  it('keeps identity/details before a fixed action group in DOM order', () => {
    const { container } = renderItem({ onCopyUrl: vi.fn(), onPreview: vi.fn() });
    const row = container.querySelector('.inline-stream-item')!;
    const children = [...row.children];
    expect(children.indexOf(row.querySelector('.inline-stream-info')!))
      .toBeLessThan(children.indexOf(row.querySelector('.inline-stream-actions')!));
    expect(row.querySelector('.inline-stream-actions'))
      .toContainElement(within(row as HTMLElement).getByRole('button', { name: 'Preview stream in browser' }));
  });

  it('renders compact timeout wording with full accessible detail and strikes', () => {
    renderItem({
      strikeThreshold: 3,
      streamStats: {
        stream_id: 10, stream_name: 'ESPN Feed', resolution: null, fps: null,
        video_codec: null, audio_codec: null, audio_channels: null, stream_type: null,
        bitrate: null, video_bitrate: null, probe_status: 'timeout',
        error_message: 'Probe exceeded the configured 30 second deadline',
        last_probed: null, created_at: '2026-06-01T00:00:00Z',
        consecutive_failures: 3, is_black_screen: false, is_low_fps: false,
      },
    });
    const warning = screen.getByLabelText('Probe timeout. Probe exceeded the configured 30 second deadline. 3 of 3 strikes.');
    expect(warning).toHaveTextContent('Probe timeout');
    expect(warning).toHaveTextContent('3/3');
    expect(warning).toHaveAttribute('title', 'Probe exceeded the configured 30 second deadline');
  });
});

describe('StreamListItem — ECM-side probe error (bead enhancedchannelmanager-q7yir)', () => {
  const errorStats = (consecutive_failures: number) => ({
    stream_id: 10, stream_name: 'ESPN Feed', resolution: '1280x720', fps: '25',
    video_codec: 'h264', audio_codec: null, audio_channels: null, stream_type: null,
    bitrate: null, video_bitrate: null, probe_status: 'error' as const,
    error_message: 'Dispatcharr stream settings unavailable',
    last_probed: null, created_at: '2026-06-01T00:00:00Z',
    consecutive_failures, is_black_screen: false, is_low_fps: false,
  });

  it('shows a distinct Probe error badge with the reason, not a strike warning', () => {
    renderItem({ strikeThreshold: 3, streamStats: errorStats(0) });
    const badge = screen.getByLabelText(
      'Probe error (ECM-side, not counted as a strike). Dispatcharr stream settings unavailable.',
    );
    expect(badge).toHaveTextContent('Probe error');
    expect(badge).toHaveClass('probe-error');
    expect(badge).not.toHaveClass('probe-failed');
    expect(badge).toHaveAttribute(
      'title', 'ECM-side probe error, not counted as a strike: Dispatcharr stream settings unavailable',
    );
    expect(screen.queryByText(/Probe failed/)).not.toBeInTheDocument();
  });

  it('still shows strikes earned by earlier real failures', () => {
    const { container } = renderItem({ strikeThreshold: 3, streamStats: errorStats(2) });
    expect(container.querySelector('.strike-count')).toHaveTextContent('2/3');
  });

  it('offers the reset action', () => {
    renderItem({ streamStats: errorStats(0), onClearStats: vi.fn() });
    expect(screen.getByRole('button', { name: 'Reset probe status' })).toBeInTheDocument();
  });
});

describe('StreamListItem — reset probe status for a non-admin (bead enhancedchannelmanager-n9vo6)', () => {
  const failedStats = { stream_id: 10, probe_status: 'failed' } as unknown as import('../types').StreamStats;

  it('disables the reset button when clearStatsDisabled', () => {
    renderItem({ onClearStats: vi.fn(), streamStats: failedStats, clearStatsDisabled: true });
    const btn = screen.getByRole('button', { name: 'Reset probe status' });
    expect(btn).toBeDisabled();
    expect(btn).toHaveAttribute('title', 'Only an administrator can reset probe status.');
  });

  it('keeps the reset button enabled by default', () => {
    renderItem({ onClearStats: vi.fn(), streamStats: failedStats });
    expect(screen.getByRole('button', { name: 'Reset probe status' })).toBeEnabled();
  });
});

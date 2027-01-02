/**
 * Bead enhancedchannelmanager-vw2e3: the "Hidden in Dispatcharr" badge says
 * when ECM hid the channel itself (every stream failed its probe), with the
 * reason, and stays the plain badge for a channel hidden by hand.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { HiddenChannelBadge } from './HiddenChannelBadge';
import { resetAutoHiddenChannelsCache } from '../hooks/useAutoHiddenChannels';

vi.mock('../services/api', async () => {
  const actual = await vi.importActual<typeof import('../services/api')>('../services/api');
  return { ...actual, getAutoHiddenChannels: vi.fn() };
});

import * as api from '../services/api';

const row = (channel_id: number, state: api.AutoHiddenChannel['state'] = 'hidden'): api.AutoHiddenChannel => ({
  channel_id,
  channel_uuid: null,
  channel_name: `Synth ${channel_id}`,
  channel_number: 700 + channel_id,
  channel_group_id: 1,
  state,
  reason: 'All 2 streams broken (11: probe failed; 12: black screen)',
  evidence: [],
  hidden_at: null,
  updated_at: null,
  operator_shown_at: null,
});

beforeEach(() => {
  resetAutoHiddenChannelsCache();
  vi.mocked(api.getAutoHiddenChannels).mockReset();
  vi.mocked(api.getAutoHiddenChannels).mockResolvedValue({ channels: [row(1), row(3, 'operator_shown')] });
});

describe('HiddenChannelBadge auto-hide', () => {
  it('says ECM auto-hid the channel, and why', async () => {
    render(<HiddenChannelBadge hidden channelId={1} />);
    expect(await screen.findByText('auto-hidden by ECM')).toBeVisible();
    expect(screen.getByText('Hidden in Dispatcharr')).toBeVisible();
    const holder = screen.getByText('Hidden in Dispatcharr').closest('.hidden-channel-badge');
    expect(holder).toHaveAttribute('title', expect.stringContaining('11: probe failed; 12: black screen'));
    expect(holder).toHaveAttribute('title', expect.stringContaining('shows it again when one of its streams probes healthy'));
  });

  it('keeps the plain badge for a channel hidden by hand', async () => {
    render(<HiddenChannelBadge hidden channelId={2} />);
    await waitFor(() => expect(api.getAutoHiddenChannels).toHaveBeenCalled());
    expect(screen.getByText('Hidden in Dispatcharr')).toBeVisible();
    expect(screen.queryByText('auto-hidden by ECM')).not.toBeInTheDocument();
  });

  it('many hidden rows share one request', async () => {
    render(
      <>
        <HiddenChannelBadge hidden channelId={1} />
        <HiddenChannelBadge hidden channelId={2} />
        <HiddenChannelBadge hidden channelId={4} />
      </>,
    );
    await screen.findByText('auto-hidden by ECM');
    expect(api.getAutoHiddenChannels).toHaveBeenCalledTimes(1);
  });

  it('a visible channel never asks', () => {
    render(<HiddenChannelBadge hidden={false} channelId={1} />);
    expect(api.getAutoHiddenChannels).not.toHaveBeenCalled();
  });
});

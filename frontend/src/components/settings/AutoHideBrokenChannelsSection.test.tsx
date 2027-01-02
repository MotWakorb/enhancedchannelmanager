/**
 * Bead enhancedchannelmanager-vw2e3: Settings -> Stream Probing, "Hide
 * Channels Whose Streams All Fail". Off by default; each change saves at once;
 * the switch is disabled with the reason on a Dispatcharr older than 0.25; the
 * outage guard takes 1-100; the preview changes nothing; Show now records an
 * override.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { AutoHideBrokenChannelsSection } from './AutoHideBrokenChannelsSection';

vi.mock('../../services/api', async () => {
  const actual = await vi.importActual<typeof import('../../services/api')>('../../services/api');
  return {
    ...actual,
    getAutoHideSettings: vi.fn(),
    updateAutoHideSettings: vi.fn(),
    previewAutoHide: vi.fn(),
    getAutoHiddenChannels: vi.fn(),
    showAutoHiddenChannel: vi.fn(),
  };
});

import * as api from '../../services/api';

const SUPPORTED = { supported: true, reason: null, dispatcharr_version: '0.35.1', min_dispatcharr_version: '0.25' };
const settings = (over: Partial<api.AutoHideSettings> = {}): api.AutoHideSettings => ({
  enabled: false,
  broken_flags: ['black_screen', 'low_fps'],
  outage_guard_percent: 25,
  available_flags: ['black_screen', 'low_fps', 'low_bitrate'],
  support: SUPPORTED,
  ...over,
});

beforeEach(() => {
  vi.mocked(api.getAutoHideSettings).mockResolvedValue(settings());
  vi.mocked(api.updateAutoHideSettings).mockReset();
  vi.mocked(api.previewAutoHide).mockReset();
  vi.mocked(api.showAutoHiddenChannel).mockReset();
  vi.mocked(api.getAutoHiddenChannels).mockResolvedValue({ channels: [] });
});

describe('AutoHideBrokenChannelsSection', () => {
  it('is off by default and turning it on saves at once', async () => {
    vi.mocked(api.updateAutoHideSettings).mockResolvedValue(settings({ enabled: true }));
    const user = userEvent.setup();
    render(<AutoHideBrokenChannelsSection />);
    const toggle = await screen.findByRole('checkbox', { name: /Hide channels whose streams all fail probes/ });
    await waitFor(() => expect(toggle).toBeEnabled());
    expect(toggle).not.toBeChecked();
    await user.click(toggle);
    expect(api.updateAutoHideSettings).toHaveBeenCalledWith({ enabled: true });
    await waitFor(() => expect(toggle).toBeChecked());
  });

  it('is disabled with the reason on an older Dispatcharr', async () => {
    const reason = "Hiding channels from Dispatcharr's output needs Dispatcharr 0.25 or later; this Dispatcharr is 0.24.0.";
    vi.mocked(api.getAutoHideSettings).mockResolvedValue(settings({
      support: { supported: false, reason, dispatcharr_version: '0.24.0', min_dispatcharr_version: '0.25' },
    }));
    render(<AutoHideBrokenChannelsSection />);
    expect(await screen.findByTestId('auto-hide-unsupported')).toHaveTextContent(reason);
    expect(screen.getByRole('checkbox', { name: /Hide channels whose streams all fail probes/ })).toBeDisabled();
  });

  it('saves a flag change', async () => {
    vi.mocked(api.updateAutoHideSettings).mockResolvedValue(settings({ broken_flags: ['black_screen', 'low_fps', 'low_bitrate'] }));
    const user = userEvent.setup();
    render(<AutoHideBrokenChannelsSection />);
    const lowBitrate = await screen.findByRole('checkbox', { name: 'Low bitrate' });
    await waitFor(() => expect(lowBitrate).toBeEnabled());
    await user.click(lowBitrate);
    expect(api.updateAutoHideSettings).toHaveBeenCalledWith({ broken_flags: ['black_screen', 'low_fps', 'low_bitrate'] });
  });

  it('saves the outage guard on blur and refuses values outside 1-100', async () => {
    vi.mocked(api.updateAutoHideSettings).mockResolvedValue(settings({ outage_guard_percent: 40 }));
    const user = userEvent.setup();
    render(<AutoHideBrokenChannelsSection />);
    const guard = await screen.findByLabelText('Outage guard');
    await waitFor(() => expect(guard).toHaveValue(25));
    await user.clear(guard);
    await user.type(guard, '0');
    await user.tab();
    expect(api.updateAutoHideSettings).not.toHaveBeenCalled();
    expect(await screen.findByRole('alert')).toHaveTextContent('1 to 100');
    await user.clear(guard);
    await user.type(guard, '40');
    await user.tab();
    expect(api.updateAutoHideSettings).toHaveBeenCalledWith({ outage_guard_percent: 40 });
  });

  it('previews what would happen', async () => {
    vi.mocked(api.previewAutoHide).mockResolvedValue({
      settings: settings(),
      would_hide: [{ channel_id: 1, channel_name: 'Synth One', channel_number: 701, channel_group_id: 1, reason: 'All 1 stream broken (11: probe failed)', streams: [] }],
      blocked_by_guard: [], would_show: [], overrides_kept: [], overrides_cleared: [],
      hidden_by_hand: [], pending_reconcile: [],
      guard: { checked: 4, would_hide: 1, share_percent: 25, threshold_percent: 25, blocked: false },
      support: SUPPORTED,
    });
    const user = userEvent.setup();
    render(<AutoHideBrokenChannelsSection />);
    await user.click(await screen.findByRole('button', { name: 'Preview' }));
    const preview = await screen.findByTestId('auto-hide-preview');
    expect(preview).toHaveTextContent('1 of 4 channels checked would be hidden');
    expect(preview).toHaveTextContent('701 Synth One');
    expect(api.updateAutoHideSettings).not.toHaveBeenCalled();
  });

  it('lists the channels ECM hid and shows one now', async () => {
    const hidden: api.AutoHiddenChannel = {
      channel_id: 5, channel_uuid: null, channel_name: 'Synth Five', channel_number: 705,
      channel_group_id: 1, state: 'hidden', reason: 'All 1 stream broken (51: timed out)', evidence: [],
      hidden_at: null, updated_at: null, operator_shown_at: null,
    };
    vi.mocked(api.getAutoHiddenChannels)
      .mockResolvedValueOnce({ channels: [hidden] })
      .mockResolvedValue({ channels: [{ ...hidden, state: 'operator_shown' }] });
    vi.mocked(api.showAutoHiddenChannel).mockResolvedValue({ ...hidden, state: 'operator_shown' });
    const user = userEvent.setup();
    render(<AutoHideBrokenChannelsSection />);
    await user.click(await screen.findByRole('button', { name: 'Show Synth Five now' }));
    expect(api.showAutoHiddenChannel).toHaveBeenCalledWith(5);
    await waitFor(() => expect(screen.getByTestId('auto-hidden-channels')).toHaveTextContent('Shown again while broken (1)'));
  });

  // Build 0.19.0-0009 integration: an answer without the settings' shape (the
  // browser harness answers unknown routes with []) crashed the whole
  // Settings tab on `broken_flags.includes`. It is now a load error.
  it('shows a load error, not a crash, when the settings answer has an unexpected shape', async () => {
    vi.mocked(api.getAutoHideSettings).mockResolvedValue([] as unknown as api.AutoHideSettings);
    render(<AutoHideBrokenChannelsSection />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load the auto-hide settings');
    expect(screen.queryByRole('checkbox', { name: /Hide channels whose streams all fail probes/ })).not.toBeInTheDocument();
  });

  it('does not save an unexpected answer to a change', async () => {
    vi.mocked(api.updateAutoHideSettings).mockResolvedValue({} as unknown as api.AutoHideSettings);
    const user = userEvent.setup();
    render(<AutoHideBrokenChannelsSection />);
    const lowBitrate = await screen.findByRole('checkbox', { name: 'Low bitrate' });
    await waitFor(() => expect(lowBitrate).toBeEnabled());
    await user.click(lowBitrate);
    expect(await screen.findByRole('alert')).toHaveTextContent('Not saved');
    expect(screen.getByRole('checkbox', { name: 'Low FPS' })).toBeChecked();
  });

  it('reports an unexpected preview answer as a failed preview', async () => {
    vi.mocked(api.previewAutoHide).mockResolvedValue([] as unknown as api.AutoHidePreview);
    const user = userEvent.setup();
    render(<AutoHideBrokenChannelsSection />);
    await user.click(await screen.findByRole('button', { name: 'Preview' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Preview failed');
    expect(screen.queryByTestId('auto-hide-preview')).not.toBeInTheDocument();
  });

  it('is read-only for a non-admin', async () => {
    render(<AutoHideBrokenChannelsSection readOnly />);
    const toggle = await screen.findByRole('checkbox', { name: /Hide channels whose streams all fail probes/ });
    expect(toggle).toBeDisabled();
    expect(screen.getByText('Only an administrator can change these settings.')).toBeInTheDocument();
  });
});

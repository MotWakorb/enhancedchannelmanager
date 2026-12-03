import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import * as api from '../../services/api';
import { SettingsTab } from './SettingsTab';

// GH-1056: the Stalled health category (Priority toggle, failed-order entry).

vi.mock('../../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../services/api')>();
  return {
    ...actual,
    getSettings: vi.fn(),
    saveSettings: vi.fn(),
    getChannelProfiles: vi.fn(),
    listAlertMethods: vi.fn(),
    getM3UAccounts: vi.fn(),
    getStreams: vi.fn(),
    getProbeHistory: vi.fn(),
    getProbeProgress: vi.fn(),
  };
});

const notifications = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
  notify: vi.fn().mockReturnValue('toast-id'),
  dismiss: vi.fn(),
}));

vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => notifications,
}));

vi.mock('../../hooks/useAuth', () => ({
  useAuth: () => ({ user: { is_admin: true, username: 'admin' } }),
}));

type SettingsResponse = Awaited<ReturnType<typeof api.getSettings>>;

const baseSettings = (): SettingsResponse => ({
  url: 'http://dispatcharr:8000',
  username: 'admin',
  stream_sort_priority: ['resolution'],
  stream_sort_enabled: { resolution: true },
  deprioritize_failed_streams: true,
} as SettingsResponse);

describe('Stalled stream settings', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.saveSettings).mockResolvedValue({
      status: 'ok', configured: true, server_changed: false,
    });
    vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
    vi.mocked(api.listAlertMethods).mockResolvedValue([]);
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
    vi.mocked(api.getStreams).mockResolvedValue({
      count: 0, next: null, previous: null, results: [],
    });
    vi.mocked(api.getProbeHistory).mockResolvedValue([]);
    vi.mocked(api.getProbeProgress).mockResolvedValue({
      in_progress: false,
      total: 0,
      current: 0,
      status: 'idle',
      current_stream: '',
      success_count: 0,
      failed_count: 0,
      skipped_count: 0,
      black_screen_count: 0,
      low_fps_count: 0,
      percentage: 0,
    });
  });

  it('defaults stall deprioritization on when the stored settings predate it', async () => {
    vi.mocked(api.getSettings).mockResolvedValue({
      ...baseSettings(),
      failed_stream_sort_order: ['failed', 'black_screen', 'low_fps', 'low_bitrate', 'unstable'],
    });
    render(<SettingsTab onSaved={vi.fn()} initialSettingsPage="channel-defaults" />);
    const toggle = await screen.findByRole('checkbox', { name: /Deprioritize Stalled Streams/i });
    expect(toggle).toBeChecked();
    fireEvent.click(toggle);
    fireEvent.click(screen.getByRole('button', { name: /Save Settings/i }));
    await waitFor(() => expect(api.saveSettings).toHaveBeenCalled());
    const payload = vi.mocked(api.saveSettings).mock.calls[0][0];
    expect(payload.deprioritize_stalled).toBe(false);
    expect(payload.failed_stream_sort_order).toEqual(
      ['failed', 'black_screen', 'low_fps', 'low_bitrate', 'unstable', 'stalled']);
  });

  it('loads a stored off value and saves it turned back on', async () => {
    vi.mocked(api.getSettings).mockResolvedValue({ ...baseSettings(), deprioritize_stalled: false });
    render(<SettingsTab onSaved={vi.fn()} initialSettingsPage="channel-defaults" />);
    const toggle = await screen.findByRole('checkbox', { name: /Deprioritize Stalled Streams/i });
    expect(toggle).not.toBeChecked();
    fireEvent.click(toggle);
    fireEvent.click(screen.getByRole('button', { name: /Save Settings/i }));
    await waitFor(() => expect(api.saveSettings).toHaveBeenCalled());
    expect(vi.mocked(api.saveSettings).mock.calls[0][0].deprioritize_stalled).toBe(true);
  });

  it('lists Stalled in the failed stream ordering', async () => {
    vi.mocked(api.getSettings).mockResolvedValue(baseSettings());
    render(<SettingsTab onSaved={vi.fn()} initialSettingsPage="channel-defaults" />);
    await screen.findByRole('checkbox', { name: /Deprioritize Stalled Streams/i });
    expect(screen.getByText('Delivery stalled during the probe bitrate sample')).toBeInTheDocument();
  });
});

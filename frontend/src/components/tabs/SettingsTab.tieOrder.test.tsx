import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import * as api from '../../services/api';
import { SettingsTab } from './SettingsTab';

// GH #1065 follow-up: how Smart Sort orders tied streams (current order or stream ID).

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

async function renderTieOrderGroup(settings: SettingsResponse) {
  vi.mocked(api.getSettings).mockResolvedValue(settings);
  render(<SettingsTab onSaved={vi.fn()} initialSettingsPage="channel-defaults" />);
  const group = await screen.findByRole('radiogroup', { name: /When streams tie/i });
  return {
    group,
    current: within(group).getByRole('radio', { name: /Keep my current order/i }),
    byId: within(group).getByRole('radio', { name: /Sort by stream ID/i }),
  };
}

async function savedPayload() {
  fireEvent.click(screen.getByRole('button', { name: /Save Settings/i }));
  await waitFor(() => expect(api.saveSettings).toHaveBeenCalled());
  return vi.mocked(api.saveSettings).mock.calls[0][0];
}

describe('Smart Sort tie order setting', () => {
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

  it('defaults to keeping the current order when stored settings predate the field', async () => {
    const { current, byId } = await renderTieOrderGroup(baseSettings());
    expect(current).toBeChecked();
    expect(byId).not.toBeChecked();
    expect((await savedPayload()).stream_sort_tie_order).toBe('current_order');
  });

  it('saves sort by stream ID when chosen', async () => {
    const { byId } = await renderTieOrderGroup(baseSettings());
    fireEvent.click(byId);
    expect(byId).toBeChecked();
    expect((await savedPayload()).stream_sort_tie_order).toBe('stream_id');
  });

  it('loads a stored stream ID value and saves it switched back', async () => {
    const { current, byId } = await renderTieOrderGroup({
      ...baseSettings(), stream_sort_tie_order: 'stream_id',
    });
    expect(byId).toBeChecked();
    fireEvent.click(current);
    expect((await savedPayload()).stream_sort_tie_order).toBe('current_order');
  });

  it('explains both choices', async () => {
    const { group } = await renderTieOrderGroup(baseSettings());
    expect(group).toHaveTextContent(/manual reorder survives/i);
    expect(group).toHaveTextContent(/lowest stream ID first/i);
    expect(group).toHaveTextContent(/original rule \(before 0\.18\.2\)/i);
  });

  it('is shown in Points mode too', async () => {
    const { group } = await renderTieOrderGroup({
      ...baseSettings(), stream_sort_strategy: 'points', stream_sort_point_rules: [],
    });
    expect(group).toBeInTheDocument();
  });
});

/**
 * Bead enhancedchannelmanager-er4mm: the server refuses a non-admin for the
 * probe controls (bead 5k016), so the Maintenance page disables them instead
 * of letting the click fail. Cancel (the running-probe banner), Reset Stuck
 * Probe and Probe Selected stale streams are disabled for a non-admin, with
 * the shared admin-only notice; an admin or an auth-disabled install keeps
 * them enabled.
 *
 * Harness copied from ./SettingsTab.timezoneGate.test.tsx.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';

vi.mock('../../services/api', () => ({
  getSettings: vi.fn(),
  saveSettings: vi.fn(),
  getChannelProfiles: vi.fn(),
  generateMCPApiKey: vi.fn(),
  revokeMCPApiKey: vi.fn(),
  getMCPStatus: vi.fn(),
  listAlertMethods: vi.fn(),
  createAlertMethod: vi.fn(),
  updateAlertMethod: vi.fn(),
  resetStats: vi.fn(),
  getM3UAccounts: vi.fn(),
  getExportSections: vi.fn(),
  listSavedBackups: vi.fn(),
  getStreams: vi.fn(),
  getProbeHistory: vi.fn(),
  getProbeProgress: vi.fn(),
  getStaleStreams: vi.fn(),
  cancelProbe: vi.fn(),
  resetProbeState: vi.fn(),
  getM3UDigestSettings: vi.fn(),
  updateM3UDigestSettings: vi.fn(),
  sendTestM3UDigest: vi.fn(),
  testSmtpConnection: vi.fn(),
  testDiscordWebhook: vi.fn(),
  testTelegramBot: vi.fn(),
}));

vi.mock('../../services/channelPipelineApi', () => ({
  getChannelPipelineRules: vi.fn(),
  getChannelPipelineGroups: vi.fn(),
  generateAndFetchDebugBundle: vi.fn(),
}));

vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => ({
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
    info: vi.fn(),
    notify: vi.fn().mockReturnValue('toast-id'),
    dismiss: vi.fn(),
  }),
}));

// Mutable so each case can pick its principal. `null` is the AUTH-DISABLED
// posture, not "unknown": useAuth leaves `user` null when the backend
// reports require_auth=false or setup_complete=false, and every gate this
// bead added no-ops in exactly that state.
let mockUser: { is_admin: boolean; username: string } | null = { is_admin: true, username: 'admin' };

vi.mock('../../hooks/useAuth', () => ({
  useAuth: () => ({ user: mockUser }),
}));

vi.mock('../settings/NormalizationEngineSection', () => ({
  NormalizationEngineSection: () => <div data-testid="stub-normalization" />,
}));
vi.mock('../settings/TagEngineSection', () => ({
  TagEngineSection: () => <div data-testid="stub-tag-engine" />,
}));
vi.mock('../settings/AuthSettingsSection', () => ({
  AuthSettingsSection: () => <div data-testid="stub-auth" />,
}));
vi.mock('../settings/UserManagementSection', () => ({
  UserManagementSection: () => <div data-testid="stub-users" />,
}));
vi.mock('../settings/LinkedAccountsSection', () => ({
  LinkedAccountsSection: () => <div data-testid="stub-linked-accounts" />,
}));
vi.mock('../settings/TLSSettingsSection', () => ({
  TLSSettingsSection: () => <div data-testid="stub-tls" />,
}));
vi.mock('../settings/BackupRestoreSection', () => ({
  BackupRestoreSection: () => <div data-testid="stub-backup" />,
}));
vi.mock('../settings/MCPSettingsSection', () => ({
  MCPSettingsSection: () => <div data-testid="stub-mcp" />,
}));
// Surfaces the prop so the wiring is asserted, not assumed.
vi.mock('../settings/AlertMethodsSection', () => ({
  AlertMethodsSection: ({ isAdmin }: { isAdmin: boolean }) => (
    <div data-testid="stub-alert-methods" data-is-admin={String(isAdmin)} />
  ),
}));
vi.mock('../ScheduledTasksSection', () => ({
  ScheduledTasksSection: () => <div data-testid="stub-scheduled-tasks" />,
}));
vi.mock('../SettingsModal', () => ({
  SettingsModal: () => <div data-testid="stub-settings-modal" />,
}));
vi.mock('../DeleteOrphanedGroupsModal', () => ({
  DeleteOrphanedGroupsModal: () => <div data-testid="stub-delete-orphaned" />,
}));
vi.mock('../ModalOverlay', () => ({
  ModalOverlay: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));
vi.mock('../CustomSelect', () => ({
  CustomSelect: ({ value, onChange, options, disabled }: {
    value: string;
    onChange: (v: string) => void;
    options: { value: string; label: string }[];
    disabled?: boolean;
  }) => (
    <select value={value} onChange={(e) => onChange(e.target.value)} disabled={disabled}>
      {options.map((o: { value: string; label: string }) => (
        <option key={o.value} value={o.value}>{o.label}</option>
      ))}
    </select>
  ),
}));

import * as api from '../../services/api';
import { SettingsTab } from './SettingsTab';

// Telegram issues `<bot id>:<exactly 35 characters>`. The 35 characters here
// are just the alphabet followed by digits, and the value is assembled from
// parts so no token-shaped literal exists on any single line. Same convention
// as `docs/pytest_conventions.md`: keep the real SHAPE, look like
// nothing.

const settingsBase = {
  configured: true,
  url: 'http://dispatcharr.test',
  auth_method: 'password' as const,
  username: 'admin',
  dispatcharr_api_key_configured: false,
  api_key_configured: false,
  theme: 'dark' as const,
  date_format: 'auto',
  auto_rename_channel_number: false,
  include_channel_number_in_name: false,
  channel_number_separator: '-',
  remove_country_prefix: false,
  include_country_in_name: false,
  country_separator: '|',
  timezone_preference: 'both',
  show_stream_urls: true,
  hide_auto_sync_groups: false,
  hide_ungrouped_streams: true,
  hide_epg_urls: false,
  hide_m3u_urls: false,
  gracenote_conflict_mode: 'ask' as const,
  default_channel_profile_ids: [],
  linked_m3u_accounts: [],
  allow_multi_provider_auto_sync: false,
  epg_auto_match_threshold: 80,
  custom_network_prefixes: [],
  custom_network_suffixes: [],
  stats_poll_interval: 10,
  user_timezone: '',
  backend_log_level: 'INFO',
  frontend_log_level: 'INFO',
  vlc_open_behavior: 'm3u_fallback' as const,
  stream_preview_mode: 'passthrough' as const,
  auto_creation_excluded_terms: [],
  auto_creation_excluded_groups: [],
  auto_creation_exclude_auto_sync_groups: false,
  max_auto_created_channels_per_run: 500,
  max_auto_creation_log_entries: 500,
  stream_probe_timeout: 30,
  stream_probe_schedule_time: '03:00',
  bitrate_sample_duration: 10,
  parallel_probing_enabled: true,
  max_concurrent_probes: 8,
  profile_distribution_strategy: 'fill_first',
  skip_recently_probed_hours: 0,
  refresh_m3us_before_probe: true,
  auto_reorder_after_probe: false,
  push_stream_stats_to_dispatcharr: false,
  probe_retry_count: 1,
  probe_retry_delay: 2,
  stream_fetch_page_limit: 200,
  stream_sort_priority: ['resolution', 'bitrate', 'framerate'] as api.SortCriterion[],
  stream_sort_enabled: { resolution: true, bitrate: true, framerate: true, video_codec: false, m3u_priority: false, audio_channels: false, custom_streams: false } as api.SortEnabledMap,
  m3u_account_priorities: {},
  black_screen_detection_enabled: false,
  black_screen_sample_duration: 5,
  low_fps_threshold: 20,
  deprioritize_failed_streams: true,
  deprioritize_black_screen: true,
  deprioritize_low_fps: true,
  failed_stream_sort_order: ['failed', 'black_screen', 'low_fps'] as api.FailedStreamCategory[],
  strike_threshold: 3,
  normalize_on_channel_create: false,
  smtp_configured: true,
  public_base_url: '',
  smtp_host: 'smtp.test',
  smtp_port: 587,
  smtp_user: '',
  smtp_from_email: 'ecm@test.local',
  smtp_from_name: 'ECM Alerts',
  smtp_use_tls: true,
  smtp_use_ssl: false,
  discord_configured: false,
  telegram_configured: false,
  mcp_api_key_configured: false,
  telemetry_client_errors_enabled: true,
  dedup_threshold: 0.80,
  dedup_m3u_toast_suppressed: false,
  emby_enabled: false,
  emby_base_url: '',
  emby_api_key_configured: false,
  plex_enabled: false,
  plex_base_url: '',
  plex_token_configured: false,
  jellyfin_enabled: false,
  jellyfin_base_url: '',
  jellyfin_api_key_configured: false,
  trusted_media_networks: [],
  ssrf_outbound_mode: 'lan_friendly' as const,
  m3u_snapshot_days: 30,
  m3u_change_log_days: 90,
  unique_client_connection_days: 90,
};

function makeSettings(overrides: Partial<typeof settingsBase> = {}): Awaited<ReturnType<typeof api.getSettings>> {
  return { ...settingsBase, ...overrides } as Awaited<ReturnType<typeof api.getSettings>>;
}

const runningProbe = {
  in_progress: true, status: 'running', total: 10, current: 3, percentage: 30,
  current_stream: 'ESPN', success_count: 2, failed_count: 1, skipped_count: 0,
  remaining: 7, black_screen_count: 0, low_fps_count: 0, low_bitrate_count: 0,
};

const staleStream = {
  stream_id: 7, stream_name: 'Old Stream', last_probed: null, provider_last_seen: null,
  reasons: [], channels: [],
};

async function selectAllStale() {
  fireEvent.click(screen.getByRole('button', { name: /Scan for Stale Streams/i }));
  fireEvent.click(await screen.findByRole('button', { name: 'Select All' }));
  return screen.findByRole('button', { name: /Probe 1 Stream\(s\)/ });
}

describe('SettingsTab probe controls are admin-only (er4mm)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getSettings).mockResolvedValue(makeSettings());
    vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
    vi.mocked(api.listAlertMethods).mockResolvedValue([]);
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
    vi.mocked(api.getStreams).mockResolvedValue({ count: 0, next: null, previous: null, results: [] });
    vi.mocked(api.getProbeProgress).mockResolvedValue(runningProbe as unknown as Awaited<ReturnType<typeof api.getProbeProgress>>);
    vi.mocked(api.getProbeHistory).mockResolvedValue([]);
    vi.mocked(api.getStaleStreams).mockResolvedValue({
      streams: [staleStream], threshold_days: 7,
    } as unknown as Awaited<ReturnType<typeof api.getStaleStreams>>);
  });

  it('disables Cancel, Reset Stuck Probe and Probe Selected for a non-admin and shows the notice', async () => {
    mockUser = { is_admin: false, username: 'viewer' };
    render(<SettingsTab onSaved={vi.fn()} initialSettingsPage="maintenance" />);

    const cancel = await screen.findByRole('button', { name: /Cancel$/ });
    expect(cancel).toBeDisabled();
    expect(screen.getByRole('button', { name: /Reset Stuck Probe/ })).toBeDisabled();
    expect(screen.getByTestId('probe-admin-only-notice')).toHaveClass('admin-only-notice');
    expect(screen.getByTestId('probe-admin-only-notice')).toHaveTextContent(/Only an administrator can/);

    expect(await selectAllStale()).toBeDisabled();
  });

  it.each([
    ['an admin', { is_admin: true, username: 'admin' }],
    ['an auth-disabled install', null],
  ])('leaves them enabled for %s', async (_label, user) => {
    mockUser = user;
    render(<SettingsTab onSaved={vi.fn()} initialSettingsPage="maintenance" />);

    const cancel = await screen.findByRole('button', { name: /Cancel$/ });
    expect(cancel).toBeEnabled();
    expect(screen.getByRole('button', { name: /Reset Stuck Probe/ })).toBeEnabled();
    expect(screen.queryByTestId('probe-admin-only-notice')).not.toBeInTheDocument();
    expect(await selectAllStale()).toBeEnabled();
  });
});

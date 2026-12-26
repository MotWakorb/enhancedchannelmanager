/**
 * Bead enhancedchannelmanager-69z37: every field the Settings tab saves
 * through POST /api/settings is install-wide, so the backend refuses a
 * non-admin change to any of them. A non-admin therefore sees those fields
 * read-only, with a notice saying why, and cannot press Save; an admin, or an
 * auth-disabled install (`user` null), edits them as before.
 *
 * Scaffolding follows ./SettingsTab.publicBaseUrl.test.tsx.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';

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
  getStreamGroups: vi.fn(),
  getM3UAccounts: vi.fn(),
  getExportSections: vi.fn(),
  listSavedBackups: vi.fn(),
  getStreams: vi.fn(),
  getProbeHistory: vi.fn(),
  getProbeProgress: vi.fn(),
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
  getEventSyncTeamAliases: vi.fn(),
  updateEventSyncTeamAliases: vi.fn(),
}));

vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => ({
    success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn(), dismiss: vi.fn(),
    notify: vi.fn().mockReturnValue('toast-id'),
  }),
}));

// `null` is the auth-disabled posture, where every admin gate no-ops.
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
vi.mock('../settings/AlertMethodsSection', () => ({
  AlertMethodsSection: () => <div data-testid="stub-alert-methods" />,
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
  CustomSelect: ({ value, onChange, options, ariaLabel }: {
    value: string;
    onChange: (v: string) => void;
    options: { value: string; label: string }[];
    ariaLabel?: string;
  }) => (
    <select aria-label={ariaLabel} value={value} onChange={(e) => onChange(e.target.value)}>
      {options.map((o: { value: string; label: string }) => (
        <option key={o.value} value={o.value}>{o.label}</option>
      ))}
    </select>
  ),
}));

import * as api from '../../services/api';
import { SettingsTab } from './SettingsTab';
import { settingsBase } from '../../test/mocks/settings';

const NOTICE = /Only an administrator can change these settings\./;

function renderPage(page: 'appearance' | 'maintenance' | 'general') {
  return render(<SettingsTab onSaved={vi.fn()} initialSettingsPage={page} />);
}

async function settledUserAgentSelect(): Promise<HTMLSelectElement> {
  const select = await screen.findByRole('combobox', { name: 'Stream User-Agent' });
  await waitFor(() => expect(api.getSettings).toHaveBeenCalled());
  await waitFor(() => expect(screen.queryByRole('status', { name: 'Settings loading' })).not.toBeInTheDocument());
  return select as HTMLSelectElement;
}

describe('SettingsTab shared settings are admin-only for writes (69z37)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getSettings).mockResolvedValue({ ...settingsBase } as Awaited<ReturnType<typeof api.getSettings>>);
    vi.mocked(api.saveSettings).mockResolvedValue({ status: 'ok', configured: true, server_changed: false });
    vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
    vi.mocked(api.listAlertMethods).mockResolvedValue([]);
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
    vi.mocked(api.getStreams).mockResolvedValue({ count: 0, next: null, previous: null, results: [] });
    vi.mocked(api.getProbeHistory).mockResolvedValue([]);
    vi.mocked(api.getProbeProgress).mockResolvedValue({
      in_progress: false, total: 0, current: 0, status: 'idle', current_stream: '',
      success_count: 0, failed_count: 0, skipped_count: 0, black_screen_count: 0,
      low_fps_count: 0, percentage: 0,
    });
  });

  it('shows a non-admin the fields read-only, says why, and disables Save', async () => {
    mockUser = { is_admin: false, username: 'viewer' };
    renderPage('appearance');

    const userAgent = await settledUserAgentSelect();
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
    expect(userAgent).toBeDisabled();
    expect(screen.getByLabelText('Show stream URLs in the UI')).toBeDisabled();
    expect(screen.getByRole('button', { name: /Save Settings/ })).toBeDisabled();
  });

  it('locks the Strike threshold, which sits outside the page fieldset', async () => {
    mockUser = { is_admin: false, username: 'viewer' };
    renderPage('maintenance');

    const strike = await screen.findByLabelText('Strike threshold');
    await waitFor(() => expect(api.getSettings).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByRole('status', { name: 'Settings loading' })).not.toBeInTheDocument());
    expect(strike).toBeDisabled();
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
  });

  it('disables every General page Save button for a non-admin', async () => {
    mockUser = { is_admin: false, username: 'viewer' };
    renderPage('general');

    await waitFor(() => expect(screen.getByText(NOTICE)).toBeInTheDocument());
    await waitFor(() => expect(screen.queryByRole('status', { name: 'Settings loading' })).not.toBeInTheDocument());
    for (const button of screen.getAllByRole('button', { name: /Save Settings/ })) {
      expect(button).toBeDisabled();
    }
  });

  it.each([
    ['an admin', { is_admin: true, username: 'admin' }],
    ['an auth-disabled install', null],
  ])('leaves the fields editable for %s', async (_label, user) => {
    mockUser = user;
    renderPage('appearance');

    const userAgent = await settledUserAgentSelect();
    expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
    expect(userAgent).not.toBeDisabled();
    expect(screen.getByLabelText('Show stream URLs in the UI')).not.toBeDisabled();
    expect(screen.getByRole('button', { name: /Save Settings/ })).not.toBeDisabled();
  });
});

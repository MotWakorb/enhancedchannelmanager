/**
 * Bead enhancedchannelmanager-ivxuv. The backend now refuses a save that
 * changes where a stored secret is sent unless the same save sends the
 * secret: the SMTP host for the SMTP password, and the Emby, Plex and
 * Jellyfin base URL for their API key or token. A blank secret field still
 * keeps the stored secret when the address is unchanged.
 *
 * These tests pin the Settings page half, the same way the Dispatcharr URL
 * and username ask for the password again: a changed address with a stored
 * secret shows an inline hint and does not save until the secret is typed,
 * a typed secret is sent with the new address, an unchanged address saves
 * with no secret, and the stored-secret hint no longer says a blank field
 * always keeps it.
 *
 * Scaffolding follows ./SettingsTab.publicBaseUrl.test.tsx.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const notificationMocks = vi.hoisted(() => ({
  success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn(), dismiss: vi.fn(),
  notify: vi.fn().mockReturnValue('toast-id'),
}));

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
  testEmbyConnection: vi.fn(),
  testPlexConnection: vi.fn(),
  testJellyfinConnection: vi.fn(),
  clearEmbyLogos: vi.fn(),
  getClearEmbyLogosStatus: vi.fn(),
  EMBY_LOGO_TYPES: ['Primary', 'LogoLight', 'LogoLightColor'],
}));

vi.mock('../../services/channelPipelineApi', () => ({
  getChannelPipelineRules: vi.fn(),
  getChannelPipelineGroups: vi.fn(),
  generateAndFetchDebugBundle: vi.fn(),
  getEventSyncTeamAliases: vi.fn(),
  updateEventSyncTeamAliases: vi.fn(),
}));

vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => notificationMocks,
}));

vi.mock('../../hooks/useAuth', () => ({
  useAuth: () => ({ user: { is_admin: true, username: 'admin' } }),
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
  CustomSelect: ({ value, onChange, options }: {
    value: string;
    onChange: (v: string) => void;
    options: { value: string; label: string }[];
  }) => (
    <select value={value} onChange={(e) => onChange(e.target.value)}>
      {options.map((o: { value: string; label: string }) => (
        <option key={o.value} value={o.value}>{o.label}</option>
      ))}
    </select>
  ),
}));

import * as api from '../../services/api';
import * as pipelineApi from '../../services/channelPipelineApi';
import { SettingsTab } from './SettingsTab';
import { settingsBase } from '../../test/mocks/settings';

type Settings = Awaited<ReturnType<typeof api.getSettings>>;

interface Pair {
  name: string;
  page: 'email' | 'integrations';
  destinationLabel: string;
  secretLabel: string;
  destinationField: 'smtp_host' | 'emby_base_url' | 'plex_base_url' | 'jellyfin_base_url';
  secretField: 'smtp_password' | 'emby_api_key' | 'plex_token' | 'jellyfin_api_key';
  hintTestId: string;
  stored: Partial<Settings>;
  storedDestination: string;
  newDestination: string;
  noSecretStored: Partial<Settings>;
  /** The toast the blocked save shows. */
  required: string;
}

const PAIRS: Pair[] = [
  {
    name: 'SMTP',
    page: 'email',
    destinationLabel: 'SMTP Host',
    secretLabel: 'Password (optional)',
    destinationField: 'smtp_host',
    secretField: 'smtp_password',
    hintTestId: 'smtp-password-required-hint',
    stored: { smtp_host: 'smtp.stored.test', smtp_password_configured: true } as Partial<Settings>,
    storedDestination: 'smtp.stored.test',
    newDestination: 'smtp.other.test',
    noSecretStored: { smtp_host: 'smtp.stored.test', smtp_password_configured: false } as Partial<Settings>,
    required: 'SMTP password is required when changing the SMTP host',
  },
  {
    name: 'Emby',
    page: 'integrations',
    destinationLabel: 'Emby base URL',
    secretLabel: 'Emby API key',
    destinationField: 'emby_base_url',
    secretField: 'emby_api_key',
    hintTestId: 'emby-api-key-required-hint',
    stored: { emby_enabled: true, emby_base_url: 'http://emby.stored.test:8096', emby_api_key_configured: true },
    storedDestination: 'http://emby.stored.test:8096',
    newDestination: 'http://emby.other.test:8096',
    noSecretStored: { emby_enabled: true, emby_base_url: 'http://emby.stored.test:8096', emby_api_key_configured: false },
    required: 'Emby API key is required when changing the Emby base URL',
  },
  {
    name: 'Plex',
    page: 'integrations',
    destinationLabel: 'Plex base URL',
    secretLabel: 'Plex token',
    destinationField: 'plex_base_url',
    secretField: 'plex_token',
    hintTestId: 'plex-token-required-hint',
    stored: { plex_enabled: true, plex_base_url: 'http://plex.stored.test:32400', plex_token_configured: true },
    storedDestination: 'http://plex.stored.test:32400',
    newDestination: 'http://plex.other.test:32400',
    noSecretStored: { plex_enabled: true, plex_base_url: 'http://plex.stored.test:32400', plex_token_configured: false },
    required: 'Plex token is required when changing the Plex base URL',
  },
  {
    name: 'Jellyfin',
    page: 'integrations',
    destinationLabel: 'Jellyfin base URL',
    secretLabel: 'Jellyfin API key',
    destinationField: 'jellyfin_base_url',
    secretField: 'jellyfin_api_key',
    hintTestId: 'jellyfin-api-key-required-hint',
    stored: { jellyfin_enabled: true, jellyfin_base_url: 'http://jellyfin.stored.test:8096', jellyfin_api_key_configured: true },
    storedDestination: 'http://jellyfin.stored.test:8096',
    newDestination: 'http://jellyfin.other.test:8096',
    noSecretStored: { jellyfin_enabled: true, jellyfin_base_url: 'http://jellyfin.stored.test:8096', jellyfin_api_key_configured: false },
    required: 'Jellyfin API key is required when changing the Jellyfin base URL',
  },
];

function makeSettings(overrides: Partial<Settings>): Settings {
  return { ...settingsBase, ...overrides } as Settings;
}

async function renderLoaded(pair: Pair, overrides: Partial<Settings>) {
  vi.mocked(api.getSettings).mockResolvedValue(makeSettings(overrides));
  render(<SettingsTab onSaved={vi.fn()} initialSettingsPage={pair.page} />);
  const destination = screen.getByLabelText(pair.destinationLabel);
  await waitFor(() => expect(destination).toBeEnabled());
  await waitFor(() => expect(destination).toHaveValue(pair.storedDestination));
  return destination;
}

function lastSaveBody(): Record<string, unknown> {
  const calls = vi.mocked(api.saveSettings).mock.calls;
  return calls[calls.length - 1][0] as unknown as Record<string, unknown>;
}

describe.each(PAIRS)('SettingsTab: $name secret follows only its saved address (bead ivxuv)', (pair) => {
  beforeEach(() => {
    vi.resetAllMocks();
    notificationMocks.notify.mockReturnValue('toast-id');
    vi.mocked(api.saveSettings).mockResolvedValue({ status: 'ok', configured: true, server_changed: false });
    vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
    vi.mocked(api.listAlertMethods).mockResolvedValue([]);
    vi.mocked(api.getStreamGroups).mockResolvedValue([]);
    vi.mocked(pipelineApi.getEventSyncTeamAliases).mockResolvedValue({ groups: [] });
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
    vi.mocked(api.getStreams).mockResolvedValue({ count: 0, next: null, previous: null, results: [] });
    vi.mocked(api.getProbeHistory).mockResolvedValue([]);
    vi.mocked(api.getProbeProgress).mockResolvedValue({ in_progress: false } as Awaited<ReturnType<typeof api.getProbeProgress>>);
  });
  afterEach(() => vi.restoreAllMocks());

  it('a changed address with the secret blank shows the hint and does not save', async () => {
    const user = userEvent.setup();
    const destination = await renderLoaded(pair, pair.stored);
    expect(screen.queryByTestId(pair.hintTestId)).not.toBeInTheDocument();

    await user.clear(destination);
    await user.type(destination, pair.newDestination);

    expect(screen.getByTestId(pair.hintTestId)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));

    expect(api.saveSettings).not.toHaveBeenCalled();
    expect(notificationMocks.error).toHaveBeenCalledWith(expect.stringContaining(pair.required), 'Save Failed');
  });

  it('sends the typed secret with the new address', async () => {
    const user = userEvent.setup();
    const destination = await renderLoaded(pair, pair.stored);

    await user.clear(destination);
    await user.type(destination, pair.newDestination);
    await user.type(screen.getByLabelText(pair.secretLabel), 'synthetic-new-secret');
    expect(screen.queryByTestId(pair.hintTestId)).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    const body = lastSaveBody();
    expect(body[pair.destinationField]).toBe(pair.newDestination);
    expect(body[pair.secretField]).toBe('synthetic-new-secret');
  });

  it('saves the unchanged address with no secret, as before', async () => {
    const user = userEvent.setup();
    await renderLoaded(pair, pair.stored);

    await user.click(screen.getByRole('button', { name: /Save Settings/i }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    const body = lastSaveBody();
    expect(body[pair.destinationField]).toBe(pair.storedDestination);
    expect(body).not.toHaveProperty(pair.secretField);
    expect(screen.queryByTestId(pair.hintTestId)).not.toBeInTheDocument();
  });

  it('with no stored secret, a new address saves with none', async () => {
    const user = userEvent.setup();
    const destination = await renderLoaded(pair, pair.noSecretStored);

    await user.clear(destination);
    await user.type(destination, pair.newDestination);
    expect(screen.queryByTestId(pair.hintTestId)).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    expect(lastSaveBody()[pair.destinationField]).toBe(pair.newDestination);
  });

  it('after a save, the saved address is the new baseline', async () => {
    const user = userEvent.setup();
    const destination = await renderLoaded(pair, pair.stored);

    await user.clear(destination);
    await user.type(destination, pair.newDestination);
    await user.type(screen.getByLabelText(pair.secretLabel), 'synthetic-new-secret');
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));
    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));

    await waitFor(() => expect(screen.getByRole('button', { name: /Save Settings/i })).toBeEnabled());
    await user.clear(screen.getByLabelText(pair.secretLabel));
    expect(screen.queryByTestId(pair.hintTestId)).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));
    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(2));
    expect(lastSaveBody()[pair.destinationField]).toBe(pair.newDestination);
  });

  it('the stored-secret hint says a new address needs the secret again', async () => {
    await renderLoaded(pair, pair.stored);

    const section = screen.getByLabelText(pair.secretLabel).closest('.form-group-vertical') as HTMLElement;
    expect(section.textContent).not.toMatch(/leave blank to keep it\.?\s*$/i);
    expect(section.textContent).toMatch(/change the (SMTP host|base URL)/);
  });
});

// The save normalizes a base URL before it compares it (path, query, fragment
// and a trailing slash dropped, scheme lowercased), so the page does too and
// asks for the key only when the save would refuse. The SMTP host is compared
// as typed on both sides.
describe.each(PAIRS.filter((pair) => pair.name !== 'SMTP'))(
  'SettingsTab: $name base URL compared as the save compares it (bead ivxuv)',
  (pair) => {
    beforeEach(() => {
      vi.resetAllMocks();
      notificationMocks.notify.mockReturnValue('toast-id');
      vi.mocked(api.saveSettings).mockResolvedValue({ status: 'ok', configured: true, server_changed: false });
      vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
      vi.mocked(api.listAlertMethods).mockResolvedValue([]);
      vi.mocked(api.getStreamGroups).mockResolvedValue([]);
      vi.mocked(pipelineApi.getEventSyncTeamAliases).mockResolvedValue({ groups: [] });
      vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
    });
    afterEach(() => vi.restoreAllMocks());

    it.each([
      ['a trailing slash', (url: string) => `${url}/`],
      ['a path and fragment', (url: string) => `${url}/web/index.html#top`],
      ['an upper-case scheme', (url: string) => url.replace('http://', 'HTTP://')],
    ])('saves %s without asking for the secret', async (_label, respell) => {
      const user = userEvent.setup();
      const destination = await renderLoaded(pair, pair.stored);

      await user.clear(destination);
      await user.type(destination, respell(pair.storedDestination));

      expect(screen.queryByTestId(pair.hintTestId)).not.toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: /Save Settings/i }));
      await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
      expect(lastSaveBody()).not.toHaveProperty(pair.secretField);
    });

    it.each([
      ['userinfo', (url: string) => `${url}@evil.test`],
      ['a fragment hiding the saved host', (url: string) => `http://evil.test#@${url.split('//')[1]}`],
    ])('still asks for the secret for %s that sends it elsewhere', async (_label, respell) => {
      const user = userEvent.setup();
      const destination = await renderLoaded(pair, pair.stored);

      await user.clear(destination);
      await user.type(destination, respell(pair.storedDestination));

      expect(screen.getByTestId(pair.hintTestId)).toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: /Save Settings/i }));
      expect(api.saveSettings).not.toHaveBeenCalled();
    });
  },
);

describe('SettingsTab: the SMTP host is compared as typed (bead ivxuv)', () => {
  const smtp = PAIRS[0];

  beforeEach(() => {
    vi.resetAllMocks();
    notificationMocks.notify.mockReturnValue('toast-id');
    vi.mocked(api.saveSettings).mockResolvedValue({ status: 'ok', configured: true, server_changed: false });
    vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
    vi.mocked(api.listAlertMethods).mockResolvedValue([]);
    vi.mocked(api.getStreamGroups).mockResolvedValue([]);
    vi.mocked(pipelineApi.getEventSyncTeamAliases).mockResolvedValue({ groups: [] });
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
  });
  afterEach(() => vi.restoreAllMocks());

  it.each(['SMTP.STORED.TEST', 'smtp.stored.test.'])('asks for the password for %s', async (host) => {
    const user = userEvent.setup();
    const destination = await renderLoaded(smtp, smtp.stored);

    await user.clear(destination);
    await user.type(destination, host);

    expect(screen.getByTestId(smtp.hintTestId)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));
    expect(api.saveSettings).not.toHaveBeenCalled();
  });
});

describe('SettingsTab: SMTP test with a changed host (bead ivxuv)', () => {
  const smtp = PAIRS[0];

  beforeEach(() => {
    vi.resetAllMocks();
    notificationMocks.notify.mockReturnValue('toast-id');
    vi.mocked(api.saveSettings).mockResolvedValue({ status: 'ok', configured: true, server_changed: false });
    vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
    vi.mocked(api.listAlertMethods).mockResolvedValue([]);
    vi.mocked(api.getStreamGroups).mockResolvedValue([]);
    vi.mocked(pipelineApi.getEventSyncTeamAliases).mockResolvedValue({ groups: [] });
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
    vi.mocked(api.testSmtpConnection).mockResolvedValue({ success: true, message: 'sent' });
  });
  afterEach(() => vi.restoreAllMocks());

  it('asks for the password before testing a new host with a stored one', async () => {
    const user = userEvent.setup();
    const destination = await renderLoaded(smtp, smtp.stored);
    await user.clear(destination);
    await user.type(destination, smtp.newDestination);
    await user.type(screen.getByLabelText('Test Recipient Email'), 'to@example.test');

    await user.click(screen.getByRole('button', { name: /Send Test Email/i }));

    expect(api.testSmtpConnection).not.toHaveBeenCalled();
    expect(notificationMocks.error).toHaveBeenCalledWith(
      expect.stringContaining('Enter the SMTP password'), 'SMTP Test',
    );
  });

  it('tests the saved host with the stored password, as before', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, smtp.stored);
    await user.type(screen.getByLabelText('Test Recipient Email'), 'to@example.test');

    await user.click(screen.getByRole('button', { name: /Send Test Email/i }));

    await waitFor(() => expect(api.testSmtpConnection).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.testSmtpConnection).mock.calls[0][0]).toMatchObject({
      smtp_host: smtp.storedDestination,
      smtp_password: '',
    });
  });
});

// Bead sx6mj: Security set to None sends the SMTP password in the clear, so a
// downgrade from TLS or SSL asks for the password again, as a new host does.
// An upgrade, or a switch between TLS and SSL, keeps the stored password.
describe('SettingsTab: SMTP security set to None needs the password again (bead sx6mj)', () => {
  const smtp = PAIRS[0];
  const tlsStored = { ...smtp.stored, smtp_use_tls: true, smtp_use_ssl: false } as Partial<Settings>;
  const sslStored = { ...smtp.stored, smtp_use_tls: false, smtp_use_ssl: true } as Partial<Settings>;
  const noneStored = { ...smtp.stored, smtp_use_tls: false, smtp_use_ssl: false } as Partial<Settings>;

  beforeEach(() => {
    vi.resetAllMocks();
    notificationMocks.notify.mockReturnValue('toast-id');
    vi.mocked(api.saveSettings).mockResolvedValue({ status: 'ok', configured: true, server_changed: false });
    vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
    vi.mocked(api.listAlertMethods).mockResolvedValue([]);
    vi.mocked(api.getStreamGroups).mockResolvedValue([]);
    vi.mocked(pipelineApi.getEventSyncTeamAliases).mockResolvedValue({ groups: [] });
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
    vi.mocked(api.testSmtpConnection).mockResolvedValue({ success: true, message: 'sent' });
  });
  afterEach(() => vi.restoreAllMocks());

  const security = () => screen.getByLabelText('Security', { selector: 'select' });

  it.each([['TLS', tlsStored], ['SSL', sslStored]])(
    'from %s to None with the password blank shows the hint and does not save',
    async (_mode, stored) => {
      const user = userEvent.setup();
      await renderLoaded(smtp, stored);
      expect(screen.queryByTestId('smtp-password-security-hint')).not.toBeInTheDocument();

      await user.selectOptions(security(), 'none');

      expect(screen.getByTestId('smtp-password-security-hint')).toBeInTheDocument();
      expect(screen.queryByTestId(smtp.hintTestId)).not.toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: /Save Settings/i }));
      expect(api.saveSettings).not.toHaveBeenCalled();
      expect(notificationMocks.error).toHaveBeenCalledWith(
        expect.stringContaining('SMTP password is required when setting SMTP security to None'), 'Save Failed',
      );
    },
  );

  it('sends the typed password with Security set to None', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, tlsStored);

    await user.selectOptions(security(), 'none');
    await user.type(screen.getByLabelText(smtp.secretLabel), 'synthetic-new-secret');
    expect(screen.queryByTestId('smtp-password-security-hint')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    expect(lastSaveBody()).toMatchObject({
      smtp_use_tls: false, smtp_use_ssl: false, smtp_password: 'synthetic-new-secret',
    });
  });

  it.each([
    ['TLS to SSL', tlsStored, 'ssl'],
    ['SSL to TLS', sslStored, 'tls'],
    ['None to TLS', noneStored, 'tls'],
  ])('%s keeps the stored password', async (_label, stored, next) => {
    const user = userEvent.setup();
    await renderLoaded(smtp, stored);

    await user.selectOptions(security(), next);
    expect(screen.queryByTestId('smtp-password-security-hint')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    expect(lastSaveBody()).not.toHaveProperty('smtp_password');
  });

  it('an already unencrypted setup saves with no password', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, noneStored);

    expect(screen.queryByTestId('smtp-password-security-hint')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
  });

  it('with no stored password, None needs none', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, { ...smtp.noSecretStored, smtp_use_tls: true, smtp_use_ssl: false } as Partial<Settings>);

    await user.selectOptions(security(), 'none');
    expect(screen.queryByTestId('smtp-password-security-hint')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
  });

  it('after saving None with the password, None is the new baseline', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, tlsStored);

    await user.selectOptions(security(), 'none');
    await user.type(screen.getByLabelText(smtp.secretLabel), 'synthetic-new-secret');
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));
    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));

    await waitFor(() => expect(screen.getByRole('button', { name: /Save Settings/i })).toBeEnabled());
    expect(screen.queryByTestId('smtp-password-security-hint')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));
    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(2));
  });

  it('asks for the password before testing with Security set to None', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, tlsStored);
    await user.selectOptions(security(), 'none');
    await user.type(screen.getByLabelText('Test Recipient Email'), 'to@example.test');

    await user.click(screen.getByRole('button', { name: /Send Test Email/i }));

    expect(api.testSmtpConnection).not.toHaveBeenCalled();
    expect(notificationMocks.error).toHaveBeenCalledWith(
      expect.stringContaining('Enter the SMTP password to test with Security set to None'), 'SMTP Test',
    );
  });

  it('the stored-password hint says None needs the password again', async () => {
    await renderLoaded(smtp, tlsStored);

    const section = screen.getByLabelText(smtp.secretLabel).closest('.form-group-vertical') as HTMLElement;
    expect(section.textContent).toMatch(/Security to None/);
  });
});

// Bead sx6mj, PO decision: the SMTP port is part of where the password goes,
// so a new port asks for the password again, as a new host does. Changing
// only the security level among encrypted modes keeps it.
describe('SettingsTab: a new SMTP port needs the password again (bead sx6mj)', () => {
  const smtp = PAIRS[0];
  const stored = { ...smtp.stored, smtp_port: 587, smtp_use_tls: true, smtp_use_ssl: false } as Partial<Settings>;

  beforeEach(() => {
    vi.resetAllMocks();
    notificationMocks.notify.mockReturnValue('toast-id');
    vi.mocked(api.saveSettings).mockResolvedValue({ status: 'ok', configured: true, server_changed: false });
    vi.mocked(api.getChannelProfiles).mockResolvedValue([]);
    vi.mocked(api.listAlertMethods).mockResolvedValue([]);
    vi.mocked(api.getStreamGroups).mockResolvedValue([]);
    vi.mocked(pipelineApi.getEventSyncTeamAliases).mockResolvedValue({ groups: [] });
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
    vi.mocked(api.testSmtpConnection).mockResolvedValue({ success: true, message: 'sent' });
  });
  afterEach(() => vi.restoreAllMocks());

  const port = () => screen.getByLabelText('SMTP Port') as HTMLInputElement;

  it('a new port with the password blank shows the hint and does not save', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, stored);
    expect(screen.queryByTestId('smtp-password-port-hint')).not.toBeInTheDocument();

    fireEvent.change(port(), { target: { value: '2525' } });

    expect(screen.getByTestId('smtp-password-port-hint')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));
    expect(api.saveSettings).not.toHaveBeenCalled();
    expect(notificationMocks.error).toHaveBeenCalledWith(
      expect.stringContaining('SMTP password is required when changing the SMTP port'), 'Save Failed',
    );
  });

  it('sends the typed password with the new port', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, stored);

    fireEvent.change(port(), { target: { value: '2525' } });
    await user.type(screen.getByLabelText(smtp.secretLabel), 'synthetic-new-secret');
    expect(screen.queryByTestId('smtp-password-port-hint')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    expect(lastSaveBody()).toMatchObject({ smtp_port: 2525, smtp_password: 'synthetic-new-secret' });
  });

  it('changing only TLS to SSL on the same port keeps the password', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, stored);

    await user.selectOptions(screen.getByLabelText('Security', { selector: 'select' }), 'ssl');
    expect(screen.queryByTestId('smtp-password-port-hint')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    expect(lastSaveBody()).not.toHaveProperty('smtp_password');
  });

  it('a port set back to the saved one asks for nothing', async () => {
    await renderLoaded(smtp, stored);

    fireEvent.change(port(), { target: { value: '2525' } });
    fireEvent.change(port(), { target: { value: '587' } });

    expect(screen.queryByTestId('smtp-password-port-hint')).not.toBeInTheDocument();
  });

  it('a new port and Security None together show one hint', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, stored);

    fireEvent.change(port(), { target: { value: '25' } });
    await user.selectOptions(screen.getByLabelText('Security', { selector: 'select' }), 'none');

    expect(screen.getByTestId('smtp-password-security-hint')).toBeInTheDocument();
    expect(screen.queryByTestId('smtp-password-port-hint')).not.toBeInTheDocument();
  });

  it('with no stored password, a new port needs none', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, { ...smtp.noSecretStored, smtp_port: 587 } as Partial<Settings>);

    fireEvent.change(port(), { target: { value: '25' } });
    expect(screen.queryByTestId('smtp-password-port-hint')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Save Settings/i }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
  });

  it('asks for the password before testing another port', async () => {
    const user = userEvent.setup();
    await renderLoaded(smtp, stored);
    fireEvent.change(port(), { target: { value: '2525' } });
    await user.type(screen.getByLabelText('Test Recipient Email'), 'to@example.test');

    await user.click(screen.getByRole('button', { name: /Send Test Email/i }));

    expect(api.testSmtpConnection).not.toHaveBeenCalled();
    expect(notificationMocks.error).toHaveBeenCalledWith(
      expect.stringContaining('Enter the SMTP password to test a port other than the saved one'), 'SMTP Test',
    );
  });
});

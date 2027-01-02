/**
 * The Settings section rail must be complete, and its anchors must resolve,
 * from FIRST PAINT — not once each page's fetch settles (bead
 * enhancedchannelmanager-b32co; the Stats half is 22fef24d / bead mch8j).
 *
 * WHY THIS IS WORSE ON SETTINGS THAN ON STATS. `StickySectionNav` selects
 * Settings sections with `.settings-section, [data-settings-section]` and
 * generates each section's `id` by SLUGGING ITS LABEL. Stats pins its ids
 * explicitly; Settings cannot, because `discover()` discards any existing
 * `settings-`-prefixed id in favour of the generated one. So on Settings a
 * section that is absent — or present but unlabelled — has no anchor AT ALL,
 * and a shared `#settings/<page>?section=…` link has nothing to name.
 *
 * TWO CONTRACTS, ASSERTED TOGETHER, because they are one contract: the rail's
 * entries AND the exact id strings. A section that gained a label but whose
 * slug changed would still break every previously-shared link. The id strings
 * below were read off the rendered app before this bead was fixed — they are
 * the ids already in circulation, not ids invented here.
 *
 * EVERY RELEVANT FETCH STAYS PENDING FOR THE WHOLE TEST, so nothing here can
 * pass by waiting for a page to settle. `getSettings` is pending too: nothing
 * on these pages is gated on it, which is itself worth pinning.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, within, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

vi.mock('../../services/channelNameMappings', () => ({
  getChannelNameMappings: vi.fn(),
  saveChannelNameMapping: vi.fn(),
  deleteChannelNameMapping: vi.fn(),
}));

vi.mock('../../services/api', () => ({
  getSettings: vi.fn(),
  saveSettings: vi.fn(),
  getChannelProfiles: vi.fn(),
  generateMCPApiKey: vi.fn(),
  revokeMCPApiKey: vi.fn(),
  getMCPStatus: vi.fn(),
  getAuthSettings: vi.fn(),
  updateAuthSettings: vi.fn(),
  listAlertMethods: vi.fn(),
  getM3UAccounts: vi.fn(),
  getExportSections: vi.fn(),
  listSavedBackups: vi.fn(),
  getStreams: vi.fn(),
  getProbeHistory: vi.fn(),
  getProbeProgress: vi.fn(),
  getM3UDigestSettings: vi.fn(),
  updateM3UDigestSettings: vi.fn(),
  sendTestM3UDigest: vi.fn(),
  // bead vw2e3: the auto-hide section's reads stay pending, so it renders its
  // heading (a rail entry) without a result.
  getAutoHideSettings: vi.fn(() => new Promise(() => {})),
  getAutoHiddenChannels: vi.fn(() => new Promise(() => {})),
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

vi.mock('../../hooks/useAuth', () => ({
  useAuth: () => ({ user: { is_admin: true, username: 'admin' } }),
}));

// Sub-components pulled in at SettingsTab module scope that none of these
// pages render. AuthSettingsSection and MCPSettingsSection are deliberately
// NOT stubbed — they are two of the three pages under test.
vi.mock('../settings/NormalizationEngineSection', () => ({
  NormalizationEngineSection: () => <div data-testid="stub-normalization" />,
}));
vi.mock('../settings/TagEngineSection', () => ({
  TagEngineSection: () => <div data-testid="stub-tag-engine" />,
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
vi.mock('../ScheduledTasksSection', () => ({
  ScheduledTasksSection: () => <div data-testid="stub-scheduled-tasks" />,
}));
vi.mock('../SettingsModal', () => ({
  SettingsModal: () => <div data-testid="stub-settings-modal" />,
}));
vi.mock('../DeleteOrphanedGroupsModal', () => ({
  DeleteOrphanedGroupsModal: () => <div data-testid="stub-delete-orphaned" />,
}));

import * as api from '../../services/api';
import * as mappings from '../../services/channelNameMappings';
import type { SettingsPage } from '../../hooks';
import { SettingsTab } from './SettingsTab';

/** A promise that never settles — the page stays in its loading branch. */
const pending = <T,>() => new Promise<T>(() => {});

const idleProbe = {
  in_progress: false, total: 0, current: 0, status: 'idle', current_stream: '',
  success_count: 0, failed_count: 0, skipped_count: 0, black_screen_count: 0,
  low_fps_count: 0, percentage: 0,
};

function renderPage(page: SettingsPage) {
  return render(<SettingsTab onSaved={vi.fn()} initialSettingsPage={page} />);
}

/**
 * Asserts the rail lists exactly `sections` in order, and that each one's
 * anchor exists under the id a shared link would name.
 */
async function expectRail(container: HTMLElement, sections: readonly (readonly [string, string])[]) {
  const nav = await screen.findByRole('navigation', { name: 'On this page' });
  expect(within(nav).getAllByRole('button').map((b) => b.textContent))
    .toEqual(sections.map(([label]) => label));
  for (const [, id] of sections) {
    expect(container.querySelector(`#${id}`), id).toBeInTheDocument();
  }
}

describe('Settings section rail — complete from first paint (bead b32co)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Element.prototype.scrollTo = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
    // SettingsTab's own mount fetches. `getSettings` stays pending on purpose:
    // no section on any page under test is gated on it.
    vi.mocked(api.getSettings).mockReturnValue(pending());
    vi.mocked(api.getStreams).mockResolvedValue({ count: 0, next: null, previous: null, results: [] });
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
    vi.mocked(api.getProbeHistory).mockResolvedValue([]);
    vi.mocked(api.getProbeProgress).mockResolvedValue(idleProbe);
  });

  it('lists every M3U Digest section while the digest fetch is still pending', async () => {
    vi.mocked(api.getM3UDigestSettings).mockReturnValue(pending());
    vi.mocked(api.getM3UAccounts).mockReturnValue(pending());

    const { container } = renderPage('m3u-digest');

    // This is the loading window, not a settled page.
    expect(screen.getByText('Loading digest settings...')).toBeInTheDocument();
    await expectRail(container, [
      ['Digest Notifications', 'settings-m3u-digest-section-digest-notifications'],
      ['Frequency', 'settings-m3u-digest-section-frequency'],
      ['Content Filters', 'settings-m3u-digest-section-content-filters'],
      ['Account Filter', 'settings-m3u-digest-section-account-filter'],
      // GH #1069 (bead w17a3): include scoping sits before the exclusions.
      ['Include Patterns', 'settings-m3u-digest-section-include-patterns'],
      ['Exclude Patterns', 'settings-m3u-digest-section-exclude-patterns'],
      ['Email Recipients', 'settings-m3u-digest-section-email-recipients'],
      ['Discord Notification', 'settings-m3u-digest-section-discord-notification'],
      // Bead 0m06f.7.2: the digest can also go to generic webhooks.
      ['Webhook Notification', 'settings-m3u-digest-section-webhook-notification'],
      // Policy decision of 2026-11-29 (bead ue130): listed before any digest exists.
      ['Last Digest', 'settings-m3u-digest-section-last-digest'],
    ]);
  });

  it('explains an empty Last Digest in the section once the digest settings have loaded (bead ue130)', async () => {
    vi.mocked(api.getM3UDigestSettings).mockResolvedValue({
      id: 1, enabled: false, frequency: 'daily', email_recipients: [],
      include_group_changes: true, include_stream_changes: true, show_detailed_list: false,
      min_changes_threshold: 1, send_to_discord: false,
      exclude_group_patterns: [], exclude_stream_patterns: [], account_ids: [],
      last_digest_at: null, created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
    } as unknown as Awaited<ReturnType<typeof api.getM3UDigestSettings>>);

    const { container } = renderPage('m3u-digest');

    // The settled card replaces the loading placeholder, so wait on the text
    // rather than on the section element (which exists from first paint).
    const hint = await screen.findByText('No digest sent yet.');
    expect(hint.closest('.settings-section')).toBe(
      container.querySelector('#settings-m3u-digest-section-last-digest'),
    );
  });

  it('lists Probe History with an empty state while the probe-history fetch is still pending (bead ue130)', async () => {
    vi.mocked(api.getProbeHistory).mockReturnValue(pending());

    const { container } = renderPage('maintenance');

    await expectRail(container, [
      ['Stream Probing', 'settings-maintenance-section-stream-probing'],
      ['Hide Channels Whose Streams All Fail', 'settings-maintenance-section-auto-hide-broken-channels'],
      ['Reset Probe State', 'settings-maintenance-section-reset-probe-state'],
      ['Probe History', 'settings-maintenance-section-probe-history'],
      ['Orphaned Channel Groups', 'settings-maintenance-section-orphaned-channel-groups'],
      ['Strike Rule', 'settings-maintenance-section-strike-rule'],
      ['Stale Streams', 'settings-maintenance-section-stale-streams'],
      ['Auto-Created Channels', 'settings-maintenance-section-auto-created-channels'],
      ['Channel Groups Diagnostic', 'settings-maintenance-section-channel-groups-diagnostic'],
      ['Channel Groups With Streams', 'settings-maintenance-section-channel-groups-with-streams'],
    ]);
    const section = container.querySelector<HTMLElement>('#settings-maintenance-section-probe-history');
    // Still pending: the section must not claim there are no runs.
    expect(within(section as HTMLElement).queryByText('No probe runs yet.')).not.toBeInTheDocument();
    expect(within(section as HTMLElement).getByText('Loading…')).toBeInTheDocument();
  });

  it('says "No probe runs yet." only once the probe-history fetch resolves with zero rows (bead ue130)', async () => {
    vi.mocked(api.getProbeHistory).mockResolvedValue([]);

    const { container } = renderPage('maintenance');

    expect(await screen.findByText('No probe runs yet.')).toBeInTheDocument();
    const section = container.querySelector<HTMLElement>('#settings-maintenance-section-probe-history');
    expect(within(section as HTMLElement).queryByText('Loading…')).not.toBeInTheDocument();
  });

  it('does not claim "No probe runs yet." when the probe-history fetch fails (bead ue130)', async () => {
    vi.mocked(api.getProbeHistory).mockRejectedValue(new Error('boom'));

    const { container } = renderPage('maintenance');

    expect(await screen.findByText('Probe history could not be loaded.')).toBeInTheDocument();
    expect(container.textContent).not.toContain('No probe runs yet.');
  });

  it('keeps the stale Probe History rows and says so when a later reload fails (bead ue130)', async () => {
    const run = {
      timestamp: '2026-11-28T10:00:00Z', end_timestamp: '2026-11-28T10:05:00Z', duration_seconds: 300,
      total: 12, success_count: 10, failed_count: 2, skipped_count: 0, status: 'completed',
      success_streams: [], failed_streams: [],
    } as unknown as Awaited<ReturnType<typeof api.getProbeHistory>>[number];
    vi.mocked(api.getProbeHistory)
      .mockResolvedValueOnce([run])
      .mockRejectedValue(new Error('reload failed'));
    // First poll sees a probe running (arms the poll); the next sees it done,
    // which is what triggers the history reload.
    vi.mocked(api.getProbeProgress)
      .mockResolvedValueOnce({ ...idleProbe, in_progress: true, total: 12, status: 'running' })
      .mockResolvedValue(idleProbe);

    const { container } = renderPage('maintenance');

    expect(await screen.findByText('Could not refresh probe history.', {}, { timeout: 4000 })).toBeInTheDocument();
    const section = container.querySelector<HTMLElement>('#settings-maintenance-section-probe-history');
    expect(section?.querySelectorAll('.probe-history-item')).toHaveLength(1);
    expect(within(section as HTMLElement).queryByText('No probe runs yet.')).not.toBeInTheDocument();
  });

  it('mounts the mapping manager with its own CRUD saves and a stable section anchor', async () => {
    const user = userEvent.setup();
    vi.mocked(mappings.getChannelNameMappings).mockResolvedValue({ mappings: [] });
    vi.mocked(mappings.saveChannelNameMapping).mockResolvedValue({ id: 1, preferred_name: 'Stars TV', aliases: ['Stars.TV'] });
    vi.mocked(mappings.deleteChannelNameMapping).mockResolvedValue(undefined);
    const { container } = renderPage('normalization');
    expect(screen.getByRole('heading', { name: 'Mapped channels' })).toBeInTheDocument();
    await expectRail(container, [
      ['Default Behavior', 'settings-normalization-section-default-behavior'],
      ['Country Prefix Format', 'settings-normalization-section-country-prefix-format'],
      ['Mapped channels', 'settings-normalization-section-mapped-channels'],
    ]);
    const manager = within(screen.getByRole('region', { name: 'Mapped channels' }));
    await user.click(await manager.findByRole('button', { name: 'Add mapping' }));
    await user.type(manager.getByLabelText('Preferred name'), 'Stars TV');
    await user.type(manager.getByLabelText('Alternative names (one per line)'), 'Stars.TV');
    await user.click(manager.getByRole('button', { name: 'Save mapping' }));
    expect(mappings.saveChannelNameMapping).toHaveBeenCalledWith({ preferred_name: 'Stars TV', aliases: ['Stars.TV'] }, undefined);
    await user.click(await manager.findByRole('button', { name: 'Edit Stars TV' }));
    await user.click(manager.getByRole('button', { name: 'Save mapping' }));
    expect(mappings.saveChannelNameMapping).toHaveBeenLastCalledWith({ preferred_name: 'Stars TV', aliases: ['Stars.TV'] }, 1);
    await user.click(await manager.findByRole('button', { name: 'Remove Stars TV' }));
    expect(mappings.deleteChannelNameMapping).toHaveBeenCalledWith(1);
    expect(await manager.findByText('No mappings defined.')).toBeInTheDocument();
    expect(api.saveSettings).not.toHaveBeenCalled();
    expect(screen.queryByRole('status', { name: 'Unsaved settings' })).not.toBeInTheDocument();
  });

  it('keeps mapping API permission denials visible in Settings without saving', async () => {
    const user = userEvent.setup();
    vi.mocked(mappings.getChannelNameMappings).mockResolvedValue({ mappings: [] });
    vi.mocked(mappings.saveChannelNameMapping).mockRejectedValue(new Error('Admin access required'));
    renderPage('normalization');
    const manager = within(screen.getByRole('region', { name: 'Mapped channels' }));
    await user.click(await manager.findByRole('button', { name: 'Add mapping' }));
    await user.type(manager.getByLabelText('Preferred name'), 'Stars TV');
    await user.click(manager.getByRole('button', { name: 'Save mapping' }));
    expect(await manager.findByRole('alert')).toHaveTextContent('Admin access required');
    expect(manager.getByLabelText('Preferred name')).toHaveValue('Stars TV');
    expect(manager.queryByText(/Mapping saved/)).not.toBeInTheDocument();
    expect(api.saveSettings).not.toHaveBeenCalled();
  });

  it('lists every Authentication section while the auth fetch is still pending', async () => {
    vi.mocked(api.getAuthSettings).mockReturnValue(pending());

    const { container } = renderPage('auth-settings');

    expect(screen.getByText('Loading authentication settings...')).toBeInTheDocument();
    await expectRail(container, [
      ['Global Settings', 'settings-auth-settings-section-global-settings'],
      ['Local Authentication', 'settings-auth-settings-section-local-authentication'],
      ['Dispatcharr SSO', 'settings-auth-settings-section-dispatcharr-sso'],
    ]);
  });

  it('lists every always-present MCP section while the MCP fetches are still pending', async () => {
    // MCPSettingsSection waits on the same `getSettings` the whole tab uses,
    // which is already pending above; `getMCPStatus` joins it.
    vi.mocked(api.getMCPStatus).mockReturnValue(pending());

    const { container } = renderPage('mcp-settings');

    expect(screen.getByText('Loading MCP settings...')).toBeInTheDocument();
    // "Connection" and "Available Tools" are listed even before a key exists
    // (policy decision of 2026-11-29, bead ue130): the rail is a stable map of the page.
    await expectRail(container, [
      ['Server Status', 'settings-mcp-settings-section-server-status'],
      ['API Key', 'settings-mcp-settings-section-api-key'],
      ['Connection', 'settings-mcp-settings-section-connection'],
      ['Available Tools', 'settings-mcp-settings-section-available-tools'],
    ]);
  });

  it('keeps Connection and Available Tools in the rail with in-section empty states when no MCP key is configured (bead ue130)', async () => {
    vi.mocked(api.getSettings).mockResolvedValue(
      { mcp_api_key_configured: false } as unknown as Awaited<ReturnType<typeof api.getSettings>>,
    );
    vi.mocked(api.getMCPStatus).mockReturnValue(pending());

    const { container } = renderPage('mcp-settings');

    await waitFor(() => {
      expect(screen.queryByText('Loading MCP settings...')).not.toBeInTheDocument();
    });
    await expectRail(container, [
      ['Server Status', 'settings-mcp-settings-section-server-status'],
      ['API Key', 'settings-mcp-settings-section-api-key'],
      ['Connection', 'settings-mcp-settings-section-connection'],
      ['Available Tools', 'settings-mcp-settings-section-available-tools'],
    ]);
    const connection = container.querySelector<HTMLElement>('#settings-mcp-settings-section-connection');
    expect(within(connection as HTMLElement).getByText('Generate a key above.')).toBeInTheDocument();
    const tools = container.querySelector<HTMLElement>('#settings-mcp-settings-section-available-tools');
    // The static catalog renders with no key at all.
    expect(tools?.querySelectorAll('.mcp-tool-card').length).toBeGreaterThan(0);
  });
});

/**
 * The Maintenance page's probe-progress banner is a transient status card, not
 * a settings section: it mounts only while a probe is running and has no
 * heading of its own. It used to carry `.settings-section` for card chrome,
 * which put it inside the rail's selector while leaving it unlabelled — so
 * `discover()` skipped it and it never received an id, forever.
 *
 * The general contract this pins: NOTHING the rail's selector matches may be
 * unlabelled. An unlabelled match is a card that can never be linked to.
 */
describe('Settings section rail — the probe-progress banner is not a section (bead b32co)', () => {
  const runningProbe = {
    ...idleProbe, in_progress: true, total: 100, current: 37, status: 'running',
    current_stream: 'Example HD', success_count: 30, failed_count: 5, skipped_count: 2, percentage: 37,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    Element.prototype.scrollTo = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
    vi.mocked(api.getSettings).mockReturnValue(pending());
    vi.mocked(api.getStreams).mockResolvedValue({ count: 0, next: null, previous: null, results: [] });
    vi.mocked(api.getM3UAccounts).mockResolvedValue([]);
    vi.mocked(api.getProbeHistory).mockResolvedValue([]);
    vi.mocked(api.getProbeProgress).mockResolvedValue(runningProbe);
  });

  afterEach(() => {
    vi.mocked(api.getProbeProgress).mockResolvedValue(idleProbe);
  });

  it('shows the running-probe banner without adding a rail entry or an unlabelled section', async () => {
    const { container } = renderPage('maintenance');

    // The banner is on screen — this is the state the defect lived in.
    await waitFor(() => {
      expect(screen.getByText(/Probing streams\.\.\. 37\/100/)).toBeInTheDocument();
    });

    const pane = container.querySelector<HTMLElement>('.settings-content-main');
    expect(pane).not.toBeNull();
    const matches = [...pane!.querySelectorAll<HTMLElement>('.settings-section, [data-settings-section]')];
    const unlabelled = matches.filter((el) => !el.id);
    expect(unlabelled.map((el) => el.className)).toEqual([]);

    // "Reset Probe State" is in this list BECAUSE a probe is running: the
    // section is unconditional since bead enhancedchannelmanager-xg9gp, so the
    // rail no longer loses an entry — and shift every entry below it — when a
    // backend-scheduled probe starts under the reader.
    await expectRail(container, [
      ['Stream Probing', 'settings-maintenance-section-stream-probing'],
      ['Hide Channels Whose Streams All Fail', 'settings-maintenance-section-auto-hide-broken-channels'],
      ['Reset Probe State', 'settings-maintenance-section-reset-probe-state'],
      ['Probe History', 'settings-maintenance-section-probe-history'],
      ['Orphaned Channel Groups', 'settings-maintenance-section-orphaned-channel-groups'],
      ['Strike Rule', 'settings-maintenance-section-strike-rule'],
      ['Stale Streams', 'settings-maintenance-section-stale-streams'],
      ['Auto-Created Channels', 'settings-maintenance-section-auto-created-channels'],
      ['Channel Groups Diagnostic', 'settings-maintenance-section-channel-groups-diagnostic'],
      ['Channel Groups With Streams', 'settings-maintenance-section-channel-groups-with-streams'],
    ]);
  });
});

/**
 * bead enhancedchannelmanager-xg9gp — the recovery control must not be hidden
 * by the condition it recovers from.
 *
 * THE LOOP THIS PINS SHUT. "Reset Stuck Probe" calls
 * `force_reset_probe_state()`, the only thing in the backend that clears
 * `StreamProber._probing_in_progress`. That flag is what the probe-progress
 * poll reports as `in_progress`, which is what drives `probingAll`, which used
 * to gate the whole section behind `{!probingAll && …}`. So a probe that wedges
 * reports `in_progress: true` forever, and the section that clears the flag is
 * never rendered. The banner's Cancel is not an escape hatch either:
 * `cancel_probe()` only sets `_probe_cancelled = True` for the probe loop to
 * observe, and a wedged loop never observes it.
 *
 * THE PROBE-PROGRESS FETCH RESOLVES HERE, deliberately — `in_progress: true` IS
 * the failure state under test, so it has to arrive. Every OTHER fetch on the
 * page stays pending, so nothing below can pass by waiting for the page to
 * settle.
 */
describe('Settings maintenance — the probe recovery control survives a running probe (bead xg9gp)', () => {
  const runningProbe = {
    ...idleProbe, in_progress: true, total: 100, current: 37, status: 'running',
    current_stream: 'Example HD', success_count: 30, failed_count: 5, skipped_count: 2, percentage: 37,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    Element.prototype.scrollTo = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
    vi.mocked(api.getSettings).mockReturnValue(pending());
    vi.mocked(api.getStreams).mockReturnValue(pending());
    vi.mocked(api.getM3UAccounts).mockReturnValue(pending());
    vi.mocked(api.getProbeHistory).mockReturnValue(pending());
    vi.mocked(api.getProbeProgress).mockResolvedValue(runningProbe);
  });

  afterEach(() => {
    vi.mocked(api.getProbeProgress).mockResolvedValue(idleProbe);
  });

  it('keeps Reset Stuck Probe rendered, enabled and rail-linked while the probe reports in_progress', async () => {
    const { container } = renderPage('maintenance');

    // The banner is up: the page believes a probe is running. This is the
    // exact state an operator following the section's own copy is in.
    await waitFor(() => {
      expect(screen.getByText(/Probing streams\.\.\. 37\/100/)).toBeInTheDocument();
    });

    // Reachable three ways, because a control you cannot get to is not a
    // recovery path: rendered, enabled, and addressable from the rail.
    const reset = screen.getByRole('button', { name: /Reset Stuck Probe/ });
    expect(reset).toBeEnabled();
    expect(container.querySelector('#settings-maintenance-section-reset-probe-state')).toBeInTheDocument();
    const nav = await screen.findByRole('navigation', { name: 'On this page' });
    expect(within(nav).getByRole('button', { name: 'Reset Probe State' })).toBeInTheDocument();

    // Its neighbour is the ordinary control, and it IS suspended during a
    // probe — with the reason attached to the control rather than left to
    // inference, which is what makes hiding unnecessary.
    const clear = screen.getByRole('button', { name: /Clear All Probe Stats/ });
    expect(clear).toBeDisabled();
    expect(clear).toHaveAccessibleDescription(/probe is running/i);
  });

  it('leaves both controls enabled once no probe is running', async () => {
    vi.mocked(api.getProbeProgress).mockResolvedValue(idleProbe);

    renderPage('maintenance');

    const clear = await screen.findByRole('button', { name: /Clear All Probe Stats/ });
    await waitFor(() => expect(clear).toBeEnabled());
    expect(screen.getByRole('button', { name: /Reset Stuck Probe/ })).toBeEnabled();
    expect(screen.queryByText(/probe is running/i)).not.toBeInTheDocument();
  });
});

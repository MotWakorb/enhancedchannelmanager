/**
 * Bead enhancedchannelmanager-oo2mx: Channel Pipeline rule active dates are
 * days in the Settings timezone. App already loads the settings; it hands
 * `user_timezone` to the Channel Pipeline tab (which passes it to the badge
 * and both rule editors) and re-reads it when Settings are saved.
 *
 * Wiring layer: App's real loaders, with the API module stubbed and the tab
 * replaced by a prop-capturing double.
 */
import { act, render, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChannelPipelineTabProps } from './components/channelPipeline/ChannelPipelineTab';

const testState = vi.hoisted(() => ({
  pipelineProps: null as ChannelPipelineTabProps | null,
  settingsOnSaved: null as (() => Promise<void> | void) | null,
  userTimezone: undefined as string | undefined,
}));

vi.mock('./hooks/useAuth', () => ({
  useAuth: () => ({
    user: { id: 7, auth_provider: 'local', username: 'operator', is_admin: true },
    logout: vi.fn(),
  }),
  useAdminNavVisible: () => true,
}));

vi.mock('./components/channelPipeline/ChannelPipelineTab', () => ({
  ChannelPipelineTab: (props: ChannelPipelineTabProps) => {
    testState.pipelineProps = props;
    return <div data-testid="channel-pipeline" />;
  },
}));

vi.mock('./components/tabs/SettingsTab', () => ({
  SettingsTab: ({ onSaved }: { onSaved: () => Promise<void> | void }) => {
    testState.settingsOnSaved = onSaved;
    return <div data-testid="settings" />;
  },
}));

vi.mock('./components/NotificationCenter', () => ({ NotificationCenter: () => null }));

vi.mock('./components', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./components')>();
  return {
    ...actual,
    SettingsModal: () => null,
    EditModeRestoreDialog: () => null,
    EditModeRestoredBadge: () => null,
    TabNavigation: () => null,
    UserMenu: () => null,
    PageHeader: ({ actions }: { actions?: ReactNode }) => <div>{actions}</div>,
    EditModeExitDialog: () => null,
  };
});

vi.mock('./services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./services/api')>();
  return {
    ...actual,
    getHealth: vi.fn().mockResolvedValue({ status: 'healthy', service: 'ECM' }),
    getSettings: vi.fn().mockImplementation(async () => ({
      configured: true,
      default_channel_profile_ids: [],
      stream_sort_priority: [],
      stream_sort_enabled: {},
      m3u_account_priorities: {},
      user_timezone: testState.userTimezone,
    })),
    getChannelGroups: vi.fn().mockResolvedValue([]),
    getChannels: vi.fn().mockResolvedValue({ results: [], count: 0, next: null }),
    getProviderGroupSettings: vi.fn().mockResolvedValue([]),
    getM3UAccounts: vi.fn().mockResolvedValue([]),
    getStreamGroups: vi.fn().mockResolvedValue([]),
    getStreams: vi.fn().mockResolvedValue({ results: [], count: 0, next: null }),
    getAllLogos: vi.fn().mockResolvedValue([]),
    getStreamProfiles: vi.fn().mockResolvedValue([]),
    getChannelProfiles: vi.fn().mockResolvedValue([]),
    getProfileConflictReviews: vi.fn().mockResolvedValue({ reviews: [], total: 0 }),
    getEPGSources: vi.fn().mockResolvedValue([]),
    getEPGData: vi.fn().mockResolvedValue([]),
    getM3UStreamMetadata: vi.fn().mockResolvedValue({ count: 0, metadata: {} }),
  };
});

import App from './App';

describe('App passes the Settings timezone to the Channel Pipeline tab (oo2mx)', () => {
  beforeEach(() => {
    sessionStorage.clear();
    testState.pipelineProps = null;
    testState.settingsOnSaved = null;
    window.history.replaceState({}, '', '#channel-pipeline');
  });

  afterEach(() => {
    window.history.replaceState({}, '', '#');
  });

  it('passes the configured IANA name', async () => {
    testState.userTimezone = 'America/Chicago';
    render(<App />);
    await waitFor(() => expect(testState.pipelineProps?.userTimezone).toBe('America/Chicago'));
  });

  it('passes an empty value (UTC) when the setting is absent', async () => {
    testState.userTimezone = undefined;
    render(<App />);
    await waitFor(() => expect(testState.pipelineProps).not.toBeNull());
    expect(testState.pipelineProps!.userTimezone).toBe('');
  });

  // Review W1: a Settings save re-reads the settings; the new zone must reach
  // the tab without a page reload.
  it('passes the new zone after Settings are saved', async () => {
    testState.userTimezone = 'America/Chicago';
    render(<App />);
    await waitFor(() => expect(testState.pipelineProps?.userTimezone).toBe('America/Chicago'));

    act(() => {
      window.history.pushState({}, '', '#settings');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    await waitFor(() => expect(testState.settingsOnSaved).toBeTypeOf('function'));
    testState.userTimezone = 'Asia/Tokyo';
    await act(async () => {
      await testState.settingsOnSaved!();
    });

    testState.pipelineProps = null;
    act(() => {
      window.history.pushState({}, '', '#channel-pipeline');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    await waitFor(() => expect(testState.pipelineProps?.userTimezone).toBe('Asia/Tokyo'));
  });
});

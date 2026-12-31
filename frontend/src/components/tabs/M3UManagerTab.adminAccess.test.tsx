/**
 * Bead enhancedchannelmanager-f88y3.10: every M3U router write is admin-only
 * when authentication is enabled, and the M3U Manager still renders its row
 * actions for a signed-in non-admin. A refused write must say why rather than
 * read like a server fault. The row actions used to show a bare "Failed to
 * ..." for any error; the modals already surface the server's
 * "Admin access required" through the error's message.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { M3UManagerTab } from './M3UManagerTab';
import * as api from '../../services/api';
import { HttpError } from '../../services/httpClient';
import type { M3UAccount } from '../../types';

vi.mock('../../services/api');

// Stable across renders, as the real hook is memoised.
const mockError = vi.fn();
const stableNotifications = { success: vi.fn(), warning: vi.fn(), error: mockError, info: vi.fn() };
vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => stableNotifications,
}));

const refused = () => new HttpError('Admin access required', 403, 'Admin access required');

function makeAccount(overrides: Partial<M3UAccount> = {}): M3UAccount {
  return {
    id: 2,
    name: 'Xtream Account',
    server_url: 'http://example.com/playlist.m3u',
    file_path: null,
    server_group: null,
    max_streams: 5,
    is_active: true,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    user_agent: null,
    profiles: [],
    locked: false,
    channel_groups: [],
    refresh_interval: 24,
    custom_properties: null,
    account_type: 'XC',
    username: null,
    password_configured: false,
    stale_stream_days: 0,
    priority: 0,
    status: 'success',
    last_message: null,
    enable_vod: true,
    auto_enable_new_groups_live: false,
    auto_enable_new_groups_vod: false,
    auto_enable_new_groups_series: false,
    ...overrides,
  };
}

/** Confirm in the delete dialog (bead h7xxj.1), once its count check settles. */
async function confirmDelete() {
  const button = await screen.findByRole('button', { name: 'Delete M3U account' });
  await waitFor(() => expect(button).not.toHaveAttribute('aria-disabled', 'true'));
  fireEvent.click(button);
}

async function renderTab() {
  render(<M3UManagerTab />);
  await screen.findByText('Xtream Account');
}

describe('M3UManagerTab: refused writes (bead f88y3.10)', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(api.getSettings).mockResolvedValue({} as never);
    vi.mocked(api.getProviderCatchupStatus).mockResolvedValue({});
    vi.mocked(api.getServerGroups).mockResolvedValue([]);
    vi.mocked(api.getM3UAccounts).mockResolvedValue([makeAccount()]);
    vi.stubGlobal('confirm', vi.fn(() => true));
  });

  it('names the missing role when a delete is refused with 403', async () => {
    vi.mocked(api.deleteM3UAccount).mockRejectedValue(refused());
    await renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'Delete account' }));
    await confirmDelete();
    await waitFor(() => expect(mockError).toHaveBeenCalledWith(
      'Failed to delete M3U account: administrator access is required', 'M3U Manager',
    ));
  });

  it('names the missing role when a refresh is refused with 403', async () => {
    vi.mocked(api.refreshM3UAccount).mockRejectedValue(refused());
    await renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'Refresh account' }));
    await waitFor(() => expect(mockError).toHaveBeenCalledWith(
      'Failed to refresh M3U account: administrator access is required', 'M3U Manager',
    ));
  });

  it('names the missing role when enable/disable is refused with 403', async () => {
    vi.mocked(api.patchM3UAccount).mockRejectedValue(refused());
    await renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'Disable account' }));
    await waitFor(() => expect(mockError).toHaveBeenCalledWith(
      'Failed to update M3U account: administrator access is required', 'M3U Manager',
    ));
  });

  it('names the missing role when a VOD refresh is refused with 403', async () => {
    vi.mocked(api.refreshM3UVod).mockRejectedValue(refused());
    await renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'More actions for Xtream Account' }));
    fireEvent.click(screen.getByRole('menuitem', { name: /refresh vod/i }));
    await waitFor(() => expect(mockError).toHaveBeenCalledWith(
      'Failed to refresh VOD: administrator access is required', 'M3U Manager',
    ));
  });

  it('names the missing role when Refresh All is refused with 403', async () => {
    vi.mocked(api.refreshM3UAccount).mockRejectedValue(refused());
    await renderTab();
    fireEvent.click(screen.getByRole('button', { name: /Refresh All/ }));
    await waitFor(() => expect(mockError).toHaveBeenCalledWith(
      'Failed to refresh M3U accounts: administrator access is required', 'M3U Manager',
    ));
  });

  it('keeps the generic message for a non-403 failure', async () => {
    vi.mocked(api.deleteM3UAccount).mockRejectedValue(new HttpError('Internal server error', 500));
    await renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'Delete account' }));
    await confirmDelete();
    await waitFor(() => expect(mockError).toHaveBeenCalledWith(
      'Failed to delete M3U account', 'M3U Manager',
    ));
  });
});

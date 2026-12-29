/**
 * Bead enhancedchannelmanager-nz3y8. Behind an authentication proxy that passes
 * /api/* but redirects /proxy/ts/status to a login page, the Dispatcharr
 * connection test said "Connected" while live stats and stream probing could
 * not work. The backend now returns a non-blocking `live_status_warning`; the
 * modal must show it and keep the connection verified, so saving stays enabled.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { SettingsModal } from './SettingsModal';

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>();
  return {
    ...actual,
    getSettings: vi.fn(),
    testConnection: vi.fn(),
  };
});

const notifications = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => notifications,
}));

import * as api from '../services/api';

const BLOCKED =
  "Dispatcharr's live status page (/proxy/ts/status) redirected ECM to a login page. " +
  'If an authentication proxy sits in front of Dispatcharr, allow /proxy/ts/status for ECM ' +
  "or point ECM at Dispatcharr's internal address.";

async function runTest() {
  render(<SettingsModal isOpen onClose={vi.fn()} onSaved={vi.fn()} />);
  await waitFor(() => expect(api.getSettings).toHaveBeenCalled());
  await userEvent.type(screen.getByLabelText('Password'), 'secret');
  await userEvent.click(screen.getByRole('button', { name: 'Test Connection' }));
  await waitFor(() => expect(api.testConnection).toHaveBeenCalled());
}

describe('SettingsModal live status notice', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getSettings).mockResolvedValue({
      url: 'http://dispatcharr.local:9191',
      auth_method: 'password',
      username: 'admin',
    } as unknown as Awaited<ReturnType<typeof api.getSettings>>);
  });

  it('shows a blocked live status page as a warning and stays connected', async () => {
    vi.mocked(api.testConnection).mockResolvedValue({
      success: true,
      message: 'Connection successful',
      live_status_warning: BLOCKED,
    });

    await runTest();

    await waitFor(() =>
      expect(notifications.warning).toHaveBeenCalledWith(BLOCKED, 'Dispatcharr Live Status'),
    );
    expect(notifications.error).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Connected' })).toBeInTheDocument();
  });

  // Bead enhancedchannelmanager-lkckr: a Dispatcharr user below admin gets
  // answers without stream URLs and M3U/EPG addresses. The backend names what
  // is missing in `user_level_warning`; it is a notice, not a failure.
  it('shows a non-admin Dispatcharr user as a warning and stays connected', async () => {
    const NOT_ADMIN =
      'The Dispatcharr user "kitchen-tv" is not an admin. Dispatcharr 0.35.1 leaves these out ' +
      'of its answers to a non-admin user and reports no error: stream URLs, which stream probing needs.';
    vi.mocked(api.testConnection).mockResolvedValue({
      success: true,
      message: 'Connection successful',
      user_level_warning: NOT_ADMIN,
    });

    await runTest();

    await waitFor(() =>
      expect(notifications.warning).toHaveBeenCalledWith(NOT_ADMIN, 'Dispatcharr User Not Admin'),
    );
    expect(notifications.error).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Connected' })).toBeInTheDocument();
  });

  it('says nothing about live status when the page is readable', async () => {
    vi.mocked(api.testConnection).mockResolvedValue({
      success: true,
      message: 'Connection successful',
    });

    await runTest();

    await waitFor(() => expect(screen.getByRole('button', { name: 'Connected' })).toBeInTheDocument());
    expect(notifications.warning).not.toHaveBeenCalled();
  });
});

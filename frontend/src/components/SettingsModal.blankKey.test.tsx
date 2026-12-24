/**
 * Bead enhancedchannelmanager-3if4m. In API key mode the key field says a
 * blank field keeps the stored key, but Test Connection refused a blank key
 * and Save needs a passed test, so the hint could not be followed. With the
 * URL unchanged, a blank key now tests the stored key server-side (the
 * browser never holds it); a changed URL still needs the key, as the backend
 * requires since xb9i7. The hint says both.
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
    saveSettings: vi.fn(),
  };
});

vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));

import * as api from '../services/api';

const STORED_URL = 'http://dispatcharr.local:9191';
const HINT =
  'Leave blank to keep the stored key. Changing the Dispatcharr URL requires entering the key again.';

function storedSettings(overrides: Record<string, unknown> = {}) {
  vi.mocked(api.getSettings).mockResolvedValue({
    url: STORED_URL,
    auth_method: 'api_key',
    username: '',
    dispatcharr_api_key_configured: true,
    ...overrides,
  } as unknown as Awaited<ReturnType<typeof api.getSettings>>);
}

async function open() {
  render(<SettingsModal isOpen onClose={vi.fn()} onSaved={vi.fn()} />);
  await waitFor(() => expect(api.getSettings).toHaveBeenCalled());
  const urlInput = await screen.findByLabelText('Dispatcharr URL');
  await waitFor(() => expect(urlInput).toHaveValue(STORED_URL));
}

describe('SettingsModal: blank API key with a stored key', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    storedSettings();
    vi.mocked(api.testConnection).mockResolvedValue({ success: true, message: 'Connection successful' });
    vi.mocked(api.saveSettings).mockResolvedValue({} as Awaited<ReturnType<typeof api.saveSettings>>);
  });

  it('describes the key field with both rules', async () => {
    await open();

    expect(screen.getByLabelText('API Key')).toHaveAccessibleDescription(HINT);
  });

  it('shows no keep-the-stored-key hint when no key is stored', async () => {
    storedSettings({ dispatcharr_api_key_configured: false });
    await open();

    expect(screen.queryByText(HINT)).not.toBeInTheDocument();
    expect(screen.getByLabelText('API Key')).toHaveAttribute('placeholder', 'Paste API key');
  });

  it('tests with a blank key on the stored URL, and Save enables after the test passes', async () => {
    await open();
    const save = screen.getByRole('button', { name: 'Save' });
    expect(save).toBeDisabled();

    await userEvent.click(screen.getByRole('button', { name: 'Test Connection' }));

    await waitFor(() => expect(screen.getByRole('button', { name: 'Connected' })).toBeInTheDocument());
    expect(api.testConnection).toHaveBeenCalledWith({
      url: STORED_URL,
      auth_method: 'api_key',
      dispatcharr_api_key: '',
    });
    expect(save).toBeEnabled();

    await userEvent.click(save);
    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    const body = vi.mocked(api.saveSettings).mock.calls[0][0];
    expect(body.url).toBe(STORED_URL);
    expect(body).not.toHaveProperty('dispatcharr_api_key');
  });

  it('keeps Save disabled when the blank-key test fails', async () => {
    vi.mocked(api.testConnection).mockResolvedValue({ success: false, message: 'Invalid API key' });
    await open();

    await userEvent.click(screen.getByRole('button', { name: 'Test Connection' }));

    await waitFor(() => expect(screen.getByRole('button', { name: 'Failed' })).toBeInTheDocument());
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
  });

  it('does not test a blank key when the install is switching from password mode', async () => {
    storedSettings({ auth_method: 'password', username: 'admin' });
    await open();
    await userEvent.click(screen.getByRole('tab', { name: 'API Key' }));

    await userEvent.click(screen.getByRole('button', { name: 'Test Connection' }));

    expect(api.testConnection).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
  });
});

/**
 * Bead enhancedchannelmanager-xb9i7 (security review F1). On an install that
 * signs in to Dispatcharr with an API key, the backend now refuses a new
 * Dispatcharr URL unless the same save sends `dispatcharr_api_key`, so the
 * stored key never follows a URL change to a new host. This modal is the only
 * place the URL is edited. It already asks for the key, the way it asks for
 * the password in password mode: Test Connection needs a typed key, and Save
 * needs a passed test. These tests pin that, so the modal keeps working with
 * the backend rule.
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
const NEW_URL = 'http://dispatcharr.other:9191';

async function openAndChangeUrl() {
  render(<SettingsModal isOpen onClose={vi.fn()} onSaved={vi.fn()} />);
  await waitFor(() => expect(api.getSettings).toHaveBeenCalled());
  const urlInput = await screen.findByLabelText('Dispatcharr URL');
  await waitFor(() => expect(urlInput).toHaveValue(STORED_URL));
  await userEvent.clear(urlInput);
  await userEvent.type(urlInput, NEW_URL);
}

describe('SettingsModal: changing the URL in API key mode', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getSettings).mockResolvedValue({
      url: STORED_URL,
      auth_method: 'api_key',
      username: '',
      dispatcharr_api_key_configured: true,
    } as unknown as Awaited<ReturnType<typeof api.getSettings>>);
    vi.mocked(api.testConnection).mockResolvedValue({
      success: true,
      message: 'Connection successful',
    });
    vi.mocked(api.saveSettings).mockResolvedValue(
      {} as Awaited<ReturnType<typeof api.saveSettings>>,
    );
  });

  it('does not test or save a new URL with the key left blank', async () => {
    await openAndChangeUrl();

    await userEvent.click(screen.getByRole('button', { name: 'Test Connection' }));

    expect(api.testConnection).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
    expect(api.saveSettings).not.toHaveBeenCalled();
  });

  it('sends the typed key with the new URL', async () => {
    await openAndChangeUrl();
    await userEvent.type(screen.getByLabelText('API Key'), 'synthetic-new-key');

    await userEvent.click(screen.getByRole('button', { name: 'Test Connection' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Connected' })).toBeInTheDocument());
    await userEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    const body = vi.mocked(api.saveSettings).mock.calls[0][0];
    expect(body.url).toBe(NEW_URL);
    expect(body.auth_method).toBe('api_key');
    expect(body.dispatcharr_api_key).toBe('synthetic-new-key');
  });
});

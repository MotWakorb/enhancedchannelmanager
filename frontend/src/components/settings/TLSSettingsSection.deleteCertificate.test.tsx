/**
 * Deleting the TLS certificate also turns TLS off, so it is gated by a typed
 * confirmation scoped to the certificate: the operator types its domain, or a
 * fixed phrase when the stored settings carry no domain (bead
 * enhancedchannelmanager-04c0u.12.2).
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import * as api from '../../services/api';
import { TLSSettingsSection } from './TLSSettingsSection';

vi.mock('../../services/api', () => ({
  getTLSStatus: vi.fn(),
  getTLSSettings: vi.fn(),
  configureTLS: vi.fn(),
  deleteCertificate: vi.fn(),
}));

const notifications = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };
vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => notifications,
}));

const status = {
  enabled: true,
  mode: 'manual' as const,
  domain: 'ecm.example.test' as string | null,
  https_port: 6143,
  cert_issued_at: null,
  cert_expires_at: null,
  cert_subject: null,
  cert_issuer: null,
  days_until_expiry: null,
  auto_renew: true,
  last_renewal_attempt: null,
  last_renewal_error: null,
  has_certificate: true,
  certificate_valid: true,
  allow_http_session_cookies: false,
  http_session_cookies_env_override: false,
  session_cookies_plaintext: false,
};

const settings = {
  enabled: true,
  mode: 'manual' as const,
  domain: 'ecm.example.test',
  https_port: 6143,
  acme_email: '',
  use_staging: false,
  dns_provider: '',
  dns_api_token: '',
  dns_zone_id: '',
  aws_access_key_id: '',
  aws_secret_access_key: '',
  aws_region: 'us-east-1',
  auto_renew: true,
  renew_days_before_expiry: 30,
  allow_http_session_cookies: false,
};

async function openDialog() {
  render(<TLSSettingsSection isAdmin />);
  fireEvent.click(await screen.findByRole('button', { name: 'Delete Certificate' }));
  return screen.getByRole('dialog', { name: 'Delete TLS Certificate' });
}

describe('TLS certificate delete confirmation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    vi.mocked(api.getTLSStatus).mockResolvedValue(status);
    vi.mocked(api.getTLSSettings).mockResolvedValue(settings);
    vi.mocked(api.deleteCertificate).mockResolvedValue({ success: true, message: 'deleted' });
  });

  it('asks for the certificate domain and says TLS will be turned off', async () => {
    const dialog = await openDialog();

    expect(window.confirm).not.toHaveBeenCalled();
    expect(dialog).toHaveAccessibleDescription(/ecm\.example\.test/);
    expect(dialog).toHaveAccessibleDescription(/turns TLS off/i);
    expect(within(dialog).getByText('ecm.example.test', { selector: 'label strong' })).toBeInTheDocument();
  });

  it('deletes only after the exact domain is typed', async () => {
    const dialog = await openDialog();
    const confirmButton = within(dialog).getByRole('button', { name: 'Delete certificate' });
    const input = within(dialog).getByLabelText(/Type .* to confirm/);

    fireEvent.change(input, { target: { value: 'ecm.example' } });
    expect(confirmButton).toBeDisabled();
    fireEvent.click(confirmButton);
    expect(api.deleteCertificate).not.toHaveBeenCalled();

    fireEvent.change(input, { target: { value: 'ecm.example.test' } });
    fireEvent.click(confirmButton);
    await waitFor(() => expect(api.deleteCertificate).toHaveBeenCalledTimes(1));
  });

  it('falls back to a fixed phrase when no domain is stored', async () => {
    vi.mocked(api.getTLSStatus).mockResolvedValue({ ...status, domain: null });
    const dialog = await openDialog();

    expect(within(dialog).getByText('DELETE CERTIFICATE', { selector: 'label strong' })).toBeInTheDocument();
    fireEvent.change(within(dialog).getByLabelText(/Type .* to confirm/), { target: { value: 'DELETE CERTIFICATE' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete certificate' }));
    await waitFor(() => expect(api.deleteCertificate).toHaveBeenCalledTimes(1));
  });

  it('sends nothing when cancelled', async () => {
    const dialog = await openDialog();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByRole('dialog', { name: 'Delete TLS Certificate' })).not.toBeInTheDocument();
    expect(api.deleteCertificate).not.toHaveBeenCalled();
  });
});

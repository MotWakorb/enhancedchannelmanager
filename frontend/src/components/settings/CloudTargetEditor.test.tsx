/**
 * CloudTargetEditor provider affordances (bead 0i2vt.8).
 *
 * - WebDAV is offered as a first-class provider and selecting it renders its
 *   credential form (WebDAV URL / Username / Password).
 * - OneDrive is offered and selecting it renders its credential form (bead
 *   td9iy); its Drive ID is required (bead hqn9c).
 * - Dropbox is offered with the refresh-token credentials (bead nponj).
 * - No provider is greyed out as "not yet supported".
 * - An existing OneDrive target renders its editor, with the provider locked.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';

const notify = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };
vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => notify,
}));

vi.mock('../../services/cloudTargetsApi', () => ({
  createCloudTarget: vi.fn().mockResolvedValue({ id: 1 }),
  updateCloudTarget: vi.fn().mockResolvedValue({ id: 1 }),
  testCloudTarget: vi.fn().mockResolvedValue({ success: true }),
  testCloudConnectionInline: vi.fn().mockResolvedValue({ success: true }),
}));

import type { CloudTarget } from '../../types/cloudTargets';
import { CloudTargetEditor } from './CloudTargetEditor';

function renderEditor(target: CloudTarget | null = null) {
  return render(
    <CloudTargetEditor target={target} onClose={vi.fn()} onSaved={vi.fn()} />,
  );
}

function openProviderDropdown() {
  // The provider CustomSelect is the only select in the modal; its trigger
  // shows the current provider label (default: the S3 option).
  fireEvent.click(screen.getByRole('button', { name: /Amazon S3/ }));
}

describe('CloudTargetEditor — provider affordances (0i2vt.8)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('is named and blocks every direct dismissal while creation is pending', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    vi.mocked(cloudApi.createCloudTarget).mockReturnValue(new Promise(() => {}));
    const onClose = vi.fn();
    render(<CloudTargetEditor target={null} onClose={onClose} onSaved={vi.fn()} />);
    const dialog = screen.getByRole('dialog', { name: 'New Cloud Target' });
    fireEvent.change(screen.getByPlaceholderText('My S3 Bucket'), { target: { value: 'Synthetic target' } });
    for (const [label, value] of [[/^Bucket Name/, 'synthetic-bucket'], [/^Access Key ID/, 'synthetic-id'], [/^Secret Access Key/, 'synthetic-key']] as const) {
      const input = screen.getByText(label).closest('.modal-form-group')?.querySelector('input');
      if (!input) throw new Error(`missing field for ${label}`);
      fireEvent.change(input, { target: { value } });
    }
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create Target' }));

    expect(within(dialog).getByRole('button', { name: 'Close' })).toBeDisabled();
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeDisabled();
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(onClose).not.toHaveBeenCalled();
    expect(dialog).toBeInTheDocument();
  });

  it('blocks Close, Cancel, and Escape while Test Connection is pending', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    vi.mocked(cloudApi.testCloudConnectionInline).mockReturnValue(new Promise(() => {}));
    const onClose = vi.fn();
    render(<CloudTargetEditor target={null} onClose={onClose} onSaved={vi.fn()} />);
    const dialog = screen.getByRole('dialog', { name: 'New Cloud Target' });
    const accessKey = screen.getByText(/^Access Key ID/).closest('.modal-form-group')?.querySelector('input');
    if (!accessKey) throw new Error('missing synthetic Access Key ID field');
    fireEvent.change(accessKey, { target: { value: 'synthetic-id' } });
    fireEvent.click(within(dialog).getByRole('button', { name: /Test Connection/ }));

    expect(within(dialog).getByRole('button', { name: 'Close' })).toBeDisabled();
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeDisabled();
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(onClose).not.toHaveBeenCalled();
    expect(dialog).toBeInTheDocument();
  });

  it('offers WebDAV as a selectable provider with its credential fields', () => {
    renderEditor();
    openProviderDropdown();

    const webdavOption = screen.getByRole('option', { name: /WebDAV/ });
    expect(webdavOption).not.toHaveClass('disabled');
    fireEvent.click(webdavOption);

    expect(screen.getByText('WebDAV URL')).toBeInTheDocument();
    expect(screen.getByText('Username')).toBeInTheDocument();
    expect(screen.getByText('Password')).toBeInTheDocument();
    // base_url is required for a new target.
    const urlGroup = screen.getByText('WebDAV URL').closest('.modal-form-group');
    expect(urlGroup?.querySelector('.modal-required')).not.toBeNull();
  });

  it('offers OneDrive and renders its credential form (bead td9iy)', () => {
    renderEditor();
    openProviderDropdown();

    const option = screen.getByRole('option', { name: 'OneDrive' });
    expect(option).not.toHaveClass('disabled');
    expect(option).not.toHaveAttribute('aria-disabled', 'true');

    fireEvent.click(option);
    expect(screen.queryByText('Bucket Name')).not.toBeInTheDocument();
    for (const label of ['Client ID', 'Client Secret', 'Tenant ID']) {
      const group = screen.getByText(label).closest('.modal-form-group');
      expect(group?.querySelector('.modal-required')).not.toBeNull();
    }
    expect(screen.getByText('Drive ID')).toBeInTheDocument();
    expect(screen.getByText('Folder Path')).toBeInTheDocument();
  });

  it('offers Dropbox with the refresh-token credentials (bead nponj)', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor();
    openProviderDropdown();

    const option = screen.getByRole('option', { name: 'Dropbox' });
    expect(option).not.toHaveClass('disabled');
    fireEvent.click(option);

    // The refresh token and app key are required; the app secret is not
    // (a PKCE app has none). No access-token box: those expire in hours.
    for (const [label, required] of [['Refresh Token', true], ['App Key', true], ['App Secret', false]] as const) {
      const group = screen.getByText(label).closest('.modal-form-group');
      expect(group?.querySelector('.modal-required') !== null).toBe(required);
      expect(group?.querySelector('input')).toHaveAttribute('type', 'password');
    }
    expect(screen.queryByText('Access Token')).not.toBeInTheDocument();

    fireEvent.change(screen.getByPlaceholderText('My S3 Bucket'), { target: { value: 'Dropbox' } });
    for (const [label, value] of [['Refresh Token', 'synthetic-refresh'], ['App Key', 'synthetic-key']] as const) {
      const input = screen.getByText(label).closest('.modal-form-group')?.querySelector('input');
      if (!input) throw new Error(`missing field for ${label}`);
      fireEvent.change(input, { target: { value } });
    }
    fireEvent.click(screen.getByRole('button', { name: 'Create Target' }));

    await vi.waitFor(() => expect(cloudApi.createCloudTarget).toHaveBeenCalled());
    const payload = vi.mocked(cloudApi.createCloudTarget).mock.calls[0][0];
    expect(payload.provider_type).toBe('dropbox');
    expect(payload.credentials).toEqual({ refresh_token: 'synthetic-refresh', app_key: 'synthetic-key' });
  });

  it('offers every provider, with none greyed out as "not yet supported"', () => {
    renderEditor();
    openProviderDropdown();

    const options = screen.getAllByRole('option');
    expect(options.map(option => option.textContent)).toEqual([
      'Amazon S3 / S3-Compatible',
      'Google Drive',
      'WebDAV (Nextcloud, ownCloud, NAS)',
      'OneDrive',
      'Dropbox',
    ]);
    for (const option of options) {
      expect(option).not.toHaveClass('disabled');
      expect(option).not.toHaveAttribute('aria-disabled', 'true');
    }
    expect(screen.queryByText(/not yet supported/)).not.toBeInTheDocument();
  });

  describe('OneDrive Drive ID is required (bead hqn9c)', () => {
    function selectOneDrive() {
      renderEditor();
      openProviderDropdown();
      fireEvent.click(screen.getByRole('option', { name: 'OneDrive' }));
    }

    function driveIdInput() {
      const input = screen.getByText('Drive ID').closest('.modal-form-group')?.querySelector('input');
      if (!input) throw new Error('missing Drive ID input');
      return input as HTMLInputElement;
    }

    it('marks Drive ID required and says why inline', () => {
      selectOneDrive();
      const group = screen.getByText('Drive ID').closest('.modal-form-group');
      expect(group?.querySelector('.modal-required')).not.toBeNull();
      const hint = within(group as HTMLElement).getByText(/signs in as an app/i);
      expect(driveIdInput()).toHaveAttribute('aria-describedby', hint.id);
    });

    it('refuses to create a OneDrive target without a Drive ID', async () => {
      const cloudApi = await import('../../services/cloudTargetsApi');
      selectOneDrive();
      fireEvent.change(screen.getByPlaceholderText('My S3 Bucket'), { target: { value: 'Work' } });
      for (const [label, value] of [['Client ID', 'cid'], ['Client Secret', 'sec'], ['Tenant ID', 'contoso.onmicrosoft.com']]) {
        const input = screen.getByText(label).closest('.modal-form-group')?.querySelector('input');
        fireEvent.change(input as HTMLInputElement, { target: { value } });
      }
      fireEvent.click(screen.getByRole('button', { name: /create target/i }));

      expect(cloudApi.createCloudTarget).not.toHaveBeenCalled();
      expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/Drive ID/));
    });
  });

  it('still renders the editor for an existing OneDrive target', () => {
    const target: CloudTarget = {
      id: 7,
      name: 'Legacy OneDrive',
      provider_type: 'onedrive',
      credentials: {},
      upload_path: '/legacy',
      enabled: true,
      insecure: false,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };
    renderEditor(target);

    expect(screen.getByText('Edit Cloud Target')).toBeInTheDocument();
    // The OneDrive credential form still renders so the row stays editable.
    expect(screen.getByText('Tenant ID')).toBeInTheDocument();
    // Provider cannot be changed while editing (pre-existing behavior).
    const trigger = screen.getByRole('button', { name: /OneDrive/ });
    expect(trigger).toBeDisabled();
  });
});

describe('CloudTargetEditor — WebDAV TLS verification opt-out (PR #743 item 2)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  function selectWebdav() {
    openProviderDropdown();
    fireEvent.click(screen.getByRole('option', { name: /WebDAV/ }));
  }

  it('shows the advanced insecure checkbox with a warning for WebDAV only', () => {
    renderEditor();
    // Default provider is S3 — no TLS opt-out affordance.
    expect(screen.queryByTestId('cloud-target-insecure')).not.toBeInTheDocument();

    selectWebdav();
    const checkbox = screen.getByTestId('cloud-target-insecure');
    expect(checkbox).not.toBeChecked();
    // A warning names the risk in plain language — the opt-out is never silent.
    expect(screen.getByTestId('cloud-target-insecure-warning')).toHaveTextContent(
      /intercept/i,
    );
  });

  it('sends the top-level insecure flag on create (never inside credentials)', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor();
    selectWebdav();

    fireEvent.change(screen.getByPlaceholderText('My S3 Bucket'), { target: { value: 'NAS' } });
    const urlGroup = screen.getByText('WebDAV URL').closest('.modal-form-group');
    fireEvent.change(urlGroup!.querySelector('input')!, {
      target: { value: 'https://nas.local/dav' },
    });
    fireEvent.click(screen.getByTestId('cloud-target-insecure'));
    fireEvent.click(screen.getByRole('button', { name: 'Create Target' }));

    await vi.waitFor(() => expect(cloudApi.createCloudTarget).toHaveBeenCalled());
    const payload = vi.mocked(cloudApi.createCloudTarget).mock.calls[0][0];
    expect(payload.insecure).toBe(true);
    expect((payload.credentials as Record<string, unknown>).insecure).toBeUndefined();
  });

  it('threads the flag into the inline connection test (test == upload policy)', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor();
    selectWebdav();

    const urlGroup = screen.getByText('WebDAV URL').closest('.modal-form-group');
    fireEvent.change(urlGroup!.querySelector('input')!, {
      target: { value: 'https://nas.local/dav' },
    });
    fireEvent.click(screen.getByTestId('cloud-target-insecure'));
    fireEvent.click(screen.getByRole('button', { name: /Test Connection/ }));

    await vi.waitFor(() =>
      expect(cloudApi.testCloudConnectionInline).toHaveBeenCalled(),
    );
    const payload = vi.mocked(cloudApi.testCloudConnectionInline).mock.calls[0][0];
    expect(payload.insecure).toBe(true);
  });

  it('pre-checks the checkbox when editing a target saved with insecure=true', () => {
    const target: CloudTarget = {
      id: 9,
      name: 'Self-signed NAS',
      provider_type: 'webdav',
      credentials: {},
      upload_path: '/backups',
      enabled: true,
      insecure: true,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };
    renderEditor(target);
    expect(screen.getByTestId('cloud-target-insecure')).toBeChecked();
  });
});

describe('CloudTargetEditor — Upload Path hint (bead …-v3h1u)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('names the bucket for S3 and the Folder ID for Google Drive', () => {
    renderEditor();
    expect(screen.getByLabelText('Upload Path')).toHaveAccessibleDescription(
      /inside the bucket/,
    );

    openProviderDropdown();
    fireEvent.click(screen.getByRole('option', { name: /Google Drive/ }));
    expect(screen.getByLabelText('Upload Path')).toHaveAccessibleDescription(
      /inside the Folder ID below, created if missing/,
    );
  });

  it('places the Upload Path inside the OneDrive Folder Path', () => {
    renderEditor({
      id: 7,
      name: 'Work OneDrive',
      provider_type: 'onedrive',
      credentials: {},
      upload_path: '/',
      enabled: true,
      insecure: false,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    });
    expect(screen.getByLabelText('Upload Path')).toHaveAccessibleDescription(
      /inside the Folder Path below/,
    );
  });
});

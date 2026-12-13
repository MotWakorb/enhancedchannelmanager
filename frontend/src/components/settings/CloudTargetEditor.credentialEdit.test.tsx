/**
 * Editing a cloud target's credentials without dropping their siblings
 * (bead …-ybr3u).
 *
 * `PATCH /api/cloud-targets/{id}` REPLACES `credentials` wholesale
 * (`routers/cloud_targets.py` — `target.credentials = encrypt_credentials(...)`),
 * exactly as the sync-target route does. The editor used to tell the operator
 * "Leave fields empty to keep existing values. Only changed fields will be
 * updated" and then submit only the box they touched, blanking `bucket_name`,
 * `region` and the rest. It also prefilled every box from the last-4 MASK,
 * inviting the operator to "keep" a value that is not the secret.
 *
 * Same two rules as bead …-a3lby, which shipped this for sync targets
 * (`SyncTargetsCard.tsx` — `handleSave`):
 *   1. all-or-nothing credential entry — a partial entry is REFUSED with the
 *      reason, never silently half-written;
 *   2. never prefill an input from a mask.
 *
 * THE INVARIANT (the specification; the S3 region field is one example of it):
 * a stored credential value changes only when the operator typed the whole
 * set, and what the form says will happen is what the route does.
 *
 * The replace-not-merge half of that contract is pinned on the backend by
 * `backend/tests/test_cloud_targets_integration.py::TestCredentialsReplaceNotMerge`
 * — if the route ever starts merging, that test fails and this hint text is
 * the thing to correct.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';

const notify = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };
vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => notify,
}));

vi.mock('../../services/cloudTargetsApi', () => ({
  createCloudTarget: vi.fn().mockResolvedValue({ id: 3 }),
  updateCloudTarget: vi.fn().mockResolvedValue({ id: 3 }),
  testCloudTarget: vi.fn().mockResolvedValue({ success: true }),
  testCloudConnectionInline: vi.fn().mockResolvedValue({ success: true }),
}));

import type { CloudTarget } from '../../types/cloudTargets';
import { CloudTargetEditor } from './CloudTargetEditor';

const S3_TARGET: CloudTarget = {
  id: 3,
  name: 'Offsite S3',
  provider_type: 's3',
  // The read shape: real KEYS, values masked to last-4 by `_mask_credentials`.
  credentials: {
    bucket_name: '***ives',
    access_key_id: '***5678',
    secret_access_key: '***wxyz',
    region: '***st-2',
  },
  upload_path: '/backups',
  enabled: true,
  insecure: false,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
};

function renderEditor(target: CloudTarget | null = null) {
  return render(
    <CloudTargetEditor target={target} onClose={vi.fn()} onSaved={vi.fn()} />,
  );
}

function credInput(label: RegExp | string) {
  const input = screen
    .getByText(label)
    .closest('.modal-form-group')
    ?.querySelector('input, textarea');
  if (!input) throw new Error(`missing credential field for ${label}`);
  return input as HTMLInputElement | HTMLTextAreaElement;
}

describe('CloudTargetEditor — credential edits are all-or-nothing (bead …-ybr3u)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('never prefills a credential input from the stored mask', () => {
    renderEditor(S3_TARGET);

    for (const label of [
      /^Endpoint URL/,
      /^Bucket Name/,
      /^Access Key ID/,
      /^Secret Access Key/,
      /^Region/,
    ]) {
      const input = credInput(label);
      expect(input).toHaveValue('');
      // Belt and braces: the mask must not reach the DOM through the
      // placeholder either.
      expect(input.placeholder).not.toContain('***');
    }
  });

  it('says the whole stored set is replaced, not that only changed fields are', () => {
    const { container } = renderEditor(S3_TARGET);
    const hint = container.querySelector('.cloud-target-credentials .form-hint');
    expect(hint).not.toBeNull();
    // The old text promised a merge the route does not perform.
    expect(hint!.textContent).not.toMatch(/only changed fields/i);
    expect(hint!.textContent).toMatch(/replac/i);
  });

  it('marks which credentials are currently stored without revealing them', () => {
    renderEditor(S3_TARGET);
    // Every S3 key is populated on this target, so every box says so — this is
    // what tells the operator which values they have to retype.
    expect(credInput(/^Bucket Name/).placeholder).toMatch(/currently set/i);
    expect(credInput(/^Region/).placeholder).toMatch(/currently set/i);
  });

  it('marks a credential the target does not have as not set', () => {
    renderEditor({ ...S3_TARGET, credentials: { bucket_name: '***ives' } });
    expect(credInput(/^Bucket Name/).placeholder).toMatch(/currently set/i);
    expect(credInput(/^Region/).placeholder).toMatch(/not set/i);
  });

  it('refuses a partial credential entry rather than blanking its siblings', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(S3_TARGET);

    // Rotating ONLY the secret — the exact edit that used to wipe bucket_name,
    // access_key_id and region.
    fireEvent.change(credInput(/^Secret Access Key/), {
      target: { value: 'rotated-secret' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

    expect(cloudApi.updateCloudTarget).not.toHaveBeenCalled();
    // The refusal NAMES the fields still missing and states WHY, so the
    // operator is not left guessing.
    expect(notify.error).toHaveBeenCalledWith(
      expect.stringMatching(/Bucket Name/),
    );
    expect(notify.error).toHaveBeenCalledWith(
      expect.stringMatching(/Access Key ID/),
    );
    expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/replac/i));
  });

  it('sends the complete credential dict once every required field is re-entered', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(S3_TARGET);

    fireEvent.change(credInput(/^Bucket Name/), { target: { value: 'offsite-archives' } });
    fireEvent.change(credInput(/^Access Key ID/), { target: { value: 'AKIA00005678' } });
    fireEvent.change(credInput(/^Secret Access Key/), { target: { value: 'rotated-secret' } });
    fireEvent.change(credInput(/^Region/), { target: { value: 'us-west-2' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

    await vi.waitFor(() => expect(cloudApi.updateCloudTarget).toHaveBeenCalledTimes(1));
    const [id, payload] = vi.mocked(cloudApi.updateCloudTarget).mock.calls[0];
    expect(id).toBe(3);
    expect(payload.credentials).toEqual({
      bucket_name: 'offsite-archives',
      access_key_id: 'AKIA00005678',
      secret_access_key: 'rotated-secret',
      region: 'us-west-2',
    });
  });

  it('omits credentials entirely when no credential box is touched', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(S3_TARGET);

    fireEvent.change(screen.getByPlaceholderText('My S3 Bucket'), {
      target: { value: 'Offsite S3 (renamed)' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

    await vi.waitFor(() => expect(cloudApi.updateCloudTarget).toHaveBeenCalledTimes(1));
    const payload = vi.mocked(cloudApi.updateCloudTarget).mock.calls[0][1];
    // Omission is the mechanism that preserves the stored set — naming the key
    // with a partial dict is what blanked its siblings.
    expect(payload).not.toHaveProperty('credentials');
    expect(payload.name).toBe('Offsite S3 (renamed)');
  });

  it('refuses to inline-test a partial credential set while editing', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(S3_TARGET);

    fireEvent.change(credInput(/^Secret Access Key/), {
      target: { value: 'rotated-secret' },
    });
    fireEvent.click(screen.getByRole('button', { name: /Test Connection/ }));

    // Neither the inline test (which would fail against a bogus half-dict and
    // read as "your stored credentials are broken") nor the saved-target test
    // (which would pass and read as "your typed secret is good").
    expect(cloudApi.testCloudConnectionInline).not.toHaveBeenCalled();
    expect(cloudApi.testCloudTarget).not.toHaveBeenCalled();
    expect(notify.error).toHaveBeenCalled();
  });

  it('still tests the SAVED credentials when no box is touched', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(S3_TARGET);

    fireEvent.click(screen.getByRole('button', { name: /Test Connection/ }));

    await vi.waitFor(() => expect(cloudApi.testCloudTarget).toHaveBeenCalledWith(3));
    expect(cloudApi.testCloudConnectionInline).not.toHaveBeenCalled();
  });

  it('leaves the create path testable field-by-field', async () => {
    // The edit-path completeness rule must not remove the create form's
    // "test as you go" affordance — there is no stored set to misrepresent.
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(null);

    fireEvent.change(credInput(/^Access Key ID/), { target: { value: 'AKIA00005678' } });
    fireEvent.click(screen.getByRole('button', { name: /Test Connection/ }));

    await vi.waitFor(() =>
      expect(cloudApi.testCloudConnectionInline).toHaveBeenCalledTimes(1),
    );
  });
});

/**
 * Stored OPTIONAL siblings (bead …-ybr3u, verify-first follow-up).
 *
 * The required-fields check above never looked at optional keys, so an edit
 * that retyped only the required ones saved a set without the stored optional
 * values and the route, which replaces the whole set, cleared them: typing a
 * new WebDAV URL dropped the stored username and password (the target went
 * anonymous), and retyping the S3 keys dropped a stored region and endpoint.
 * The only warning was the static hint. The edit now refuses with the names
 * of the stored values it would clear, unless the operator confirms clearing
 * them. Nothing becomes mandatory: an optional box that holds no stored value
 * can stay blank, and a confirmed clear is still possible (anonymous WebDAV).
 */
const WEBDAV_TARGET: CloudTarget = {
  ...S3_TARGET,
  id: 4,
  name: 'NAS',
  provider_type: 'webdav',
  credentials: { base_url: '***iles', username: '***user', password: '***word' },
};

const S3_WITH_OPTIONALS: CloudTarget = {
  ...S3_TARGET,
  credentials: { ...S3_TARGET.credentials, endpoint_url: '***.com' },
};

const GDRIVE_TARGET: CloudTarget = {
  ...S3_TARGET,
  id: 5,
  name: 'Drive',
  provider_type: 'gdrive',
  credentials: { service_account_json: '***"}', folder_id: '***0001' },
};

describe('CloudTargetEditor — stored optional credentials are not silently cleared (bead …-ybr3u)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('refuses a WebDAV URL-only edit that would clear the stored login, naming it', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(WEBDAV_TARGET);

    fireEvent.change(credInput(/^WebDAV URL/), { target: { value: 'https://nas.example.com/dav' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

    expect(cloudApi.updateCloudTarget).not.toHaveBeenCalled();
    expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/Username/));
    expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/Password/));
    expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/clear/i));
  });

  it('refuses to test a WebDAV URL-only edit that would clear the stored login', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(WEBDAV_TARGET);

    fireEvent.change(credInput(/^WebDAV URL/), { target: { value: 'https://nas.example.com/dav' } });
    fireEvent.click(screen.getByRole('button', { name: /Test Connection/ }));

    expect(cloudApi.testCloudConnectionInline).not.toHaveBeenCalled();
    expect(cloudApi.testCloudTarget).not.toHaveBeenCalled();
    expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/Username/));
  });

  it('clears the stored login only once the operator confirms it (anonymous WebDAV)', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(WEBDAV_TARGET);

    fireEvent.change(credInput(/^WebDAV URL/), { target: { value: 'https://nas.example.com/dav' } });
    const confirm = screen.getByTestId('cloud-target-confirm-clear');
    expect(confirm.closest('label')!.textContent).toMatch(/Username, Password/);
    fireEvent.click(confirm);

    fireEvent.click(screen.getByRole('button', { name: /Test Connection/ }));
    await vi.waitFor(() => expect(cloudApi.testCloudConnectionInline).toHaveBeenCalledTimes(1));
    expect(vi.mocked(cloudApi.testCloudConnectionInline).mock.calls[0][0].credentials).toEqual({
      base_url: 'https://nas.example.com/dav',
    });

    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
    await vi.waitFor(() => expect(cloudApi.updateCloudTarget).toHaveBeenCalledTimes(1));
    expect(vi.mocked(cloudApi.updateCloudTarget).mock.calls[0][1].credentials).toEqual({
      base_url: 'https://nas.example.com/dav',
    });
  });

  it('keeps the login when the operator retypes it, with no confirmation asked', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(WEBDAV_TARGET);

    fireEvent.change(credInput(/^WebDAV URL/), { target: { value: 'https://nas.example.com/dav' } });
    fireEvent.change(credInput(/^Username/), { target: { value: 'dav-user' } });
    fireEvent.change(credInput(/^Password/), { target: { value: 'dav-pass' } });
    expect(screen.queryByTestId('cloud-target-confirm-clear')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

    await vi.waitFor(() => expect(cloudApi.updateCloudTarget).toHaveBeenCalledTimes(1));
    expect(vi.mocked(cloudApi.updateCloudTarget).mock.calls[0][1].credentials).toEqual({
      base_url: 'https://nas.example.com/dav',
      username: 'dav-user',
      password: 'dav-pass',
    });
  });

  it('refuses an S3 required-keys-only edit that would clear a stored region and endpoint', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(S3_WITH_OPTIONALS);

    fireEvent.change(credInput(/^Bucket Name/), { target: { value: 'offsite-archives' } });
    fireEvent.change(credInput(/^Access Key ID/), { target: { value: 'AKIA00005678' } });
    fireEvent.change(credInput(/^Secret Access Key/), { target: { value: 'rotated-secret' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

    expect(cloudApi.updateCloudTarget).not.toHaveBeenCalled();
    expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/Endpoint URL/));
    expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/Region/));
  });

  it('does not demand an optional value the target never stored', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor({
      ...S3_TARGET,
      credentials: { bucket_name: '***ives', access_key_id: '***5678', secret_access_key: '***wxyz' },
    });

    fireEvent.change(credInput(/^Bucket Name/), { target: { value: 'offsite-archives' } });
    fireEvent.change(credInput(/^Access Key ID/), { target: { value: 'AKIA00005678' } });
    fireEvent.change(credInput(/^Secret Access Key/), { target: { value: 'rotated-secret' } });
    expect(screen.queryByTestId('cloud-target-confirm-clear')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

    await vi.waitFor(() => expect(cloudApi.updateCloudTarget).toHaveBeenCalledTimes(1));
    expect(vi.mocked(cloudApi.updateCloudTarget).mock.calls[0][1].credentials).toEqual({
      bucket_name: 'offsite-archives',
      access_key_id: 'AKIA00005678',
      secret_access_key: 'rotated-secret',
    });
  });

  it('treats the Google Drive folder ID as required, as the adapter does', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(GDRIVE_TARGET);

    fireEvent.change(credInput(/^Service Account JSON/), {
      target: { value: '{"type": "service_account"}' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

    expect(cloudApi.updateCloudTarget).not.toHaveBeenCalled();
    expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/Folder ID/));
    // Required means no "clear it anyway" escape hatch.
    expect(screen.queryByTestId('cloud-target-confirm-clear')).toBeNull();
  });

  it('refuses to create a Google Drive target without a folder ID', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    renderEditor(null);

    fireEvent.change(screen.getByPlaceholderText('My S3 Bucket'), { target: { value: 'Drive' } });
    // Provider select is a CustomSelect; switch through its options.
    fireEvent.click(screen.getByText('Amazon S3 / S3-Compatible'));
    fireEvent.click(screen.getByText('Google Drive'));
    fireEvent.change(credInput(/^Service Account JSON/), {
      target: { value: '{"type": "service_account"}' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Create Target' }));

    expect(cloudApi.createCloudTarget).not.toHaveBeenCalled();
    expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/Folder ID/));
  });
});

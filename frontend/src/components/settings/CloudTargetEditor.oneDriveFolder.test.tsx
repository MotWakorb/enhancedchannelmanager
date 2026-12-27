/**
 * The OneDrive folder the operator types reaches the adapter (bead …-hn5pn).
 *
 * The editor sends the folder as `credentials.folder_path`; the adapter used
 * to read only `upload_folder_path`, so the folder was ignored and uploads
 * landed in the drive root. `folder_path` is now the canonical key and the
 * adapter still reads the old spelling for targets saved with it.
 *
 * The payload asserted here is the shared fixture that
 * `backend/tests/routers/test_hn5pn_onedrive_folder_path.py` replays through
 * the API into the adapter, so the two halves test one real payload rather
 * than two guesses at it.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import recorded from '../../../../backend/tests/fixtures/hn5pn/onedrive_editor_patch_body.json';

const notify = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };
vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => notify,
}));

vi.mock('../../services/cloudTargetsApi', () => ({
  createCloudTarget: vi.fn().mockResolvedValue({ id: 7 }),
  updateCloudTarget: vi.fn().mockResolvedValue({ id: 7 }),
  testCloudTarget: vi.fn().mockResolvedValue({ success: true }),
  testCloudConnectionInline: vi.fn().mockResolvedValue({ success: true }),
}));

import type { CloudTarget } from '../../types/cloudTargets';
import { CloudTargetEditor } from './CloudTargetEditor';

// An existing target: the recorded payload is the editor's PATCH body.
function oneDriveTarget(credentials: Record<string, string>): CloudTarget {
  return {
    id: recorded.target.id,
    name: recorded.target.name,
    provider_type: 'onedrive',
    credentials,
    upload_path: recorded.target.upload_path,
    enabled: true,
    insecure: false,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  };
}

const MASKED_REQUIRED = {
  client_id: '***-id>',
  client_secret: '***et>',
  tenant_id: '***.com',
  drive_id: '***_xyz',
};

function credInput(label: RegExp) {
  const input = screen
    .getByText(label)
    .closest('.modal-form-group')
    ?.querySelector('input, textarea');
  if (!input) throw new Error(`missing credential field for ${label}`);
  return input as HTMLInputElement;
}

describe('CloudTargetEditor — OneDrive folder path (bead …-hn5pn)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('sends the folder as credentials.folder_path, exactly the recorded payload', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    render(
      <CloudTargetEditor target={oneDriveTarget(MASKED_REQUIRED)} onClose={vi.fn()} onSaved={vi.fn()} />,
    );
    const creds = recorded.patch_body.credentials;

    fireEvent.change(credInput(/^Client ID/), { target: { value: creds.client_id } });
    fireEvent.change(credInput(/^Client Secret/), { target: { value: creds.client_secret } });
    fireEvent.change(credInput(/^Tenant ID/), { target: { value: creds.tenant_id } });
    fireEvent.change(credInput(/^Drive ID/), { target: { value: creds.drive_id } });
    fireEvent.change(credInput(/^Folder Path/), { target: { value: creds.folder_path } });
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

    await vi.waitFor(() => expect(cloudApi.updateCloudTarget).toHaveBeenCalledTimes(1));
    const [id, payload] = vi.mocked(cloudApi.updateCloudTarget).mock.calls[0];
    expect(id).toBe(recorded.target.id);
    expect(payload).toEqual(recorded.patch_body);
    expect(payload.credentials).not.toHaveProperty('upload_folder_path');
  });

  it('marks the folder as currently set for a target saved with folder_path', () => {
    render(
      <CloudTargetEditor
        target={oneDriveTarget({ ...MASKED_REQUIRED, folder_path: '***kups' })}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    const input = credInput(/^Folder Path/);
    expect(input).toHaveValue('');
    expect(input.placeholder).toMatch(/currently set/i);
  });

  it('marks the folder as currently set for a target saved with the old upload_folder_path key', () => {
    render(
      <CloudTargetEditor
        target={oneDriveTarget({ ...MASKED_REQUIRED, upload_folder_path: '***kups' })}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    expect(credInput(/^Folder Path/).placeholder).toMatch(/currently set/i);
  });

  it('asks before a replacement set drops a folder stored under the old key', async () => {
    const cloudApi = await import('../../services/cloudTargetsApi');
    render(
      <CloudTargetEditor
        target={oneDriveTarget({ ...MASKED_REQUIRED, upload_folder_path: '***kups' })}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    const creds = recorded.patch_body.credentials;
    fireEvent.change(credInput(/^Client ID/), { target: { value: creds.client_id } });
    fireEvent.change(credInput(/^Client Secret/), { target: { value: creds.client_secret } });
    fireEvent.change(credInput(/^Tenant ID/), { target: { value: creds.tenant_id } });
    // Every required box filled (Drive ID since bead hqn9c), so the refusal
    // below is the folder clear, not a missing required value.
    fireEvent.change(credInput(/^Drive ID/), { target: { value: creds.drive_id } });
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

    expect(cloudApi.updateCloudTarget).not.toHaveBeenCalled();
    expect(notify.error).toHaveBeenCalledWith(expect.stringMatching(/Folder Path/));
  });
});

describe('CloudTargetEditor — WebDAV URL saved under the legacy url key', () => {
  it('marks the WebDAV URL as currently set', () => {
    render(
      <CloudTargetEditor
        target={{
          ...oneDriveTarget({ url: '***/dav' }),
          provider_type: 'webdav',
        }}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    expect(credInput(/^WebDAV URL/).placeholder).toMatch(/currently set/i);
  });
});

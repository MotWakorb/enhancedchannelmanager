/**
 * Bead ppx8o: Settings > Backup & Restore card for Dispatcharr's OWN backups.
 *
 * Contract:
 *   - Lists Dispatcharr's backups, saying which ones ECM took and why.
 *   - Every download link is ECM's proxy URL; no Dispatcharr URL or token.
 *   - "Take a Dispatcharr backup now" starts one and follows its status.
 *   - On a Dispatcharr without /api/backups/ the control is disabled and the
 *     reason is shown.
 *   - There is no restore, upload, delete or schedule control.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';

vi.mock('../../services/api', () => ({
  listDispatcharrBackups: vi.fn(),
  createDispatcharrBackup: vi.fn(),
  getDispatcharrBackupStatus: vi.fn(),
  getDispatcharrBackupDownloadUrl: (name: string) => `/api/dispatcharr-backups/${encodeURIComponent(name)}/download`,
}));

const notify = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };
vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => notify,
}));

import * as api from '../../services/api';
import { DispatcharrBackupsCard } from './DispatcharrBackupsCard';

type Mock = ReturnType<typeof vi.fn>;

const SUPPORTED = { supported: true, reason: null, dispatcharr_version: '0.35.1', min_dispatcharr_version: '0.15' };
const LISTING = {
  support: SUPPORTED,
  settings: { automatic_retention: 5, bulk_channel_threshold: 50, wait_seconds: 240 },
  backups: [
    { name: 'dispatcharr-backup-2026.12.31.01.37.48.zip', size: 53751, created: '2026-12-31T01:37:48Z',
      taken_by_ecm: { kind: 'automatic', trigger: 'dbas_restore' } },
    { name: 'dispatcharr-backup-2026.12.30.03.00.00.zip', size: 2048, created: '2026-12-30T03:00:00Z', taken_by_ecm: null },
  ],
};

describe('DispatcharrBackupsCard', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.useRealTimers();
  });

  it('lists backups with where each came from, downloading only through ECM', async () => {
    (api.listDispatcharrBackups as Mock).mockResolvedValue(LISTING);
    render(<DispatcharrBackupsCard />);
    await waitFor(() => expect(screen.getByText(LISTING.backups[0].name)).toBeInTheDocument());
    expect(screen.getByText(/Automatic, before a DBAS restore/)).toBeInTheDocument();
    expect(screen.getByText(/Not taken by ECM/)).toBeInTheDocument();
    const link = screen.getByRole('link', { name: `Download ${LISTING.backups[0].name}` });
    expect(link.getAttribute('href')).toBe(`/api/dispatcharr-backups/${LISTING.backups[0].name}/download`);
    expect(link.getAttribute('href')).not.toMatch(/token/);
    expect(screen.getByText(/keeps its newest 5/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /restore|upload|delete|schedule/i })).toBeNull();
  });

  it('is disabled with the reason on a Dispatcharr without backups', async () => {
    const reason = "Taking and downloading Dispatcharr's own backups needs Dispatcharr 0.15 or later; this Dispatcharr is 0.14.0.";
    (api.listDispatcharrBackups as Mock).mockResolvedValue({
      support: { ...SUPPORTED, supported: false, reason, dispatcharr_version: '0.14.0' }, backups: [],
    });
    render(<DispatcharrBackupsCard />);
    await waitFor(() => expect(screen.getByText(reason)).toBeInTheDocument());
    expect(screen.getByRole('button', { name: /take a dispatcharr backup now/i })).toBeDisabled();
  });

  it('takes a backup now and follows it to completion', async () => {
    (api.listDispatcharrBackups as Mock).mockResolvedValue(LISTING);
    (api.createDispatcharrBackup as Mock).mockResolvedValue({ task_id: 'b68ecfad-604b-4925-8d61-24c5de393f3b', status: 'pending' });
    (api.getDispatcharrBackupStatus as Mock).mockResolvedValue({
      task_id: 'b68ecfad-604b-4925-8d61-24c5de393f3b', state: 'completed',
      filename: 'dispatcharr-backup-2026.12.31.02.00.00.zip', size_bytes: 10, reason: null,
    });
    render(<DispatcharrBackupsCard />);
    const take = await screen.findByRole('button', { name: /take a dispatcharr backup now/i });
    await waitFor(() => expect(take).toBeEnabled());
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(take);
    await vi.advanceTimersByTimeAsync(2500);
    vi.useRealTimers();
    await waitFor(() => expect(notify.success).toHaveBeenCalled());
    expect(api.getDispatcharrBackupStatus).toHaveBeenCalledWith('b68ecfad-604b-4925-8d61-24c5de393f3b');
    expect(api.listDispatcharrBackups).toHaveBeenCalledTimes(2);
  });

  it('says why a backup failed', async () => {
    (api.listDispatcharrBackups as Mock).mockResolvedValue(LISTING);
    (api.createDispatcharrBackup as Mock).mockResolvedValue({ task_id: 'b68ecfad-604b-4925-8d61-24c5de393f3b', status: 'pending' });
    (api.getDispatcharrBackupStatus as Mock).mockResolvedValue({
      task_id: 'b68ecfad-604b-4925-8d61-24c5de393f3b', state: 'failed', filename: null, size_bytes: null,
      reason: 'Dispatcharr reported that the backup failed.',
    });
    render(<DispatcharrBackupsCard />);
    const take = await screen.findByRole('button', { name: /take a dispatcharr backup now/i });
    await waitFor(() => expect(take).toBeEnabled());
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(take);
    await vi.advanceTimersByTimeAsync(2500);
    vi.useRealTimers();
    await waitFor(() => expect(notify.error).toHaveBeenCalledWith(
      'Dispatcharr reported that the backup failed.', 'Dispatcharr Backup Failed',
    ));
  });
});

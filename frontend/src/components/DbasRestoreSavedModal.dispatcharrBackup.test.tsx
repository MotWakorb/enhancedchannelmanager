/**
 * Bead ppx8o: a DBAS restore apply takes a Dispatcharr backup first. When it
 * fails, nothing is restored; the modal says why and offers "Restore without a
 * Dispatcharr backup", which sends the explicit override.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { HttpError } from '../services/httpClient';

vi.mock('../services/api', () => ({
  getSettings: vi.fn(),
  restoreDbasBackupSaved: vi.fn(),
  getTaskHistory: vi.fn(),
}));

let mockView: Record<string, unknown>;
vi.mock('../hooks/useRestoreProgress', () => ({
  useRestoreProgress: () => mockView,
}));
vi.mock('../hooks/useNavigateAwayGuard', () => ({ useNavigateAwayGuard: () => {} }));

import * as api from '../services/api';
import { DbasRestoreSavedModal } from './DbasRestoreSavedModal';

type Mock = ReturnType<typeof vi.fn>;
const FILENAME = 'ecm-backup-2026-01-01_000000.zip';
const DETAIL = {
  code: 'dispatcharr_backup_failed',
  message: 'The DBAS restore was not started: ECM could not take a Dispatcharr backup first. Dispatcharr did not finish the backup within 240 seconds.',
  reason: 'Dispatcharr did not finish the backup within 240 seconds.',
  override: 'proceed_without_dispatcharr_backup',
};

function view(over: Record<string, unknown> = {}) {
  return {
    progress: null, stageNumber: 1, totalStages: 13, stageLabel: 'Pre-flight',
    itemCurrent: 0, itemTotal: 0, percentage: 0, status: 'idle',
    isRunning: false, isError: false, isComplete: false, error: null,
    stopPolling: vi.fn(), ...over,
  };
}

const dryRunReport = {
  contract_version: 1, is_dry_run: true, outcome: null,
  categories: [], logo_misses: 0, notes: [],
};

async function applyThroughConfirm() {
  fireEvent.click(screen.getByRole('button', { name: /run preview/i }));
  await waitFor(() =>
    expect(screen.getByRole('button', { name: /apply these changes/i })).toBeInTheDocument(),
  );
  fireEvent.click(screen.getByRole('button', { name: /apply these changes/i }));
  fireEvent.change(screen.getByLabelText(/type/i), { target: { value: FILENAME } });
  fireEvent.click(screen.getByRole('button', { name: 'Apply restore' }));
}

describe('DbasRestoreSavedModal: Dispatcharr backup failed', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockView = view();
    (api.getSettings as Mock).mockResolvedValue({ url: 'http://disp:9191' });
  });

  it('shows why, and restores without a backup only when asked', async () => {
    (api.getTaskHistory as Mock).mockResolvedValue({
      history: [{ status: 'completed', details: { run_id: 'dry', restore_report: dryRunReport } }],
    });
    mockView = view({ isComplete: true, status: 'completed' });
    (api.restoreDbasBackupSaved as Mock)
      .mockResolvedValueOnce({ status: 'started', task_id: 'dbas_restore', run_id: 'dry', is_dry_run: true })
      .mockRejectedValueOnce(new HttpError(DETAIL.message, 409, DETAIL))
      .mockResolvedValueOnce({ status: 'started', task_id: 'dbas_restore', run_id: 'r1', is_dry_run: false });

    render(<DbasRestoreSavedModal filename={FILENAME} onClose={vi.fn()} />);
    await applyThroughConfirm();

    await waitFor(() => expect(screen.getByText(DETAIL.message)).toBeInTheDocument());
    expect(api.restoreDbasBackupSaved).toHaveBeenCalledTimes(2);
    expect(api.restoreDbasBackupSaved).toHaveBeenLastCalledWith(FILENAME, true, undefined, 'preserve');

    fireEvent.click(screen.getByRole('button', { name: 'Restore without a Dispatcharr backup' }));
    await waitFor(() => expect(api.restoreDbasBackupSaved).toHaveBeenCalledTimes(3));
    expect(api.restoreDbasBackupSaved).toHaveBeenLastCalledWith(FILENAME, true, undefined, 'preserve', true);
  });
});

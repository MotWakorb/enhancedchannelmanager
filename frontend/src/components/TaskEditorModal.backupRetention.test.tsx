/**
 * TaskEditorModal - DBAS backup retention fields (bead enhancedchannelmanager-1vm5r).
 *
 * The backend (backend/tasks/dbas_backup.py) already honours retention_enabled,
 * retention_last_n and retention_max_age_days; the editor must expose them,
 * validate them, and state the effective rule in plain words.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { TaskEditorModal } from './TaskEditorModal';
import type { TaskStatus } from '../services/api';
import * as api from '../services/api';

vi.mock('../services/api', async () => {
  const actual = await vi.importActual<typeof api>('../services/api');
  return {
    ...actual,
    getTaskParameterSchema: vi.fn().mockResolvedValue({ parameters: [] }),
    updateTask: vi.fn().mockResolvedValue(undefined),
    getChannelGroups: vi.fn().mockResolvedValue([]),
    getEPGSources: vi.fn().mockResolvedValue([]),
    getM3UAccounts: vi.fn().mockResolvedValue([]),
    getExportSections: vi.fn().mockResolvedValue([]),
    getSettings: vi.fn().mockResolvedValue({}),
    getTaskSchedules: vi.fn().mockResolvedValue({ schedules: [] }),
  };
});

vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => ({
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
    info: vi.fn(),
  }),
}));

vi.mock('../contexts/BackupDestinationPromptContext', () => ({
  useBackupDestinationPrompt: () => ({ promptBackupDestination: vi.fn() }),
}));

vi.mock('../services/channelPipelineApi', () => ({
  getChannelPipelineRules: vi.fn().mockResolvedValue([]),
}));

function makeBackupTask(config: Record<string, unknown> = {}, taskId = 'dbas_backup'): TaskStatus {
  return {
    task_id: taskId,
    task_name: 'Scheduled Backup',
    task_description: 'Create a backup',
    status: 'idle',
    enabled: true,
    progress: {
      total: 0,
      current: 0,
      status: 'idle',
      current_item: null,
      success_count: 0,
      failed_count: 0,
      skipped_count: 0,
    } as unknown as TaskStatus['progress'],
    schedule: { schedule_type: 'cron', cron_expression: '0 3 * * *' } as unknown as TaskStatus['schedule'],
    schedules: [],
    last_run: null,
    next_run: null,
    config,
  };
}

function renderEditor(config: Record<string, unknown> = {}, taskId = 'dbas_backup') {
  return render(<TaskEditorModal task={makeBackupTask(config, taskId)} onClose={() => {}} onSaved={() => {}} />);
}

describe('TaskEditorModal - DBAS backup retention', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('shows the retention toggle off by default and hides the numeric inputs', async () => {
    renderEditor({ retention_enabled: false, retention_last_n: 7, retention_max_age_days: 30 });
    const toggle = await screen.findByRole('checkbox', { name: /prune old backups/i });
    expect(toggle).not.toBeChecked();
    expect(screen.queryByLabelText(/keep the newest/i)).not.toBeInTheDocument();
    expect(screen.getByText(/old backups are never deleted/i)).toBeInTheDocument();
  });

  it('is not shown for other tasks', async () => {
    renderEditor({}, 'cleanup');
    await screen.findByText(/Retention Settings/i);
    expect(screen.queryByRole('checkbox', { name: /prune old backups/i })).not.toBeInTheDocument();
  });

  it('states the effective rule when enabled', async () => {
    renderEditor({ retention_enabled: true, retention_last_n: 5, retention_max_age_days: 14 });
    expect(await screen.findByLabelText(/keep the newest/i)).toHaveValue(5);
    expect(screen.getByLabelText(/older than \(days\)/i)).toHaveValue(14);
    expect(screen.getByTestId('backup-retention-rule')).toHaveTextContent(
      /keeps the newest 5 backups.*deletes older ones only when they are more than 14 days old/i,
    );
  });

  it('states the parsed number in the rule, so 007 reads as 7', async () => {
    renderEditor({ retention_enabled: true, retention_last_n: 5, retention_max_age_days: 14 });
    fireEvent.change(await screen.findByLabelText(/keep the newest/i), { target: { value: '007' } });
    fireEvent.change(screen.getByLabelText(/older than \(days\)/i), { target: { value: '0030' } });
    const rule = screen.getByTestId('backup-retention-rule');
    expect(rule).toHaveTextContent(/keeps the newest 7 backups/i);
    expect(rule).toHaveTextContent(/more than 30 days old/i);
  });

  it('saves the three retention fields through the task config', async () => {
    renderEditor({ retention_enabled: false, retention_last_n: 7, retention_max_age_days: 30 });
    fireEvent.click(await screen.findByRole('checkbox', { name: /prune old backups/i }));
    fireEvent.change(screen.getByLabelText(/keep the newest/i), { target: { value: '10' } });
    fireEvent.change(screen.getByLabelText(/older than \(days\)/i), { target: { value: '60' } });
    fireEvent.click(screen.getByRole('button', { name: /save changes/i }));
    await waitFor(() => expect(api.updateTask).toHaveBeenCalled());
    const [taskId, body] = (api.updateTask as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(taskId).toBe('dbas_backup');
    expect(body.config).toMatchObject({
      retention_enabled: true,
      retention_last_n: 10,
      retention_max_age_days: 60,
    });
  });

  it.each([
    ['0', /at least 1/i],
    ['-3', /at least 1/i],
    ['2.5', /whole number/i],
    ['', /whole number/i],
  ])('rejects keep-newest value %j and disables Save', async (raw, message) => {
    renderEditor({ retention_enabled: true, retention_last_n: 7, retention_max_age_days: 30 });
    const input = await screen.findByLabelText(/keep the newest/i);
    fireEvent.change(input, { target: { value: raw } });
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(input).toHaveAccessibleDescription(message);
    expect(screen.getByRole('button', { name: /save changes/i })).toBeDisabled();
    expect(api.updateTask).not.toHaveBeenCalled();
  });

  it('rejects an invalid max-age and recovers when corrected', async () => {
    renderEditor({ retention_enabled: true, retention_last_n: 7, retention_max_age_days: 30 });
    const input = await screen.findByLabelText(/older than \(days\)/i);
    fireEvent.change(input, { target: { value: '0' } });
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByRole('button', { name: /save changes/i })).toBeDisabled();
    fireEvent.change(input, { target: { value: '45' } });
    expect(input).not.toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByRole('button', { name: /save changes/i })).toBeEnabled();
  });

  it('does not block Save for invalid numbers while retention is off', async () => {
    renderEditor({ retention_enabled: true, retention_last_n: 7, retention_max_age_days: 30 });
    const input = await screen.findByLabelText(/keep the newest/i);
    fireEvent.change(input, { target: { value: '0' } });
    fireEvent.click(screen.getByRole('checkbox', { name: /prune old backups/i }));
    expect(screen.getByRole('button', { name: /save changes/i })).toBeEnabled();
  });
});

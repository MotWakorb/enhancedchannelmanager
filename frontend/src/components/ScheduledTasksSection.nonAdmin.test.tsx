/**
 * ScheduledTasksSection for a signed-in non-administrator (bead j15fw).
 *
 * The section passes the caller's role to the task editor, so the Database
 * Cleanup retention fields the backend refuses to a non-admin open disabled
 * with the notice the Settings pages use.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { ScheduledTasksSection } from './ScheduledTasksSection';
import type { TaskStatus } from '../services/api';
import * as api from '../services/api';

const notify = {
  success: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
  dismiss: vi.fn(),
  dismissAll: vi.fn(),
};

vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => notify,
}));

vi.mock('../contexts/BackupDestinationPromptContext', () => ({
  useBackupDestinationPrompt: () => ({ promptBackupDestination: vi.fn() }),
}));

vi.mock('./TaskHistoryPanel', () => ({
  TaskHistoryPanel: () => null,
}));

vi.mock('../services/channelPipelineApi', () => ({
  getChannelPipelineRules: vi.fn().mockResolvedValue([]),
}));

vi.mock('../services/api', async () => {
  const actual = await vi.importActual<typeof api>('../services/api');
  return {
    ...actual,
    getTasks: vi.fn(),
    getTaskParameterSchema: vi.fn().mockResolvedValue({ parameters: [] }),
    getTaskSchedules: vi.fn().mockResolvedValue({ schedules: [] }),
    getSettings: vi.fn().mockResolvedValue({
      m3u_snapshot_days: 14, m3u_change_log_days: 60, unique_client_connection_days: 365,
    }),
  };
});

const NOTICE =
  'Only an administrator can change these settings. They apply to every ECM user, so they are read-only for your account.';

function cleanupTask(): TaskStatus {
  return {
    task_id: 'cleanup',
    task_name: 'Database Cleanup',
    task_description: 'Clean up old data',
    status: 'idle',
    enabled: true,
    progress: {
      total: 0, current: 0, status: 'idle', current_item: null,
      success_count: 0, failed_count: 0, skipped_count: 0,
    } as unknown as TaskStatus['progress'],
    schedule: { schedule_type: 'manual' } as unknown as TaskStatus['schedule'],
    schedules: [],
    last_run: null,
    next_run: null,
    config: { probe_history_days: 30, vacuum_db: true },
  } as unknown as TaskStatus;
}

describe('ScheduledTasksSection — non-admin', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getTasks).mockResolvedValue({ tasks: [cleanupTask()] } as Awaited<ReturnType<typeof api.getTasks>>);
  });

  it('opens the Database Cleanup editor with the retention fields read-only', async () => {
    render(<ScheduledTasksSection isAdmin={false} />);
    fireEvent.click(await screen.findByRole('button', { name: /edit$/i }));

    expect(await screen.findByText(NOTICE)).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: /compact database after cleanup/i })).toBeDisabled();
  });

  // bead vrjwg: every task route is admin-only, so the whole editor and the
  // card's Run Now are read-only for a non-admin.
  it('disables Run Now and opens the whole editor read-only', async () => {
    render(<ScheduledTasksSection isAdmin={false} />);
    expect(await screen.findByRole('button', { name: /run now/i })).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: /edit$/i }));
    expect(await screen.findByText(NOTICE)).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: /enable task/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /add schedule/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /save changes/i })).toBeDisabled();
  });

  it('keeps Run Now enabled for an admin', async () => {
    render(<ScheduledTasksSection />);
    expect(await screen.findByRole('button', { name: /run now/i })).not.toBeDisabled();
  });

  it('keeps the editor editable for an admin', async () => {
    render(<ScheduledTasksSection />);
    fireEvent.click(await screen.findByRole('button', { name: /edit$/i }));

    const vacuum = await screen.findByRole('checkbox', { name: /compact database after cleanup/i });
    expect(vacuum).not.toBeDisabled();
    expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
  });
});

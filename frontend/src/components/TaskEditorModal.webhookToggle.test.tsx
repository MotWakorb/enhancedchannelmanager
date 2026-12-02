/**
 * Per-task "Webhook" channel toggle (bead enhancedchannelmanager-0m06f.7.1).
 *
 * The task editor shows a Webhook box beside Email / Discord / Telegram. It
 * reflects the stored `send_to_webhook`, treats a missing value as on (the
 * backend default, which keeps today's delivery), and saves the operator's
 * choice through PATCH /api/tasks/{id}.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { TaskEditorModal } from './TaskEditorModal';
import type { TaskStatus } from '../services/api';
import * as api from '../services/api';

vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }),
}));

vi.mock('../contexts/BackupDestinationPromptContext', () => ({
  useBackupDestinationPrompt: () => ({ promptBackupDestination: vi.fn() }),
}));

vi.mock('../services/channelPipelineApi', () => ({
  getChannelPipelineRules: vi.fn().mockResolvedValue([]),
}));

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

function makeTask(overrides: Partial<TaskStatus> = {}): TaskStatus {
  return {
    task_id: 'epg_refresh',
    task_name: 'EPG Refresh',
    task_description: 'Refresh EPG sources',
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
    config: {},
    send_alerts: true,
    ...overrides,
  } as TaskStatus;
}

describe('TaskEditorModal — per-task webhook toggle', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('shows the stored webhook toggle and saves the operator turning it on', async () => {
    const user = userEvent.setup();
    render(<TaskEditorModal task={makeTask({ send_to_webhook: false })} onClose={() => {}} onSaved={() => {}} />);

    const box = await screen.findByRole('checkbox', { name: 'Webhook' });
    expect(box).not.toBeChecked();
    await user.click(box);
    await user.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(api.updateTask).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.updateTask).mock.calls[0][1].send_to_webhook).toBe(true);
  });

  it('treats a task without the field as sending to webhooks', async () => {
    const user = userEvent.setup();
    render(<TaskEditorModal task={makeTask()} onClose={() => {}} onSaved={() => {}} />);

    expect(await screen.findByRole('checkbox', { name: 'Webhook' })).toBeChecked();
    await user.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(api.updateTask).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.updateTask).mock.calls[0][1].send_to_webhook).toBe(true);
  });
});

/**
 * Database Cleanup: M3U snapshot, M3U change log and client connection
 * retention (bead zbnw7).
 *
 * These three windows live in the global settings (POST /api/settings), not
 * in the task's own config, so the editor loads them with getSettings and
 * saves them with saveSettings on top of a fresh copy of the stored settings.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { TaskEditorModal } from './TaskEditorModal';
import type { TaskStatus } from '../services/api';
import * as api from '../services/api';

const notify = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
}));

vi.mock('../services/api', async () => {
  const actual = await vi.importActual<typeof api>('../services/api');
  return {
    ...actual,
    getTaskParameterSchema: vi.fn().mockResolvedValue({ parameters: [] }),
    updateTask: vi.fn().mockResolvedValue(undefined),
    getSettings: vi.fn(),
    saveSettings: vi.fn().mockResolvedValue({ status: 'saved' }),
    getTaskSchedules: vi.fn().mockResolvedValue({ schedules: [] }),
  };
});

vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => notify,
}));

vi.mock('../contexts/BackupDestinationPromptContext', () => ({
  useBackupDestinationPrompt: () => ({ promptBackupDestination: vi.fn() }),
}));

vi.mock('../services/channelPipelineApi', () => ({
  getChannelPipelineRules: vi.fn().mockResolvedValue([]),
}));

type Settings = Awaited<ReturnType<typeof api.getSettings>>;

function storedSettings(overrides: Partial<Settings> = {}): Settings {
  return {
    url: 'http://dispatcharr.example',
    auth_method: 'password',
    username: 'admin',
    theme: 'dark',
    m3u_snapshot_days: 14,
    m3u_change_log_days: 60,
    unique_client_connection_days: 365,
    ...overrides,
  } as Settings;
}

function makeCleanupTask(overrides: Partial<TaskStatus> = {}): TaskStatus {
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
    ...overrides,
  };
}

const LABELS = {
  snapshot: /m3u snapshot retention \(days\)/i,
  changeLog: /m3u change log retention \(days\)/i,
  clients: /client connection history retention \(days\)/i,
};

function renderEditor(task: TaskStatus = makeCleanupTask()) {
  const onClose = vi.fn();
  const onSaved = vi.fn();
  render(<TaskEditorModal task={task} onClose={onClose} onSaved={onSaved} />);
  return { onClose, onSaved };
}

describe('TaskEditorModal — Database Cleanup settings retention (zbnw7)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getSettings).mockResolvedValue(storedSettings());
    vi.mocked(api.saveSettings).mockResolvedValue({ status: 'saved' } as Awaited<ReturnType<typeof api.saveSettings>>);
    vi.mocked(api.updateTask).mockResolvedValue(undefined as never);
  });

  it('renders the three windows with the stored values and 1-3650 bounds', async () => {
    renderEditor();

    const snapshot = await screen.findByRole('spinbutton', { name: LABELS.snapshot });
    const changeLog = screen.getByRole('spinbutton', { name: LABELS.changeLog });
    const clients = screen.getByRole('spinbutton', { name: LABELS.clients });

    expect(snapshot).toHaveValue(14);
    expect(changeLog).toHaveValue(60);
    expect(clients).toHaveValue(365);
    for (const input of [snapshot, changeLog, clients]) {
      expect(input).toHaveAttribute('min', '1');
      expect(input).toHaveAttribute('max', '3650');
    }
  });

  it('explains in plain words what is kept and when older entries go', async () => {
    renderEditor();
    const snapshot = await screen.findByRole('spinbutton', { name: LABELS.snapshot });

    const help = document.getElementById(snapshot.getAttribute('aria-describedby') ?? '');
    expect(help?.textContent).toMatch(/650 KB/);
    expect(help?.textContent).toMatch(/deleted at the next cleanup/i);
    for (const label of [LABELS.changeLog, LABELS.clients]) {
      const input = screen.getByRole('spinbutton', { name: label });
      const hint = document.getElementById(input.getAttribute('aria-describedby') ?? '');
      expect(hint?.textContent).toMatch(/deleted at the next cleanup/i);
    }
  });

  it('saves changed windows over a fresh copy of the stored settings', async () => {
    const user = userEvent.setup();
    const { onClose } = renderEditor();
    const snapshot = await screen.findByRole('spinbutton', { name: LABELS.snapshot });

    // Something else changed the stored settings while the editor was open.
    vi.mocked(api.getSettings).mockResolvedValue(storedSettings({ theme: 'light' }));
    fireEvent.change(snapshot, { target: { value: '20' } });
    fireEvent.change(screen.getByRole('spinbutton', { name: LABELS.clients }), { target: { value: '30' } });
    await user.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    expect(api.saveSettings).toHaveBeenCalledWith(expect.objectContaining({
      theme: 'light',
      url: 'http://dispatcharr.example',
      m3u_snapshot_days: 20,
      m3u_change_log_days: 60,
      unique_client_connection_days: 30,
    }));
    await waitFor(() => expect(api.updateTask).toHaveBeenCalledWith('cleanup', expect.anything()));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });

  it('does not touch the global settings when the windows are unchanged', async () => {
    const user = userEvent.setup();
    renderEditor();
    await screen.findByRole('spinbutton', { name: LABELS.snapshot });

    await user.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(api.updateTask).toHaveBeenCalled());
    expect(api.saveSettings).not.toHaveBeenCalled();
  });

  it.each([
    ['0', /at least 1/i],
    ['3651', /no larger than 3650/i],
    ['', /whole number/i],
    ['2.5', /whole number/i],
  ])('flags %s and blocks Save', async (raw, message) => {
    const user = userEvent.setup();
    renderEditor();
    const changeLog = await screen.findByRole('spinbutton', { name: LABELS.changeLog });

    fireEvent.change(changeLog, { target: { value: raw } });

    expect(await screen.findByRole('alert')).toHaveTextContent(message);
    expect(changeLog).toHaveAttribute('aria-invalid', 'true');
    const save = screen.getByRole('button', { name: /save changes/i });
    expect(save).toBeDisabled();
    await user.click(save);
    expect(api.saveSettings).not.toHaveBeenCalled();
    expect(api.updateTask).not.toHaveBeenCalled();
  });

  it('keeps the editor open and skips the task save when the settings save fails', async () => {
    const user = userEvent.setup();
    vi.mocked(api.saveSettings).mockRejectedValue(new Error('403'));
    const { onClose } = renderEditor();
    const snapshot = await screen.findByRole('spinbutton', { name: LABELS.snapshot });

    fireEvent.change(snapshot, { target: { value: '21' } });
    await user.click(screen.getByRole('button', { name: /save changes/i }));

    await waitFor(() => expect(notify.error).toHaveBeenCalled());
    expect(api.updateTask).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('says so, and still saves the task, when the settings cannot be loaded', async () => {
    const user = userEvent.setup();
    vi.mocked(api.getSettings).mockRejectedValue(new Error('offline'));
    renderEditor();

    expect(await screen.findByText(/could not load the m3u and client connection retention/i)).toBeInTheDocument();
    expect(screen.queryByRole('spinbutton', { name: LABELS.snapshot })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /save changes/i }));
    await waitFor(() => expect(api.updateTask).toHaveBeenCalled());
    expect(api.saveSettings).not.toHaveBeenCalled();
  });

  it('does not load the global settings for other tasks', async () => {
    renderEditor(makeCleanupTask({ task_id: 'journal_noise_purge', task_name: 'Journal Noise Purge', config: {} }));
    await screen.findByRole('dialog', { name: 'Configure Task' });
    expect(screen.queryByRole('spinbutton', { name: LABELS.snapshot })).not.toBeInTheDocument();
    expect(api.getSettings).not.toHaveBeenCalled();
  });
});

// bead enhancedchannelmanager-j15fw: the backend refuses a non-admin save of
// every retention window here (the settings windows since bead 69z37, the task
// config because Database Cleanup is a privileged task). A non-admin sees them
// disabled, with the notice the Settings pages use, instead of a late refusal.
describe('TaskEditorModal — Database Cleanup retention for a non-admin (j15fw)', () => {
  const NOTICE =
    'Only an administrator can change these settings. They apply to every ECM user, so they are read-only for your account.';

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getSettings).mockResolvedValue(storedSettings());
  });

  it('disables every retention field and shows the Settings notice', async () => {
    render(<TaskEditorModal task={makeCleanupTask()} onClose={vi.fn()} onSaved={vi.fn()} readOnly />);
    const snapshot = await screen.findByRole('spinbutton', { name: LABELS.snapshot });

    expect(screen.getByText(NOTICE)).toBeInTheDocument();
    expect(snapshot).toBeDisabled();
    expect(screen.getByRole('spinbutton', { name: LABELS.changeLog })).toBeDisabled();
    expect(screen.getByRole('spinbutton', { name: LABELS.clients })).toBeDisabled();
    expect(screen.getByRole('spinbutton', { name: /event sync pending review retention/i })).toBeDisabled();
    expect(screen.getByRole('checkbox', { name: /compact database after cleanup/i })).toBeDisabled();
  });

  it('leaves the fields editable, with no notice, for an admin', async () => {
    renderEditor();
    const snapshot = await screen.findByRole('spinbutton', { name: LABELS.snapshot });

    expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
    expect(snapshot).not.toBeDisabled();
  });
});

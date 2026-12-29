/**
 * Tests for NotificationCenter probe pause/resume controls (bead vdrku).
 *
 * Contract: Pause/Resume buttons render for an active/paused probe
 * notification and call the real StreamProber-backed endpoints
 * (POST /api/stream-stats/probe/pause, /probe/resume — added alongside
 * this test; see backend/routers/stream_stats.py and the
 * TestPauseProbe/TestResumeProbe classes in
 * backend/tests/routers/test_stream_stats.py). Prior to this bead the
 * buttons called endpoints that did not exist on the backend router even
 * though `StreamProber.pause_probe`/`resume_probe` were already fully
 * implemented and honored by the probe loops (backend/stream_prober.py) —
 * git history shows no removal (`git log -S "probe/pause"` — only hit is
 * the frontend's original commit), so this was a missing 2-endpoint HTTP
 * wire-up, not a refactor regression, and trivially recoverable per the
 * bead's restore-vs-remove criterion. Cancel must keep working regardless
 * of probe status.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import type { Notification } from '../services/api';
import { PROFILE_CONFLICT_REVIEW_EVENT } from './ProfileConflictReviewModal';

vi.mock('../services/api', () => ({
  getNotifications: vi.fn(),
  cancelProbe: vi.fn(),
  pauseProbe: vi.fn(),
  resumeProbe: vi.fn(),
  markNotificationRead: vi.fn(),
  markAllNotificationsRead: vi.fn(),
  deleteNotification: vi.fn(),
  clearNotifications: vi.fn(),
  restartServices: vi.fn(),
}));

vi.mock('../contexts/NotificationContext', () => ({
  useNotifications: () => ({
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
    notify: vi.fn(),
  }),
}));

import * as api from '../services/api';
import { NotificationCenter } from './NotificationCenter';

type Mock = ReturnType<typeof vi.fn>;

function probeNotification(status: string, overrides: Partial<Notification> = {}): Notification {
  return {
    id: 1,
    type: 'info',
    title: 'Probing streams',
    message: 'Probe in progress',
    read: false,
    source: 'stream_probe',
    source_id: null,
    action_label: null,
    action_url: null,
    metadata: {
      progress: {
        current: 5,
        total: 10,
        success: 3,
        failed: 1,
        skipped: 0,
        black_screen: 0,
        low_fps: 0,
        status,
        current_stream: 'ESPN',
      },
    },
    created_at: new Date().toISOString(),
    read_at: null,
    expires_at: null,
    ...overrides,
  };
}

async function openPanel() {
  render(<NotificationCenter />);
  // Wait for the initial mount-time loadNotifications() to settle before
  // interacting, so the click's own state update isn't racing it (avoids a
  // spurious "not wrapped in act" warning from the unrelated initial load).
  await waitFor(() => {
    expect(api.getNotifications).toHaveBeenCalled();
  });
  const bell = await screen.findByRole('button', { name: /Notifications/i });
  fireEvent.click(bell);
  await waitFor(() => {
    expect(screen.getByText('Notifications')).toBeInTheDocument();
  });
}

describe('NotificationCenter probe controls', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('offers a review action for profile conflicts and routes it to the app root', async () => {
    const notification = probeNotification('completed', {
      id: 44,
      type: 'warning',
      title: 'Channel profile choice required',
      message: 'NBA has competing source selections.',
      source: 'profile_reconcile',
      metadata: { review_id: 91, fingerprint: 'profile-fingerprint' },
    });
    const onNotificationClick = vi.fn();
    const event = vi.fn();
    window.addEventListener(PROFILE_CONFLICT_REVIEW_EVENT, event);
    (api.getNotifications as Mock).mockResolvedValue({
      notifications: [notification],
      unread_count: 1,
    });

    render(<NotificationCenter onNotificationClick={onNotificationClick} />);
    await waitFor(() => expect(api.getNotifications).toHaveBeenCalled());
    fireEvent.click(await screen.findByRole('button', { name: /Notifications/i }));
    fireEvent.click(await screen.findByRole('button', { name: 'Review choice' }));

    expect(onNotificationClick).toHaveBeenCalledWith(notification);
    expect(event).toHaveBeenCalledTimes(1);
    expect((event.mock.calls[0][0] as CustomEvent).detail).toEqual({
      review_id: 91,
      fingerprint: 'profile-fingerprint',
    });
    window.removeEventListener(PROFILE_CONFLICT_REVIEW_EVENT, event);
  });

  it('renders a Pause button for an actively probing notification and calls the real pause endpoint', async () => {
    (api.getNotifications as Mock).mockResolvedValue({
      notifications: [probeNotification('probing')],
      unread_count: 1,
    });
    (api.pauseProbe as Mock).mockResolvedValue({ status: 'paused', message: 'Probe paused' });

    await openPanel();

    const pauseBtn = await screen.findByRole('button', { name: /Pause probe/i });
    fireEvent.click(pauseBtn);

    await waitFor(() => {
      expect(api.pauseProbe).toHaveBeenCalledTimes(1);
    });
    // No Resume button while status is 'probing'.
    expect(screen.queryByRole('button', { name: /Resume probe/i })).not.toBeInTheDocument();
  });

  it('renders a Resume button for a paused notification and calls the real resume endpoint', async () => {
    (api.getNotifications as Mock).mockResolvedValue({
      notifications: [probeNotification('paused')],
      unread_count: 1,
    });
    (api.resumeProbe as Mock).mockResolvedValue({ status: 'resumed', message: 'Probe resumed' });

    await openPanel();

    const resumeBtn = await screen.findByRole('button', { name: /Resume probe/i });
    fireEvent.click(resumeBtn);

    await waitFor(() => {
      expect(api.resumeProbe).toHaveBeenCalledTimes(1);
    });
    // No Pause button while already paused.
    expect(screen.queryByRole('button', { name: /Pause probe/i })).not.toBeInTheDocument();
  });

  it('Cancel still works for an active probe notification', async () => {
    (api.getNotifications as Mock).mockResolvedValue({
      notifications: [probeNotification('probing')],
      unread_count: 1,
    });
    (api.cancelProbe as Mock).mockResolvedValue({ status: 'cancelling', message: 'Probe cancellation requested' });

    await openPanel();

    const cancelBtn = await screen.findByRole('button', { name: /Cancel probe/i });
    fireEvent.click(cancelBtn);

    await waitFor(() => {
      expect(api.cancelProbe).toHaveBeenCalledTimes(1);
    });
  });

  it('renders no pause/resume/cancel controls for a completed probe notification', async () => {
    (api.getNotifications as Mock).mockResolvedValue({
      notifications: [probeNotification('completed')],
      unread_count: 1,
    });

    await openPanel();

    await screen.findByText('Probing streams');
    expect(screen.queryByRole('button', { name: /Pause probe/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Resume probe/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Cancel probe/i })).not.toBeInTheDocument();
  });
});

/**
 * Bead enhancedchannelmanager-er4mm: the server refuses a non-admin for
 * notification mark-read and delete and for probe controls (bead 5k016), so
 * the bell disables them with the shared admin-only notice instead of
 * offering a click that fails. Viewing stays available.
 */
describe('NotificationCenter for a non-admin (er4mm)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  function plain(id: number, read: boolean): Notification {
    return probeNotification('completed', {
      id, read, title: `Plain ${id}`, message: 'hello', source: 'task_x', metadata: {},
    });
  }

  async function openAs(isAdmin: boolean) {
    render(<NotificationCenter isAdmin={isAdmin} />);
    await waitFor(() => expect(api.getNotifications).toHaveBeenCalled());
    fireEvent.click(await screen.findByRole('button', { name: /Notifications/i }));
    await screen.findByText('Notifications');
  }

  it('disables mark-read, mark-all-read, clear and delete controls and shows the notice, while still listing items', async () => {
    (api.getNotifications as Mock).mockResolvedValue({
      notifications: [plain(1, false), plain(2, true)],
      unread_count: 1,
    });
    await openAs(false);

    expect(await screen.findByText('Plain 1')).toBeInTheDocument();
    expect(screen.getByText('Plain 2')).toBeInTheDocument();
    expect(screen.getByTestId('notification-admin-only-notice')).toHaveClass('admin-only-notice');
    expect(screen.getByRole('button', { name: 'Mark all as read' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Clear read notifications' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Delete all notifications' })).toBeDisabled();
    for (const b of screen.getAllByRole('button', { name: 'Delete notification' })) expect(b).toBeDisabled();
    for (const b of screen.getAllByRole('button', { name: /Mark as (read|unread)/ })) expect(b).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: 'Mark all as read' }));
    fireEvent.click(screen.getAllByRole('button', { name: 'Delete notification' })[0]);
    expect(api.markAllNotificationsRead).not.toHaveBeenCalled();
    expect(api.deleteNotification).not.toHaveBeenCalled();
  });

  it('does not try to mark an item read when a non-admin follows its Edit Schedule action', async () => {
    const n = probeNotification('completed', {
      id: 5, title: 'Task failed', source: 'task_x',
      metadata: { action_type: 'configure_task', task_id: 'task-1' },
    });
    (api.getNotifications as Mock).mockResolvedValue({ notifications: [n], unread_count: 1 });
    await openAs(false);

    fireEvent.click(await screen.findByRole('button', { name: /Edit Schedule/ }));
    expect(api.markNotificationRead).not.toHaveBeenCalled();
  });

  it('disables the probe pause and cancel controls for a non-admin', async () => {
    (api.getNotifications as Mock).mockResolvedValue({
      notifications: [probeNotification('probing')],
      unread_count: 1,
    });
    await openAs(false);

    expect(await screen.findByRole('button', { name: /Pause probe/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /Cancel probe/i })).toBeDisabled();
  });

  it('keeps every control enabled for an admin and shows no notice', async () => {
    (api.getNotifications as Mock).mockResolvedValue({
      notifications: [plain(1, false), plain(2, true)],
      unread_count: 1,
    });
    await openAs(true);

    await screen.findByText('Plain 1');
    expect(screen.queryByTestId('notification-admin-only-notice')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Mark all as read' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Delete all notifications' })).toBeEnabled();
    for (const b of screen.getAllByRole('button', { name: 'Delete notification' })) expect(b).toBeEnabled();
  });
});

/**
 * Bead enhancedchannelmanager-ojsw3: POST /api/settings/restart-services
 * refuses a non-admin, so the bell's Restart Services action is disabled for
 * one, named in the shared admin-only notice, instead of failing on click.
 */
describe('NotificationCenter Restart Services for a non-admin (ojsw3)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  function restartNotification(): Notification {
    return probeNotification('completed', {
      id: 7,
      type: 'warning',
      title: 'Settings changed',
      message: 'Restart services to apply the new settings.',
      source: 'settings',
      metadata: { action_type: 'restart_services' },
    });
  }

  async function openAs(isAdmin: boolean) {
    render(<NotificationCenter isAdmin={isAdmin} />);
    await waitFor(() => expect(api.getNotifications).toHaveBeenCalled());
    fireEvent.click(await screen.findByRole('button', { name: /Notifications/i }));
    await screen.findByText('Notifications');
  }

  it('disables Restart Services for a non-admin and names it in the admin-only notice', async () => {
    (api.getNotifications as Mock).mockResolvedValue({
      notifications: [restartNotification()],
      unread_count: 1,
    });
    await openAs(false);

    const restart = await screen.findByRole('button', { name: /Restart Services/ });
    expect(restart).toBeDisabled();
    expect(restart).toHaveAttribute('title', 'Only an administrator can do this.');
    const notice = screen.getByTestId('notification-admin-only-notice');
    expect(notice).toHaveClass('admin-only-notice');
    expect(notice).toHaveTextContent(/restart services/i);

    fireEvent.click(restart);
    expect(api.restartServices).not.toHaveBeenCalled();
  });

  it('keeps Restart Services enabled for an admin and runs it on click', async () => {
    (api.getNotifications as Mock).mockResolvedValue({
      notifications: [restartNotification()],
      unread_count: 1,
    });
    (api.restartServices as Mock).mockResolvedValue({ success: true, message: 'ok' });
    await openAs(true);

    const restart = await screen.findByRole('button', { name: /Restart Services/ });
    expect(restart).toBeEnabled();
    fireEvent.click(restart);
    await waitFor(() => expect(api.restartServices).toHaveBeenCalledTimes(1));
  });
});

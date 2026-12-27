import { useState, useEffect, useRef, useCallback, useMemo } from 'react';
import * as api from '../services/api';
import type { Notification } from '../services/api';
import { useNotifications } from '../contexts/NotificationContext';
import { logger } from '../utils/logger';
import { getDateLocale } from '../utils/formatting';
import {
  OPEN_TASK_EDITOR_EVENT,
  OPEN_TASK_EDITOR_STORAGE_KEY,
  type OpenTaskEditorIntent,
} from '../utils/openTaskEditor';
import { decoratePendingMergesToast } from './pendingMergesToast';
import {
  collapseTaskNotificationPairs,
  collapsedUnreadAdjustment,
  isEntryRead,
  type NotificationDisplayEntry,
} from './notificationGrouping';
import { PENDING_MERGES_EVENT } from './tabs/ChannelManagerTab';
import { PROFILE_CONFLICT_REVIEW_EVENT } from './ProfileConflictReviewModal';
import './NotificationCenter.css';

interface NotificationCenterProps {
  onNotificationClick?: (notification: Notification) => void;
  /**
   * When true, suppress the dedup-specific "N streams queued for dedup
   * review" toast that would otherwise fire when a post-M3U-refresh
   * auto_creation notification carries a non-zero pending_merges_added
   * count. Sourced from `Settings.dedup_m3u_toast_suppressed` (BD-K).
   * Defaults to `false` so the toast fires by default when the feature
   * is shipped.
   *
   * The underlying notification still appears in NotificationCenter; only
   * the dedicated decorated toast (with a "View" action linking to the
   * Pending Merges page) is suppressed. The plain auto_creation toast
   * fired by the existing TOAST_SOURCES branch is also suppressed for the
   * pending-merges case so we do not surface two stacked toasts for the
   * same event.
   */
  dedupM3uToastSuppressed?: boolean;
  /**
   * Whether the signed-in user is an administrator. The server refuses a
   * non-admin for mark-read, delete, the probe controls (bead
   * enhancedchannelmanager-5k016) and Restart Services (bead
   * enhancedchannelmanager-ojsw3), so those controls are disabled for a
   * non-admin rather than failing on click. Viewing is unaffected. Defaults
   * to `true`, matching an auth-disabled install.
   */
  isAdmin?: boolean;
}

// Progress metadata structure for task notifications
interface ProbeProgress {
  current: number;
  total: number;
  success: number;
  failed: number;
  skipped: number;
  black_screen: number;
  low_fps: number;
  low_bitrate?: number;
  status: 'idle' | 'starting' | 'fetching' | 'refreshing' | 'probing' | 'paused' | 'cancelled' | 'completed' | 'deferred' | 'reordering' | 'failed' | 'fetching_sources' | 'fetching_accounts' | 'building_digest' | 'sending_email' | 'sending_discord' | 'clearing';
  current_stream: string;
}

interface ProgressMetadata {
  progress?: ProbeProgress;
}

// Helper to check if notification has progress (from any task)
const isProgressNotification = (n: Notification): boolean => {
  // Match stream_probe source OR any task_* source with progress metadata
  const hasProgressSource = n.source === 'stream_probe' || n.source?.startsWith('task_');
  return !!hasProgressSource && n.metadata?.progress !== undefined;
};

// Alias for backward compatibility
const isProbeNotification = isProgressNotification;

// Helper to get progress from notification
const getProbeProgress = (n: Notification): ProbeProgress | null => {
  if (!isProgressNotification(n)) return null;
  return (n.metadata as ProgressMetadata)?.progress || null;
};

// Helper to check if task is actively running (not completed, failed, or idle)
const isProbeActive = (status: ProbeProgress['status']): boolean => {
  return ['probing', 'fetching', 'refreshing', 'reordering', 'starting', 'fetching_sources', 'fetching_accounts', 'building_digest', 'sending_email', 'sending_discord', 'clearing'].includes(status);
};

// Sources that should auto-show toasts when new notifications arrive
const TOAST_SOURCES = new Set(['auto_creation']);

const ADMIN_ONLY_TITLE = 'Only an administrator can do this.';

export function NotificationCenter({
  onNotificationClick,
  dedupM3uToastSuppressed = false,
  isAdmin = true,
}: NotificationCenterProps) {
  const [isOpen, setIsOpen] = useState(false);
  const [notifications, setNotifications] = useState<Notification[]>([]);
  const [unreadCount, setUnreadCount] = useState(0);
  const [loading, setLoading] = useState(false);
  const [restartingFromNotification, setRestartingFromNotification] = useState<number | null>(null);
  // Ticking "now" timestamp used by hasActiveChannelPipeline freshness check.
  // Kept in state (not Date.now() in render) so the memo remains pure --
  // satisfies react-hooks/purity. Updated on a 10s interval below.
  const [now, setNow] = useState(() => Date.now());
  const panelRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const toasts = useNotifications();
  const toastsRef = useRef(toasts);
  toastsRef.current = toasts;
  // Stable ref for the suppress flag — read inside the polling callback so
  // the operator flipping the Settings toggle is honoured on the next poll
  // without forcing the callback to re-create (which would also re-create
  // the polling interval and re-fire the initial load).
  const dedupSuppressedRef = useRef(dedupM3uToastSuppressed);
  dedupSuppressedRef.current = dedupM3uToastSuppressed;
  const seenNotificationIds = useRef<Set<number>>(new Set());
  const initialLoadDone = useRef(false);

  // Load notifications
  const loadNotifications = useCallback(async (showLoading = false) => {
    try {
      if (showLoading) setLoading(true);
      const response = await api.getNotifications({ page_size: 20 });

      // Show toasts for new notifications from opted-in sources.
      // For dedup-relevant auto_creation notifications (post-M3U-refresh
      // pending merges added), `decoratePendingMergesToast` returns the
      // BD-J decorated toast options with a "View" action that opens the
      // Pending Merges page; otherwise we fall back to the existing un-
      // decorated toast. Per ADR-008 §D1 / bd-gfxrz we emit at most ONE
      // toast per refresh — the seen-id guard in NotificationCenter is the
      // de-dupe contract.
      if (initialLoadDone.current) {
        for (const n of response.notifications) {
          if (!seenNotificationIds.current.has(n.id) && n.source && TOAST_SOURCES.has(n.source)) {
            const t = toastsRef.current;
            const dedup = n.source === 'auto_creation'
              ? decoratePendingMergesToast({
                  notification: n,
                  dedupM3uToastSuppressed: dedupSuppressedRef.current,
                })
              : null;

            if (dedup) {
              // Decorated dedup toast — operator-facing action routes them
              // straight into the Pending Merges page via the cross-tree
              // CustomEvent contract.
              t.notify({
                type: 'info',
                title: dedup.title,
                message: dedup.message,
                action: {
                  label: dedup.actionLabel,
                  onClick: () => {
                    window.dispatchEvent(new CustomEvent(PENDING_MERGES_EVENT));
                  },
                },
              });
            } else if (n.source === 'auto_creation' && dedupSuppressedRef.current
                && /pending\s+merges?\s+queued/i.test(n.title ?? '')) {
              // Operator has suppressed the dedup toast in Settings (BD-K)
              // AND this notification is the dedup case. Honour the
              // suppression by skipping the plain toast as well — otherwise
              // the operator would still see a toast for the event they
              // explicitly silenced. The notification still appears in
              // NotificationCenter so the operator can find it later.
              continue;
            } else {
              const toastMethod = n.type === 'error' ? t.error
                : n.type === 'warning' ? t.warning
                : n.type === 'success' ? t.success
                : t.info;
              toastMethod(n.message, n.title || undefined);
            }
          }
        }
      }

      // Track all seen IDs
      seenNotificationIds.current = new Set(response.notifications.map(n => n.id));
      initialLoadDone.current = true;

      // Store in API order (newest first); pinning of active entries and
      // pair collapsing happen in the displayEntries memo below (bd-ib2w3).
      setNotifications(response.notifications);
      setUnreadCount(response.unread_count);
    } catch (err) {
      logger.error('Failed to load notifications:', err);
    } finally {
      if (showLoading) setLoading(false);
    }
  }, []);

  // Collapse task started/completed pairs into single display entries
  // (bd-ib2w3), then pin active task/probe entries to the top.
  const displayEntries = useMemo(() => {
    const entries = collapseTaskNotificationPairs(notifications);
    const isActiveEntry = (e: NotificationDisplayEntry) => {
      const progress = getProbeProgress(e.primary);
      return !!(progress && (isProbeActive(progress.status) || progress.status === 'paused'));
    };
    return [...entries].sort((a, b) => {
      const aActive = isActiveEntry(a);
      const bActive = isActiveEntry(b);
      if (aActive && !bActive) return -1;
      if (!aActive && bActive) return 1;
      return 0; // preserve API order within each group
    });
  }, [notifications]);

  // Badge count: a collapsed pair where both halves are unread counts once.
  const displayUnreadCount = useMemo(
    () => Math.max(0, unreadCount - collapsedUnreadAdjustment(displayEntries)),
    [unreadCount, displayEntries],
  );

  // Check if any notification has an active probe running (including paused)
  const hasActiveProbe = useMemo(() => {
    return notifications.some(n => {
      const progress = getProbeProgress(n);
      return progress && (isProbeActive(progress.status) || progress.status === 'paused');
    });
  }, [notifications]);

  // Check if the channel pipeline is in progress (has "Starting" but no completion yet within 2 minutes)
  const hasActiveChannelPipeline = useMemo(() => {
    const channelPipelineNotifs = notifications.filter(n => n.source === 'auto_creation');
    if (channelPipelineNotifs.length === 0) return false;
    const latest = channelPipelineNotifs[0]; // sorted by newest first from API
    const isStarting = latest.title?.includes('Starting');
    if (!isStarting) return false;
    // Only consider active if within last 2 minutes. `now` is state that
    // ticks every 10s (see effect below) so this stays fresh without
    // calling Date.now() during render (react-hooks/purity).
    const age = now - new Date(latest.created_at).getTime();
    return age < 120_000;
  }, [notifications, now]);

  // Tick `now` every 10s so the 2-minute freshness window in
  // hasActiveChannelPipeline re-evaluates without violating render purity.
  // 10s is well below the 2-minute window and the slowest poll interval,
  // so no perceptible lag.
  useEffect(() => {
    const tick = setInterval(() => setNow(Date.now()), 10_000);
    return () => clearInterval(tick);
  }, []);

  // Load on mount and periodically - faster when probe or the channel pipeline is running
  useEffect(() => {
    loadNotifications(true); // Show loading spinner on initial load only
    // Poll every 2 seconds when probe is running, 5s for the channel pipeline, otherwise every 30 seconds
    const pollInterval = hasActiveProbe ? 2000 : hasActiveChannelPipeline ? 5000 : 30000;
    const interval = setInterval(() => loadNotifications(false), pollInterval);
    return () => clearInterval(interval);
  }, [loadNotifications, hasActiveProbe, hasActiveChannelPipeline]);

  // Close panel when clicking outside
  useEffect(() => {
    function handleClickOutside(event: MouseEvent) {
      if (
        panelRef.current &&
        buttonRef.current &&
        !panelRef.current.contains(event.target as Node) &&
        !buttonRef.current.contains(event.target as Node)
      ) {
        setIsOpen(false);
      }
    }

    if (isOpen) {
      document.addEventListener('mousedown', handleClickOutside);
      return () => document.removeEventListener('mousedown', handleClickOutside);
    }
  }, [isOpen]);

  const handleToggle = () => {
    setIsOpen(!isOpen);
    if (!isOpen) {
      loadNotifications();
    }
  };

  const handleMarkRead = async (notification: Notification) => {
    if (!isAdmin) return;
    try {
      await api.markNotificationRead(notification.id, !notification.read);
      loadNotifications();
    } catch (err) {
      logger.error('Failed to mark notification:', err);
    }
  };

  // Mark a display entry (possibly a collapsed pair) read/unread as one unit
  // so unread semantics stay sensible — a pair counts once (bd-ib2w3).
  const handleMarkEntryRead = async (entry: NotificationDisplayEntry) => {
    if (!isAdmin) return;
    const target = !isEntryRead(entry);
    try {
      await api.markNotificationRead(entry.primary.id, target);
      if (entry.collapsed) {
        await api.markNotificationRead(entry.collapsed.id, target);
      }
      loadNotifications();
    } catch (err) {
      logger.error('Failed to mark notification:', err);
    }
  };

  // Delete a display entry — both halves of a collapsed pair.
  const handleDeleteEntry = async (entry: NotificationDisplayEntry) => {
    if (!isAdmin) return;
    try {
      await api.deleteNotification(entry.primary.id);
      if (entry.collapsed) {
        await api.deleteNotification(entry.collapsed.id);
      }
      loadNotifications();
    } catch (err) {
      logger.error('Failed to delete notification:', err);
    }
  };

  const handleMarkAllRead = async () => {
    if (!isAdmin) return;
    try {
      await api.markAllNotificationsRead();
      loadNotifications();
    } catch (err) {
      logger.error('Failed to mark all read:', err);
    }
  };

  const handleClearAll = async () => {
    if (!isAdmin) return;
    try {
      await api.clearNotifications(true); // Only clear read
      loadNotifications();
    } catch (err) {
      logger.error('Failed to clear notifications:', err);
    }
  };

  const handleDeleteAll = async () => {
    if (!isAdmin) return;
    try {
      await api.clearNotifications(false); // Delete ALL notifications
      loadNotifications();
    } catch (err) {
      logger.error('Failed to delete all notifications:', err);
    }
  };

  const handleCancelProbe = async (e: React.MouseEvent) => {
    e.stopPropagation(); // Prevent notification click
    if (!isAdmin) return;
    try {
      await api.cancelProbe();
      loadNotifications();
    } catch (err) {
      logger.error('Failed to cancel probe:', err);
    }
  };

  const handlePauseProbe = async (e: React.MouseEvent) => {
    e.stopPropagation(); // Prevent notification click
    if (!isAdmin) return;
    try {
      await api.pauseProbe();
      loadNotifications();
    } catch (err) {
      logger.error('Failed to pause probe:', err);
    }
  };

  const handleResumeProbe = async (e: React.MouseEvent) => {
    e.stopPropagation(); // Prevent notification click
    if (!isAdmin) return;
    try {
      await api.resumeProbe();
      loadNotifications();
    } catch (err) {
      logger.error('Failed to resume probe:', err);
    }
  };

  const handleRestartServices = async (notification: Notification) => {
    if (!isAdmin) return;
    setRestartingFromNotification(notification.id);
    try {
      const result = await api.restartServices();
      if (result.success) {
        // Dispatch event to dismiss any restart toasts from SettingsTab
        window.dispatchEvent(new CustomEvent('services-restarted'));
        toasts.success('Services restarted successfully with new settings.', 'Restart Complete');
        // Delete this notification since the action is complete
        await api.deleteNotification(notification.id);
        loadNotifications();
      } else {
        toasts.error(result.message || 'Failed to restart services', 'Restart Failed');
      }
    } catch (err) {
      logger.error('Failed to restart services:', err);
      toasts.error('Failed to restart services', 'Restart Failed');
    } finally {
      setRestartingFromNotification(null);
    }
  };

  const handleNotificationClick = (notification: Notification) => {
    if (onNotificationClick) {
      onNotificationClick(notification);
    }
    if (notification.source === 'profile_reconcile') {
      const detail: { review_id?: number; fingerprint?: string } = {};
      if (typeof notification.metadata?.review_id === 'number') {
        detail.review_id = notification.metadata.review_id;
      }
      if (typeof notification.metadata?.fingerprint === 'string') {
        detail.fingerprint = notification.metadata.fingerprint;
      }
      window.dispatchEvent(new CustomEvent(PROFILE_CONFLICT_REVIEW_EVENT, { detail }));
    }
    if (notification.action_url) {
      // Handle navigation if needed
      window.location.href = notification.action_url;
    }
    if (notification.source === 'profile_reconcile') setIsOpen(false);
  };

  const formatTime = (dateStr: string) => {
    const date = new Date(dateStr);
    const now = new Date();
    const diffMs = now.getTime() - date.getTime();
    const diffMins = Math.floor(diffMs / 60000);
    const diffHours = Math.floor(diffMs / 3600000);
    const diffDays = Math.floor(diffMs / 86400000);

    if (diffMins < 1) return 'just now';
    if (diffMins < 60) return `${diffMins}m ago`;
    if (diffHours < 24) return `${diffHours}h ago`;
    if (diffDays < 7) return `${diffDays}d ago`;
    return date.toLocaleDateString(getDateLocale());
  };

  const getIcon = (type: string) => {
    switch (type) {
      case 'success': return 'check_circle';
      case 'warning': return 'warning';
      case 'error': return 'error';
      default: return 'info';
    }
  };

  const hasRestartAction = (notification: Notification): boolean => {
    return notification.metadata?.action_type === 'restart_services';
  };

  const hasConfigureTaskAction = (notification: Notification): boolean => {
    return notification.metadata?.action_type === 'configure_task' && !!notification.metadata?.task_id;
  };

  const handleConfigureTask = (notification: Notification) => {
    const taskId = notification.metadata?.task_id as string;
    // Mark as read
    handleMarkRead(notification);
    // Close the notification panel
    setIsOpen(false);
    // Store intent in sessionStorage so components can pick it up when they mount
    const intent: OpenTaskEditorIntent = { taskId };
    sessionStorage.setItem(OPEN_TASK_EDITOR_STORAGE_KEY, JSON.stringify(intent));
    // Dispatch event so App.tsx can switch to settings tab. The route change may
    // be DEFERRED by the Edit Mode exit guard, and App.tsx removes the stored
    // intent above if the operator cancels it (bead
    // enhancedchannelmanager-6fi7p).
    window.dispatchEvent(new CustomEvent(OPEN_TASK_EDITOR_EVENT, { detail: intent }));
  };

  // Render progress bar for probe notifications
  const renderProbeProgress = (notification: Notification) => {
    const progress = getProbeProgress(notification);
    if (!progress) return null;

    const percentage = progress.total > 0
      ? Math.round((progress.current / progress.total) * 100)
      : 0;

    return (
      <div className="notification-probe-progress">
        {/* Progress bar */}
        <div className="notification-progress-bar">
          <div
            className="notification-progress-fill"
            style={{ width: `${percentage}%` }}
          />
        </div>

        {/* Stats and controls row - stats left, buttons right */}
        <div className="notification-probe-controls-row">
          <div className="notification-probe-stats">
            {progress.success > 0 && (
              <span className="probe-stat probe-stat-success">
                <span className="material-icons">check</span>
                {progress.success}
              </span>
            )}
            {progress.failed > 0 && (
              <span className="probe-stat probe-stat-failed">
                <span className="material-icons">close</span>
                {progress.failed}
              </span>
            )}
            {progress.black_screen > 0 && (
              <span className="probe-stat probe-stat-black-screen">
                <span className="material-icons">tv_off</span>
                {progress.black_screen}
              </span>
            )}
            {progress.low_fps > 0 && (
              <span className="probe-stat probe-stat-low-fps">
                <span className="material-icons">slow_motion_video</span>
                {progress.low_fps}
              </span>
            )}
            {(progress.low_bitrate ?? 0) > 0 && (
              <span className="probe-stat probe-stat-low-fps" title="Low bitrate streams">
                <span className="material-icons">speed</span>
                {progress.low_bitrate}
              </span>
            )}
            {progress.skipped > 0 && (
              <span className="probe-stat probe-stat-skipped">
                <span className="material-icons">remove</span>
                {progress.skipped}
              </span>
            )}
          </div>

          {(isProbeActive(progress.status) || progress.status === 'paused') && (
            <div className="probe-control-buttons">
              {isProbeActive(progress.status) && (
                <button
                  className="probe-control-btn probe-pause-btn"
                  onClick={handlePauseProbe}
                  disabled={!isAdmin}
                  title={isAdmin ? 'Pause probe' : ADMIN_ONLY_TITLE}
                  aria-label="Pause probe"
                >
                  <span className="material-icons" aria-hidden="true">pause</span>
                </button>
              )}
              {progress.status === 'paused' && (
                <button
                  className="probe-control-btn probe-resume-btn"
                  onClick={handleResumeProbe}
                  disabled={!isAdmin}
                  title={isAdmin ? 'Resume probe' : ADMIN_ONLY_TITLE}
                  aria-label="Resume probe"
                >
                  <span className="material-icons" aria-hidden="true">play_arrow</span>
                </button>
              )}
              <button
                className="probe-control-btn probe-cancel-btn"
                onClick={handleCancelProbe}
                disabled={!isAdmin}
                title={isAdmin ? 'Cancel probe' : ADMIN_ONLY_TITLE}
                aria-label="Cancel probe"
              >
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>
          )}
        </div>

        {/* Current stream name if still running or paused */}
        {(isProbeActive(progress.status) || progress.status === 'paused') && progress.current_stream && (
          <div className="notification-probe-current">
            {progress.current_stream}
          </div>
        )}
      </div>
    );
  };

  return (
    <div className="notification-center">
      <button
        ref={buttonRef}
        className={`notification-bell ${displayUnreadCount > 0 ? 'has-unread' : ''}`}
        onClick={handleToggle}
        title={`Notifications${displayUnreadCount > 0 ? ` (${displayUnreadCount} unread)` : ''}`}
        aria-label={`Notifications${displayUnreadCount > 0 ? ` (${displayUnreadCount} unread)` : ''}`}
      >
        <span className="material-icons" aria-hidden="true">notifications</span>
        {displayUnreadCount > 0 && (
          <span className="notification-badge">
            {displayUnreadCount > 99 ? '99+' : displayUnreadCount}
          </span>
        )}
      </button>

      {isOpen && (
        <div ref={panelRef} className="notification-panel">
          <div className="notification-panel-header">
            <h3>Notifications</h3>
            <div className="notification-panel-actions">
              {displayUnreadCount > 0 && (
                <button
                  className="notification-action-btn"
                  onClick={handleMarkAllRead}
                  disabled={!isAdmin}
                  title={isAdmin ? 'Mark all as read' : ADMIN_ONLY_TITLE}
                  aria-label="Mark all as read"
                >
                  <span className="material-icons" aria-hidden="true">done_all</span>
                </button>
              )}
              {notifications.some(n => n.read) && (
                <button
                  className="notification-action-btn"
                  onClick={handleClearAll}
                  disabled={!isAdmin}
                  title={isAdmin ? 'Clear read notifications' : ADMIN_ONLY_TITLE}
                  aria-label="Clear read notifications"
                >
                  <span className="material-icons" aria-hidden="true">delete_sweep</span>
                </button>
              )}
              {notifications.length > 0 && (
                <button
                  className="notification-action-btn delete-all"
                  onClick={handleDeleteAll}
                  disabled={!isAdmin}
                  title={isAdmin ? 'Delete all notifications' : ADMIN_ONLY_TITLE}
                  aria-label="Delete all notifications"
                >
                  <span className="material-icons" aria-hidden="true">delete_forever</span>
                </button>
              )}
            </div>
          </div>

          {!isAdmin && (
            <p className="admin-only-notice" role="note" data-testid="notification-admin-only-notice">
              Only an administrator can mark notifications read, delete them, control a
              probe or restart services. Controls you can&apos;t use are disabled.
            </p>
          )}

          <div className="notification-list">
            {loading && notifications.length === 0 ? (
              <div className="notification-empty">
                <span className="material-icons spinning">sync</span>
                <span>Loading...</span>
              </div>
            ) : notifications.length === 0 ? (
              <div className="notification-empty">
                <span className="material-icons">notifications_none</span>
                <span>No notifications</span>
              </div>
            ) : (
              displayEntries.map((entry) => {
                const notification = entry.primary;
                const entryRead = isEntryRead(entry);
                return (
                <div
                  key={notification.id}
                  className={`notification-item notification-${notification.type} ${entryRead ? 'read' : 'unread'} ${isProbeNotification(notification) ? 'notification-probe' : ''}`}
                  onClick={() => handleNotificationClick(notification)}
                >
                  <div className="notification-icon">
                    <span className="material-icons">{getIcon(notification.type)}</span>
                  </div>
                  <div className="notification-content">
                    {notification.title && (
                      <div className="notification-title">{notification.title}</div>
                    )}
                    <div className="notification-message">{notification.message}</div>
                    {hasRestartAction(notification) && (
                      <button
                        className="notification-action-btn-inline"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleRestartServices(notification);
                        }}
                        disabled={!isAdmin || restartingFromNotification === notification.id}
                        title={isAdmin ? undefined : ADMIN_ONLY_TITLE}
                      >
                        <span className={`material-icons ${restartingFromNotification === notification.id ? 'spinning' : ''}`}>
                          {restartingFromNotification === notification.id ? 'sync' : 'restart_alt'}
                        </span>
                        {restartingFromNotification === notification.id ? 'Restarting...' : 'Restart Services'}
                      </button>
                    )}
                    {hasConfigureTaskAction(notification) && (
                      <button
                        className="notification-action-btn-inline"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleConfigureTask(notification);
                        }}
                      >
                        <span className="material-icons">edit_calendar</span>
                        {notification.action_label || 'Edit Schedule'}
                      </button>
                    )}
                    {notification.source === 'profile_reconcile' && (
                      <button
                        className="notification-action-btn-inline"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleNotificationClick(notification);
                        }}
                      >
                        <span className="material-icons" aria-hidden="true">rule</span>
                        Review choice
                      </button>
                    )}
                    {renderProbeProgress(notification)}
                    <div className="notification-time">
                      {formatTime(notification.created_at)}
                      {entry.collapsed && (
                        <span className="notification-time-started">
                          {` · started ${formatTime(entry.collapsed.created_at)}`}
                        </span>
                      )}
                    </div>
                  </div>
                  {/* Hide actions for active probe notifications */}
                  {!(isProbeNotification(notification) &&
                     getProbeProgress(notification) &&
                     (isProbeActive(getProbeProgress(notification)!.status) ||
                      getProbeProgress(notification)!.status === 'paused')) && (
                    <div className="notification-actions">
                      <button
                        className="notification-item-action"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleMarkEntryRead(entry);
                        }}
                        disabled={!isAdmin}
                        title={isAdmin ? (entryRead ? 'Mark as unread' : 'Mark as read') : ADMIN_ONLY_TITLE}
                        aria-label={entryRead ? 'Mark as unread' : 'Mark as read'}
                      >
                        <span className="material-icons" aria-hidden="true">
                          {entryRead ? 'mark_email_unread' : 'mark_email_read'}
                        </span>
                      </button>
                      <button
                        className="notification-item-action delete"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleDeleteEntry(entry);
                        }}
                        disabled={!isAdmin}
                        title={isAdmin ? 'Delete' : ADMIN_ONLY_TITLE}
                        aria-label="Delete notification"
                      >
                        <span className="material-icons" aria-hidden="true">close</span>
                      </button>
                    </div>
                  )}
                </div>
                );
              })
            )}
          </div>
        </div>
      )}
    </div>
  );
}

export default NotificationCenter;

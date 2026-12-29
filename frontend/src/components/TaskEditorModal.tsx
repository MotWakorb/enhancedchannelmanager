import { useState, useEffect, useCallback, useMemo } from 'react';
import * as api from '../services/api';
import * as channelPipelineApi from '../services/channelPipelineApi';
import type { TaskStatus, TaskSchedule, TaskScheduleCreate, TaskScheduleUpdate, TaskParameterSchema, SettingsResponse } from '../services/api';
import type { EPGSource, M3UAccount, ChannelGroup } from '../types';
import type { ChannelPipelineRule } from '../types/channelPipeline';
import { logger } from '../utils/logger';
import { isDisplayableM3UAccount } from '../utils/m3uAccountVisibility';
import { ScheduleEditor } from './ScheduleEditor';
import { ModalOverlay } from './ModalOverlay';
import { BackupRetentionFields } from './BackupRetentionFields';
import { CleanupSettingsRetentionFields } from './CleanupSettingsRetentionFields';
import type { CleanupSettingsRetention } from './CleanupSettingsRetentionFields';
import { useOwnedDialog } from '../hooks/useOwnedDialog';
import { useNotifications } from '../contexts/NotificationContext';
import { useBackupDestinationPrompt } from '../contexts/BackupDestinationPromptContext';
import './ModalBase.css';
import './TaskEditorModal.css';

/** The scheduled-backup task whose schedule enable/create triggers the backup-destination choice (bead s5a3o). */
const BACKUP_TASK_ID = 'dbas_backup';

interface TaskEditorModalProps {
  task: TaskStatus;
  onClose: () => void;
  onSaved: () => void;
  /** Open with the Add Schedule sub-editor already showing (vkktd.4 Fix-it path). */
  openAddSchedule?: boolean;
  /**
   * The signed-in user is not an administrator. Every task write is
   * admin-only (beads j15fw, vrjwg), so the editor opens read-only.
   */
  readOnly?: boolean;
}

/** The notice the Settings pages show a non-admin (bead 69z37). */
const ADMIN_ONLY_NOTICE =
  'Only an administrator can change these settings. They apply to every ECM user, so they are read-only for your account.';

export function TaskEditorModal({ task, onClose, onSaved, openAddSchedule, readOnly = false }: TaskEditorModalProps) {
  const { titleId: taskTitleId, containerRef: taskContainerRef } = useOwnedDialog();
  // Task state
  const [enabled, setEnabled] = useState(task.enabled);
  const [taskConfig, setTaskConfig] = useState<Record<string, unknown>>(task.config || {});
  const [taskConfigDirty, setTaskConfigDirty] = useState(false);
  const updateTaskConfig = (config: Record<string, unknown>) => {
    setTaskConfig(config);
    setTaskConfigDirty(true);
  };

  // Backup retention inputs invalid (blocks Save; bead 1vm5r)
  const [retentionInvalid, setRetentionInvalid] = useState(false);

  // Database Cleanup windows stored in the global settings, not the task
  // config (bead zbnw7): loaded with getSettings, saved with saveSettings.
  const isCleanupTask = task.task_id === 'cleanup';
  const [settingsRetentionState, setSettingsRetentionState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [settingsRetention, setSettingsRetention] = useState<CleanupSettingsRetention | null>(null);
  const [settingsRetentionDirty, setSettingsRetentionDirty] = useState(false);
  const [settingsRetentionInvalid, setSettingsRetentionInvalid] = useState(false);
  const updateSettingsRetention = useCallback((values: CleanupSettingsRetention) => {
    setSettingsRetention(values);
    setSettingsRetentionDirty(true);
  }, []);

  // Alert configuration state
  const [sendAlerts, setSendAlerts] = useState(task.send_alerts ?? true);
  const [alertOnSuccess, setAlertOnSuccess] = useState(task.alert_on_success ?? true);
  const [alertOnWarning, setAlertOnWarning] = useState(task.alert_on_warning ?? true);
  const [alertOnError, setAlertOnError] = useState(task.alert_on_error ?? true);
  const [alertOnInfo, setAlertOnInfo] = useState(task.alert_on_info ?? false);
  // Notification channels
  const [sendToEmail, setSendToEmail] = useState(task.send_to_email ?? true);
  const [sendToDiscord, setSendToDiscord] = useState(task.send_to_discord ?? true);
  const [sendToTelegram, setSendToTelegram] = useState(task.send_to_telegram ?? true);
  const [sendToWebhook, setSendToWebhook] = useState(task.send_to_webhook ?? true);
  const [showNotifications, setShowNotifications] = useState(task.show_notifications ?? true);

  // Schedules state
  const [schedules, setSchedules] = useState<TaskSchedule[]>(task.schedules || []);
  const [editingSchedule, setEditingSchedule] = useState<TaskSchedule | null>(null);
  const [isAddingSchedule, setIsAddingSchedule] = useState(!!openAddSchedule && !readOnly);
  const { titleId: addScheduleTitleId, containerRef: addScheduleContainerRef } = useOwnedDialog(isAddingSchedule);
  const { titleId: editScheduleTitleId, containerRef: editScheduleContainerRef } = useOwnedDialog(Boolean(editingSchedule));

  // EPG/M3U/Channel Group data for task-specific config and schedule parameters
  const [epgSources, setEpgSources] = useState<EPGSource[]>([]);
  const [m3uAccounts, setM3uAccounts] = useState<M3UAccount[]>([]);
  const [channelGroups, setChannelGroups] = useState<ChannelGroup[]>([]);
  const [channelPipelineRules, setChannelPipelineRules] = useState<ChannelPipelineRule[]>([]);
  const [channelPipelineRuleState, setChannelPipelineRuleState] = useState<'loading' | 'ready' | 'empty' | 'error'>(
    task.task_id === 'auto_creation' ? 'loading' : 'ready'
  );
  const [backupSections, setBackupSections] = useState<{key: string; label: string}[]>([]);

  // Settings for default parameter values (stream_probe)
  const [settings, setSettings] = useState<SettingsResponse | null>(null);

  // Parameter schema for schedule parameters
  const [parameterSchema, setParameterSchema] = useState<TaskParameterSchema[]>([]);

  // UI state
  const [saving, setSaving] = useState(false);
  const [savingSchedule, setSavingSchedule] = useState(false);
  const closeTask = () => { if (!saving) onClose(); };
  const closeAddSchedule = () => { if (!savingSchedule) setIsAddingSchedule(false); };
  const closeEditSchedule = () => { if (!savingSchedule) setEditingSchedule(null); };
  const [runningSchedules, setRunningSchedules] = useState<Set<number>>(new Set());
  const notifications = useNotifications();
  const { promptBackupDestination } = useBackupDestinationPrompt();

  // Enabling/creating a backup schedule is one of the two "actively configuring
  // backups" triggers for the backup-destination first-run choice (bead s5a3o).
  // Only fires for the dbas_backup task, and only the first time (no-op once the
  // operator has answered). Non-blocking — the schedule change has already committed.
  const maybePromptBackupDestination = useCallback(() => {
    if (task.task_id === BACKUP_TASK_ID) {
      promptBackupDestination();
    }
  }, [task.task_id, promptBackupDestination]);

  // Load data for task-specific config and schedule parameters
  useEffect(() => {
    async function loadData() {
      try {
        // Load parameter schema for this task
        const schemaResponse = await api.getTaskParameterSchema(task.task_id);
        const params = schemaResponse.parameters || [];
        setParameterSchema(params);

        // Load data based on which sources the schema references
        const sources = new Set(params.map(p => p.source).filter(Boolean));
        const loaders: Promise<void>[] = [];

        if (sources.has('channel_groups')) {
          loaders.push(api.getChannelGroups().then(setChannelGroups));
        }
        if (sources.has('epg_sources')) {
          loaders.push(api.getEPGSources().then(setEpgSources));
        }
        if (sources.has('m3u_accounts')) {
          loaders.push(api.getM3UAccounts().then(setM3uAccounts));
        }
        if (sources.has('auto_creation_rules')) {
          setChannelPipelineRuleState('loading');
          loaders.push(channelPipelineApi.getChannelPipelineRules().then((rules) => {
            setChannelPipelineRules(rules);
            setChannelPipelineRuleState(
              rules.some(rule => rule.enabled && rule.runnable !== false) ? 'ready' : 'empty'
            );
          }).catch((error) => {
            logger.error('Failed to load Channel Pipeline rules', error);
            setChannelPipelineRuleState('error');
          }));
        }
        if (sources.has('backup_sections')) {
          loaders.push(api.getExportSections().then(setBackupSections));
        }

        // Load settings for default parameter values (stream_probe)
        if (task.task_id === 'stream_probe') {
          loaders.push(api.getSettings().then(setSettings));
        }

        await Promise.all(loaders);
      } catch (err) {
        logger.error('Failed to load data for task config', err);
      }
    }
    loadData();
  }, [task.task_id]);

  // Build parameter options for ScheduleEditor based on loaded data
  const parameterOptions = useMemo(() => {
    const options: Record<string, { value: string | number; label: string; badge?: string }[]> = {};

    // Channel groups (for stream_probe) - only groups with channels
    const groupsWithChannels = channelGroups.filter(g => g.channel_count > 0);
    if (groupsWithChannels.length > 0) {
      options['channel_groups'] = groupsWithChannels.map(g => ({
        value: g.id,
        label: `${g.name} (${g.channel_count})`,
        badge: g.is_auto_sync ? 'auto' : undefined,
      }));
    }

    // M3U accounts (for m3u_refresh) - exclude "custom" account
    const filteredM3uAccounts = m3uAccounts.filter(isDisplayableM3UAccount);
    if (filteredM3uAccounts.length > 0) {
      options['m3u_accounts'] = filteredM3uAccounts.map(a => ({
        value: a.id,
        label: a.name,
      }));
    }

    // EPG sources (for epg_refresh)
    if (epgSources.length > 0) {
      options['epg_sources'] = epgSources.map(s => ({
        value: s.id,
        label: s.name,
      }));
    }

    // Channel pipeline rules (for auto_creation)
    const enabledPipelineRules = channelPipelineRules.filter(
      r => r.enabled && r.runnable !== false
    );
    if (enabledPipelineRules.length > 0) {
      options['auto_creation_rules'] = enabledPipelineRules.map(r => ({
        value: r.id,
        label: r.name,
      }));
    }

    // Backup sections (for yaml_backup)
    if (backupSections.length > 0) {
      options['backup_sections'] = backupSections.map(s => ({
        value: s.key,
        label: s.label,
      }));
    }

    return options;
  }, [channelGroups, m3uAccounts, epgSources, channelPipelineRules, backupSections]);

  // Compute default parameters for new schedules
  const defaultParameters = useMemo(() => {
    const defaults: Record<string, unknown> = {};

    // For stream_probe: default to all groups with channels selected
    // and use settings for timeout, max_concurrent
    if (task.task_id === 'stream_probe') {
      const allGroupsWithChannels = channelGroups
        .filter(g => g.channel_count > 0)
        .map(g => g.id);
      if (allGroupsWithChannels.length > 0) {
        defaults['channel_groups'] = allGroupsWithChannels;
      }

      // Use settings values as defaults for numeric parameters
      if (settings) {
        defaults['timeout'] = settings.stream_probe_timeout;
        defaults['max_concurrent'] = settings.max_concurrent_probes;
      }
    }

    return defaults;
  }, [task.task_id, channelGroups, settings]);

  useEffect(() => {
    if (!isCleanupTask) return;
    let cancelled = false;
    api.getSettings().then((loaded) => {
      if (cancelled) return;
      const values: CleanupSettingsRetention = {
        m3u_snapshot_days: loaded.m3u_snapshot_days,
        m3u_change_log_days: loaded.m3u_change_log_days,
        unique_client_connection_days: loaded.unique_client_connection_days,
      };
      // A backend older than this bundle does not return them: show the
      // load message rather than inputs that would post undefined.
      if (!Object.values(values).every((v) => Number.isInteger(v))) {
        setSettingsRetentionState('error');
        return;
      }
      setSettingsRetention(values);
      setSettingsRetentionState('ready');
    }).catch((err) => {
      if (cancelled) return;
      logger.error('Failed to load cleanup retention settings', err);
      setSettingsRetentionState('error');
    });
    return () => { cancelled = true; };
  }, [isCleanupTask]);

  // Refresh schedules from server
  const refreshSchedules = useCallback(async () => {
    try {
      const result = await api.getTaskSchedules(task.task_id);
      setSchedules(result.schedules);
    } catch (err) {
      logger.error('Failed to refresh schedules', err);
    }
  }, [task.task_id]);

  // Load schedules when modal opens (component mounts)
  useEffect(() => {
    refreshSchedules();
  }, [refreshSchedules]);

  // vkktd.4: a task fires only when BOTH the parent task AND >=1 child
  // schedule are enabled. MANUAL-only tasks (legacy schedule_type 'manual',
  // no schedule rows) never auto-fire by design and must not be flagged.
  const manualOnly = task.schedule?.schedule_type === 'manual' && schedules.length === 0;
  const wontRun = enabled && !manualOnly && !schedules.some(s => s.enabled);
  // The backend auto-reconcile (enable the newest existing schedule on task
  // enable) skips MANUAL-typed tasks, so only promise it when it will happen.
  const reconcileOnSave = wontRun && schedules.length > 0 && task.schedule?.schedule_type !== 'manual';

  // Save task-level settings (enabled, config, alerts)
  const handleSaveTask = async () => {
    setSaving(true);

    // vkktd.4: saving with the task enabled and no enabled child schedule
    // triggers the backend auto-reconcile (it enables the newest existing
    // schedule so the task actually fires). Detect it so we can surface a
    // toast — a silent reconcile is a different trust problem.
    const mayReconcile = reconcileOnSave;

    try {
      const config: api.TaskConfigUpdate = {
        enabled,
        // Alert configuration
        send_alerts: sendAlerts,
        alert_on_success: alertOnSuccess,
        alert_on_warning: alertOnWarning,
        alert_on_error: alertOnError,
        alert_on_info: alertOnInfo,
        // Notification channels
        send_to_email: sendToEmail,
        send_to_discord: sendToDiscord,
        send_to_telegram: sendToTelegram,
        send_to_webhook: sendToWebhook,
        show_notifications: showNotifications,
      };

      // Include task-specific configuration
      if (taskConfigDirty) {
        config.config = taskConfig;
      }

      // Cleanup windows held in the global settings (bead zbnw7). Saved on a
      // fresh copy of the stored settings so this cannot undo a change made
      // elsewhere while the editor was open, and before the task so a refused
      // settings save leaves the editor open with nothing half-saved.
      if (isCleanupTask && settingsRetentionDirty && settingsRetention) {
        const latest = await api.getSettings();
        await api.saveSettings({ ...latest, ...settingsRetention });
      }

      await api.updateTask(task.task_id, config);
      onSaved();
      onClose();
      notifications.success('Settings saved successfully');

      // Confirm the auto-reconcile actually happened (rather than assuming)
      // before announcing it: re-read the schedules post-save.
      if (mayReconcile) {
        try {
          const after = await api.getTaskSchedules(task.task_id);
          const nowEnabled = after.schedules.find(s => s.enabled);
          if (nowEnabled) {
            notifications.info(
              `Also enabled the "${nowEnabled.name || nowEnabled.description}" schedule, so this task will actually run`,
              task.task_name
            );
          }
        } catch (reconcileErr) {
          // Non-fatal — the save already succeeded; we just can't confirm the toast.
          logger.warn('Failed to confirm schedule auto-reconcile', reconcileErr);
        }
      }
    } catch (err) {
      logger.error('Failed to save task configuration', err);
      notifications.error('Failed to save configuration', 'Save Failed');
    } finally {
      setSaving(false);
    }
  };

  // Create new schedule
  const handleAddSchedule = async (data: TaskScheduleCreate | TaskScheduleUpdate) => {
    setSavingSchedule(true);
    try {
      await api.createTaskSchedule(task.task_id, data as TaskScheduleCreate);
      await refreshSchedules();
      setIsAddingSchedule(false);
      onSaved();
      // Creating a backup schedule = actively configuring backups (bead s5a3o).
      maybePromptBackupDestination();
    } catch (err) {
      logger.error('Failed to create schedule', err);
      throw err;
    } finally {
      setSavingSchedule(false);
    }
  };

  // Update existing schedule
  const handleUpdateSchedule = async (data: TaskScheduleUpdate) => {
    if (!editingSchedule) return;
    setSavingSchedule(true);
    try {
      await api.updateTaskSchedule(task.task_id, editingSchedule.id, data);
      await refreshSchedules();
      setEditingSchedule(null);
      onSaved();
      // Editing a backup schedule into the enabled state = actively configuring
      // backups (bead s5a3o). Only when the save results in an enabled schedule.
      if (data.enabled) maybePromptBackupDestination();
    } catch (err) {
      logger.error('Failed to update schedule', err);
      throw err;
    } finally {
      setSavingSchedule(false);
    }
  };

  // Toggle schedule enabled/disabled
  const handleToggleSchedule = async (schedule: TaskSchedule) => {
    try {
      const nowEnabled = !schedule.enabled;
      await api.updateTaskSchedule(task.task_id, schedule.id, {
        enabled: nowEnabled,
      });
      await refreshSchedules();
      onSaved();
      // Toggling a backup schedule ON = actively configuring backups (bead s5a3o).
      if (nowEnabled) maybePromptBackupDestination();
    } catch (err) {
      logger.error('Failed to toggle schedule', err);
    }
  };

  // Delete schedule
  const handleDeleteSchedule = async (schedule: TaskSchedule) => {
    if (!confirm(`Delete schedule "${schedule.name || schedule.description}"?`)) return;
    try {
      await api.deleteTaskSchedule(task.task_id, schedule.id);
      await refreshSchedules();
      onSaved();
    } catch (err) {
      logger.error('Failed to delete schedule', err);
    }
  };

  // Run schedule now (for stream_probe)
  const handleRunSchedule = async (schedule: TaskSchedule) => {
    const scheduleName = schedule.name || schedule.description;
    setRunningSchedules((prev) => new Set(prev).add(schedule.id));
    notifications.info(`Starting ${task.task_name} with "${scheduleName}" settings...`, 'Task Started');

    try {
      const result = await api.runTask(task.task_id, schedule.id);
      logger.info(`Task ${task.task_id} with schedule ${schedule.id} completed`, result);

      if (result.error === 'CANCELLED') {
        // Task was cancelled - always show cancellation notification
        if (showNotifications) {
          notifications.info(
            `${task.task_name} was cancelled. ${result.success_count} items completed before cancellation`,
            'Task Cancelled'
          );
        }
      } else if (showNotifications) {
        // Only show toast if show_notifications is enabled
        if (!result.success) {
          notifications.error(
            result.message || `${task.task_name} failed`,
            'Task Failed'
          );
        } else if (result.failed_count > 0) {
          // Completed WITH WARNINGS (e.g. a coalesced/deferred profile reconcile
          // returns success=true, failed_count>0): never render deferred/partial
          // work as a plain green success — surface the message amber, matching
          // the Task History panel.
          notifications.warning(
            result.message || `${task.task_name} completed with warnings: ${result.success_count} succeeded, ${result.failed_count} failed`,
            'Completed with warnings'
          );
        } else {
          notifications.success(
            `${task.task_name} completed: ${result.success_count} succeeded, ${result.failed_count} failed`,
            'Task Completed'
          );
        }
      }

      await refreshSchedules();
      onSaved();
    } catch (err) {
      logger.error(`Failed to run schedule ${schedule.id}`, err);
      notifications.error(
        `Failed to run ${task.task_name}: ${err instanceof Error ? err.message : 'Unknown error'}`,
        'Task Error'
      );
    } finally {
      setRunningSchedules((prev) => {
        const next = new Set(prev);
        next.delete(schedule.id);
        return next;
      });
    }
  };

  // Format next run time
  const formatNextRun = (nextRunAt: string | null) => {
    if (!nextRunAt) return 'Not scheduled';
    const date = new Date(nextRunAt);
    const now = new Date();
    const diffMs = date.getTime() - now.getTime();
    const diffMins = Math.round(diffMs / 60000);
    const diffHours = Math.round(diffMs / 3600000);
    const diffDays = Math.round(diffMs / 86400000);

    if (diffMs < 0) return 'Overdue';
    if (diffMins < 60) return `in ${diffMins}m`;
    if (diffHours < 24) return `in ${diffHours}h`;
    return `in ${diffDays}d`;
  };

  return (
    <ModalOverlay onClose={closeTask} role="dialog" aria-modal="true" aria-labelledby={taskTitleId}>
      <div className="modal-container modal-md task-editor-modal" ref={taskContainerRef}>
        {/* Header */}
        <div className="modal-header">
          <div>
            <h2 id={taskTitleId}>Configure Task</h2>
            <div className="modal-subtitle">{task.task_name}</div>
          </div>
          <button className="modal-close-btn" onClick={closeTask} disabled={saving} aria-label="Close" title="Close">
            <span className="material-icons" aria-hidden="true">close</span>
          </button>
        </div>

        {/* Content */}
        <div className="modal-body">
          {/* Task Description */}
          <div className="task-description">
            {task.task_description}
          </div>

          {/* Every task write is admin-only (beads j15fw, vrjwg), so a
              non-admin sees the whole editor read-only. */}
          {readOnly && (
            <p className="settings-load-status" role="note" data-testid="task-editor-admin-only-notice">
              {ADMIN_ONLY_NOTICE}
            </p>
          )}
          <fieldset className="settings-load-fields" disabled={readOnly}>

          {/* Enable/Disable Task */}
          <div className="enable-section">
            <label className="enable-label">
              <input
                type="checkbox"
                checked={enabled}
                onChange={(e) => setEnabled(e.target.checked)}
              />
              <span>Enable task</span>
            </label>
            <div className="enable-hint">
              The task and at least one schedule below must both be enabled for this to run automatically.
            </div>
          </div>

          {/* Schedules Section */}
          <div className="schedules-section">
            <div className="schedules-header">
              <label>Schedules</label>
              <button className="add-schedule-btn" onClick={() => setIsAddingSchedule(true)}>
                <span className="material-icons">add</span>
                Add Schedule
              </button>
            </div>

            {/* vkktd.4: live "enabled but won't run" warning — the task is
                enabled but no child schedule is, so it will never fire. */}
            {wontRun && (
              <div className="schedule-wont-run-warning" role="alert" data-testid="schedule-wont-run-warning">
                <span className="material-icons" aria-hidden="true">warning</span>
                <span>
                  {schedules.length === 0
                    ? 'This task is enabled but has no schedules, so it will not run automatically. Add a schedule below.'
                    : reconcileOnSave
                      ? 'This task is enabled but none of its schedules are, so it will not run automatically. Enable a schedule below, or save and the most recent schedule will be enabled for you.'
                      : 'This task is enabled but none of its schedules are, so it will not run automatically. Enable a schedule below.'}
                </span>
              </div>
            )}

            {schedules.length === 0 ? (
              <div className="empty-schedules">
                <span className="material-icons">event_busy</span>
                No schedules configured.
                <br />
                <span className="hint">
                  Click "Add Schedule" to create one, or run the task manually.
                </span>
              </div>
            ) : (
              <div className="schedule-list">
                {schedules.map((schedule) => (
                  <div
                    key={schedule.id}
                    className={`schedule-item ${!schedule.enabled ? 'disabled' : ''}`}
                  >
                    {/* Enable toggle. The toggle and the schedule's own text
                        are one <label>: before, the checkbox had no
                        accessible name at all and the 16px box was the entire
                        pointer target (bead
                        enhancedchannelmanager-m26f8). The actions and the
                        stale-groups warning stay outside it — they carry
                        buttons and an icon ligature. */}
                    <label className="schedule-toggle">
                      <input
                        type="checkbox"
                        checked={schedule.enabled}
                        onChange={() => handleToggleSchedule(schedule)}
                      />

                      {/* Schedule info */}
                      <div className="schedule-info">
                        <div className="schedule-name">
                          {schedule.name || schedule.description}
                        </div>
                        {schedule.name && (
                          <div className="schedule-description">
                            {schedule.description}
                          </div>
                        )}
                        {schedule.enabled && schedule.next_run_at && (
                          <div className="schedule-next-run">
                            Next: {formatNextRun(schedule.next_run_at)}
                          </div>
                        )}
                      </div>
                    </label>

                    {/* Stale groups warning */}
                    {Array.isArray(schedule.parameters?._stale_groups) &&
                      (schedule.parameters._stale_groups as string[]).length > 0 && (
                      <div className="schedule-stale-warning">
                        <span className="material-icons">warning</span>
                        <span>
                          {(schedule.parameters._stale_groups as string[]).length} channel group(s) no longer exist
                        </span>
                      </div>
                    )}
                    {schedule.selection_error && (
                      <div className="schedule-stale-warning" role="alert">
                        <span className="material-icons" aria-hidden="true">warning</span>
                        <span>{schedule.selection_error}</span>
                      </div>
                    )}

                    {/* Actions */}
                    <div className="schedule-actions">
                      {/* Run Now button - only for stream_probe */}
                      {(task.task_id === 'stream_probe' || task.task_id === 'auto_creation') && (
                        <button
                          className={`schedule-action-btn run ${runningSchedules.has(schedule.id) ? 'running' : ''}`}
                          onClick={() => handleRunSchedule(schedule)}
                          disabled={runningSchedules.has(schedule.id) || runningSchedules.size > 0}
                          title={runningSchedules.has(schedule.id) ? 'Running...' : 'Run now with this schedule\'s settings'}
                          aria-label={runningSchedules.has(schedule.id) ? 'Running...' : 'Run now with this schedule\'s settings'}
                        >
                          <span className="material-icons" style={runningSchedules.has(schedule.id) ? { animation: 'spin 1s linear infinite reverse' } : undefined} aria-hidden="true">
                            {runningSchedules.has(schedule.id) ? 'sync' : 'play_arrow'}
                          </span>
                        </button>
                      )}
                      <button
                        className="schedule-action-btn"
                        onClick={() => setEditingSchedule(schedule)}
                        title="Edit schedule"
                        aria-label="Edit schedule"
                      >
                        <span className="material-icons" aria-hidden="true">edit</span>
                      </button>
                      <button
                        className="schedule-action-btn delete"
                        onClick={() => handleDeleteSchedule(schedule)}
                        title="Delete schedule"
                        aria-label="Delete schedule"
                      >
                        <span className="material-icons" aria-hidden="true">delete</span>
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* Notification Center Settings Section */}
          <div className="alert-config-section">
            <div className="alert-config-header">
              <label className="section-label">Notification Center</label>
            </div>
            <div className="alert-config-content">
              <label className="alert-toggle master-toggle">
                <input
                  type="checkbox"
                  checked={showNotifications}
                  onChange={(e) => setShowNotifications(e.target.checked)}
                />
                <span>Show notifications in bell icon</span>
              </label>
              <div className="alert-hint" style={{ marginLeft: '1.5rem', marginTop: '0.25rem' }}>
                When enabled, task results appear in the notification center (bell icon).
              </div>
            </div>
          </div>

          {/* Alert Configuration Section */}
          <div className="alert-config-section">
            <div className="alert-config-header">
              <label className="section-label">External Alerts</label>
            </div>
            <div className="alert-config-content">
              <label className="alert-toggle master-toggle">
                <input
                  type="checkbox"
                  checked={sendAlerts}
                  onChange={(e) => setSendAlerts(e.target.checked)}
                />
                <span>Send external alerts</span>
              </label>
              {sendAlerts && (
                <>
                  <div className="alert-subsection">
                    <div className="alert-subsection-label">Alert Types</div>
                    <div className="alert-type-toggles">
                      <label className="alert-toggle">
                        <input
                          type="checkbox"
                          checked={alertOnError}
                          onChange={(e) => setAlertOnError(e.target.checked)}
                        />
                        <span>Error</span>
                      </label>
                      <label className="alert-toggle">
                        <input
                          type="checkbox"
                          checked={alertOnWarning}
                          onChange={(e) => setAlertOnWarning(e.target.checked)}
                        />
                        <span>Warning</span>
                      </label>
                      <label className="alert-toggle">
                        <input
                          type="checkbox"
                          checked={alertOnSuccess}
                          onChange={(e) => setAlertOnSuccess(e.target.checked)}
                        />
                        <span>Success</span>
                      </label>
                      <label className="alert-toggle">
                        <input
                          type="checkbox"
                          checked={alertOnInfo}
                          onChange={(e) => setAlertOnInfo(e.target.checked)}
                        />
                        <span>Info</span>
                      </label>
                    </div>
                  </div>
                  <div className="alert-subsection">
                    {/* GH #1026: each toggle covers every Alert Methods
                        destination of that type (Webhook: every generic
                        webhook, 0m06f.7.1); ntfy has no per-task toggle. */}
                    <div className="alert-subsection-label">Notification Channels (all destinations of each type)</div>
                    <div className="alert-type-toggles">
                      <label className="alert-toggle">
                        <input
                          type="checkbox"
                          checked={sendToEmail}
                          onChange={(e) => setSendToEmail(e.target.checked)}
                        />
                        <span>Email</span>
                      </label>
                      <label className="alert-toggle">
                        <input
                          type="checkbox"
                          checked={sendToDiscord}
                          onChange={(e) => setSendToDiscord(e.target.checked)}
                        />
                        <span>Discord</span>
                      </label>
                      <label className="alert-toggle">
                        <input
                          type="checkbox"
                          checked={sendToTelegram}
                          onChange={(e) => setSendToTelegram(e.target.checked)}
                        />
                        <span>Telegram</span>
                      </label>
                      <label className="alert-toggle">
                        <input
                          type="checkbox"
                          checked={sendToWebhook}
                          onChange={(e) => setSendToWebhook(e.target.checked)}
                        />
                        <span>Webhook</span>
                      </label>
                    </div>
                  </div>
                </>
              )}
            </div>
          </div>

          {/* Task-Specific Configuration: Cleanup */}
          {task.task_id === 'cleanup' && (
            <div className="config-section">
              <label className="section-label">Retention Settings</label>
              <div className="retention-grid">
                <div className="retention-item">
                  <label>Probe history retention (days)</label>
                  <input
                    type="number"
                    min={1}
                    max={365}
                    value={(taskConfig.probe_history_days as number) || 30}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, probe_history_days: parseInt(e.target.value) || 30 })}
                  />
                </div>
                <div className="retention-item">
                  <label>Task history retention (days)</label>
                  <input
                    type="number"
                    min={1}
                    max={365}
                    value={(taskConfig.task_history_days as number) || 30}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, task_history_days: parseInt(e.target.value) || 30 })}
                  />
                </div>
                <div className="retention-item">
                  <label>Journal retention (days)</label>
                  <input
                    type="number"
                    min={1}
                    max={365}
                    value={(taskConfig.journal_days as number) || 30}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, journal_days: parseInt(e.target.value) || 30 })}
                  />
                </div>
                {/* bd-ia28g: three new retention fields for the
                    auto_creation_executions BLOB columns (77% of operator DB
                    per DBA spike), the legacy health_checks table (14% / 53k
                    rows), and the notifications table. */}
                <div className="retention-item">
                  <label>Channel Pipeline execution BLOB retention (days)</label>
                  <input
                    type="number"
                    min={1}
                    max={365}
                    value={(taskConfig.auto_creation_blob_days as number) || 30}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, auto_creation_blob_days: parseInt(e.target.value) || 30 })}
                  />
                  <small className="form-hint">
                    NULLs out execution_log / dry_run_results / created_entities /
                    modified_entities columns on older rows. Summary row (status,
                    counts, timing) is preserved for audit history.
                  </small>
                </div>
                <div className="retention-item">
                  <label>Health checks retention (days)</label>
                  <input
                    type="number"
                    min={1}
                    max={365}
                    value={(taskConfig.health_checks_days as number) || 7}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, health_checks_days: parseInt(e.target.value) || 7 })}
                  />
                  <small className="form-hint">
                    High-frequency polling data; loses diagnostic value
                    quickly. Default 7 days per DBA recommendation. No-op on
                    installs without the legacy health_checks table.
                  </small>
                </div>
                <div className="retention-item">
                  <label>Notifications retention (days)</label>
                  <input
                    type="number"
                    min={1}
                    max={365}
                    value={(taskConfig.notifications_days as number) || 30}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, notifications_days: parseInt(e.target.value) || 30 })}
                  />
                  <small className="form-hint">
                    Uses each row's expires_at if set; otherwise deletes when
                    older than this many days by created_at.
                  </small>
                </div>
                <div className="retention-item">
                  <label htmlFor="event-sync-review-retention-days">
                    Event Sync pending review retention (days)
                  </label>
                  <input
                    id="event-sync-review-retention-days"
                    type="number"
                    min={0}
                    max={3650}
                    step={1}
                    value={(taskConfig.event_sync_review_retention_days as number) ?? 0}
                    onChange={(e) => updateTaskConfig({
                      ...taskConfig,
                      event_sync_review_retention_days: Number.parseInt(e.target.value, 10),
                    })}
                  />
                  <small className="form-hint">
                    0 disables automatic deletion. Otherwise, each cleanup pass
                    deletes at most 200 pending items last seen strictly before
                    the 1-3650 day cutoff. Accepted and rejected decisions stay.
                  </small>
                </div>
                {settingsRetentionState === 'ready' && settingsRetention && (
                  <CleanupSettingsRetentionFields
                    initial={settingsRetention}
                    onChange={updateSettingsRetention}
                    onInvalidChange={setSettingsRetentionInvalid}
                  />
                )}
                {settingsRetentionState === 'error' && (
                  <small className="form-hint form-hint-error" role="status">
                    Could not load the M3U and client connection retention settings.
                    Close and reopen this editor to change them.
                  </small>
                )}
                <label className="config-checkbox">
                  <input
                    type="checkbox"
                    checked={taskConfig.vacuum_db !== false}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, vacuum_db: e.target.checked })}
                  />
                  <span>Compact database after cleanup</span>
                </label>
              </div>
            </div>
          )}

          {/* Task-Specific Configuration: DBAS backup retention (bead 1vm5r). */}
          {task.task_id === BACKUP_TASK_ID && (
            <BackupRetentionFields
              config={taskConfig}
              onChange={updateTaskConfig}
              onInvalidChange={setRetentionInvalid}
            />
          )}

          {/* Task-Specific Configuration: Journal Noise Purge
              (beads enhancedchannelmanager-uliyr and -gjb01). Surfaces the
              PO-decided auto-purge policy: the four automated-noise journal
              buckets and the 3-day default retention window. */}
          {task.task_id === 'journal_noise_purge' && (
            <div className="config-section">
              <label className="section-label">Automated-Noise Retention</label>
              <div className="retention-grid">
                <div className="retention-item">
                  <label htmlFor="journal-noise-retention-days">Noise retention (days)</label>
                  <input
                    id="journal-noise-retention-days"
                    type="number"
                    min={1}
                    max={365}
                    value={(taskConfig.retention_days as number) || 3}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, retention_days: parseInt(e.target.value) || 3 })}
                  />
                  <small className="form-hint">
                    Automated-noise journal entries older than this many days
                    are deleted on each run. Default 3 days. Only the
                    categories below are purged — all other journal categories
                    are untouched (use the Journal tab&apos;s Purge control for
                    those).
                  </small>
                </div>
                <label className="config-checkbox">
                  <input
                    type="checkbox"
                    checked={taskConfig.purge_watch_events !== false}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, purge_watch_events: e.target.checked })}
                  />
                  <span>Watch start/stop events</span>
                </label>
                <small className="form-hint">
                  Automatic viewing telemetry logged by the bandwidth tracker
                  each time a channel starts or stops being watched.
                </small>
                <label className="config-checkbox">
                  <input
                    type="checkbox"
                    checked={taskConfig.purge_pipeline_rule_pairs !== false}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, purge_pipeline_rule_pairs: e.target.checked })}
                  />
                  <span>Channel Pipeline rule create/delete entries</span>
                </label>
                <small className="form-hint">
                  Rule create/delete churn from automated test clients (plus
                  unmarked entries from before the automation marker existed).
                  Operator-initiated rule create/delete entries are kept, as
                  are rule updates, imports, rollbacks, and snapshot entries.
                </small>
                <label className="config-checkbox">
                  <input
                    type="checkbox"
                    checked={taskConfig.purge_run_on_refresh_skipped !== false}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, purge_run_on_refresh_skipped: e.target.checked })}
                  />
                  <span>Run-on-refresh suppression notices</span>
                </label>
                <small className="form-hint">
                  &quot;Auto-creation after M3U refresh skipped&quot; entries
                  written on every refresh while the circuit breaker or
                  break-glass switch is active.
                </small>
                <label className="config-checkbox">
                  <input
                    type="checkbox"
                    checked={taskConfig.purge_task_start_complete !== false}
                    onChange={(e) => updateTaskConfig({ ...taskConfig, purge_task_start_complete: e.target.checked })}
                  />
                  <span>Scheduled-task start/complete entries</span>
                </label>
                <small className="form-hint">
                  Routine lifecycle rows from scheduled task runs.
                  Manually-triggered runs and task cancel/fail/error entries
                  are kept, and full execution history remains in Task
                  History under its own retention.
                </small>
              </div>
            </div>
          )}

          </fieldset>
        </div>

        {/* Footer */}
        <div className="modal-footer">
          <button className="modal-btn modal-btn-secondary" onClick={onClose} disabled={saving}>
            Cancel
          </button>
          <button
            className="modal-btn modal-btn-primary"
            onClick={handleSaveTask}
            disabled={readOnly || saving || retentionInvalid || settingsRetentionInvalid}
          >
            {saving ? 'Saving...' : 'Save Changes'}
          </button>
        </div>
      </div>

      {/* Schedule Editor Modal (Add) */}
      {isAddingSchedule && (
        <ModalOverlay onClose={closeAddSchedule} className="modal-overlay schedule-editor-modal" style={{ zIndex: 1001 }} role="dialog" aria-modal="true" aria-labelledby={addScheduleTitleId}>
          <div className="modal-container modal-sm" ref={addScheduleContainerRef}>
            <div className="modal-header">
              <h2 id={addScheduleTitleId}>Add Schedule</h2>
              <button className="modal-close-btn" onClick={closeAddSchedule} disabled={savingSchedule} aria-label="Close" title="Close">
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>
            <ScheduleEditor
              onSave={handleAddSchedule}
              onCancel={closeAddSchedule}
              saving={savingSchedule}
              taskId={task.task_id}
              parameterSchema={task.task_id === 'cleanup' ? [] : parameterSchema}
              parameterOptions={parameterOptions}
              defaultParameters={defaultParameters}
              parameterSourceStatus={{ auto_creation_rules: channelPipelineRuleState }}
            />
          </div>
        </ModalOverlay>
      )}

      {/* Schedule Editor Modal (Edit) */}
      {editingSchedule && (
        <ModalOverlay onClose={closeEditSchedule} className="modal-overlay schedule-editor-modal" style={{ zIndex: 1001 }} role="dialog" aria-modal="true" aria-labelledby={editScheduleTitleId}>
          <div className="modal-container modal-sm" ref={editScheduleContainerRef}>
            <div className="modal-header">
              <h2 id={editScheduleTitleId}>Edit Schedule</h2>
              <button className="modal-close-btn" onClick={closeEditSchedule} disabled={savingSchedule} aria-label="Close" title="Close">
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>
            <ScheduleEditor
              schedule={editingSchedule}
              onSave={handleUpdateSchedule}
              onCancel={closeEditSchedule}
              saving={savingSchedule}
              taskId={task.task_id}
              parameterSchema={task.task_id === 'cleanup' ? [] : parameterSchema}
              parameterOptions={parameterOptions}
              defaultParameters={defaultParameters}
              parameterSourceStatus={{ auto_creation_rules: channelPipelineRuleState }}
            />
          </div>
        </ModalOverlay>
      )}
    </ModalOverlay>
  );
}

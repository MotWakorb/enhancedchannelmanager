import { logger } from '../../utils/logger';
import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import type { M3UAccount, ServerGroup, EPGSource, ChannelGroup, ChannelProfile, StreamProfile } from '../../types';
import * as api from '../../services/api';
import { naturalCompare } from '../../utils/naturalSort';
import { M3UAccountModal } from '../M3UAccountModal';
import { M3UGroupsModal } from '../M3UGroupsModal';
import { ServerGroupsModal } from '../ServerGroupsModal';
import { StreamProfilesListModal } from '../StreamProfilesListModal';
import { M3UFiltersModal } from '../M3UFiltersModal';
import { M3ULinkedAccountsModal } from '../M3ULinkedAccountsModal';
import { M3UProfileModal } from '../M3UProfileModal';
import { M3UAccountDeleteDialog } from '../M3UAccountDeleteDialog';
import { CustomSelect } from '../CustomSelect';
import { CatchupBadge } from '../CatchupBadge';
import { PageHeader } from '../PageHeader';
import { RouteHeaderSlot } from '../RouteHeaderSlots';
import { SourceLoadStatus } from '../SourceLoadStatus';
import { classifySourceLoadError, type SourceLoadState } from '../sourceLoadState';
import { OverflowMenu } from '../OverflowMenu';
import type { OverflowMenuItem } from '../OverflowMenu';
import { DenseToolbar } from '../DenseToolbar';
import { useNotifications } from '../../contexts/NotificationContext';
import { configWriteErrorMessage } from '../../utils/adminAccessError';
import { formatDateTime } from '../../utils/formatting';
import { isHDHomerunAccount } from '../../utils/hdhomerun';
import { isActiveDisplayableM3UAccount, isDisplayableM3UAccount } from '../../utils/m3uAccountVisibility';
import {
  createRefreshAllTracker,
  refreshAllToast,
  type RefreshAllTracker,
} from '../../utils/refreshAllTracker';
import './M3UManagerTab.css';

const M3U_REFRESH_NOUN = { one: 'M3U account', many: 'M3U accounts' };
/** How long one Refresh All request waits before reporting what is still running. */
const M3U_REFRESH_TIMEOUT_MS = 5 * 60 * 1000;

interface M3UManagerTabProps {
  epgSources?: EPGSource[];
  channelGroups?: ChannelGroup[];
  channelProfiles?: ChannelProfile[];
  streamProfiles?: StreamProfile[];
  onChannelGroupsChange?: () => void;
  onAccountsChange?: () => void;  // Called when M3U accounts are added/deleted/modified
  onStreamProfilesChange?: () => void;  // Called when a stream profile is created (bead hq3de.j)
  hideM3uUrls?: boolean;
  // bd-dgs64 (GH #591): when true, the Manage Groups modal no longer locks a
  // group's auto-sync controls just because another M3U account already
  // auto-syncs that (global) channel_group ID. Admin-only setting, default false.
  allowMultiProviderAutoSync?: boolean;
}

interface M3UAccountRowProps {
  account: M3UAccount;
  onEdit: (account: M3UAccount) => void;
  onDelete: (account: M3UAccount) => void;
  onRefresh: (account: M3UAccount) => void;
  onToggleActive: (account: M3UAccount) => void;
  onManageGroups: (account: M3UAccount) => void;
  onManageFilters: (account: M3UAccount) => void;
  onManageProfiles: (account: M3UAccount) => void;
  onRefreshVod: (account: M3UAccount) => void;
  linkedAccountNames?: string[];  // Names of accounts linked to this one
  hideM3uUrls?: boolean;
  priority?: number;  // Sort priority for this account (higher = better)
  onPriorityChange?: (accountId: number, priority: number) => void;
  isBeingRefreshed?: boolean;  // Whether we're tracking this account as still refreshing
  isRefreshingVod?: boolean;
  // Provider catch-up badge (bead 4dpiz): true when ANY stream on this provider
  // supports catch-up; catchupDays is the provider's sampled catch-up depth.
  hasCatchup?: boolean;
  catchupDays?: number;
}

function M3UAccountRow({
  account,
  onEdit,
  onDelete,
  onRefresh,
  onToggleActive,
  onManageGroups,
  onManageFilters,
  onManageProfiles,
  onRefreshVod,
  linkedAccountNames,
  hideM3uUrls = false,
  priority = 0,
  onPriorityChange,
  isBeingRefreshed = false,
  isRefreshingVod = false,
  hasCatchup = false,
  catchupDays,
}: M3UAccountRowProps) {
  // Consider refreshing if status says so OR if we're tracking it as refreshing
  const isRefreshing = isBeingRefreshed || account.status === 'fetching' || account.status === 'parsing';

  const getStatusIcon = (status: M3UAccount['status']) => {
    // Show actual status from Dispatcharr - icons reflect real progress
    switch (status) {
      case 'success': return 'check_circle';
      case 'error': return 'error';
      case 'fetching': return 'cloud_download';
      case 'parsing': return 'hourglass_empty';
      case 'disabled': return 'block';
      case 'pending_setup': return 'pending';
      default: return 'schedule';
    }
  };

  const getStatusClass = (status: M3UAccount['status']) => {
    // Show actual status class from Dispatcharr
    switch (status) {
      case 'success': return 'status-success';
      case 'error': return 'status-error';
      case 'fetching':
      case 'parsing': return 'status-pending';
      case 'disabled': return 'status-disabled';
      case 'pending_setup': return 'status-pending';
      default: return 'status-idle';
    }
  };

  const getStatusLabel = (status: M3UAccount['status']) => {
    // Show actual status label from Dispatcharr - users see real progress
    switch (status) {
      case 'success': return 'Ready';
      case 'error': return 'Error';
      case 'fetching': return 'Downloading...';
      case 'parsing': return 'Processing...';
      case 'disabled': return 'Disabled';
      case 'pending_setup': return 'Pending Setup';
      default: return 'Idle';
    }
  };

  // Connection type shown on the meta line. HDHomeRun has no stored account
  // type — a tuner is a plain `STD` account pointed at the device's lineup
  // endpoint — so it is inferred from the URL by the shared helper in
  // utils/hdhomerun (bead enhancedchannelmanager-sccol). The returned key
  // doubles as the chip's modifier class.
  const accountTypeChip = isHDHomerunAccount(account)
    ? { key: 'hdhr', label: 'HDHomeRun' }
    : account.account_type === 'XC'
      ? { key: 'xc', label: 'XtreamCodes' }
      : { key: 'std', label: 'Standard M3U' };

  // Count enabled groups and auto-sync groups
  const enabledGroupCount = account.channel_groups.filter(g => g.enabled).length;
  const totalGroupCount = account.channel_groups.length;
  const autoSyncGroupCount = account.channel_groups.filter(g => g.auto_channel_sync).length;

  // Per-account setup actions, collapsed into the row's kebab so the visible
  // action buttons fit the 180px actions column at their declared 32px box
  // (bead enhancedchannelmanager-xh33o). Refresh VOD is XtreamCodes-only, so
  // it is filtered out rather than shown disabled for other account types.
  const rowMenuItems: OverflowMenuItem[] = [
    ...(account.account_type === 'XC'
      ? [{
          label: isRefreshingVod ? 'Refreshing VOD...' : 'Refresh VOD',
          icon: isRefreshingVod ? 'sync' : 'video_library',
          onClick: () => onRefreshVod(account),
          disabled: !account.is_active || isRefreshingVod || account.locked,
          title: 'Refresh VOD content',
        }]
      : []),
    {
      label: 'Manage Groups',
      icon: 'folder',
      onClick: () => onManageGroups(account),
    },
    {
      label: 'Manage Account Profiles',
      icon: 'account_circle',
      onClick: () => onManageProfiles(account),
    },
    {
      label: 'Manage Filters',
      icon: 'filter_alt',
      onClick: () => onManageFilters(account),
    },
  ];

  return (
    <div className={`m3u-account-row ${!account.is_active ? 'inactive' : ''}`}>
      <div className={`account-status ${getStatusClass(account.status)}`} title={account.last_message || ''}>
        <span className={`material-icons ${isRefreshing ? 'spinning' : ''}`}>
          {getStatusIcon(account.status)}
        </span>
        <span className="status-label micro-label">{getStatusLabel(account.status)}</span>
      </div>

      <div className="account-info">
        <div className="account-name">
          {linkedAccountNames && linkedAccountNames.length > 0 && (
            <span
              className="link-indicator"
              title={`Linked with: ${linkedAccountNames.join(', ')}`}
            >
              <span className="material-icons">link</span>
            </span>
          )}
          {account.name}
          {account.profiles && account.profiles.length > 1 && (
            <span
              className="profile-indicator"
              title={`${account.profiles.length - 1} additional profile${account.profiles.length - 1 !== 1 ? 's' : ''} configured${account.profiles.filter((p, i) => i > 0 && p.is_active).length > 0 ? ` (${account.profiles.filter((p, i) => i > 0 && p.is_active).length} active)` : ''}`}
            >
              <span className="material-icons">account_circle</span>
              <span className="profile-count">{account.profiles.length - 1}</span>
            </span>
          )}
        </div>
        <div className="account-details">
          <span className={`account-type ${accountTypeChip.key}`}>
            {accountTypeChip.label}
          </span>
          {/* Sits beside the connection type, not up on the name line: both
              chips answer "what kind of feed is this" (bead
              enhancedchannelmanager-sccol). The badge carries its own
              title/aria-label, so it still reads as "Provider supports
              catch-up ..." rather than borrowing context from the account
              name it used to sit next to. */}
          <CatchupBadge
            isCatchup={hasCatchup}
            catchupDays={catchupDays}
            title={
              typeof catchupDays === 'number' && catchupDays > 0
                ? `Provider supports catch-up — up to ${catchupDays} day${catchupDays === 1 ? '' : 's'}`
                : 'Provider supports catch-up'
            }
          />
          {account.server_url && !hideM3uUrls && (
            <span className="account-url" title={account.server_url}>
              {account.server_url}
            </span>
          )}
        </div>
        {account.last_message && account.status === 'error' && (
          <div className="account-message" title={account.last_message}>
            {account.last_message}
          </div>
        )}
      </div>

      <div className="account-groups">
        <span className="group-count" title={`${enabledGroupCount} enabled out of ${totalGroupCount} total groups`}>
          {enabledGroupCount} / {totalGroupCount} groups
        </span>
        {autoSyncGroupCount > 0 && (
          <span className="auto-sync-count" title={`${autoSyncGroupCount} groups set to auto-sync`}>
            <span className="material-icons">sync</span>
            {autoSyncGroupCount} auto-sync
          </span>
        )}
      </div>

      <div className="account-settings">
        <span className="setting-item">
          Streams: {account.max_streams === 0 ? 'Unlimited' : account.max_streams}
        </span>
        <span className="setting-item">
          Refresh: {account.refresh_interval === 0 ? 'Disabled' : `${account.refresh_interval}h`}
        </span>
      </div>

      {onPriorityChange && (
        <div className="account-priority">
          <input
            type="text"
            className="priority-input"
            value={priority || ''}
            onChange={(e) => {
              const val = e.target.value;
              // Allow empty or numbers only
              if (val === '' || /^\d+$/.test(val)) {
                const num = parseInt(val) || 0;
                // Clamp to 1-100 range (0 means not set)
                onPriorityChange(account.id, Math.min(100, Math.max(0, num)));
              }
            }}
            placeholder="-"
            title="Sort priority (1-100, higher = better)"
          />
        </div>
      )}

      <div className="account-updated">
        <span className="updated-label">Updated:</span>
        <span className="updated-time">{formatDateTime(account.updated_at)}</span>
      </div>

      {/* Four primary actions plus the kebab is exactly what the 180px actions
          column holds at the declared 32px box (bead
          enhancedchannelmanager-xh33o). The setup actions below it are the
          ones an operator reaches for once per account rather than per
          refresh, which is the split docs/css_guidelines.md
          § "Collapse-to-kebab" describes. Refresh VOD is XC-only and lives in
          the kebab, so the visible count does not vary by account type. */}
      <div className="account-actions">
        <button
          className={`action-btn toggle ${account.is_active ? 'active' : ''}`}
          onClick={() => onToggleActive(account)}
          title={account.is_active ? 'Disable' : 'Enable'}
          aria-label={account.is_active ? 'Disable account' : 'Enable account'}
          aria-pressed={account.is_active}
        >
          <span className="material-icons" aria-hidden="true">
            {account.is_active ? 'toggle_on' : 'toggle_off'}
          </span>
        </button>
        <button
          className="action-btn"
          onClick={() => onRefresh(account)}
          title="Refresh"
          disabled={!account.is_active || isRefreshing || account.locked}
          aria-label="Refresh account"
        >
          <span className="material-icons" aria-hidden="true">refresh</span>
        </button>
        <button
          className="action-btn"
          onClick={() => onEdit(account)}
          title="Edit"
          disabled={account.locked}
          aria-label="Edit account"
        >
          <span className="material-icons" aria-hidden="true">edit</span>
        </button>
        <button
          className="action-btn delete"
          onClick={() => onDelete(account)}
          title="Delete"
          disabled={account.locked}
          aria-label="Delete account"
        >
          <span className="material-icons" aria-hidden="true">delete</span>
        </button>
        <OverflowMenu items={rowMenuItems} label={`More actions for ${account.name}`} />
      </div>
    </div>
  );
}

export function M3UManagerTab({
  epgSources = [],
  channelGroups = [],
  channelProfiles = [],
  streamProfiles = [],
  onChannelGroupsChange,
  onAccountsChange,
  onStreamProfilesChange,
  hideM3uUrls = false,
  allowMultiProviderAutoSync = false,
}: M3UManagerTabProps) {
  const notifications = useNotifications();
  const [accounts, setAccounts] = useState<M3UAccount[]>([]);
  // Per-provider catch-up status (bead 4dpiz), keyed by account id string.
  const [catchupStatus, setCatchupStatus] = useState<Record<string, api.ProviderCatchupStatus>>({});
  const [serverGroups, setServerGroups] = useState<ServerGroup[]>([]);
  const [loading, setLoading] = useState(true);
  const [sourceLoadState, setSourceLoadState] = useState<SourceLoadState>('loading');
  const [hasLoadedSourceData, setHasLoadedSourceData] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [editingAccount, setEditingAccount] = useState<M3UAccount | null>(null);
  // The account whose delete confirmation is open (bead h7xxj.1).
  const [deletingAccount, setDeletingAccount] = useState<M3UAccount | null>(null);
  const pollingRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Track accounts being refreshed - stores initial updated_at to detect completion
  const [refreshingAccounts, setRefreshingAccounts] = useState<Map<number, { initialUpdatedAt: string | null; startTime: number }>>(new Map());
  // The Refresh All request awaiting its completion toast (bead hmr0e). The
  // ref holds the tracker the poll feeds; the state keeps the poll running
  // (and the button disabled) until that request has been announced.
  const refreshAllRef = useRef<{ tracker: RefreshAllTracker } | null>(null);
  // True while a Refresh All click is still sending its refresh requests.
  const refreshAllStartingRef = useRef(false);
  const [refreshAllPending, setRefreshAllPending] = useState(false);

  // Check if any accounts are actively refreshing
  // An account is refreshing if: status is fetching/parsing OR we're waiting for updated_at to change
  const anyRefreshing = refreshAllPending || accounts.some(
    a => a.is_active && (
      a.status === 'fetching' ||
      a.status === 'parsing' ||
      refreshingAccounts.has(a.id)
    )
  );
  const [filterServerGroup, setFilterServerGroup] = useState<number | null>(null);
  const [groupsModalOpen, setGroupsModalOpen] = useState(false);
  const [groupsAccount, setGroupsAccount] = useState<M3UAccount | null>(null);
  const [filtersModalOpen, setFiltersModalOpen] = useState(false);
  const [filtersAccount, setFiltersAccount] = useState<M3UAccount | null>(null);
  const [profilesModalOpen, setProfilesModalOpen] = useState(false);
  const [profilesAccount, setProfilesAccount] = useState<M3UAccount | null>(null);
  const [linkedAccountsModalOpen, setLinkedAccountsModalOpen] = useState(false);
  const [linkedM3UAccounts, setLinkedM3UAccounts] = useState<number[][]>([]);
  const [syncingGroups, setSyncingGroups] = useState(false);
  const [m3uAccountPriorities, setM3uAccountPriorities] = useState<Record<string, number>>({});
  const [pendingPriorities, setPendingPriorities] = useState<Record<string, number>>({});
  const [savingPriorities, setSavingPriorities] = useState(false);
  // Server groups CRUD (enhancedchannelmanager-hq3de.c) — distinct from
  // `groupsModalOpen` above, which is M3UGroupsModal (a single account's
  // channel groups).
  const [serverGroupsModalOpen, setServerGroupsModalOpen] = useState(false);
  // Stream profiles (enhancedchannelmanager-hq3de.j) — create-only UI.
  const [streamProfilesModalOpen, setStreamProfilesModalOpen] = useState(false);
  // Refresh VOD (enhancedchannelmanager-hq3de.d) — fire-and-forget per XC
  // account; the backend kicks Dispatcharr's VOD refresh and returns
  // immediately, so this only tracks a brief in-flight spinner, not a
  // pollable completion state (no status field for it on M3UAccount).
  const [refreshingVodIds, setRefreshingVodIds] = useState<Set<number>>(new Set());

  const loadData = useCallback(async () => {
    setLoading(true);
    setSourceLoadState('loading');
    try {
      const [accountsData, serverGroupsData, settings] = await Promise.all([
        api.getM3UAccounts(),
        api.getServerGroups(),
        api.getSettings(),
      ]);
      setAccounts(accountsData);
      setServerGroups(serverGroupsData);
      setLinkedM3UAccounts(settings.linked_m3u_accounts ?? []);
      const priorities = settings.m3u_account_priorities ?? {};
      setM3uAccountPriorities(priorities);
      setPendingPriorities(priorities);
      setHasLoadedSourceData(true);
      setSourceLoadState('success');
    } catch (err) {
      setSourceLoadState(classifySourceLoadError(err));
      notifications.error(err instanceof Error ? err.message : 'Failed to load M3U accounts', 'M3U Manager');
    } finally {
      setLoading(false);
    }
    // Best-effort catch-up badges (bead 4dpiz): a failure here must never block
    // or fault the M3U manager — degrade silently to no badges.
    try {
      setCatchupStatus((await api.getProviderCatchupStatus()) ?? {});
    } catch {
      setCatchupStatus({});
    }
  }, [notifications]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  // Poll for refresh status when any account is refreshing
  useEffect(() => {
    // Clear any existing polling
    if (pollingRef.current) {
      clearInterval(pollingRef.current);
      pollingRef.current = null;
    }

    // Start polling if any accounts are refreshing
    if (anyRefreshing) {
      const REFRESH_TIMEOUT_MS = 5 * 60 * 1000; // 5 minutes

      pollingRef.current = setInterval(async () => {
        try {
          const updatedAccounts = await api.getM3UAccounts();
          setAccounts(updatedAccounts);

          // Check each tracked account to see if refresh completed
          const now = Date.now();

          // Refresh All completion toast (bead hmr0e): one per request, on a
          // fresh terminal reading of every account it refreshed, or on the
          // tracker's own deadline.
          const refreshAll = refreshAllRef.current;
          if (refreshAll) {
            const settled = refreshAll.tracker.observe(updatedAccounts);
            const timedOut = refreshAll.tracker.timedOut(now);
            if (settled || timedOut) {
              refreshAllRef.current = null;
              const toast = refreshAllToast(
                M3U_REFRESH_NOUN,
                refreshAll.tracker.summary(),
                settled ? undefined : refreshAll.tracker.elapsedLabel(now),
              );
              notifications[toast.type](toast.message, 'M3U Manager');
              setRefreshAllPending(false);
            }
          }
          const completedIds: number[] = [];

          refreshingAccounts.forEach((tracking, accountId) => {
            const account = updatedAccounts.find(a => a.id === accountId);
            if (!account) {
              // Account was deleted
              completedIds.push(accountId);
              return;
            }

            // Refresh is complete if:
            // 1. Status is no longer fetching/parsing (success, error, idle, disabled)
            // 2. Timeout exceeded (safety fallback)
            const isStillRefreshing = account.status === 'fetching' || account.status === 'parsing';
            if (
              !isStillRefreshing ||
              (now - tracking.startTime) > REFRESH_TIMEOUT_MS
            ) {
              completedIds.push(accountId);
            }
          });

          // Remove completed accounts from tracking
          if (completedIds.length > 0) {
            setRefreshingAccounts(prev => {
              const next = new Map(prev);
              completedIds.forEach(id => next.delete(id));
              return next;
            });
          }

          // Also check status-based refreshing for accounts not in our tracking
          const stillRefreshingByStatus = updatedAccounts.some(
            a => a.is_active && (a.status === 'fetching' || a.status === 'parsing')
          );

          // Stop polling when no accounts are refreshing and no Refresh All
          // request is still waiting for its completion toast
          if (
            refreshingAccounts.size === 0 &&
            !stillRefreshingByStatus &&
            !refreshAllRef.current &&
            pollingRef.current
          ) {
            clearInterval(pollingRef.current);
            pollingRef.current = null;
          }
        } catch (err) {
          logger.error('Failed to poll account status:', err);
        }
      }, 2000);
    }

    // Cleanup on unmount
    return () => {
      if (pollingRef.current) {
        clearInterval(pollingRef.current);
        pollingRef.current = null;
      }
    };
  }, [anyRefreshing, refreshingAccounts, notifications]);

  const handleAddAccount = () => {
    setEditingAccount(null);
    setModalOpen(true);
  };

  const handleEditAccount = (account: M3UAccount) => {
    setEditingAccount(account);
    setModalOpen(true);
  };

  // Opens the confirmation, which says what the delete also removes.
  const handleDeleteAccount = (account: M3UAccount) => {
    setDeletingAccount(account);
  };

  const handleConfirmDeleteAccount = async (account: M3UAccount) => {
    setDeletingAccount(null);
    try {
      const result = await api.deleteM3UAccount(account.id);
      await loadData();
      onAccountsChange?.();  // Notify parent to reload providers
      if (result.linked_settings_cleanup === 'failed') {
        notifications.warning(
          result.message ?? 'The account was deleted, but linked-settings cleanup failed. This DELETE must not be retried.',
          'M3U account deleted with cleanup warning',
        );
      }
    } catch (err) {
      logger.error('M3UManagerTab: failed to delete M3U account', err);
      notifications.error(configWriteErrorMessage(err, 'Failed to delete M3U account'), 'M3U Manager');
    }
  };

  const handleRefreshAccount = async (account: M3UAccount) => {
    try {
      // Capture initial updated_at before triggering refresh
      const initialUpdatedAt = account.updated_at || null;

      await api.refreshM3UAccount(account.id);

      // Track this account as refreshing
      setRefreshingAccounts(prev => {
        const next = new Map(prev);
        next.set(account.id, { initialUpdatedAt, startTime: Date.now() });
        return next;
      });

      // Update local state to show refreshing status
      setAccounts(prev => prev.map(a =>
        a.id === account.id ? { ...a, status: 'fetching' } : a
      ));
    } catch (err) {
      logger.error('M3UManagerTab: failed to refresh M3U account', err);
      notifications.error(configWriteErrorMessage(err, 'Failed to refresh M3U account'), 'M3U Manager');
    }
  };

  const handleRefreshVod = async (account: M3UAccount) => {
    setRefreshingVodIds((prev) => new Set(prev).add(account.id));
    try {
      await api.refreshM3UVod(account.id);
      notifications.success(`VOD refresh started for "${account.name}"`, 'M3U Manager');
    } catch (err) {
      logger.error('M3UManagerTab: failed to refresh VOD', err);
      notifications.error(configWriteErrorMessage(err, 'Failed to refresh VOD'), 'M3U Manager');
    } finally {
      setRefreshingVodIds((prev) => {
        const next = new Set(prev);
        next.delete(account.id);
        return next;
      });
    }
  };

  const handleToggleActive = async (account: M3UAccount) => {
    try {
      await api.patchM3UAccount(account.id, { is_active: !account.is_active });
      await loadData();
    } catch (err) {
      logger.error('M3UManagerTab: failed to toggle M3U account active state', err);
      notifications.error(configWriteErrorMessage(err, 'Failed to update M3U account'), 'M3U Manager');
    }
  };

  const handleRefreshAll = async () => {
    // One request at a time (review of bead hmr0e): the button only disables
    // after a re-render, so a second click landing while the refresh calls
    // are still being sent is dropped here.
    if (refreshAllStartingRef.current || refreshAllRef.current) return;
    refreshAllStartingRef.current = true;
    setRefreshAllPending(true);
    try {
      // Filter out the hidden "custom" account - don't refresh it
      const accountsToRefresh = accounts.filter(isActiveDisplayableM3UAccount);

      // Capture initial updated_at for all accounts
      const now = Date.now();
      const tracking = new Map<number, { initialUpdatedAt: string | null; startTime: number }>();
      accountsToRefresh.forEach(a => {
        tracking.set(a.id, {
          initialUpdatedAt: a.updated_at || null,
          startTime: now,
        });
      });

      // Completion toast for this request (bead hmr0e), tracked from before
      // the click's requests go out; the tracker owns the 5-minute deadline.
      const tracker = createRefreshAllTracker(accountsToRefresh, {
        timeoutMs: M3U_REFRESH_TIMEOUT_MS,
        startedAt: now,
      });

      // Trigger refresh for each account individually
      await Promise.all(accountsToRefresh.map(a => api.refreshM3UAccount(a.id)));

      // With nothing to refresh there is nothing to wait for, so say so now.
      if (accountsToRefresh.length === 0) {
        const toast = refreshAllToast(M3U_REFRESH_NOUN, tracker.summary());
        notifications[toast.type](toast.message, 'M3U Manager');
        setRefreshAllPending(false);
        return;
      }
      refreshAllRef.current = { tracker };

      // Track all accounts as refreshing
      setRefreshingAccounts(prev => {
        const next = new Map(prev);
        tracking.forEach((value, key) => next.set(key, value));
        return next;
      });

      // Mark these accounts as fetching
      setAccounts(prev => prev.map(a =>
        isActiveDisplayableM3UAccount(a) ? { ...a, status: 'fetching' } : a
      ));
    } catch (err) {
      logger.error('M3UManagerTab: failed to refresh all M3U accounts', err);
      notifications.error(configWriteErrorMessage(err, 'Failed to refresh M3U accounts'), 'M3U Manager');
      setRefreshAllPending(false);
    } finally {
      refreshAllStartingRef.current = false;
    }
  };

  const handleManageGroups = (account: M3UAccount) => {
    setGroupsAccount(account);
    setGroupsModalOpen(true);
  };

  const handleGroupsSaved = () => {
    loadData();
    onAccountsChange?.();  // Reload providers + stream groups in parent
  };

  const handleManageFilters = (account: M3UAccount) => {
    setFiltersAccount(account);
    setFiltersModalOpen(true);
  };

  const handleFiltersSaved = () => {
    loadData();
  };

  const handleManageProfiles = (account: M3UAccount) => {
    setProfilesAccount(account);
    setProfilesModalOpen(true);
  };

  const handleProfilesSaved = () => {
    loadData();
  };

  // Handle M3U account priority change (local only, not saved until Save button clicked)
  const handlePriorityChange = useCallback((accountId: number, priority: number) => {
    setPendingPriorities(prev => {
      const newPriorities = { ...prev };
      if (priority === 0) {
        delete newPriorities[String(accountId)];
      } else {
        newPriorities[String(accountId)] = priority;
      }
      return newPriorities;
    });
  }, []);

  // Check if there are unsaved priority changes
  const hasPriorityChanges = useMemo(() => {
    const savedKeys = Object.keys(m3uAccountPriorities);
    const pendingKeys = Object.keys(pendingPriorities);
    if (savedKeys.length !== pendingKeys.length) return true;
    return savedKeys.some(key => m3uAccountPriorities[key] !== pendingPriorities[key]);
  }, [m3uAccountPriorities, pendingPriorities]);

  // Save priority changes
  const handleSavePriorities = useCallback(async () => {
    setSavingPriorities(true);
    try {
      // Load current settings and merge with priority changes
      const settings = await api.getSettings();
      await api.saveSettings({
        ...settings,
        m3u_account_priorities: pendingPriorities,
      });
      setM3uAccountPriorities(pendingPriorities);
      notifications.success('M3U account priorities saved successfully.');
    } catch (err) {
      logger.error('Failed to save M3U priorities:', err);
      // Priorities are an install-wide setting, admin-only for writes (bead 69z37).
      notifications.error(configWriteErrorMessage(err, 'Failed to save M3U priorities'));
    } finally {
      setSavingPriorities(false);
    }
  }, [pendingPriorities, notifications]);

  const handleAccountSaved = () => {
    loadData();
    onAccountsChange?.();  // Notify parent to reload providers
  };

  const handleSaveLinkedAccounts = async (linkGroups: number[][]) => {
    try {
      // Load current settings and update linked_m3u_accounts
      const settings = await api.getSettings();
      await api.saveSettings({
        ...settings,
        linked_m3u_accounts: linkGroups,
      });
      setLinkedM3UAccounts(linkGroups);
    } catch (err) {
      logger.error('M3UManagerTab: failed to save linked accounts', err);
      notifications.error(configWriteErrorMessage(err, 'Failed to save linked accounts'), 'M3U Manager');
    }
  };

  // Sync groups across all linked M3U accounts using Union (OR) logic
  // If a group is enabled in ANY linked account, enable it in ALL linked accounts
  const handleSyncGroups = async () => {
    if (linkedM3UAccounts.length === 0) {
      notifications.warning('No linked accounts configured. Use "Manage Links" to set up linked accounts first.', 'M3U Manager');
      return;
    }

    setSyncingGroups(true);

    try {
      // Process each link group
      for (const linkGroup of linkedM3UAccounts) {
        if (linkGroup.length < 2) continue;

        // Fetch fresh data for all accounts in this link group
        const accountsData = await Promise.all(
          linkGroup.map(id => api.getM3UAccount(id))
        );

        // Build a map of channel_group ID -> enabled (union of all accounts)
        // If enabled in ANY account, it should be enabled in ALL
        const groupEnabledUnion = new Map<number, boolean>();

        for (const account of accountsData) {
          for (const group of account.channel_groups) {
            const currentEnabled = groupEnabledUnion.get(group.channel_group) ?? false;
            // Union (OR): if enabled in this account OR already marked enabled, keep enabled
            groupEnabledUnion.set(group.channel_group, currentEnabled || group.enabled);
          }
        }

        // Update each account with the union result
        const applySummary: api.ProfileApplyOutcome[] = [];
        for (const account of accountsData) {
          const groupSettings = account.channel_groups.map(g => ({
            channel_group: g.channel_group,
            enabled: groupEnabledUnion.get(g.channel_group) ?? g.enabled,
            auto_channel_sync: g.auto_channel_sync,
            auto_sync_channel_start: g.auto_sync_channel_start,
          }));

          const resp = await api.updateM3UGroupSettings(account.id, { group_settings: groupSettings });
          // A group untouched by THIS sync may still carry a channel_profile_ids
          // selection whose reconcile ran and partially failed / conflicted —
          // surface it rather than silently succeeding (#9 / Should-Fix 4).
          applySummary.push(...(resp?.ecm_profile_apply ?? []));
        }
        const applyWarning = api.profileApplyWarningMessage(applySummary);
        if (applyWarning) {
          notifications.warning(applyWarning, 'M3U Manager');
        }
      }

      // Reload data to show updated state
      await loadData();
      onAccountsChange?.();  // Reload providers + stream groups in parent
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to sync groups', 'M3U Manager');
    } finally {
      setSyncingGroups(false);
    }
  };

  // Create a map from account ID to linked account names
  const linkedAccountNamesMap = useMemo(() => {
    const map = new Map<number, string[]>();
    const accountNameMap = new Map<number, string>();
    accounts.forEach(a => accountNameMap.set(a.id, a.name));

    for (const group of linkedM3UAccounts) {
      for (const accountId of group) {
        // Get names of OTHER accounts in this group
        const otherNames = group
          .filter(id => id !== accountId)
          .map(id => accountNameMap.get(id) ?? `Account ${id}`);
        if (otherNames.length > 0) {
          map.set(accountId, otherNames);
        }
      }
    }
    return map;
  }, [accounts, linkedM3UAccounts]);

  // Filter and sort accounts: hide "custom" account, optionally filter by server group,
  // then sort with Standard M3U first, XtreamCodes second, natural sort within each type
  const filteredAccounts = useMemo(() => {
    return accounts
      .filter(isDisplayableM3UAccount)
      .filter(a => filterServerGroup === null || a.server_group === filterServerGroup)
      .sort((a, b) => {
        // First sort by type: STD (Standard M3U) before XC (XtreamCodes)
        if (a.account_type !== b.account_type) {
          return a.account_type === 'STD' ? -1 : 1;
        }
        // Then natural sort by name within each type
        return naturalCompare(a.name, b.name);
      });
  }, [accounts, filterServerGroup]);
  // Empty-state copy keys off whether ANY account exists, never off the
  // filtered set: a hidden "custom" account or a server-group filter can empty
  // filteredAccounts while accounts still exist.
  const hasAccounts = accounts.length > 0;

  // Setup/admin actions surfaced through the header kebab (bead 09x38.2).
  const adminMenuItems: OverflowMenuItem[] = [
    {
      label: 'Server Groups',
      icon: 'workspaces',
      onClick: () => setServerGroupsModalOpen(true),
      title: 'Create, rename, or delete server groups',
    },
    {
      label: 'Stream Profiles',
      icon: 'settings_input_component',
      onClick: () => setStreamProfilesModalOpen(true),
      title: 'View and create stream profiles',
    },
    {
      label: 'Manage Links',
      icon: 'link',
      onClick: () => setLinkedAccountsModalOpen(true),
    },
    {
      label: syncingGroups ? 'Syncing...' : 'Sync Groups',
      icon: 'sync_alt',
      onClick: handleSyncGroups,
      disabled: syncingGroups || linkedM3UAccounts.length === 0,
      title: linkedM3UAccounts.length === 0
        ? 'No linked accounts configured'
        : 'Sync enabled groups across all linked accounts',
    },
  ];

  if (loading && !hasLoadedSourceData) {
    return (
      <div className="m3u-manager-tab">
        <RouteHeaderSlot name="controls">
          <DenseToolbar
            label="M3U account controls"
            secondaryActions={(
              <button className="btn-secondary" type="button" disabled>
                <span className="material-icons spinning">sync</span>
                Loading accounts
              </button>
            )}
          />
        </RouteHeaderSlot>
        <RouteHeaderSlot name="status">
          <SourceLoadStatus
            state={sourceLoadState}
            sourceName="provider accounts"
            successText=""
          />
        </RouteHeaderSlot>
        <div className="tab-loading">
          <span className="material-icons spinning">sync</span>
          <p>Loading M3U accounts...</p>
        </div>
      </div>
    );
  }
  if (sourceLoadState === 'permission' || (sourceLoadState === 'error' && !hasLoadedSourceData)) {
    return (
      <div className="m3u-manager-tab">
        <RouteHeaderSlot name="status">
          <SourceLoadStatus
            state={sourceLoadState}
            sourceName="provider accounts"
            successText=""
            onRetry={loadData}
          />
        </RouteHeaderSlot>
        <div className="tab-load-unavailable">
          <SourceLoadStatus
            state={sourceLoadState}
            sourceName="provider accounts"
            successText=""
            announce={false}
          />
        </div>
      </div>
    );
  }

  return (
    <div className="m3u-manager-tab">
      <RouteHeaderSlot name="primary-action">
        <button className="btn-primary" onClick={handleAddAccount}>
          <span className="material-icons">add</span>
          Add M3U Account
        </button>
      </RouteHeaderSlot>
      {/* A healthy, loaded M3U Manager says nothing here. The slot used to
          carry "N provider accounts"; the accounts are listed directly below
          it, so the count restated what the page already showed (bead
          enhancedchannelmanager-tygwm). What remains is only the states the
          list itself cannot express: a refresh in flight, and a stale list
          behind a failed reload with its scoped Retry. Rendering the slot
          conditionally rather than rendering an empty one keeps the header's
          meta row collapsible — see PageHeader.css. */}
      {(anyRefreshing || sourceLoadState !== 'success') && (
        <RouteHeaderSlot name="status">
          {anyRefreshing
            ? <span>Provider refresh in progress</span>
            : (
              <SourceLoadStatus
                state={sourceLoadState}
                sourceName="provider accounts"
                successText=""
                stale={sourceLoadState === 'error'}
                onRetry={loadData}
              />
            )}
        </RouteHeaderSlot>
      )}
      <RouteHeaderSlot name="controls">
        <DenseToolbar
          label="M3U account controls"
          filters={serverGroups.length > 0 ? <CustomSelect
            className="server-group-filter"
            value={filterServerGroup?.toString() ?? ''}
            onChange={(val) => setFilterServerGroup(val ? Number(val) : null)}
            options={[
              { value: '', label: 'All Server Groups' },
              ...serverGroups.map(sg => ({ value: sg.id.toString(), label: sg.name })),
            ]}
          /> : undefined}
          sortView={<button
            className="btn-secondary save-priorities-btn"
            onClick={handleSavePriorities}
            disabled={savingPriorities || !hasPriorityChanges}
            title={hasPriorityChanges ? 'Save priority changes' : 'No priority changes to save'}
          >
            <span className={`material-icons ${savingPriorities ? 'spinning' : ''}`}>
              {savingPriorities ? 'sync' : 'save'}
            </span>
            {savingPriorities ? 'Saving...' : 'Save Priorities'}
          </button>}
          secondaryActions={<>
            <button className="btn-secondary" onClick={handleRefreshAll} disabled={anyRefreshing}>
              <span className={`material-icons ${anyRefreshing ? 'spinning' : ''}`}>sync</span>
              {anyRefreshing ? 'Refreshing...' : 'Refresh All'}
            </button>
            {/* Setup/admin actions collapse into a kebab so the 7-button
                toolbar no longer squeezes the title column at 1280 (bead
                09x38.2). Refresh All + Add M3U Account stay primary. */}
            <OverflowMenu items={adminMenuItems} label="M3U setup actions" />
          </>}
        />
      </RouteHeaderSlot>

      {/* The pane used to open on an unlabelled table — route title,
          description, then straight into the accounts list (bead
          enhancedchannelmanager-7dxx0). Rendered through PageHeader rather
          than a local h2 so it takes the same section role
          (`.header-title h2`, 15px/600/1.3) as EPG Manager's headings,
          automatically. Unconditional: the heading names the section, not the
          rows, and keeping it over the empty state also stops the outline
          skipping from the route h1 to the empty state's h3. */}
      <PageHeader className="page-header-heading-only" title="M3U Accounts" />

      {filteredAccounts.length === 0 ? (
        <div className="empty-state">
          <span className="material-icons">playlist_play</span>
          <h3>{!hasAccounts
            ? 'No M3U Accounts'
            : filterServerGroup !== null
              ? 'No matching M3U accounts'
              : 'No M3U accounts to display'}</h3>
          <p>{!hasAccounts
            ? 'Add an M3U account to start importing streams.'
            : filterServerGroup !== null
              ? 'No accounts belong to the selected server group.'
              : "The only account present is Dispatcharr's hidden custom account. Add an M3U account to start importing streams."}</p>
          {hasAccounts && filterServerGroup !== null
            ? <button className="btn-secondary" onClick={() => setFilterServerGroup(null)}>Clear filters</button>
            : <button className="btn-primary" onClick={handleAddAccount}>
                <span className="material-icons">add</span>
                Add M3U Account
              </button>}
        </div>
      ) : (
        <div className="m3u-accounts-list">
          <div className="list-header">
            <span className="col-status">Status</span>
            <span className="col-info">Account</span>
            <span className="col-groups">Groups</span>
            <span className="col-settings">Settings</span>
            <span className="col-priority" title="Sort priority for Smart Sort (higher = better)">Priority</span>
            <span className="col-updated">Last Updated</span>
            <span className="col-actions">Actions</span>
          </div>

          <div className="m3u-accounts-list-body">
            {filteredAccounts.map(account => (
              <M3UAccountRow
                key={account.id}
                account={account}
                onEdit={handleEditAccount}
                onDelete={handleDeleteAccount}
                onRefresh={handleRefreshAccount}
                onToggleActive={handleToggleActive}
                onManageGroups={handleManageGroups}
                onManageFilters={handleManageFilters}
                onManageProfiles={handleManageProfiles}
                onRefreshVod={handleRefreshVod}
                isRefreshingVod={refreshingVodIds.has(account.id)}
                linkedAccountNames={linkedAccountNamesMap.get(account.id)}
                hideM3uUrls={hideM3uUrls}
                priority={pendingPriorities[String(account.id)] ?? 0}
                onPriorityChange={handlePriorityChange}
                isBeingRefreshed={refreshingAccounts.has(account.id)}
                hasCatchup={catchupStatus[String(account.id)]?.has_catchup ?? false}
                catchupDays={catchupStatus[String(account.id)]?.catchup_days ?? undefined}
              />
            ))}
          </div>
        </div>
      )}

      {deletingAccount && (
        <M3UAccountDeleteDialog
          account={deletingAccount}
          onCancel={() => setDeletingAccount(null)}
          onConfirm={() => handleConfirmDeleteAccount(deletingAccount)}
        />
      )}

      <M3UAccountModal
        isOpen={modalOpen}
        onClose={() => setModalOpen(false)}
        onSaved={handleAccountSaved}
        account={editingAccount}
        serverGroups={serverGroups}
      />

      {groupsAccount && (
        <M3UGroupsModal
          isOpen={groupsModalOpen}
          onClose={() => setGroupsModalOpen(false)}
          onSaved={handleGroupsSaved}
          account={groupsAccount}
          allAccounts={accounts}
          linkedAccountGroups={linkedM3UAccounts}
          epgSources={epgSources}
          channelGroups={channelGroups}
          channelProfiles={channelProfiles}
          streamProfiles={streamProfiles}
          onChannelGroupsChange={onChannelGroupsChange}
          allowMultiProviderAutoSync={allowMultiProviderAutoSync}
        />
      )}

      {filtersAccount && (
        <M3UFiltersModal
          isOpen={filtersModalOpen}
          onClose={() => setFiltersModalOpen(false)}
          onSaved={handleFiltersSaved}
          account={filtersAccount}
        />
      )}

      {profilesAccount && (
        <M3UProfileModal
          isOpen={profilesModalOpen}
          onClose={() => setProfilesModalOpen(false)}
          onSaved={handleProfilesSaved}
          account={profilesAccount}
        />
      )}

      {serverGroupsModalOpen && (
        <ServerGroupsModal
          onClose={() => setServerGroupsModalOpen(false)}
          onChanged={loadData}
        />
      )}

      {streamProfilesModalOpen && (
        <StreamProfilesListModal
          streamProfiles={streamProfiles}
          onClose={() => setStreamProfilesModalOpen(false)}
          onChanged={() => onStreamProfilesChange?.()}
        />
      )}

      <M3ULinkedAccountsModal
        isOpen={linkedAccountsModalOpen}
        onClose={() => setLinkedAccountsModalOpen(false)}
        onSave={handleSaveLinkedAccounts}
        accounts={accounts}
        linkGroups={linkedM3UAccounts}
      />
    </div>
  );
}

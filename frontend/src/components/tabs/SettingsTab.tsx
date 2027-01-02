import { useState, useEffect, useRef, useCallback } from 'react';
import * as api from '../../services/api';
import * as channelPipelineApi from '../../services/channelPipelineApi';
import { useNotifications } from '../../contexts/NotificationContext';
import type { Theme, ProbeHistoryEntry, SortCriterion, SortEnabledMap, FailedStreamCategory, GracenoteConflictMode, StreamPreviewMode, StreamSortStrategy, StreamSortTieOrder, StreamSortPointCriterion, StreamSortPointOperator, StreamSortPointRule } from '../../services/api';
import type { StreamUserAgent } from '../../services/api';
import { NormalizationEngineSection } from '../settings/NormalizationEngineSection';
import { MappedChannels } from '../MappedChannels';
import { TagEngineSection } from '../settings/TagEngineSection';
import { AuthSettingsSection } from '../settings/AuthSettingsSection';
import { UserManagementSection } from '../settings/UserManagementSection';
import { LinkedAccountsSection } from '../settings/LinkedAccountsSection';
import { TLSSettingsSection } from '../settings/TLSSettingsSection';
import { BackupRestoreSection } from '../settings/BackupRestoreSection';
import { MCPSettingsSection } from '../settings/MCPSettingsSection';
import { AlertMethodsSection } from '../settings/AlertMethodsSection';
import { EventSyncTeamAliasesSection } from '../settings/EventSyncTeamAliasesSection';
import { StreamWarningExclusionsSection } from '../settings/StreamWarningExclusionsSection';
import { AutoHideBrokenChannelsSection } from '../settings/AutoHideBrokenChannelsSection';
import { DigestPatternList } from '../settings/DigestPatternList';
import {
  SettingsSectionHeader,
  SettingsSectionPlaceholders,
  type SettingsSectionMeta,
} from '../settings/SettingsSectionHeader';
import { useAuth } from '../../hooks/useAuth';
import type { ChannelProfile, M3UDigestSettings, M3UDigestFrequency } from '../../types';
import { logger } from '../../utils/logger';
import { copyToClipboard } from '../../utils/clipboard';
import { setDateFormatLocale, formatDateCompact, type DateFormatPref } from '../../utils/formatting';
import { normalizeSmtpRecipientsPaste, parseSmtpRecipients } from '../../utils/smtpRecipients';
import { baseUrlChanged, savedBaseUrl } from '../../utils/outboundBaseUrl';
import { OPEN_TASK_EDITOR_STORAGE_KEY } from '../../utils/openTaskEditor';
import { isActiveDisplayableM3UAccount, isOfferableM3UAccount, m3uAccountOptionLabel } from '../../utils/m3uAccountVisibility';
import type { LogLevel as FrontendLogLevel } from '../../utils/logger';
import { DeleteOrphanedGroupsModal } from '../DeleteOrphanedGroupsModal';
import { ScheduledTasksSection } from '../ScheduledTasksSection';
import { SettingsModal } from '../SettingsModal';
import { CustomSelect } from '../CustomSelect';
import { ModalOverlay } from '../ModalOverlay';
import { GroupMultiSelectDropdown } from '../GroupMultiSelectDropdown';
import { useScrollTopReset } from '../../hooks/useScrollTopReset';
import { StickySectionNav } from '../StickySectionNav';
import { useOwnedDialog } from '../../hooks/useOwnedDialog';
import {
  DndContext,
  closestCenter,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
  DragEndEvent,
} from '@dnd-kit/core';
import {
  arrayMove,
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { USER_TIMEZONE_OPTIONS } from '../../constants/userTimezones';
import './SettingsTab.css';

const PROBE_DEFERRED_MESSAGE = 'Probe deferred: provider capacity was unavailable or could not be verified; see skipped stream reasons';

// Sort priority item configuration
const SORT_CRITERION_CONFIG: Record<SortCriterion, { icon: string; label: string; description: string }> = {
  resolution: { icon: 'aspect_ratio', label: 'Resolution', description: '4K > 1080p > 720p' },
  bitrate: { icon: 'speed', label: 'Bitrate', description: 'Higher bitrate first' },
  framerate: { icon: 'slow_motion_video', label: 'Framerate', description: '60fps > 30fps' },
  video_codec: { icon: 'movie_filter', label: 'Video Codec', description: 'AV1 > HEVC > H.264 > MPEG2' },
  m3u_priority: { icon: 'low_priority', label: 'M3U Priority', description: 'Higher priority M3U first' },
  audio_channels: { icon: 'surround_sound', label: 'Audio Channels', description: '5.1 > Stereo > Mono' },
  custom_streams: { icon: 'edit_note', label: 'Custom Streams', description: 'Operator-added custom streams first' },
  catchup: { icon: 'history', label: 'Catch-up', description: 'Catch-up enabled' },
};

// Failed stream category configuration for drag-and-drop ordering
const FAILED_CATEGORY_CONFIG: Record<FailedStreamCategory, { icon: string; label: string; description: string }> = {
  failed: { icon: 'error', label: 'Failed Streams', description: 'Dead, timeout, or pending' },
  black_screen: { icon: 'videocam_off', label: 'Black Screen', description: 'Probe OK but no video content' },
  low_fps: { icon: 'slow_motion_video', label: 'Low FPS', description: 'Below FPS threshold' },
  low_bitrate: { icon: 'speed', label: 'Low Bitrate', description: 'Below resolution-based bitrate threshold' },
  unstable: { icon: 'sync_problem', label: 'Unstable Playback', description: 'Frequent in-place reconnects in Playback Probe' },
  stalled: { icon: 'hourglass_empty', label: 'Stalled', description: 'Delivery stalled during the probe bitrate sample' },
};

const DEFAULT_FAILED_STREAM_ORDER: FailedStreamCategory[] = ['failed', 'black_screen', 'low_fps', 'low_bitrate', 'unstable', 'stalled'];
// Categories added after the order was first stored; a saved order without one gets it appended.
const APPENDED_FAILED_STREAM_CATEGORIES: FailedStreamCategory[] = ['low_bitrate', 'unstable', 'stalled'];

// Emby channel-logo image types for the Clear Logos control (GH #475, bd-v9tp7).
// Defined locally (not read from the api module at render time) so the
// Integrations page renders even in tests that mock `api` without this export.
const EMBY_LOGO_TYPES: readonly api.EmbyLogoType[] = ['Primary', 'LogoLight', 'LogoLightColor'];

// All known sort criteria - used to merge new criteria into saved settings
const ALL_SORT_CRITERIA: SortCriterion[] = ['resolution', 'bitrate', 'framerate', 'video_codec', 'm3u_priority', 'audio_channels', 'custom_streams', 'catchup'];

// Default enabled state for each criterion
const DEFAULT_SORT_ENABLED: SortEnabledMap = {
  resolution: true,
  bitrate: true,
  framerate: true,
  video_codec: false,
  m3u_priority: false,
  audio_channels: false,
  custom_streams: false,
  catchup: false,
};

type PointCriterionConfig = {
  label: string;
  input: 'number' | 'codec' | 'boolean';
  defaultValue: number | string | boolean;
  defaultOperator: StreamSortPointOperator;
  valueLabel: string;
  step?: number;
};

const ALL_POINT_CRITERIA: StreamSortPointCriterion[] = [
  ...ALL_SORT_CRITERIA,
  'failed',
  'black_screen',
  'low_fps',
  'low_bitrate',
  'unstable',
  'stalled',
];

const POINT_CRITERION_CONFIG: Record<StreamSortPointCriterion, PointCriterionConfig> = {
  resolution: { label: 'Resolution', input: 'number', defaultValue: 1080, defaultOperator: 'gte', valueLabel: 'Value (vertical pixels)', step: 1 },
  bitrate: { label: 'Bitrate', input: 'number', defaultValue: 6000, defaultOperator: 'gte', valueLabel: 'Value (kbps)', step: 1 },
  framerate: { label: 'Framerate', input: 'number', defaultValue: 30, defaultOperator: 'gte', valueLabel: 'Value (FPS)', step: 0.01 },
  video_codec: { label: 'Video Codec', input: 'codec', defaultValue: 'h264', defaultOperator: 'eq', valueLabel: 'Codec' },
  m3u_priority: { label: 'M3U Priority', input: 'number', defaultValue: 0, defaultOperator: 'gte', valueLabel: 'Priority value', step: 1 },
  audio_channels: { label: 'Audio Channels', input: 'number', defaultValue: 2, defaultOperator: 'gte', valueLabel: 'Value (channels)', step: 1 },
  custom_streams: { label: 'Custom Streams', input: 'boolean', defaultValue: true, defaultOperator: 'eq', valueLabel: 'Matches when' },
  catchup: { label: 'Catch-up', input: 'boolean', defaultValue: true, defaultOperator: 'eq', valueLabel: 'Matches when' },
  failed: { label: 'Failed Streams', input: 'boolean', defaultValue: true, defaultOperator: 'eq', valueLabel: 'Matches when' },
  black_screen: { label: 'Black Screen', input: 'boolean', defaultValue: true, defaultOperator: 'eq', valueLabel: 'Matches when' },
  low_fps: { label: 'Low FPS', input: 'boolean', defaultValue: true, defaultOperator: 'eq', valueLabel: 'Matches when' },
  low_bitrate: { label: 'Low Bitrate', input: 'boolean', defaultValue: true, defaultOperator: 'eq', valueLabel: 'Matches when' },
  unstable: { label: 'Unstable Playback', input: 'boolean', defaultValue: true, defaultOperator: 'eq', valueLabel: 'Matches when' },
  stalled: { label: 'Stalled', input: 'boolean', defaultValue: true, defaultOperator: 'eq', valueLabel: 'Matches when' },
};

const POINT_CRITERION_OPTIONS = ALL_POINT_CRITERIA.map((criterion) => ({
  value: criterion,
  label: POINT_CRITERION_CONFIG[criterion].label,
}));

const ORDERED_POINT_OPERATOR_OPTIONS: { value: StreamSortPointOperator; label: string }[] = [
  { value: 'eq', label: 'Equals (=)' },
  { value: 'ne', label: 'Does not equal (!=)' },
  { value: 'gt', label: 'Greater than (>)' },
  { value: 'gte', label: 'At least (>=)' },
  { value: 'lt', label: 'Less than (<)' },
  { value: 'lte', label: 'At most (<=)' },
];

const BOOLEAN_POINT_OPERATOR_OPTIONS = [ORDERED_POINT_OPERATOR_OPTIONS[0]];
const BOOLEAN_POINT_VALUE_OPTIONS = [
  { value: 'true', label: 'True' },
  { value: 'false', label: 'False' },
];
const VIDEO_CODEC_OPTIONS = [
  { value: 'av1', label: 'AV1' },
  { value: 'hevc', label: 'HEVC' },
  { value: 'h265', label: 'H.265' },
  { value: 'vp9', label: 'VP9' },
  { value: 'h264', label: 'H.264' },
  { value: 'avc', label: 'AVC' },
  { value: 'vp8', label: 'VP8' },
  { value: 'mpeg2video', label: 'MPEG-2 Video' },
  { value: 'mpeg2', label: 'MPEG-2' },
];

type PointRuleValidation = {
  value?: string;
  points?: string;
};

function createPointRule(criterion: StreamSortPointCriterion = 'resolution'): StreamSortPointRule {
  const config = POINT_CRITERION_CONFIG[criterion];
  return {
    criterion,
    operator: config.defaultOperator,
    value: config.defaultValue,
    points: 10,
  };
}

function validatePointRule(rule: StreamSortPointRule): PointRuleValidation {
  const config = POINT_CRITERION_CONFIG[rule.criterion];
  const errors: PointRuleValidation = {};

  if (config.input === 'number' && (typeof rule.value !== 'number' || !Number.isFinite(rule.value))) {
    errors.value = 'Value must be a finite number.';
  } else if (config.input === 'codec' && (
    typeof rule.value !== 'string' || !VIDEO_CODEC_OPTIONS.some((option) => option.value === String(rule.value).toLowerCase())
  )) {
    errors.value = 'Choose a supported video codec.';
  } else if (config.input === 'boolean' && typeof rule.value !== 'boolean') {
    errors.value = 'Choose True or False.';
  }

  if (!Number.isSafeInteger(rule.points)) {
    errors.points = 'Points must be a signed whole number.';
  }

  return errors;
}

// Merge saved sort criteria with any new criteria that may have been added
// Preserves saved order and enabled state, appends new criteria at end (disabled)
function mergeSortCriteria(
  savedPriority: SortCriterion[] | undefined,
  savedEnabled: SortEnabledMap | undefined
): { priority: SortCriterion[]; enabled: SortEnabledMap } {
  if (!savedPriority || savedPriority.length === 0) {
    return { priority: ALL_SORT_CRITERIA, enabled: DEFAULT_SORT_ENABLED };
  }

  // Start with saved criteria in their saved order
  const priority = [...savedPriority];
  const enabled = { ...DEFAULT_SORT_ENABLED, ...savedEnabled };

  // Add any new criteria that aren't in the saved list
  for (const criterion of ALL_SORT_CRITERIA) {
    if (!priority.includes(criterion)) {
      priority.push(criterion);
      // New criteria default to disabled
      enabled[criterion] = false;
    }
  }

  return { priority, enabled };
}

// Sortable item component for drag-and-drop
function SortablePriorityItem({
  id,
  index,
  enabled,
  onToggleEnabled
}: {
  id: SortCriterion;
  index: number;
  enabled: boolean;
  onToggleEnabled: (id: SortCriterion) => void;
}) {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id });

  const config = SORT_CRITERION_CONFIG[id];

  // Use inline styles to avoid any CSS conflicts
  const containerStyle: React.CSSProperties = {
    transform: CSS.Transform.toString(transform),
    transition,
    display: 'flex',
    alignItems: 'center',
    gap: '0.75rem',
    padding: '0.75rem 1rem',
    backgroundColor: 'var(--input-bg)',
    border: '1px solid var(--border-primary)',
    borderRadius: '6px',
    opacity: isDragging ? 0.5 : enabled ? 1 : 0.6,
    boxShadow: isDragging ? '0 4px 12px rgba(0, 0, 0, 0.3)' : undefined,
  };

  return (
    <div ref={setNodeRef} style={containerStyle}>
      <span
        {...attributes}
        {...listeners}
        style={{
          display: 'flex',
          alignItems: 'center',
          cursor: 'grab',
          color: 'var(--text-muted)',
          touchAction: 'none',
        }}
      >
        <span className="material-icons" style={{ fontSize: '20px' }}>drag_indicator</span>
      </span>
      {/* Everything to the right of the drag handle is one <label>, so the
          pointer target for the toggle is the row rather than the 16px box
          (WCAG 2.5.8; bead enhancedchannelmanager-m26f8). The handle stays
          OUTSIDE it — dnd-kit's listeners are bound only there, and a label
          wrapped around them would turn every drag start into a toggle.

          `aria-label` rather than the label's own text: the region contains a
          Material Icons ligature and the priority badge, whose text content
          ("high_quality", "3") would otherwise be read as part of the name.
          The box itself is sized by --control-box-size in index.css; this used
          to restate 16px inline. */}
      <label
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: '0.75rem',
          flex: 1,
          minWidth: 0,
          cursor: 'pointer',
          // This row sits inside a `.form-group`, whose `label` rule in
          // shared/common.css would otherwise give the new element a block
          // display, the label type role and a 0.375rem bottom margin. Inline
          // wins over all of it, which is why the rest of this component is
          // written inline too.
          margin: 0,
          font: 'inherit',
          color: 'inherit',
        }}
      >
        <input
          type="checkbox"
          checked={enabled}
          onChange={() => onToggleEnabled(id)}
          aria-label={`${config.label} — use as a stream sort criterion`}
          style={{
            cursor: 'pointer',
            accentColor: 'var(--accent-primary)',
          }}
          title={enabled ? 'Click to disable this sort criterion' : 'Click to enable this sort criterion'}
        />
        <span
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            width: '24px',
            height: '24px',
            borderRadius: '50%',
            backgroundColor: enabled ? 'var(--accent-primary, #3b82f6)' : 'var(--text-muted, #6b7280)',
            color: 'var(--bg-primary, #1e1e23)',
            fontSize: '0.75rem',
            fontWeight: 600,
            flexShrink: 0,
            lineHeight: 1,
          }}
        >
          {enabled ? index + 1 : '-'}
        </span>
        <span
          className="material-icons"
          aria-hidden="true"
          style={{ fontSize: '20px', color: 'var(--text-secondary)', flexShrink: 0 }}
        >
          {config.icon}
        </span>
        <div style={{ flex: 1, display: 'flex', flexDirection: 'column', gap: '0.125rem', minWidth: 0 }}>
          <span style={{ fontSize: '0.9rem', fontWeight: 500, color: 'var(--text-primary)' }}>{config.label}</span>
          <span style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>{config.description}</span>
        </div>
      </label>
    </div>
  );
}

// Sortable item for failed stream category ordering (no checkbox, always active)
function SortableFailedCategoryItem({
  id,
  index,
}: {
  id: FailedStreamCategory;
  index: number;
}) {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id });

  const config = FAILED_CATEGORY_CONFIG[id];

  const containerStyle: React.CSSProperties = {
    transform: CSS.Transform.toString(transform),
    transition,
    display: 'flex',
    alignItems: 'center',
    gap: '0.75rem',
    padding: '0.75rem 1rem',
    backgroundColor: 'var(--input-bg)',
    border: '1px solid var(--border-primary)',
    borderRadius: '6px',
    opacity: isDragging ? 0.5 : 1,
    boxShadow: isDragging ? '0 4px 12px rgba(0, 0, 0, 0.3)' : undefined,
  };

  return (
    <div ref={setNodeRef} style={containerStyle}>
      <span
        {...attributes}
        {...listeners}
        style={{
          display: 'flex',
          alignItems: 'center',
          cursor: 'grab',
          color: 'var(--text-muted)',
          touchAction: 'none',
        }}
      >
        <span className="material-icons" style={{ fontSize: '20px' }}>drag_indicator</span>
      </span>
      <span
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          width: '24px',
          height: '24px',
          borderRadius: '50%',
          backgroundColor: 'var(--text-muted, #6b7280)',
          color: 'var(--bg-primary, #1e1e23)',
          fontSize: '0.75rem',
          fontWeight: 600,
          flexShrink: 0,
          lineHeight: 1,
        }}
      >
        {index + 1}
      </span>
      <span className="material-icons" style={{ fontSize: '20px', color: 'var(--text-secondary)', flexShrink: 0 }}>
        {config.icon}
      </span>
      <div style={{ flex: 1, display: 'flex', flexDirection: 'column', gap: '0.125rem', minWidth: 0 }}>
        <span style={{ fontSize: '0.9rem', fontWeight: 500, color: 'var(--text-primary)' }}>{config.label}</span>
        <span style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>{config.description}</span>
      </div>
    </div>
  );
}

/**
 * The M3U Digest page's sections, in render order. Single authority for both
 * the loading placeholders and the loaded cards, so the Settings section rail
 * is complete from first paint and its anchor ids never move (see
 * settings/SettingsSectionHeader.tsx; bead enhancedchannelmanager-b32co).
 *
 * "Last Digest" is always listed (policy decision of 2026-11-29, bead ue130): before
 * any digest has been sent the section says so in words instead of vanishing
 * from the rail.
 */
const M3U_DIGEST_SECTIONS = {
  notifications: { icon: 'notifications', label: 'Digest Notifications' },
  frequency: { icon: 'schedule', label: 'Frequency' },
  contentFilters: { icon: 'filter_list', label: 'Content Filters' },
  accountFilter: { icon: 'checklist', label: 'Account Filter' },
  includePatterns: { icon: 'playlist_add_check', label: 'Include Patterns' },
  excludePatterns: { icon: 'filter_alt', label: 'Exclude Patterns' },
  emailRecipients: { icon: 'mail', label: 'Email Recipients' },
  discord: { icon: 'forum', label: 'Discord Notification' },
  webhook: { icon: 'webhook', label: 'Webhook Notification' },
  lastDigest: { icon: 'history', label: 'Last Digest' },
} as const satisfies Record<string, SettingsSectionMeta>;

const M3U_DIGEST_ALWAYS_PRESENT: readonly SettingsSectionMeta[] = [
  M3U_DIGEST_SECTIONS.notifications,
  M3U_DIGEST_SECTIONS.frequency,
  M3U_DIGEST_SECTIONS.contentFilters,
  M3U_DIGEST_SECTIONS.accountFilter,
  M3U_DIGEST_SECTIONS.includePatterns,
  M3U_DIGEST_SECTIONS.excludePatterns,
  M3U_DIGEST_SECTIONS.emailRecipients,
  M3U_DIGEST_SECTIONS.discord,
  M3U_DIGEST_SECTIONS.webhook,
  M3U_DIGEST_SECTIONS.lastDigest,
];

interface SettingsTabProps {
  onSaved: () => void;
  onThemeChange?: (theme: Theme) => void;
  channelProfiles?: ChannelProfile[];
  onProbeComplete?: () => void;
  initialSettingsPage?: SettingsPage | null;
  onSettingsPageChange?: (page: SettingsPage) => void;
}

import type { SettingsPage } from '../../hooks';
import { useServerDataInvalidation } from '../../hooks/useServerDataInvalidation';

export function SettingsTab({ onSaved, onThemeChange, channelProfiles = [], onProbeComplete, initialSettingsPage, onSettingsPageChange }: SettingsTabProps) {
  const [activePage, setActivePageInternal] = useState<SettingsPage>(initialSettingsPage || 'general');
  const settingsContentRef = useRef<HTMLDivElement>(null);
  const [hasPendingChanges, setHasPendingChanges] = useState(false);
  const [saveFeedback, setSaveFeedback] = useState<'idle' | 'success' | 'error' | 'revert-error'>('idle');
  const [settingsBaselineVersion, setSettingsBaselineVersion] = useState(0);
  const [settingsLoading, setSettingsLoading] = useState(true);
  const pendingSettingsLoadsRef = useRef(0);
  const settingsLoadGenerationRef = useRef(0);
  const [settingsLoadError, setSettingsLoadError] = useState(false);
  const settingsInitialized = settingsBaselineVersion > 0;
  const baselineSignatureRef = useRef<string | null>(null);
  const adoptNextSignatureRef = useRef(false);
  const auditedLongSettingsPages: ReadonlySet<SettingsPage> = new Set([
    'general', 'channel-defaults', 'appearance', 'email',
    'integrations', 'channel-pipeline', 'maintenance',
  ]);
  const supportsPageSave = auditedLongSettingsPages.has(activePage);
  const usesSharedSettings = supportsPageSave || activePage === 'normalization';
  // Reset scroll position when navigating between Settings sub-pages — the
  // content pane otherwise preserves scrollTop from the previously viewed
  // sub-page, landing mid-page and burying top-of-page warnings (bead 09x38.11).
  useScrollTopReset(settingsContentRef, activePage);

  // Wrap setActivePage to also notify parent for hash routing
  const setActivePage = (page: SettingsPage) => {
    if (onSettingsPageChange) {
      onSettingsPageChange(page);
    } else {
      setActivePageInternal(page);
    }
  };

  // Sync with external initialSettingsPage changes (e.g., browser back/forward)
  useEffect(() => {
    const nextPage = initialSettingsPage || 'general';
    if (nextPage !== activePage) {
      setActivePageInternal(nextPage);
    }
    // Only re-run when initialSettingsPage changes, not activePage
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialSettingsPage]);
  const notifications = useNotifications();
  const { user } = useAuth();
  // bead enhancedchannelmanager-9kwzp.10: "may act as admin", the same
  // predicate BackupRestoreSection is given. `user` is null on an
  // auth-disabled or setup-incomplete instance, where every gate this bead
  // added no-ops, so null must read as PERMITTED rather than as denied.
  // (`user?.is_admin ?? false` would wrongly lock a single-operator install
  // out of its own settings.) ProtectedRoute renders a spinner until the auth
  // check settles, so this tab never mounts with an unresolved user.
  const isAdminUser = !user || user.is_admin;
  // bead enhancedchannelmanager-69z37: every field this tab saves through
  // POST /api/settings is install-wide, so the backend refuses a non-admin
  // change to any of them. A non-admin sees those fields read-only.
  const sharedFieldsLocked = settingsLoading || !settingsInitialized || !isAdminUser;
  const restartToastIdRef = useRef<string | null>(null);

  useEffect(() => {
    const beforeUnload = (event: BeforeUnloadEvent) => {
      if (!hasPendingChanges) return;
      event.preventDefault();
      event.returnValue = '';
    };
    const protectRouteNavigation = (event: Event) => {
      if (!hasPendingChanges) return;
      if (!window.confirm('Discard unsaved settings and leave this page?')) {
        event.preventDefault();
      } else {
        setHasPendingChanges(false);
        void loadSettings().catch(() => {
          // Navigation proceeds after explicit confirmation. A destination
          // that keeps Settings mounted will retain its current values if the
          // refresh fails and become dirty again on the next mutation.
        });
      }
    };
    window.addEventListener('beforeunload', beforeUnload);
    window.addEventListener('ecm:before-route-change', protectRouteNavigation);
    return () => {
      window.removeEventListener('beforeunload', beforeUnload);
      window.removeEventListener('ecm:before-route-change', protectRouteNavigation);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- listener lifecycle is owned by `hasPendingChanges`; `loadSettings` is called from inside the confirm branch of the handler, so its identity must not re-arm and re-remove these two window listeners on every render
  }, [hasPendingChanges]);

  useEffect(() => {
    if (!hasPendingChanges) return;
    requestAnimationFrame(() => {
      const container = settingsContentRef.current;
      const focused = document.activeElement as HTMLElement | null;
      const pending = container?.querySelector<HTMLElement>('.settings-pending-actions');
      if (!container || !focused || !container.contains(focused) || !pending) return;
      const overlap = focused.getBoundingClientRect().bottom - pending.getBoundingClientRect().top;
      if (overlap >= 0) container.scrollTop += overlap + 12;
    });
  }, [hasPendingChanges]);

  // Listen for restart events from NotificationCenter to dismiss the restart toast
  useEffect(() => {
    const handleServicesRestarted = () => {
      if (restartToastIdRef.current) {
        notifications.dismiss(restartToastIdRef.current);
        restartToastIdRef.current = null;
      }
    };
    window.addEventListener('services-restarted', handleServicesRestarted);
    return () => window.removeEventListener('services-restarted', handleServicesRestarted);
  }, [notifications]);

  // Mount-only: deps must stay [] — setActivePage triggers a route change, which re-renders, which would re-run this effect into an infinite loop.
  // This is the effect that makes a stranded intent expensive: it redirects the
  // operator's chosen settings page on EVERY mount until the entry is removed,
  // which is why the Edit Mode guard clears it when it cancels the navigation
  // that stored it (bead enhancedchannelmanager-6fi7p).
  useEffect(() => {
    const pending = sessionStorage.getItem(OPEN_TASK_EDITOR_STORAGE_KEY);
    if (pending) {
      setActivePage('scheduled-tasks');
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Connection settings
  const [url, setUrl] = useState('');
  const [authMethod, setAuthMethod] = useState<'password' | 'api_key'>('password');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [apiKeyConfigured, setApiKeyConfigured] = useState(false);

  // Channel defaults
  const [autoRenameChannelNumber, setAutoRenameChannelNumber] = useState(false);
  const [includeChannelNumberInName, setIncludeChannelNumberInName] = useState(false);
  const [channelNumberSeparator, setChannelNumberSeparator] = useState('-');
  const [removeCountryPrefix, setRemoveCountryPrefix] = useState(false);
  const [includeCountryInName, setIncludeCountryInName] = useState(false);
  const [countrySeparator, setCountrySeparator] = useState('|');
  const [timezonePreference, setTimezonePreference] = useState('both');
  const [defaultChannelProfileIds, setDefaultChannelProfileIds] = useState<number[]>([]);
  const [epgAutoMatchThreshold, setEpgAutoMatchThreshold] = useState(80);
  const [customNetworkPrefixes, setCustomNetworkPrefixes] = useState<string[]>([]);
  const [customNetworkSuffixes, setCustomNetworkSuffixes] = useState<string[]>([]);
  const [normalizeOnChannelCreate, setNormalizeOnChannelCreate] = useState(false);
  // Dedup settings (BD-K / bd-ugzn4, ADR-008 §D2). UI stores as integer percent (60-100);
  // converted to float (0.60-1.00) on save and back to integer percent on load.
  const [dedupThreshold, setDedupThreshold] = useState(80);
  const [dedupM3uToastSuppressed, setDedupM3uToastSuppressed] = useState(false);

  // Emby integration (bd-8wc6q, epic bd-2cenq). The api_key form-state is
  // populated from operator input only — the backend never returns the key,
  // only ``embyApiKeyConfigured``. On save, an empty key is omitted from
  // the request body to honor the preserve-on-omit contract.
  const [embyEnabled, setEmbyEnabled] = useState(false);
  const [embyBaseUrl, setEmbyBaseUrl] = useState('');
  const [embyApiKey, setEmbyApiKey] = useState('');
  const [embyApiKeyConfigured, setEmbyApiKeyConfigured] = useState(false);
  // Test-connection inline state. ``status`` controls the inline message:
  //   'idle' — no test attempted this session
  //   'testing' — request in flight
  //   'success' — last test succeeded
  //   'error' — last test failed; ``message`` carries the operator-facing string
  const [embyTestStatus, setEmbyTestStatus] = useState<'idle' | 'testing' | 'success' | 'error'>('idle');
  const [embyTestMessage, setEmbyTestMessage] = useState('');

  // Clear Emby Logos (GH #475, bd-v9tp7). Per-type checkboxes default to all
  // three so the common "flush everything" case is one click. ``status``
  // drives the inline message the same way the test-connection block does.
  const [embyClearLogoTypes, setEmbyClearLogoTypes] = useState<Record<api.EmbyLogoType, boolean>>({
    Primary: true,
    LogoLight: true,
    LogoLightColor: true,
  });
  const [embyClearStatus, setEmbyClearStatus] = useState<'idle' | 'running' | 'success' | 'error'>('idle');
  const [embyClearMessage, setEmbyClearMessage] = useState('');

  // Plex integration (bd-r5f0c.5 / W5). plex_token uses preserve-on-omit.
  const [plexEnabled, setPlexEnabled] = useState(false);
  const [plexBaseUrl, setPlexBaseUrl] = useState('');
  const [plexToken, setPlexToken] = useState('');
  const [plexTokenConfigured, setPlexTokenConfigured] = useState(false);
  const [plexTestStatus, setPlexTestStatus] = useState<'idle' | 'testing' | 'success' | 'error'>('idle');
  const [plexTestMessage, setPlexTestMessage] = useState('');
  // bd-r5f0c.15 / W15: controls "How to find your Plex token" discovery modal
  const [showPlexTokenHelp, setShowPlexTokenHelp] = useState(false);

  // Jellyfin integration (bd-r5f0c.5 / W5). jellyfin_api_key uses preserve-on-omit.
  const [jellyfinEnabled, setJellyfinEnabled] = useState(false);
  const [jellyfinBaseUrl, setJellyfinBaseUrl] = useState('');
  const [jellyfinApiKey, setJellyfinApiKey] = useState('');
  const [jellyfinApiKeyConfigured, setJellyfinApiKeyConfigured] = useState(false);
  const [jellyfinTestStatus, setJellyfinTestStatus] = useState<'idle' | 'testing' | 'success' | 'error'>('idle');
  const [jellyfinTestMessage, setJellyfinTestMessage] = useState('');

  // bd-mlcla: trusted media/proxy networks (CIDRs or bare IPs). Edited as a
  // newline/comma-separated textarea; used ONLY to rank media-server
  // attribution candidates, never to gate.
  const [trustedMediaNetworks, setTrustedMediaNetworks] = useState<string[]>([]);

  const [streamSortPriority, setStreamSortPriority] = useState<SortCriterion[]>(['resolution', 'bitrate', 'framerate', 'video_codec', 'm3u_priority', 'audio_channels', 'custom_streams', 'catchup']);
  const [streamSortEnabled, setStreamSortEnabled] = useState<SortEnabledMap>({ resolution: true, bitrate: true, framerate: true, video_codec: false, m3u_priority: false, audio_channels: false, custom_streams: false, catchup: false });
  const [streamSortStrategy, setStreamSortStrategy] = useState<StreamSortStrategy>('priority');
  const [streamSortTieOrder, setStreamSortTieOrder] = useState<StreamSortTieOrder>('current_order');
  const [streamSortPointRules, setStreamSortPointRules] = useState<StreamSortPointRule[]>([]);
  const [streamSortPointRulesDirty, setStreamSortPointRulesDirty] = useState(false);
  const streamSortPointRulesRevisionRef = useRef(0);
  const [pointRuleFocusRequest, setPointRuleFocusRequest] = useState(0);
  const pointRulesEditorRef = useRef<HTMLDivElement>(null);
  const [m3uAccountPriorities, setM3uAccountPriorities] = useState<Record<string, number>>({});
  const [deprioritizeFailedStreams, setDeprioritizeFailedStreams] = useState(true);
  const [deprioritizeBlackScreen, setDeprioritizeBlackScreen] = useState(true);
  const [deprioritizeLowFps, setDeprioritizeLowFps] = useState(true);
  const [deprioritizeLowBitrate, setDeprioritizeLowBitrate] = useState(false);
  const [deprioritizeUnstable, setDeprioritizeUnstable] = useState(false);
  const [deprioritizeStalled, setDeprioritizeStalled] = useState(false);
  const [failedStreamSortOrder, setFailedStreamSortOrder] = useState<FailedStreamCategory[]>(DEFAULT_FAILED_STREAM_ORDER);
  const [strikeThreshold, setStrikeThreshold] = useState(3);

  // Reorder mode gates the Smart Sort Priority DndContexts. @dnd-kit's
  // useRect() attaches a MutationObserver to document.body for every mounted
  // DndContext; we only mount when the user is actively reordering (gh #207).
  // One toggle gates both the streamSortPriority list and the
  // failedStreamSortOrder list since they live in the same section.
  const [isSortPriorityReorderMode, setIsSortPriorityReorderMode] = useState(false);

  // Appearance settings
  const [showStreamUrls, setShowStreamUrls] = useState(true);
  const [hideAutoSyncGroups, setHideAutoSyncGroups] = useState(false);
  // bd-dgs64 (GH #591): opt out of the M3UGroupsModal single-owner auto-sync
  // guard. Admin-only install-wide toggle (duplicate-channel risk), default false.
  const [allowMultiProviderAutoSync, setAllowMultiProviderAutoSync] = useState(false);
  const [hideUngroupedStreams, setHideUngroupedStreams] = useState(true);
  const [hideEpgUrls, setHideEpgUrls] = useState(false);
  const [hideM3uUrls, setHideM3uUrls] = useState(false);
  const [gracenoteConflictMode, setGracenoteConflictMode] = useState<GracenoteConflictMode>('ask');
  const [theme, setTheme] = useState<Theme>('dark');
  const [dateFormat, setDateFormat] = useState<DateFormatPref>('auto');
  const [vlcOpenBehavior, setVlcOpenBehavior] = useState<'protocol_only' | 'm3u_fallback' | 'm3u_only'>('m3u_fallback');
  const [streamPreviewMode, setStreamPreviewMode] = useState<StreamPreviewMode>('passthrough');
  const [streamUserAgent, setStreamUserAgent] = useState<StreamUserAgent>('dispatcharr');

  // Stats settings
  const [statsPollInterval, setStatsPollInterval] = useState(10);
  const [userTimezone, setUserTimezone] = useState('');

  // Log level settings
  const [backendLogLevel, setBackendLogLevel] = useState('INFO');
  const [frontendLogLevel, setFrontendLogLevel] = useState('INFO');
  const [debugBundleLoading, setDebugBundleLoading] = useState(false);

  const handleDownloadDebugBundle = async () => {
    setDebugBundleLoading(true);
    try {
      const { blob, filename } = await channelPipelineApi.generateAndFetchDebugBundle();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      notifications.success('Debug bundle downloaded', 'Logging');
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to generate debug bundle', 'Logging');
    } finally {
      setDebugBundleLoading(false);
    }
  };

  // Auto-creation exclusion settings
  const [channelPipelineExcludedTerms, setChannelPipelineExcludedTerms] = useState<string[]>([]);
  const [newExcludedTermInput, setNewExcludedTermInput] = useState('');
  const [channelPipelineExcludedGroups, setChannelPipelineExcludedGroups] = useState<string[]>([]);
  const [availableStreamGroups, setAvailableStreamGroups] = useState<string[]>([]);
  const [selectedExcludeGroup, setSelectedExcludeGroup] = useState('');
  const [channelPipelineExcludeAutoSyncGroups, setChannelPipelineExcludeAutoSyncGroups] = useState(false);
  // GH #473 channel pipeline OOM safety-valve caps (skg35). Admin-only on save;
  // 0 disables. Default 500 matches the backend.
  const [maxAutoCreatedChannelsPerRun, setMaxAutoCreatedChannelsPerRun] = useState(500);
  const [maxChannelPipelineLogEntries, setMaxChannelPipelineLogEntries] = useState(500);

  // M3U Digest settings
  const [digestSettings, setDigestSettings] = useState<M3UDigestSettings | null>(null);
  const [digestLoading, setDigestLoading] = useState(false);
  // Latches after a failed load so the activation effect below stops
  // re-issuing request batches; cleared only by an explicit Retry
  // (bead enhancedchannelmanager-fi3dq).
  const [digestError, setDigestError] = useState<string | null>(null);
  const [digestSaving, setDigestSaving] = useState(false);
  // M3U accounts for the digest notification account-filter picker (GH #496)
  const [digestM3uAccounts, setDigestM3uAccounts] = useState<{ id: number; name: string }[]>([]);

  // Canonical public origin for links ECM emails out (bead qsqfv)
  const [publicBaseUrl, setPublicBaseUrl] = useState('');
  // Shared SMTP (Email) settings
  const [smtpHost, setSmtpHost] = useState('');
  const [smtpPort, setSmtpPort] = useState(587);
  const [smtpUser, setSmtpUser] = useState('');
  const [smtpPassword, setSmtpPassword] = useState('');
  const [smtpFromEmail, setSmtpFromEmail] = useState('');
  const [smtpFromName, setSmtpFromName] = useState('ECM Alerts');
  const [smtpUseTls, setSmtpUseTls] = useState(true);
  const [smtpUseSsl, setSmtpUseSsl] = useState(false);
  const [smtpConfigured, setSmtpConfigured] = useState(false);
  // Bead ivxuv: whether a password is stored (never the password), and the
  // saved host. A stored secret is only sent to its saved address, so a new
  // SMTP host or media server base URL needs the secret typed again.
  const [smtpPasswordConfigured, setSmtpPasswordConfigured] = useState(false);
  const [savedSecretDestinations, setSavedSecretDestinations] = useState({
    smtpHost: '', embyBaseUrl: '', plexBaseUrl: '', jellyfinBaseUrl: '',
    // Bead sx6mj: whether the saved SMTP security mode is TLS or SSL, and the
    // saved port.
    smtpEncrypted: true,
    smtpPort: 587,
  });
  const [smtpTestEmail, setSmtpTestEmail] = useState('');
  const [smtpTesting, setSmtpTesting] = useState(false);
  const [smtpAlertMethodId, setSmtpAlertMethodId] = useState<number | null>(null);
  const [smtpAlertRecipients, setSmtpAlertRecipients] = useState('');
  const [smtpAlertRecipientsLoading, setSmtpAlertRecipientsLoading] = useState(false);
  const [smtpAlertRecipientsSaving, setSmtpAlertRecipientsSaving] = useState(false);
  const [smtpAlertRecipientsError, setSmtpAlertRecipientsError] = useState<string | null>(null);
  const [smtpAlertRecipientsLastSavedAt, setSmtpAlertRecipientsLastSavedAt] = useState<Date | null>(null);
  const [smtpAlertRecipientsFlashState, setSmtpAlertRecipientsFlashState] = useState<'success' | null>(null);
  const [smtpAlertRecipientsPersisted, setSmtpAlertRecipientsPersisted] = useState<{
    methodId: number | null;
    recipients: string;
  }>({
    methodId: null,
    recipients: '',
  });

  // Whether an enabled Discord alert method exists (GH #1026). The M3U digest
  // posts to the first one, so its Discord toggle is gated on this. Seeded
  // from GET /api/settings, then kept current from the Alert Methods list so
  // adding or disabling a Discord destination updates the digest page without
  // a reload.
  const [discordConfigured, setDiscordConfigured] = useState(false);
  // The same for generic webhooks, which the digest can also go to (0m06f.7.2).
  const [webhookConfigured, setWebhookConfigured] = useState(false);
  const handleAlertMethodsChanged = useCallback((methods: api.AlertMethod[]) => {
    setDiscordConfigured(methods.some((m) => m.method_type === 'discord' && m.enabled));
    setWebhookConfigured(methods.some((m) => m.method_type === 'webhook' && m.enabled));
  }, []);

  // Stream probe settings (scheduled probing is controlled by Task Engine)
  const [streamProbeTimeout, setStreamProbeTimeout] = useState(30);
  const [useResdetForResolution, setUseResdetForResolution] = useState(false);
  const [bitrateSampleDuration, setBitrateSampleDuration] = useState(10);
  const [parallelProbingEnabled, setParallelProbingEnabled] = useState(true);
  const [maxConcurrentProbes, setMaxConcurrentProbes] = useState(8);
  const [probeCapacityWaitTimeout, setProbeCapacityWaitTimeout] = useState(300);
  const [profileDistributionStrategy, setProfileDistributionStrategy] = useState('fill_first');
  const [skipRecentlyProbedHours, setSkipRecentlyProbedHours] = useState(0);
  const [refreshM3usBeforeProbe, setRefreshM3usBeforeProbe] = useState(true);
  const [autoReorderAfterProbe, setAutoReorderAfterProbe] = useState(false);
  const [pushStreamStatsToDispatcharr, setPushStreamStatsToDispatcharr] = useState(false);
  const [probeRetryCount, setProbeRetryCount] = useState(1);
  const [probeRetryDelay, setProbeRetryDelay] = useState(2);
  const [blackScreenDetectionEnabled, setBlackScreenDetectionEnabled] = useState(false);
  const [blackScreenSampleDuration, setBlackScreenSampleDuration] = useState(5);
  const [lowFpsThreshold, setLowFpsThreshold] = useState(20);
  const [lowBitrateThreshold, setLowBitrateThreshold] = useState(1.0);
  const [playbackReconnectThreshold, setPlaybackReconnectThreshold] = useState(4);
  const [playbackStartFailureThreshold, setPlaybackStartFailureThreshold] = useState(2);
  const [streamFetchPageLimit, setStreamFetchPageLimit] = useState(200);
  const [probingAll, setProbingAll] = useState(false);
  const [probeProgress, setProbeProgress] = useState<{
    in_progress: boolean;
    total: number;
    current: number;
    status: string;
    deferred_reason?: string | null;
    current_stream: string;
    success_count: number;
    failed_count: number;
    skipped_count: number;
    black_screen_count: number;
    low_fps_count: number;
    low_bitrate_count?: number;
    percentage: number;
    rate_limited?: boolean;
    rate_limited_hosts?: Array<{ host: string; backoff_remaining: number; consecutive_429s: number }>;
    max_backoff_remaining?: number;
  } | null>(null);
  const [showProbeResultsModal, setShowProbeResultsModal] = useState(false);
  const [probeResultsType, setProbeResultsType] = useState<'success' | 'failed' | 'skipped' | 'black_screen' | 'low_fps' | 'low_bitrate'>('success');
  const [probeResults, setProbeResults] = useState<{
    success_streams: Array<{ id: number; name: string; url?: string }>;
    failed_streams: Array<{ id: number; name: string; url?: string; error?: string }>;
    skipped_streams: Array<{ id: number; name: string; url?: string; reason?: string }>;
    black_screen_streams: Array<{ id: number; name: string; url?: string }>;
    low_fps_streams: Array<{ id: number; name: string; url?: string }>;
    low_bitrate_streams?: Array<{ id: number; name: string; url?: string }>;
    success_count: number;
    failed_count: number;
    skipped_count: number;
    black_screen_count: number;
    low_fps_count: number;
    low_bitrate_count?: number;
  } | null>(null);
  const [probeHistory, setProbeHistory] = useState<ProbeHistoryEntry[]>([]);
  // Distinguishes "no runs" from "not fetched yet" / "fetch failed" so the
  // empty text is never a false claim (bead enhancedchannelmanager-ue130).
  const [probeHistoryStatus, setProbeHistoryStatus] = useState<'loading' | 'loaded' | 'error'>('loading');
  const [showReorderModal, setShowReorderModal] = useState(false);
  const [reorderData, setReorderData] = useState<ProbeHistoryEntry['reordered_channels'] | null>(null);
  const [reorderSortConfig, setReorderSortConfig] = useState<ProbeHistoryEntry['sort_config'] | null>(null);
  const { titleId: probeResultsTitleId, containerRef: probeResultsContainerRef } = useOwnedDialog(showProbeResultsModal);
  const { titleId: reorderTitleId, containerRef: reorderContainerRef } = useOwnedDialog(showReorderModal);
  const [copiedUrl, setCopiedUrl] = useState<string | null>(null);
  // M3U accounts for guidance on max concurrent probes
  const [m3uAccountsMaxStreams, setM3uAccountsMaxStreams] = useState<{ name: string; max_streams: number }[]>([]);
  const [hasMultipleProfiles, setHasMultipleProfiles] = useState(false);

  // Preserve settings not managed by this tab (to avoid overwriting them on save)
  const [linkedM3UAccounts, setLinkedM3UAccounts] = useState<number[][]>([]);

  // UI state
  const [loading, setLoading] = useState(false);

  // Maintenance state
  const [orphanedGroups, setOrphanedGroups] = useState<{ id: number; name: string; reason?: string }[]>([]);
  const [loadingOrphaned, setLoadingOrphaned] = useState(false);
  const [cleaningOrphaned, setCleaningOrphaned] = useState(false);
  const [showDeleteModal, setShowDeleteModal] = useState(false);
  const [showConnectionModal, setShowConnectionModal] = useState(false);
  const [resettingStats, setResettingStats] = useState(false);

  // Channel-groups diagnostic + with-streams views (enhancedchannelmanager-hq3de.b)
  // — read-only, alongside the orphaned/auto-created scans above.
  const [groupsDiagnostic, setGroupsDiagnostic] = useState<api.ChannelGroupsDiagnostic | null>(null);
  const [loadingGroupsDiagnostic, setLoadingGroupsDiagnostic] = useState(false);
  const [groupsWithStreams, setGroupsWithStreams] = useState<{ id: number; name: string }[] | null>(null);
  const [totalGroupsForStreams, setTotalGroupsForStreams] = useState(0);
  const [loadingGroupsWithStreams, setLoadingGroupsWithStreams] = useState(false);

  // Auto-created channels maintenance state
  const [autoCreatedGroups, setAutoCreatedGroups] = useState<api.AutoCreatedGroup[]>([]);
  const [totalAutoCreatedChannels, setTotalAutoCreatedChannels] = useState(0);
  const [loadingAutoCreated, setLoadingAutoCreated] = useState(false);
  const [selectedAutoCreatedGroups, setSelectedAutoCreatedGroups] = useState<Set<number>>(new Set());
  const [clearingAutoCreated, setClearingAutoCreated] = useState(false);

  // Strike rule state
  const [struckOutStreams, setStruckOutStreams] = useState<api.StruckOutStream[]>([]);
  const [loadingStruckOut, setLoadingStruckOut] = useState(false);
  const [removingStruckOut, setRemovingStruckOut] = useState(false);
  const [selectedStruckOut, setSelectedStruckOut] = useState<Set<number>>(new Set());
  const [struckOutScanned, setStruckOutScanned] = useState(false);

  // Stale streams state
  const [staleStreamDays, setStaleStreamDays] = useState(7);
  const [staleStreams, setStaleStreams] = useState<api.StaleStream[]>([]);
  const [loadingStaleStreams, setLoadingStaleStreams] = useState(false);
  const [probingStaleStreams, setProbingStaleStreams] = useState(false);
  const [selectedStaleStreams, setSelectedStaleStreams] = useState<Set<number>>(new Set());
  const [staleStreamsScanned, setStaleStreamsScanned] = useState(false);

  // Track original URL/username to detect if auth settings changed
  const [originalUrl, setOriginalUrl] = useState('');
  const [originalUsername, setOriginalUsername] = useState('');

  // Track original settings to detect if restart is needed
  const [originalPollInterval, setOriginalPollInterval] = useState(10);
  const [originalTimezone, setOriginalTimezone] = useState('');
  const [, setOriginalAutoReorder] = useState(false);
  const [, setOriginalRefreshM3usBeforeProbe] = useState(true);
  const [, setNeedsRestart] = useState(false);
  const [, setRestarting] = useState(false);

  // DnD sensors for sort priority
  // This inventory mirrors every value sent by handleSave. Comparing it to
  // the last successful load/save makes dirty state independent of DOM event
  // type (native inputs, portalled listboxes, buttons, and drag controls).
  const savePayloadSignature = JSON.stringify([
    url, authMethod, username, password, autoRenameChannelNumber,
    includeChannelNumberInName, channelNumberSeparator, removeCountryPrefix,
    includeCountryInName, countrySeparator, timezonePreference, showStreamUrls,
    hideAutoSyncGroups, allowMultiProviderAutoSync, hideUngroupedStreams,
    hideEpgUrls, hideM3uUrls, gracenoteConflictMode, theme, dateFormat,
    defaultChannelProfileIds, epgAutoMatchThreshold, customNetworkPrefixes,
    customNetworkSuffixes, normalizeOnChannelCreate, dedupThreshold,
    dedupM3uToastSuppressed, embyEnabled, embyBaseUrl, embyApiKey, plexEnabled,
    plexBaseUrl, plexToken, jellyfinEnabled, jellyfinBaseUrl, jellyfinApiKey,
    trustedMediaNetworks, statsPollInterval, userTimezone, backendLogLevel,
    frontendLogLevel, vlcOpenBehavior, streamPreviewMode, streamUserAgent, channelPipelineExcludedTerms,
    channelPipelineExcludedGroups, channelPipelineExcludeAutoSyncGroups,
    maxAutoCreatedChannelsPerRun, maxChannelPipelineLogEntries, linkedM3UAccounts,
    streamProbeTimeout, useResdetForResolution, bitrateSampleDuration, parallelProbingEnabled,
    maxConcurrentProbes, probeCapacityWaitTimeout, profileDistributionStrategy, skipRecentlyProbedHours,
    refreshM3usBeforeProbe, autoReorderAfterProbe, pushStreamStatsToDispatcharr,
    probeRetryCount, probeRetryDelay, blackScreenDetectionEnabled,
    blackScreenSampleDuration, lowFpsThreshold, streamFetchPageLimit,
    lowBitrateThreshold, deprioritizeLowBitrate,
    playbackReconnectThreshold, playbackStartFailureThreshold, deprioritizeUnstable,
    streamSortPriority, streamSortEnabled, streamSortStrategy, streamSortPointRules,
    streamSortTieOrder, m3uAccountPriorities,
    deprioritizeFailedStreams, deprioritizeBlackScreen, deprioritizeLowFps, deprioritizeStalled,
    failedStreamSortOrder, strikeThreshold, publicBaseUrl, smtpHost, smtpPort, smtpUser,
    smtpPassword, smtpFromEmail, smtpFromName, smtpUseTls, smtpUseSsl,
  ]);

  useEffect(() => {
    if (settingsBaselineVersion > 0) {
      baselineSignatureRef.current = savePayloadSignature;
      setHasPendingChanges(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settingsBaselineVersion]);

  useEffect(() => {
    if (adoptNextSignatureRef.current) {
      adoptNextSignatureRef.current = false;
      baselineSignatureRef.current = savePayloadSignature;
      setHasPendingChanges(false);
      return;
    }
    if (supportsPageSave && baselineSignatureRef.current !== null) {
      const changed = savePayloadSignature !== baselineSignatureRef.current;
      setHasPendingChanges(changed);
      if (changed) setSaveFeedback('idle');
    }
  }, [savePayloadSignature, supportsPageSave]);

  const sensors = useSensors(
    useSensor(PointerSensor),
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
    })
  );

  const handleSortPriorityDragEnd = (event: DragEndEvent) => {
    const { active, over } = event;
    if (over && active.id !== over.id) {
      setStreamSortPriority((items) => {
        const oldIndex = items.indexOf(active.id as SortCriterion);
        const newIndex = items.indexOf(over.id as SortCriterion);
        return arrayMove(items, oldIndex, newIndex);
      });
    }
  };

  const handleFailedOrderDragEnd = (event: DragEndEvent) => {
    const { active, over } = event;
    if (over && active.id !== over.id) {
      setFailedStreamSortOrder((items) => {
        const oldIndex = items.indexOf(active.id as FailedStreamCategory);
        const newIndex = items.indexOf(over.id as FailedStreamCategory);
        return arrayMove(items, oldIndex, newIndex);
      });
    }
  };

  const editPointRules = (update: (rules: StreamSortPointRule[]) => StreamSortPointRule[]) => {
    streamSortPointRulesRevisionRef.current += 1;
    setStreamSortPointRules(update);
    setStreamSortPointRulesDirty(true);
  };

  const updatePointRule = (index: number, changes: Partial<StreamSortPointRule>) => {
    editPointRules((rules) => rules.map((rule, ruleIndex) => (
      ruleIndex === index ? { ...rule, ...changes } : rule
    )));
  };

  const changePointRuleCriterion = (index: number, criterion: StreamSortPointCriterion) => {
    editPointRules((rules) => rules.map((rule, ruleIndex) => (
      ruleIndex === index ? { ...createPointRule(criterion), points: rule.points } : rule
    )));
  };

  const movePointRule = (index: number, direction: -1 | 1) => {
    editPointRules((rules) => arrayMove(rules, index, index + direction));
  };

  useEffect(() => {
    if (pointRuleFocusRequest > 0 && streamSortStrategy === 'points') {
      pointRulesEditorRef.current?.querySelector<HTMLElement>('[aria-invalid="true"]')?.focus();
    }
  }, [pointRuleFocusRequest, streamSortStrategy]);

  useEffect(() => {
    void loadSettings().catch(() => {
      // loadSettings exposes initial failure beside the disabled form.
    });
    loadProbeHistory();
    checkForOngoingProbe();
    loadM3UAccountsMaxStreams();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- initial page load, deliberately once per mount; `loadSettings` is rebuilt every render and ProtectedRoute renders a spinner until auth settles, so the `isAdminUser` it closes over is already final when this tab first mounts
  }, []);

  // Load M3U digest settings when that page is activated. The !digestError
  // guard is load-bearing: without it, a failed load (digestSettings still
  // null, digestLoading back to false) re-armed this effect into a tight
  // retry loop that spammed one error toast per attempt (bead fi3dq).
  useEffect(() => {
    if (activePage === 'm3u-digest' && !digestSettings && !digestLoading && !digestError) {
      loadDigestSettings();
    }
  }, [activePage, digestSettings, digestLoading, digestError]);

  // Load available stream groups when channel pipeline page is activated
  useEffect(() => {
    if (activePage === 'channel-pipeline' && availableStreamGroups.length === 0) {
      api.getStreamGroups().then(groups => {
        setAvailableStreamGroups(groups.map(g => g.name).sort((a, b) => a.localeCompare(b)));
      }).catch(() => {});
    }
    // The `length === 0` guard makes repeated activations safe even if
    // availableStreamGroups changes identity.
    // eslint-disable-next-line react-hooks/exhaustive-deps -- intentional: fetch only when first activated
  }, [activePage]);

  // Load M3U accounts to show guidance for max concurrent probes
  const loadM3UAccountsMaxStreams = async () => {
    try {
      const accounts = await api.getM3UAccounts();
      const maxStreamsList = accounts
        // The shared predicate, not max_streams, is what hides the internal
        // "custom" account (bead 6qvts): its max_streams is 0 only by accident.
        .filter(a => isActiveDisplayableM3UAccount(a) && a.max_streams > 0)
        .map(a => ({ name: a.name, max_streams: a.max_streams }));
      setM3uAccountsMaxStreams(maxStreamsList);
      setHasMultipleProfiles(accounts.some(a => a.is_active && a.profiles && a.profiles.length > 1));
    } catch (err) {
      logger.warn('Failed to load M3U accounts for max streams guidance', err);
    }
  };

  // Check if a probe is already in progress (e.g., when returning to Settings tab)
  const checkForOngoingProbe = async () => {
    try {
      const progress = await api.getProbeProgress();
      if (progress.in_progress) {
        // A probe is running - restore the progress state and start polling
        logger.info('Detected ongoing probe, resuming progress display');
        setProbeProgress(progress);
        setProbingAll(true);
      }
    } catch (err) {
      logger.warn('Failed to check for ongoing probe', err);
    }
  };

  // Periodically check for scheduled probes (runs even when probingAll is false)
  useEffect(() => {
    // Don't run this polling if we're already tracking a probe
    if (probingAll) {
      return;
    }

    const checkForScheduledProbe = async () => {
      try {
        const progress = await api.getProbeProgress();
        if (progress.in_progress) {
          // A scheduled probe started - show it in the UI
          logger.info('Detected scheduled probe starting, showing progress');
          setProbeProgress(progress);
          setProbingAll(true);
        }
      } catch {
        // Silently ignore errors - this is background polling
      }
    };

    // Check every 5 seconds for scheduled probes
    const interval = setInterval(checkForScheduledProbe, 5000);

    return () => {
      clearInterval(interval);
    };
  }, [probingAll]);

  // Poll for probe all streams progress (faster polling when actively probing)
  useEffect(() => {
    if (!probingAll) {
      return;
    }

    const pollProgress = async () => {
      try {
        const progress = await api.getProbeProgress();
        setProbeProgress(progress);

        // Stop polling when probe is complete
        if (!progress.in_progress) {
          setProbingAll(false);
          // Reload probe history when probe completes
          loadProbeHistory();
          // Notify parent to reload channels (auto-reorder may have changed stream order)
          onProbeComplete?.();
          if (progress.status === 'completed') {
            const skippedMsg = progress.skipped_count > 0 ? `, Skipped: ${progress.skipped_count}` : '';
            notifications.success(`Probe completed! ${progress.total} streams probed. Success: ${progress.success_count}, Failed: ${progress.failed_count}${skippedMsg}`, 'Stream Probe');
          } else if (progress.status === 'failed') {
            notifications.error('Probe failed', 'Stream Probe');
          } else if (progress.status === 'cancelled') {
            notifications.warning('Probe was cancelled', 'Stream Probe');
          } else if (progress.status === 'deferred') {
            notifications.warning(progress.deferred_reason || PROBE_DEFERRED_MESSAGE, 'Stream Probe Deferred');
          }
        }
      } catch (err) {
        logger.error('Failed to fetch probe progress:', err);
      }
    };

    // Poll immediately, then continue every second
    // Using immediate poll to catch fast probes that might complete quickly
    pollProgress();
    const interval = setInterval(pollProgress, 1000);

    return () => {
      clearInterval(interval);
    };
    // onProbeComplete is an optional parent callback; not including it is fine
    // since the polling shuts down on progress completion regardless.
    // eslint-disable-next-line react-hooks/exhaustive-deps -- polling lifecycle is owned by `probingAll`; parent callback identity doesn't need to restart polling
  }, [probingAll, notifications]);

  const loadProbeHistory = async () => {
    try {
      const history = await api.getProbeHistory();
      setProbeHistory(history);
      setProbeHistoryStatus('loaded');
    } catch (err) {
      logger.warn('Failed to load probe history', err);
      setProbeHistoryStatus('error');
    }
  };

  const loadSettings = async () => {
    const generation = ++settingsLoadGenerationRef.current;
    pendingSettingsLoadsRef.current += 1;
    setSettingsLoading(true);
    setSettingsLoadError(false);
    try {
      const settings = await api.getSettings();
      // Connection invalidation, retry and discard share this loader. Only
      // the latest invocation may publish at either asynchronous boundary.
      if (generation !== settingsLoadGenerationRef.current) return false;
      setUrl(settings.url);
      setAuthMethod(settings.auth_method || 'password');
      setUsername(settings.username);
      setOriginalUrl(settings.url);
      setOriginalUsername(settings.username);
      setPassword(''); // Never load password from server
      // bd-jmi1c (GH #273): prefer the canonical
      // ``dispatcharr_api_key_configured`` indicator; fall back to the
      // legacy alias so this bundle still works against an older backend.
      // Both fields are optional on the response type (bd-jmi1c P1-3 /
      // bd-46g4t), so the trailing ``?? false`` keeps the setter's
      // boolean contract when both are absent.
      setApiKeyConfigured(settings.dispatcharr_api_key_configured ?? settings.api_key_configured ?? false);
      setAutoRenameChannelNumber(settings.auto_rename_channel_number);
      setIncludeChannelNumberInName(settings.include_channel_number_in_name);
      setChannelNumberSeparator(settings.channel_number_separator);
      setRemoveCountryPrefix(settings.remove_country_prefix);
      setIncludeCountryInName(settings.include_country_in_name);
      setCountrySeparator(settings.country_separator);
      setTimezonePreference(settings.timezone_preference);
      setShowStreamUrls(settings.show_stream_urls);
      setHideAutoSyncGroups(settings.hide_auto_sync_groups);
      setAllowMultiProviderAutoSync(settings.allow_multi_provider_auto_sync ?? false);
      setHideUngroupedStreams(settings.hide_ungrouped_streams);
      setHideEpgUrls(settings.hide_epg_urls ?? false);
      setHideM3uUrls(settings.hide_m3u_urls ?? false);
      setGracenoteConflictMode(settings.gracenote_conflict_mode || 'ask');
      setTheme(settings.theme || 'dark');
      setDateFormat((settings.date_format as DateFormatPref) || 'auto');
      const vlcBehavior = settings.vlc_open_behavior as 'protocol_only' | 'm3u_fallback' | 'm3u_only';
      setVlcOpenBehavior(vlcBehavior || 'm3u_fallback');
      setStreamPreviewMode(settings.stream_preview_mode || 'passthrough');
      setStreamUserAgent(settings.stream_user_agent || 'dispatcharr');
      setChannelPipelineExcludedTerms(settings.auto_creation_excluded_terms ?? []);
      setChannelPipelineExcludedGroups(settings.auto_creation_excluded_groups ?? []);
      setChannelPipelineExcludeAutoSyncGroups(settings.auto_creation_exclude_auto_sync_groups ?? false);
      setMaxAutoCreatedChannelsPerRun(settings.max_auto_created_channels_per_run ?? 500);
      setMaxChannelPipelineLogEntries(settings.max_auto_creation_log_entries ?? 500);
      setDefaultChannelProfileIds(settings.default_channel_profile_ids);
      setEpgAutoMatchThreshold(settings.epg_auto_match_threshold ?? 80);
      setCustomNetworkPrefixes(settings.custom_network_prefixes ?? []);
      setCustomNetworkSuffixes(settings.custom_network_suffixes ?? []);
      setNormalizeOnChannelCreate(settings.normalize_on_channel_create ?? false);
      // Dedup settings: server stores as float (0.60-1.00), UI shows as integer percent (60-100).
      setDedupThreshold(Math.round((settings.dedup_threshold ?? 0.80) * 100));
      setDedupM3uToastSuppressed(settings.dedup_m3u_toast_suppressed ?? false);
      // Emby integration (bd-8wc6q). The API key itself is never returned —
      // only the configured indicator — so we leave the embyApiKey form
      // field blank on load. Operators re-enter the key only when rotating.
      setEmbyEnabled(settings.emby_enabled ?? false);
      setEmbyBaseUrl(settings.emby_base_url ?? '');
      setEmbyApiKey('');
      setEmbyApiKeyConfigured(settings.emby_api_key_configured ?? false);
      setEmbyTestStatus('idle');
      setEmbyTestMessage('');
      // Plex integration (bd-r5f0c.5 / W5)
      setPlexEnabled(settings.plex_enabled ?? false);
      setPlexBaseUrl(settings.plex_base_url ?? '');
      setPlexToken('');
      setPlexTokenConfigured(settings.plex_token_configured ?? false);
      setPlexTestStatus('idle');
      setPlexTestMessage('');
      // Jellyfin integration (bd-r5f0c.5 / W5)
      setJellyfinEnabled(settings.jellyfin_enabled ?? false);
      setJellyfinBaseUrl(settings.jellyfin_base_url ?? '');
      setJellyfinApiKey('');
      setJellyfinApiKeyConfigured(settings.jellyfin_api_key_configured ?? false);
      setJellyfinTestStatus('idle');
      setJellyfinTestMessage('');
      // bd-mlcla: trusted media/proxy networks (ranking hint only).
      setTrustedMediaNetworks(settings.trusted_media_networks ?? []);
      setStatsPollInterval(settings.stats_poll_interval ?? 10);
      setOriginalPollInterval(settings.stats_poll_interval ?? 10);
      setUserTimezone(settings.user_timezone ?? '');
      setOriginalTimezone(settings.user_timezone ?? '');
      setBackendLogLevel(settings.backend_log_level ?? 'INFO');
      const frontendLevel = settings.frontend_log_level ?? 'INFO';
      setFrontendLogLevel(frontendLevel);
      // Apply frontend log level immediately
      const frontendLogLevel = frontendLevel === 'WARNING' ? 'WARN' : frontendLevel;
      if (['DEBUG', 'INFO', 'WARN', 'ERROR'].includes(frontendLogLevel)) {
        logger.setLevel(frontendLogLevel as FrontendLogLevel);
      }
      setLinkedM3UAccounts(settings.linked_m3u_accounts ?? []);
      // Stream probe settings (scheduled probing is controlled by Task Engine)
      setStreamProbeTimeout(settings.stream_probe_timeout ?? 30);
      setUseResdetForResolution(settings.use_resdet_for_resolution ?? false);
      setBitrateSampleDuration(settings.bitrate_sample_duration ?? 10);
      setParallelProbingEnabled(settings.parallel_probing_enabled ?? true);
      setMaxConcurrentProbes(settings.max_concurrent_probes ?? 8);
      setProbeCapacityWaitTimeout(settings.probe_capacity_wait_timeout ?? 300);
      setProfileDistributionStrategy(settings.profile_distribution_strategy ?? 'fill_first');
      setSkipRecentlyProbedHours(settings.skip_recently_probed_hours ?? 0);
      setRefreshM3usBeforeProbe(settings.refresh_m3us_before_probe ?? true);
      setOriginalRefreshM3usBeforeProbe(settings.refresh_m3us_before_probe ?? true);
      setAutoReorderAfterProbe(settings.auto_reorder_after_probe ?? false);
      setOriginalAutoReorder(settings.auto_reorder_after_probe ?? false);
      setPushStreamStatsToDispatcharr(settings.push_stream_stats_to_dispatcharr ?? false);
      setProbeRetryCount(settings.probe_retry_count ?? 1);
      setProbeRetryDelay(settings.probe_retry_delay ?? 2);
      setBlackScreenDetectionEnabled(settings.black_screen_detection_enabled ?? false);
      setBlackScreenSampleDuration(settings.black_screen_sample_duration ?? 5);
      setLowFpsThreshold(settings.low_fps_threshold ?? 20);
      setLowBitrateThreshold(settings.low_bitrate_threshold ?? 1.0);
      setPlaybackReconnectThreshold(settings.playback_reconnect_threshold ?? 4);
      setPlaybackStartFailureThreshold(settings.playback_start_failure_threshold ?? 2);
      setStreamFetchPageLimit(settings.stream_fetch_page_limit ?? 200);
      // Merge saved criteria with any new criteria that may have been added in updates
      const merged = mergeSortCriteria(settings.stream_sort_priority, settings.stream_sort_enabled);
      setStreamSortPriority(merged.priority);
      setStreamSortEnabled(merged.enabled);
      setStreamSortStrategy(settings.stream_sort_strategy ?? 'priority');
      setStreamSortTieOrder(settings.stream_sort_tie_order ?? 'current_order');
      setStreamSortPointRules((settings.stream_sort_point_rules ?? []).map((rule) => ({ ...rule })));
      setStreamSortPointRulesDirty(false);
      setM3uAccountPriorities(settings.m3u_account_priorities ?? {});
      setDeprioritizeFailedStreams(settings.deprioritize_failed_streams ?? true);
      setDeprioritizeBlackScreen(settings.deprioritize_black_screen ?? true);
      setDeprioritizeLowFps(settings.deprioritize_low_fps ?? true);
      setDeprioritizeLowBitrate(settings.deprioritize_low_bitrate ?? false);
      setDeprioritizeUnstable(settings.deprioritize_unstable ?? false);
      setDeprioritizeStalled(settings.deprioritize_stalled ?? false);
      const failedOrder = settings.failed_stream_sort_order ?? DEFAULT_FAILED_STREAM_ORDER;
      const withHealth = APPENDED_FAILED_STREAM_CATEGORIES.reduce(
        (order, category) => (order.includes(category) ? order : [...order, category]), failedOrder);
      setFailedStreamSortOrder(withHealth);
      setStrikeThreshold(settings.strike_threshold ?? 3);
      setPublicBaseUrl(settings.public_base_url ?? '');
      // Shared SMTP settings
      setSmtpHost(settings.smtp_host ?? '');
      setSmtpPort(settings.smtp_port ?? 587);
      setSmtpUser(settings.smtp_user ?? '');
      setSmtpPassword(''); // Never load password from server
      setSmtpFromEmail(settings.smtp_from_email ?? '');
      setSmtpFromName(settings.smtp_from_name ?? 'ECM Alerts');
      setSmtpUseTls(settings.smtp_use_tls ?? true);
      setSmtpUseSsl(settings.smtp_use_ssl ?? false);
      setSmtpConfigured(settings.smtp_configured ?? false);
      setSmtpPasswordConfigured(settings.smtp_password_configured ?? false);
      setSavedSecretDestinations({
        smtpHost: settings.smtp_host ?? '',
        smtpEncrypted: (settings.smtp_use_tls ?? true) || (settings.smtp_use_ssl ?? false),
        smtpPort: settings.smtp_port ?? 587,
        embyBaseUrl: settings.emby_base_url ?? '',
        plexBaseUrl: settings.plex_base_url ?? '',
        jellyfinBaseUrl: settings.jellyfin_base_url ?? '',
      });
      setDiscordConfigured(settings.discord_configured ?? false);
      setWebhookConfigured(settings.webhook_configured ?? false);
      setNeedsRestart(false);

      // Load SMTP alert recipients from Alert Methods (used by task email alerts).
      //
      // bead enhancedchannelmanager-9kwzp.10 item 4: GET /api/alert-methods is
      // human-admin now, because its response carries every method's `config`
      // in clear (webhook URL, bot token, SMTP password). A non-admin must not
      // fire the request at all: it is a guaranteed 403 on every Settings load,
      // and the catch below would leave the persisted-recipients baseline
      // holding whatever a previous admin session left in it. Clear the state
      // explicitly instead, so the control renders as empty and read-only.
      if (!isAdminUser) {
        setSmtpAlertMethodId(null);
        setSmtpAlertRecipients('');
        setSmtpAlertRecipientsPersisted({ methodId: null, recipients: '' });
        setSmtpAlertRecipientsLoading(false);
        setSettingsBaselineVersion((version) => version + 1);
        return true;
      }
      setSmtpAlertRecipientsLoading(true);
      try {
        const extractToEmails = (config: Record<string, unknown>): string | null => {
          const raw = config.to_emails;
          if (Array.isArray(raw)) {
            const parts = raw.filter((v): v is string => typeof v === 'string').map(s => s.trim()).filter(Boolean);
            return parts.length ? parts.join(', ') : '';
          }
          if (typeof raw === 'string') return raw;
          return null;
        };

        const methods = await api.listAlertMethods();
        if (generation !== settingsLoadGenerationRef.current) return false;
        const smtpMethod = methods.find(m => m.method_type === 'smtp' && m.name === 'Email') ?? methods.find(m => m.method_type === 'smtp');
        if (smtpMethod) {
          setSmtpAlertMethodId(smtpMethod.id);
          const recipients = extractToEmails(smtpMethod.config);
          const persisted = recipients ?? '';
          setSmtpAlertRecipients(persisted);
          setSmtpAlertRecipientsPersisted({ methodId: smtpMethod.id, recipients: persisted });
        } else {
          setSmtpAlertMethodId(null);
          setSmtpAlertRecipients('');
          setSmtpAlertRecipientsPersisted({ methodId: null, recipients: '' });
        }
      } catch (err) {
        if (generation !== settingsLoadGenerationRef.current) return false;
        logger.warn('Failed to load alert methods (SMTP recipients)', err);
      }
      setSettingsBaselineVersion((version) => version + 1);
      return true;
    } catch (err) {
      if (generation !== settingsLoadGenerationRef.current) return false;
      setSettingsLoadError(true);
      logger.error('Failed to load settings:', err);
      throw err;
    } finally {
      // The newest GET may fail before reaching the recipient read. It still
      // owns settlement of a recipient spinner inherited from an older load.
      if (generation === settingsLoadGenerationRef.current) setSmtpAlertRecipientsLoading(false);
      // Keep the shared readiness gate closed until overlapping loads settle;
      // superseded completions cannot adopt a baseline or change load errors.
      pendingSettingsLoadsRef.current -= 1;
      if (pendingSettingsLoadsRef.current === 0) setSettingsLoading(false);
    }
  };

  // The Dispatcharr connection can be saved from a modal this tab does not
  // own — App opens its own copy of SettingsModal on a first run, and that
  // save used to leave the connection summary card here reading "Not
  // configured" until a page reload (bead enhancedchannelmanager-5z7c9,
  // instance 1). Refetch whoever saved it.
  useServerDataInvalidation('settings', () => {
    void loadSettings().catch(() => {
      // The tab keeps its current values if the refresh fails; the operator
      // still has the modal's own success/failure feedback.
    });
  });

  const handleSaveSmtpRecipients = async () => {
    // bead enhancedchannelmanager-9kwzp.10 item 4: POST/PATCH /api/alert-methods
    // are human-admin. The control below is already disabled for a non-admin;
    // this is the belt to that brace, so no code path can present a save that
    // is guaranteed to 403.
    if (!isAdminUser) return;
    setSmtpAlertRecipientsSaving(true);
    try {
      setSmtpAlertRecipientsError(null);
      const parsed = parseSmtpRecipients(smtpAlertRecipients);
      if (parsed.invalid) {
        const msg = `${parsed.invalid} is not a valid email address. Use a comma-separated list.`;
        setSmtpAlertRecipientsError(msg);
        notifications.error(msg, 'Email Alert Recipients');
        return;
      }

      const recipients = parsed.recipients;

      if (recipients.length === 0) {
        const msg = 'Add at least one recipient email address';
        setSmtpAlertRecipientsError(msg);
        notifications.error(msg, 'Email Alert Recipients');
        return;
      }

      const config = { to_emails: recipients.join(', ') };

      if (smtpAlertMethodId) {
        await api.updateAlertMethod(smtpAlertMethodId, {
          config,
        });
      } else {
        const created = await api.createAlertMethod({
          name: 'Email',
          method_type: 'smtp',
          enabled: true,
          config,
          notify_info: false,
          notify_success: true,
          notify_warning: true,
          notify_error: true,
        });
        setSmtpAlertMethodId(created.id);
        setSmtpAlertRecipientsPersisted({ methodId: created.id, recipients: parsed.normalized });
      }

      setSmtpAlertRecipients(parsed.normalized);
      if (smtpAlertMethodId) {
        setSmtpAlertRecipientsPersisted({ methodId: smtpAlertMethodId, recipients: parsed.normalized });
      }

      if (parsed.dedupedCount > 0) {
        notifications.warning(`Removed ${parsed.dedupedCount} duplicate ${parsed.dedupedCount === 1 ? 'recipient' : 'recipients'}`, 'Email Alert Recipients');
      }

      notifications.success('Email alert recipients saved', 'Email Alert Recipients');
      setSmtpAlertRecipientsLastSavedAt(new Date());
      setSmtpAlertRecipientsFlashState('success');
      window.setTimeout(() => setSmtpAlertRecipientsFlashState(null), 1500);
    } catch (err) {
      logger.error('Failed to save SMTP alert recipients', err);
      notifications.error(err instanceof Error ? err.message : 'Failed to save recipients', 'Email Alert Recipients');
    } finally {
      setSmtpAlertRecipientsSaving(false);
    }
  };

  const handleBlurSmtpRecipients = () => {
    if (!smtpAlertRecipients.trim()) {
      setSmtpAlertRecipientsError(null);
      return;
    }
    const parsed = parseSmtpRecipients(smtpAlertRecipients);
    if (parsed.invalid) {
      setSmtpAlertRecipientsError(`${parsed.invalid} is not a valid email address. Use a comma-separated list.`);
      return;
    }
    setSmtpAlertRecipientsError(null);
  };

  // Handle theme change with immediate preview
  const handleThemeChange = (newTheme: Theme) => {
    setTheme(newTheme);
    // Apply theme immediately for preview
    document.documentElement.setAttribute('data-theme', newTheme === 'dark' ? '' : newTheme);
    onThemeChange?.(newTheme);
  };

  // Emby Settings UI 'Test Connection' button (bd-8wc6q). Sends the
  // current form-state values (NOT saved settings) so operators can test
  // BEFORE saving. The backend never raises on connection failure — it
  // returns ``{ok: false, error: <msg>}`` so we render the message inline.
  const handleTestEmbyConnection = async () => {
    if (!embyBaseUrl) {
      setEmbyTestStatus('error');
      setEmbyTestMessage('Base URL is required');
      return;
    }
    // If the operator hasn't entered a new key and there's no stored key,
    // the test would fail with a useless 401 — flag it early.
    if (!embyApiKey && !embyApiKeyConfigured) {
      setEmbyTestStatus('error');
      setEmbyTestMessage('API key is required');
      return;
    }
    setEmbyTestStatus('testing');
    setEmbyTestMessage('');
    try {
      // If the form has a fresh key, use it; otherwise the operator is
      // testing the stored key — but the endpoint takes credentials inline
      // per the spec, so we send what we have. An empty embyApiKey paired
      // with an existing configured key means we cannot test without
      // re-entering — surface that to the operator.
      if (!embyApiKey) {
        setEmbyTestStatus('error');
        setEmbyTestMessage('Re-enter the API key to test the connection');
        return;
      }
      const result = await api.testEmbyConnection(embyBaseUrl, embyApiKey);
      if (result.ok) {
        setEmbyTestStatus('success');
        setEmbyTestMessage('Connection successful');
      } else {
        setEmbyTestStatus('error');
        setEmbyTestMessage(result.error || 'Connection failed');
      }
    } catch (err) {
      logger.error('Failed to test Emby connection', err);
      setEmbyTestStatus('error');
      setEmbyTestMessage(err instanceof Error ? err.message : 'Connection failed');
    }
  };

  // Clear Emby Logos (GH #475, bd-v9tp7). Kicks off the backend background job
  // (fire-and-forget). Live progress + the final result render in the
  // NotificationCenter as a progress notification (source task_clear_emby_logos),
  // exactly like stream probe — so the button only confirms the run started.
  const handleClearEmbyLogos = async () => {
    const selectedTypes = EMBY_LOGO_TYPES.filter(
      (t) => embyClearLogoTypes[t],
    );
    if (selectedTypes.length === 0) {
      setEmbyClearStatus('error');
      setEmbyClearMessage('Select at least one logo type to clear');
      return;
    }
    setEmbyClearStatus('running');
    setEmbyClearMessage('');
    try {
      await api.clearEmbyLogos(selectedTypes);
      setEmbyClearStatus('success');
      setEmbyClearMessage('Started — watch the Notifications panel for progress.');
    } catch (err) {
      logger.error('Failed to clear Emby logos', err);
      setEmbyClearStatus('error');
      setEmbyClearMessage(err instanceof Error ? err.message : 'Clear logos failed');
    }
  };

  // Plex test-connection (bd-r5f0c.5 / W5). Mirrors Emby pattern.
  // SEC-1: uses server-local Plex token (operator-entered), not plex.tv account token.
  const handleTestPlexConnection = async () => {
    if (!plexBaseUrl) {
      setPlexTestStatus('error');
      setPlexTestMessage('Base URL is required');
      return;
    }
    if (!plexToken && !plexTokenConfigured) {
      setPlexTestStatus('error');
      setPlexTestMessage('Plex token is required');
      return;
    }
    if (!plexToken) {
      setPlexTestStatus('error');
      setPlexTestMessage('Re-enter the token to test the connection');
      return;
    }
    setPlexTestStatus('testing');
    setPlexTestMessage('');
    try {
      const result = await api.testPlexConnection(plexBaseUrl, plexToken);
      if (result.ok) {
        setPlexTestStatus('success');
        setPlexTestMessage('Connection successful');
      } else {
        setPlexTestStatus('error');
        setPlexTestMessage(result.error || 'Connection failed');
      }
    } catch (err) {
      logger.error('Failed to test Plex connection', err);
      setPlexTestStatus('error');
      setPlexTestMessage(err instanceof Error ? err.message : 'Connection failed');
    }
  };

  // Jellyfin test-connection (bd-r5f0c.5 / W5). Mirrors Emby pattern.
  const handleTestJellyfinConnection = async () => {
    if (!jellyfinBaseUrl) {
      setJellyfinTestStatus('error');
      setJellyfinTestMessage('Base URL is required');
      return;
    }
    if (!jellyfinApiKey && !jellyfinApiKeyConfigured) {
      setJellyfinTestStatus('error');
      setJellyfinTestMessage('API key is required');
      return;
    }
    if (!jellyfinApiKey) {
      setJellyfinTestStatus('error');
      setJellyfinTestMessage('Re-enter the API key to test the connection');
      return;
    }
    setJellyfinTestStatus('testing');
    setJellyfinTestMessage('');
    try {
      const result = await api.testJellyfinConnection(jellyfinBaseUrl, jellyfinApiKey);
      if (result.ok) {
        setJellyfinTestStatus('success');
        setJellyfinTestMessage('Connection successful');
      } else {
        setJellyfinTestStatus('error');
        setJellyfinTestMessage(result.error || 'Connection failed');
      }
    } catch (err) {
      logger.error('Failed to test Jellyfin connection', err);
      setJellyfinTestStatus('error');
      setJellyfinTestMessage(err instanceof Error ? err.message : 'Connection failed');
    }
  };

  const handleResetStats = async () => {
    if (!confirm('This will clear all channel/stream statistics, watch history, and hidden groups. Use this when switching Dispatcharr servers. Continue?')) {
      return;
    }

    setResettingStats(true);
    try {
      const result = await api.resetStats();
      if (result.success) {
        notifications.success(result.message, 'Reset Statistics');
      } else {
        notifications.error('Failed to reset statistics', 'Reset Statistics');
      }
    } catch (err) {
      logger.error('SettingsTab: failed to reset statistics', err);
      notifications.error('Failed to reset statistics', 'Reset Statistics');
    } finally {
      setResettingStats(false);
    }
  };

  // Bead ivxuv: each stored secret whose address the form changed while the
  // secret field is blank. The backend refuses that save (400); the page asks
  // first, the way it asks for the Dispatcharr password on a URL change. A base
  // URL is compared after the save's own normalization (baseUrlChanged), so a
  // trailing slash the save drops does not ask; the SMTP host is compared as
  // typed, as the save compares it.
  const smtpPasswordRequired = smtpPasswordConfigured && !!smtpHost
    && smtpHost !== savedSecretDestinations.smtpHost && !smtpPassword;
  // Bead sx6mj: Security set to None (from TLS or SSL) sends the password in
  // the clear, so the save asks for it as it does for a new host. Only when the
  // host is unchanged: a new host already asks, with its own hint.
  const smtpPasswordRequiredForSecurity = smtpPasswordConfigured && !!smtpHost
    && !smtpPasswordRequired && savedSecretDestinations.smtpEncrypted
    && !smtpUseTls && !smtpUseSsl && !smtpPassword;
  // Policy: a new port can be another service on the same host, so it asks
  // too. One hint at a time: host, then security, then port.
  const smtpPasswordRequiredForPort = smtpPasswordConfigured && !!smtpHost
    && !smtpPasswordRequired && !smtpPasswordRequiredForSecurity
    && smtpPort !== savedSecretDestinations.smtpPort && !smtpPassword;
  const embyApiKeyRequired = embyApiKeyConfigured && !!embyBaseUrl
    && baseUrlChanged(embyBaseUrl, savedSecretDestinations.embyBaseUrl) && !embyApiKey;
  const plexTokenRequired = plexTokenConfigured && !!plexBaseUrl
    && baseUrlChanged(plexBaseUrl, savedSecretDestinations.plexBaseUrl) && !plexToken;
  const jellyfinApiKeyRequired = jellyfinApiKeyConfigured && !!jellyfinBaseUrl
    && baseUrlChanged(jellyfinBaseUrl, savedSecretDestinations.jellyfinBaseUrl) && !jellyfinApiKey;

  const handleSave = async () => {
    if (!settingsInitialized || settingsLoading) return;
    if (!Number.isFinite(lowBitrateThreshold) || lowBitrateThreshold <= 0) {
      notifications.error('Low bitrate threshold must be positive and finite');
      return;
    }
    if (!Number.isFinite(playbackReconnectThreshold) || playbackReconnectThreshold <= 0) {
      notifications.error('Playback reconnect threshold must be positive and finite');
      return;
    }
    if (!Number.isInteger(playbackStartFailureThreshold) || playbackStartFailureThreshold < 1) {
      notifications.error('Playback start-failure threshold must be a whole number of at least 1');
      return;
    }
    // Check if password-auth fields have changed (only meaningful in password mode)
    const authChanged = url !== originalUrl || username !== originalUsername;

    if (!url) {
      notifications.error('URL is required');
      return;
    }

    // Validation only for password-mode; api_key mode validation lives in the
    // connection modal since the key field isn't on this page.
    if (authMethod === 'password') {
      if (!username) {
        notifications.error('URL and username are required');
        return;
      }
      if (authChanged && !password) {
        notifications.error('Password is required when changing URL or username');
        return;
      }
    }

    const missingSecrets = [
      smtpPasswordRequired && 'SMTP password is required when changing the SMTP host',
      smtpPasswordRequiredForSecurity && 'SMTP password is required when setting SMTP security to None',
      smtpPasswordRequiredForPort && 'SMTP password is required when changing the SMTP port',
      embyApiKeyRequired && 'Emby API key is required when changing the Emby base URL',
      plexTokenRequired && 'Plex token is required when changing the Plex base URL',
      jellyfinApiKeyRequired && 'Jellyfin API key is required when changing the Jellyfin base URL',
    ].filter((message): message is string => Boolean(message));
    if (missingSecrets.length > 0) {
      notifications.error(missingSecrets.join('. '), 'Save Failed');
      return;
    }

    if (streamSortPointRulesDirty && streamSortPointRules.some((rule) => Object.keys(validatePointRule(rule)).length > 0)) {
      setStreamSortStrategy('points');
      setIsSortPriorityReorderMode(false);
      setPointRuleFocusRequest((request) => request + 1);
      notifications.error('Fix the invalid Smart Sort point rules before saving.');
      return;
    }

    setLoading(true);
    const streamSortPointRulesRevision = streamSortPointRulesRevisionRef.current;

    try {
      const result = await api.saveSettings({
        url,
        auth_method: authMethod,
        username,
        // Only send password if it was entered
        ...(password ? { password } : {}),
        auto_rename_channel_number: autoRenameChannelNumber,
        include_channel_number_in_name: includeChannelNumberInName,
        channel_number_separator: channelNumberSeparator,
        remove_country_prefix: removeCountryPrefix,
        include_country_in_name: includeCountryInName,
        country_separator: countrySeparator,
        timezone_preference: timezonePreference,
        show_stream_urls: showStreamUrls,
        hide_auto_sync_groups: hideAutoSyncGroups,
        allow_multi_provider_auto_sync: allowMultiProviderAutoSync,
        hide_ungrouped_streams: hideUngroupedStreams,
        hide_epg_urls: hideEpgUrls,
        hide_m3u_urls: hideM3uUrls,
        gracenote_conflict_mode: gracenoteConflictMode,
        theme: theme,
        date_format: dateFormat,
        default_channel_profile_ids: defaultChannelProfileIds,
        epg_auto_match_threshold: epgAutoMatchThreshold,
        custom_network_prefixes: customNetworkPrefixes,
        custom_network_suffixes: customNetworkSuffixes,
        normalize_on_channel_create: normalizeOnChannelCreate,
        // Dedup: UI works in integer percent (60-100); backend stores float (0.60-1.00).
        dedup_threshold: dedupThreshold / 100,
        dedup_m3u_toast_suppressed: dedupM3uToastSuppressed,
        // Emby integration (bd-8wc6q). Only send emby_api_key when the
        // operator has entered a value — empty means "keep the stored
        // key" per the preserve-on-omit contract on the backend.
        emby_enabled: embyEnabled,
        emby_base_url: embyBaseUrl,
        ...(embyApiKey ? { emby_api_key: embyApiKey } : {}),
        // Plex integration (bd-r5f0c.5 / W5). preserve-on-omit for token.
        plex_enabled: plexEnabled,
        plex_base_url: plexBaseUrl,
        ...(plexToken ? { plex_token: plexToken } : {}),
        // Jellyfin integration (bd-r5f0c.5 / W5). preserve-on-omit for key.
        jellyfin_enabled: jellyfinEnabled,
        jellyfin_base_url: jellyfinBaseUrl,
        ...(jellyfinApiKey ? { jellyfin_api_key: jellyfinApiKey } : {}),
        // bd-mlcla: trusted media/proxy networks (ranking hint only).
        trusted_media_networks: trustedMediaNetworks,
        stats_poll_interval: statsPollInterval,
        user_timezone: userTimezone,
        backend_log_level: backendLogLevel,
        frontend_log_level: frontendLogLevel,
        vlc_open_behavior: vlcOpenBehavior,
        stream_preview_mode: streamPreviewMode,
        stream_user_agent: streamUserAgent,
        auto_creation_excluded_terms: channelPipelineExcludedTerms,
        auto_creation_excluded_groups: channelPipelineExcludedGroups,
        auto_creation_exclude_auto_sync_groups: channelPipelineExcludeAutoSyncGroups,
        // skg35: GH #473 safety-valve caps. Always echoed (loaded from the
        // stored value) so a non-admin save sends the unchanged value and the
        // backend field-level admin gate does NOT trip; only an admin who edits
        // the disabled-for-non-admins input sends a real change.
        max_auto_created_channels_per_run: maxAutoCreatedChannelsPerRun,
        max_auto_creation_log_entries: maxChannelPipelineLogEntries,
        linked_m3u_accounts: linkedM3UAccounts,
        // Stream probe settings (scheduled probing is controlled by Task Engine)
        stream_probe_timeout: streamProbeTimeout,
        use_resdet_for_resolution: useResdetForResolution,
        bitrate_sample_duration: bitrateSampleDuration,
        parallel_probing_enabled: parallelProbingEnabled,
        max_concurrent_probes: maxConcurrentProbes,
        probe_capacity_wait_timeout: probeCapacityWaitTimeout,
        profile_distribution_strategy: profileDistributionStrategy,
        skip_recently_probed_hours: skipRecentlyProbedHours,
        refresh_m3us_before_probe: refreshM3usBeforeProbe,
        auto_reorder_after_probe: autoReorderAfterProbe,
        push_stream_stats_to_dispatcharr: pushStreamStatsToDispatcharr,
        probe_retry_count: probeRetryCount,
        probe_retry_delay: probeRetryDelay,
        black_screen_detection_enabled: blackScreenDetectionEnabled,
        black_screen_sample_duration: blackScreenSampleDuration,
        low_fps_threshold: lowFpsThreshold,
        low_bitrate_threshold: lowBitrateThreshold,
        deprioritize_low_bitrate: deprioritizeLowBitrate,
        playback_reconnect_threshold: playbackReconnectThreshold,
        playback_start_failure_threshold: playbackStartFailureThreshold,
        deprioritize_unstable: deprioritizeUnstable,
        stream_fetch_page_limit: streamFetchPageLimit,
        stream_sort_priority: streamSortPriority,
        stream_sort_strategy: streamSortStrategy,
        stream_sort_tie_order: streamSortTieOrder,
        ...(streamSortPointRulesDirty ? { stream_sort_point_rules: streamSortPointRules } : {}),
        stream_sort_enabled: streamSortEnabled,
        m3u_account_priorities: m3uAccountPriorities,
        deprioritize_failed_streams: deprioritizeFailedStreams,
        deprioritize_black_screen: deprioritizeBlackScreen,
        deprioritize_low_fps: deprioritizeLowFps,
        deprioritize_stalled: deprioritizeStalled,
        failed_stream_sort_order: failedStreamSortOrder,
        strike_threshold: strikeThreshold,
        // Canonical public origin for emailed links. Always sent (trimmed) so an
        // operator can clear it; the backend keeps the stored value only when
        // the field is absent entirely.
        public_base_url: publicBaseUrl.trim(),
        // Shared SMTP settings
        smtp_host: smtpHost,
        smtp_port: smtpPort,
        smtp_user: smtpUser,
        // Only send SMTP password if it was entered
        ...(smtpPassword ? { smtp_password: smtpPassword } : {}),
        smtp_from_email: smtpFromEmail,
        smtp_from_name: smtpFromName,
        smtp_use_tls: smtpUseTls,
        smtp_use_ssl: smtpUseSsl,
      });
      // If server URL changed, all data was invalidated - reload the page
      if (result.server_changed) {
        logger.info('Dispatcharr server URL changed - reloading page to refresh all data');
        window.location.reload();
        return;
      }
      // Bead ivxuv: what was just saved is the new baseline for the
      // secret-follows-address check.
      if (smtpPassword) setSmtpPasswordConfigured(true);
      if (embyApiKey) setEmbyApiKeyConfigured(true);
      if (plexToken) setPlexTokenConfigured(true);
      if (jellyfinApiKey) setJellyfinApiKeyConfigured(true);
      // Base URLs as the save stored them (normalized only when they changed).
      setSavedSecretDestinations((saved) => ({
        smtpHost,
        smtpEncrypted: smtpUseTls || smtpUseSsl,
        smtpPort,
        embyBaseUrl: savedBaseUrl(embyBaseUrl, saved.embyBaseUrl),
        plexBaseUrl: savedBaseUrl(plexBaseUrl, saved.plexBaseUrl),
        jellyfinBaseUrl: savedBaseUrl(jellyfinBaseUrl, saved.jellyfinBaseUrl),
      }));
      // Clear SMTP password field after save
      setSmtpPassword('');
      // Update SMTP configured status
      setSmtpConfigured(!!(smtpHost && smtpFromEmail));
      // Apply frontend log level immediately
      const frontendLevel = frontendLogLevel === 'WARNING' ? 'WARN' : frontendLogLevel;
      if (['DEBUG', 'INFO', 'WARN', 'ERROR'].includes(frontendLevel)) {
        logger.setLevel(frontendLevel as FrontendLogLevel);
        logger.info(`Frontend log level changed to ${frontendLevel}`);
      }
      // Update global VLC settings for vlc utility to access
      window.__vlcSettings = { behavior: vlcOpenBehavior };
      setOriginalUrl(url);
      setOriginalUsername(username);
      setPassword('');
      if (streamSortPointRulesRevisionRef.current === streamSortPointRulesRevision) {
        setStreamSortPointRulesDirty(false);
      }
      logger.info('Settings saved successfully');
      // Check if any settings that require a restart have changed
      // Only poll interval and timezone changes require a full service restart.
      // Probe settings (auto_reorder, refresh_m3us, timeout, etc.) are pushed
      // live to the prober on save — no restart needed.
      const pollOrTimezoneChanged = statsPollInterval !== originalPollInterval || userTimezone !== originalTimezone;
      const restartRequired = pollOrTimezoneChanged || result.restart_required;

      // Update originals for probe settings that are now applied live
      setOriginalAutoReorder(autoReorderAfterProbe);
      setOriginalRefreshM3usBeforeProbe(refreshM3usBeforeProbe);

      // Debug logging for restart detection
      logger.info(`[RESTART-CHECK] Poll interval: ${statsPollInterval} vs original ${originalPollInterval}`);
      logger.info(`[RESTART-CHECK] Timezone: "${userTimezone}" vs original "${originalTimezone}"`);
      logger.info(`[RESTART-CHECK] pollOrTimezoneChanged=${pollOrTimezoneChanged}`);
      logger.info(`[RESTART-CHECK] backendRestartRequired=${result.restart_required}`);

      if (restartRequired) {
        logger.info('[RESTART-CHECK] Setting needsRestart=true');
        setNeedsRestart(true);

        // Show toast notification with restart action
        const message = result.restart_required
          ? 'Persistent logging settings changed. Restart services to apply.'
          : 'Stats or timezone settings changed. Restart services to apply.';

        // Dismiss any previous restart toast before showing new one
        if (restartToastIdRef.current) {
          notifications.dismiss(restartToastIdRef.current);
        }

        restartToastIdRef.current = notifications.notify({
          type: 'warning',
          title: 'Restart Required',
          message,
          duration: 0, // Don't auto-dismiss
          action: {
            label: 'Restart Now',
            onClick: handleRestart,
          },
        });

        if (pollOrTimezoneChanged) {
          logger.info('Stats polling or timezone changed - backend restart recommended');
        }
      } else {
        logger.info('[RESTART-CHECK] No restart-requiring changes detected');
        // Show success toast only if no restart is required (restart toast handles its own messaging)
        notifications.success('Settings saved successfully');
      }
      onSaved();
      baselineSignatureRef.current = savePayloadSignature;
      adoptNextSignatureRef.current = Boolean(password || smtpPassword);
      setHasPendingChanges(false);
      setSaveFeedback('success');
    } catch (err) {
      const errorMessage = err instanceof Error ? err.message : 'Failed to save settings';
      logger.error('Failed to save settings', err);
      notifications.error(errorMessage, 'Save Failed');
      setSaveFeedback('error');
    } finally {
      setLoading(false);
    }
  };

  // M3U Digest Settings Management
  const loadDigestSettings = async () => {
    setDigestLoading(true);
    setDigestError(null);
    try {
      const [settings, accounts] = await Promise.all([
        api.getM3UDigestSettings(),
        api.getM3UAccounts(),
      ]);
      setDigestSettings(settings);
      // A saved selection of the hidden account stays listed, labelled, so
      // it can be seen and removed (tradeoff 3 in m3uAccountVisibility.ts).
      const savedIds = new Set(settings.account_ids ?? []);
      setDigestM3uAccounts(accounts
        .filter(a => isOfferableM3UAccount(a, savedIds.has(a.id)))
        .map(a => ({ id: a.id, name: m3uAccountOptionLabel(a) })));
    } catch (err) {
      // Inline recoverable error state instead of a toast: the activation
      // effect stops retrying while digestError is set, so one failed
      // activation costs exactly one request batch and zero toast noise
      // (bead enhancedchannelmanager-fi3dq).
      setDigestError(err instanceof Error ? err.message : 'Failed to load digest settings');
    } finally {
      setDigestLoading(false);
    }
  };

  const handleDigestSettingChange = <K extends keyof M3UDigestSettings>(
    key: K,
    value: M3UDigestSettings[K]
  ) => {
    if (!digestSettings) return;
    setDigestSettings({ ...digestSettings, [key]: value });
  };

  // Account names for the group picker (accounts the digest offers; others show no name).
  const digestGroupAccountNames: Record<number, string> =
    Object.fromEntries(digestM3uAccounts.map(a => [a.id, a.name]));

  const handleSaveDigestSettings = async () => {
    if (!digestSettings) return;
    setDigestSaving(true);
    try {
      const updated = await api.updateM3UDigestSettings({
        enabled: digestSettings.enabled,
        frequency: digestSettings.frequency,
        email_recipients: digestSettings.email_recipients,
        include_group_changes: digestSettings.include_group_changes,
        include_stream_changes: digestSettings.include_stream_changes,
        show_detailed_list: digestSettings.show_detailed_list,
        min_changes_threshold: digestSettings.min_changes_threshold,
        send_to_discord: digestSettings.send_to_discord,
        send_to_webhook: digestSettings.send_to_webhook,
        exclude_group_patterns: digestSettings.exclude_group_patterns,
        exclude_stream_patterns: digestSettings.exclude_stream_patterns,
        include_group_patterns: digestSettings.include_group_patterns ?? [],
        include_stream_patterns: digestSettings.include_stream_patterns ?? [],
        account_ids: digestSettings.account_ids,
      });
      setDigestSettings(updated);
      notifications.success('Settings saved successfully');
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to save digest settings', 'Save Failed');
    } finally {
      setDigestSaving(false);
    }
  };

  const handleSendTestDigest = async () => {
    if (!digestSettings) return;
    setDigestSaving(true);
    try {
      // Save settings first to ensure recipients are in the database
      await api.updateM3UDigestSettings({
        enabled: digestSettings.enabled,
        frequency: digestSettings.frequency,
        email_recipients: digestSettings.email_recipients,
        include_group_changes: digestSettings.include_group_changes,
        include_stream_changes: digestSettings.include_stream_changes,
        show_detailed_list: digestSettings.show_detailed_list,
        min_changes_threshold: digestSettings.min_changes_threshold,
        send_to_discord: digestSettings.send_to_discord,
        send_to_webhook: digestSettings.send_to_webhook,
        exclude_group_patterns: digestSettings.exclude_group_patterns,
        exclude_stream_patterns: digestSettings.exclude_stream_patterns,
        include_group_patterns: digestSettings.include_group_patterns ?? [],
        include_stream_patterns: digestSettings.include_stream_patterns ?? [],
        account_ids: digestSettings.account_ids,
      });
      // Now send the test
      const result = await api.sendTestM3UDigest();
      if (result.success) {
        notifications.success(result.message, 'Test Digest');
      } else {
        notifications.error(result.message, 'Test Digest');
      }
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to send test digest', 'Test Digest');
    } finally {
      setDigestSaving(false);
    }
  };

  const handleAddDigestRecipient = (email: string) => {
    if (!digestSettings || !email.trim()) return;
    const trimmed = email.trim().toLowerCase();
    if (digestSettings.email_recipients.includes(trimmed)) return;
    setDigestSettings({
      ...digestSettings,
      email_recipients: [...digestSettings.email_recipients, trimmed],
    });
  };

  const handleRemoveDigestRecipient = (email: string) => {
    if (!digestSettings) return;
    setDigestSettings({
      ...digestSettings,
      email_recipients: digestSettings.email_recipients.filter(e => e !== email),
    });
  };

  const handleInvalidDigestPattern = (pattern: string) => {
    notifications.error(`Invalid regex: ${pattern}`, 'Invalid Pattern');
  };

  const handleRestart = async () => {
    setRestarting(true);
    try {
      const result = await api.restartServices();
      if (result.success) {
        setOriginalPollInterval(statsPollInterval);
        setOriginalTimezone(userTimezone);
        setOriginalAutoReorder(autoReorderAfterProbe);
        setOriginalRefreshM3usBeforeProbe(refreshM3usBeforeProbe);
        setNeedsRestart(false);

        // Dismiss the restart toast
        if (restartToastIdRef.current) {
          notifications.dismiss(restartToastIdRef.current);
          restartToastIdRef.current = null;
        }

        notifications.success('Services restarted successfully with new settings.', 'Restart Complete');
      } else {
        notifications.error(result.message || 'Failed to restart services', 'Restart Failed');
      }
    } catch (err) {
      logger.error('SettingsTab: failed to restart services', err);
      notifications.error('Failed to restart services', 'Restart Failed');
    } finally {
      setRestarting(false);
    }
  };

  const handleCancelProbe = async () => {
    try {
      const result = await api.cancelProbe();
      notifications.info(result.message || 'Probe cancelled', 'Stream Probe');
    } catch (err) {
      const errorMessage = err instanceof Error ? err.message : 'Failed to cancel probe';
      notifications.error(errorMessage, 'Stream Probe');
    }
  };

  const handleResetProbeState = async () => {
    try {
      const result = await api.resetProbeState();
      notifications.success(result.message || 'Probe state reset', 'Stream Probe');
      setProbingAll(false);
      setProbeProgress(null);
    } catch (err) {
      const errorMessage = err instanceof Error ? err.message : 'Failed to reset probe state';
      notifications.error(errorMessage, 'Stream Probe');
    }
  };

  const handleClearAllProbeStats = async () => {
    try {
      const result = await api.clearAllStreamStats();
      notifications.success(`Cleared ${result.cleared} probe stats`, 'Stream Probe');
    } catch (err) {
      const errorMessage = err instanceof Error ? err.message : 'Failed to clear probe stats';
      notifications.error(errorMessage, 'Stream Probe');
    }
  };

  const handleRerunFailed = async () => {
    setShowProbeResultsModal(false);

    // Null check for probeResults
    if (!probeResults || !probeResults.failed_streams) {
      logger.warn('No probe results available');
      return;
    }

    // Extract stream IDs from failed streams
    const failedStreamIds = probeResults.failed_streams.map(stream => stream.id);

    if (failedStreamIds.length === 0) {
      logger.warn('No failed streams to re-probe');
      return;
    }

    logger.info(`Re-probing ${failedStreamIds.length} failed streams`);
    setProbingAll(true);
    setProbeProgress(null);  // Reset progress to show fresh progress for re-probe

    try {
      // Use probeAllStreams with stream_ids filter for proper progress tracking
      // Skip M3U refresh for re-probes (already have fresh data from initial probe)
      const result = await api.probeAllStreams([], true, failedStreamIds);
      notifications.info(result.message || `Re-probing ${failedStreamIds.length} failed streams...`, 'Stream Probe');
      // Progress polling will handle the rest - probingAll will be set to false when complete
    } catch (err) {
      const errorMessage = err instanceof Error ? err.message : 'Failed to re-probe streams';
      logger.error('Failed to re-probe failed streams', err);
      notifications.error(errorMessage, 'Stream Probe');
      setProbingAll(false);
    }
  };

  const handleCopyUrl = async (url: string) => {
    const success = await copyToClipboard(url, 'stream URL');
    if (success) {
      setCopiedUrl(url);
      // Clear the "copied" indicator after 2 seconds
      setTimeout(() => setCopiedUrl(null), 2000);
    }
  };

  const handleClearStream = async (streamId: number) => {
    try {
      await api.clearStreamStats([streamId]);
      logger.info(`Cleared stats for stream ${streamId}`);
    } catch (err) {
      logger.error('Failed to clear stream stats', err);
    }
  };

  const handleShowHistoryResults = async (historyEntry: ProbeHistoryEntry, type: 'success' | 'failed' | 'skipped' | 'black_screen' | 'low_fps' | 'low_bitrate') => {
    // Use the history entry's streams for the modal
    setProbeResults({
      success_streams: historyEntry.success_streams,
      failed_streams: historyEntry.failed_streams,
      skipped_streams: historyEntry.skipped_streams || [],
      black_screen_streams: historyEntry.black_screen_streams || [],
      low_fps_streams: historyEntry.low_fps_streams || [],
      low_bitrate_streams: historyEntry.low_bitrate_streams || [],
      low_bitrate_count: historyEntry.low_bitrate_count || 0,
      success_count: historyEntry.success_count,
      failed_count: historyEntry.failed_count,
      skipped_count: historyEntry.skipped_count || 0,
      black_screen_count: historyEntry.black_screen_count || 0,
      low_fps_count: historyEntry.low_fps_count || 0,
    });
    setProbeResultsType(type);
    setShowProbeResultsModal(true);
  };

  const handleShowReorderResults = (historyEntry: ProbeHistoryEntry) => {
    setReorderData(historyEntry.reordered_channels || []);
    setReorderSortConfig(historyEntry.sort_config || null);
    setShowReorderModal(true);
  };

  const formatDuration = (seconds: number): string => {
    if (seconds < 60) return `${seconds}s`;
    const minutes = Math.floor(seconds / 60);
    const secs = seconds % 60;
    if (minutes < 60) return `${minutes}m ${secs}s`;
    const hours = Math.floor(minutes / 60);
    const mins = minutes % 60;
    return `${hours}h ${mins}m`;
  };

  const formatTimestamp = (isoTimestamp: string): string => {
    try {
      const date = new Date(isoTimestamp);
      return date.toLocaleString();
    } catch {
      return isoTimestamp;
    }
  };

  const handleScanStruckOut = async () => {
    setLoadingStruckOut(true);
    setStruckOutScanned(true);
    try {
      const result = await api.getStruckOutStreams();
      setStruckOutStreams(result.streams);
      setSelectedStruckOut(new Set());
      if (result.streams.length === 0) {
        notifications.success('No struck-out streams found.');
      }
    } catch (err) {
      notifications.error(`Failed to scan for struck-out streams: ${err}`);
    } finally {
      setLoadingStruckOut(false);
    }
  };

  const handleRemoveStruckOut = async () => {
    if (selectedStruckOut.size === 0) return;
    setRemovingStruckOut(true);
    try {
      const result = await api.removeStruckOutStreams(Array.from(selectedStruckOut));
      notifications.success(`Removed ${selectedStruckOut.size} stream(s) from ${result.removed_from_channels} channel assignment(s).`);
      // Rescan
      await handleScanStruckOut();
      onSaved();
    } catch (err) {
      notifications.error(`Failed to remove struck-out streams: ${err}`);
    } finally {
      setRemovingStruckOut(false);
    }
  };

  const handleScanStaleStreams = async () => {
    setLoadingStaleStreams(true);
    setStaleStreamsScanned(true);
    try {
      const result = await api.getStaleStreams(staleStreamDays);
      setStaleStreams(result.streams);
      setSelectedStaleStreams(new Set());
      if (result.streams.length === 0) {
        notifications.success('No stale streams found.');
      }
    } catch (err) {
      notifications.error(`Failed to scan for stale streams: ${err}`);
    } finally {
      setLoadingStaleStreams(false);
    }
  };

  const handleProbeSelectedStale = async () => {
    if (selectedStaleStreams.size === 0) return;
    setProbingStaleStreams(true);
    try {
      const streamIds = Array.from(selectedStaleStreams);
      // NOTE: probeBulkStreams() is typed as returning { probed, results } (BulkProbeResult),
      // but POST /probe/bulk was made async in enhancedchannelmanager-znc76.5 (synchronous
      // probing 504'd at batches >=3) — it now actually responds immediately with
      // { status: 'started' | 'already_running', message, total } and probes in the
      // background. The declared type is stale; see enhancedchannelmanager-n4g7g follow-up
      // bead for fixing it (and its two other ChannelsPane.tsx callers) at the source.
      const startResult = await api.probeBulkStreams(streamIds) as unknown as {
        status: string;
        message?: string;
        total?: number;
      };

      if (startResult.status === 'already_running') {
        notifications.warning('A probe is already in progress; try again once it finishes.');
        return;
      }
      if (startResult.status !== 'started') {
        notifications.warning(startResult.message || 'The probe could not be started; try again.');
        return;
      }

      notifications.info(`Probing ${streamIds.length} stream(s)...`);

      // Poll until the background probe finishes before rescanning — an immediate
      // rescan would race the background job and show the list unchanged.
      while (true) {
        await new Promise((resolve) => setTimeout(resolve, 1500));
        const progress = await api.getProbeProgress();
        if (!progress.in_progress) {
          if (progress.status === 'deferred') {
            notifications.warning(progress.deferred_reason || PROBE_DEFERRED_MESSAGE, 'Stream Probe Deferred');
            return;
          }
          if (progress.status !== 'completed') {
            notifications.warning(`Probe stopped (${progress.status}).`, 'Stream Probe');
            return;
          }
          break;
        }
      }

      notifications.success(`Finished probing ${streamIds.length} stream(s).`);
      await handleScanStaleStreams();
    } catch (err) {
      notifications.error(`Failed to probe stale streams: ${err}`);
    } finally {
      setProbingStaleStreams(false);
    }
  };

  const handleLoadOrphanedGroups = async () => {
    setLoadingOrphaned(true);
    try {
      const result = await api.getOrphanedChannelGroups();
      setOrphanedGroups(result.orphaned_groups);
      if (result.orphaned_groups.length === 0) {
        notifications.success('No orphaned groups found. Your database is clean!');
      }
    } catch (err) {
      notifications.error(`Failed to load orphaned groups: ${err}`);
    } finally {
      setLoadingOrphaned(false);
    }
  };

  // Channel-groups diagnostic + with-streams views (bead hq3de.b)
  const handleLoadGroupsDiagnostic = async () => {
    setLoadingGroupsDiagnostic(true);
    try {
      const result = await api.getChannelGroupsDiagnostic();
      setGroupsDiagnostic(result);
    } catch (err) {
      notifications.error(`Failed to load channel groups diagnostic: ${err}`);
    } finally {
      setLoadingGroupsDiagnostic(false);
    }
  };

  const handleLoadGroupsWithStreams = async () => {
    setLoadingGroupsWithStreams(true);
    try {
      const result = await api.getChannelGroupsWithStreams();
      setGroupsWithStreams(result.groups);
      setTotalGroupsForStreams(result.total_groups);
    } catch (err) {
      notifications.error(`Failed to load groups with streams: ${err}`);
    } finally {
      setLoadingGroupsWithStreams(false);
    }
  };

  const handleCleanupOrphanedGroups = async () => {
    // Show the confirmation modal
    setShowDeleteModal(true);
  };

  const handleConfirmDelete = async (selectedGroupIds: number[]) => {
    setCleaningOrphaned(true);
    try {
      const result = await api.deleteOrphanedChannelGroups(selectedGroupIds);

      if (result.failed_groups.length > 0) {
        // Each error already names its group and Dispatcharr's reason.
        const failures = result.failed_groups.map(g => g.error || g.name).join(' ');
        notifications.warning(`${result.message}. Failed to delete: ${failures}`);
      } else {
        notifications.success(result.message);
      }

      if (result.deleted_groups.length > 0) {
        // Reload to refresh the list
        await handleLoadOrphanedGroups();
        // Notify parent to refresh data
        onSaved();
      }
    } catch (err) {
      notifications.error(`Failed to cleanup orphaned groups: ${err}`);
    } finally {
      setCleaningOrphaned(false);
    }
  };

  // Auto-created channels handlers
  const handleLoadAutoCreatedGroups = async () => {
    setLoadingAutoCreated(true);
    try {
      const result = await api.getGroupsWithAutoCreatedChannels();
      setAutoCreatedGroups(result.groups);
      setTotalAutoCreatedChannels(result.total_auto_created_channels);
      setSelectedAutoCreatedGroups(new Set()); // Clear selection
      if (result.groups.length === 0) {
        notifications.success('No groups with auto_created channels found.');
      }
    } catch (err) {
      notifications.error(`Failed to load groups: ${err}`);
    } finally {
      setLoadingAutoCreated(false);
    }
  };

  const handleToggleAutoCreatedGroup = (groupId: number) => {
    setSelectedAutoCreatedGroups(prev => {
      const newSet = new Set(prev);
      if (newSet.has(groupId)) {
        newSet.delete(groupId);
      } else {
        newSet.add(groupId);
      }
      return newSet;
    });
  };

  const handleSelectAllAutoCreatedGroups = () => {
    if (selectedAutoCreatedGroups.size === autoCreatedGroups.length) {
      setSelectedAutoCreatedGroups(new Set());
    } else {
      setSelectedAutoCreatedGroups(new Set(autoCreatedGroups.map(g => g.id)));
    }
  };

  const handleClearAutoCreatedFlag = async () => {
    if (selectedAutoCreatedGroups.size === 0) return;

    setClearingAutoCreated(true);
    try {
      const result = await api.clearAutoCreatedFlag(Array.from(selectedAutoCreatedGroups));

      if (result.failed_channels.length > 0) {
        notifications.warning(`${result.message}. ${result.failed_channels.length} channel(s) failed to update.`);
      } else {
        notifications.success(result.message);
      }

      if (result.updated_count > 0) {
        // Reload to refresh the list
        await handleLoadAutoCreatedGroups();
        // Notify parent to refresh data (channels may have changed)
        onSaved();
      }
    } catch (err) {
      notifications.error(`Failed to clear auto_created flag: ${err}`);
    } finally {
      setClearingAutoCreated(false);
    }
  };

  const renderGeneralPage = () => (
    <div className="settings-page">

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">link</span>
          <h3>Dispatcharr Connection</h3>
          <button
            className="btn-edit-connection"
            onClick={() => setShowConnectionModal(true)}
            title="Edit connection settings"
          >
            <span className="material-icons">edit</span>
            Edit
          </button>
        </div>

        <div className="connection-info-display">
          <div className="connection-info-row">
            <span className="connection-label">Server URL:</span>
            <span className="connection-value">{url || 'Not configured'}</span>
          </div>
          <div className="connection-info-row">
            <span className="connection-label">Auth Method:</span>
            <span className="connection-value">
              {authMethod === 'api_key' ? 'API Key' : 'Username & Password'}
            </span>
          </div>
          {authMethod === 'api_key' ? (
            <div className="connection-info-row">
              <span className="connection-label">API Key:</span>
              <span className="connection-value">{apiKeyConfigured ? '••••••••' : 'Not configured'}</span>
            </div>
          ) : (
            <>
              <div className="connection-info-row">
                <span className="connection-label">Username:</span>
                <span className="connection-value">{username || 'Not configured'}</span>
              </div>
              <div className="connection-info-row">
                <span className="connection-label">Password:</span>
                <span className="connection-value">••••••••</span>
              </div>
            </>
          )}
        </div>
        <div className="connection-actions">
          <button
            className="btn-reset-stats"
            onClick={handleResetStats}
            disabled={resettingStats || !isAdminUser}
            title="Clear all statistics when switching Dispatcharr servers"
          >
            <span className="material-icons">{resettingStats ? 'sync' : 'refresh'}</span>
            {resettingStats ? 'Resetting...' : 'Reset Statistics'}
          </button>
          <span className="form-description">
            Clear all channel/stream statistics when switching servers.
            {!isAdminUser && ' Only an administrator can reset statistics.'}
          </span>
        </div>
      </div>

      <fieldset className="settings-load-fields" disabled={sharedFieldsLocked}>
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">speed</span>
          <h3>Stats Polling</h3>
        </div>

        <div className="form-group-vertical">
          <label htmlFor="statsPollInterval">Poll interval (seconds)</label>
          <span className="form-description">
            How often to poll Dispatcharr for channel statistics and bandwidth tracking.
            Lower values provide more frequent updates but use more resources.
          </span>
          <div className="threshold-input-group">
            <input
              id="statsPollInterval"
              type="number"
              min="5"
              max="300"
              value={statsPollInterval}
              onChange={(e) => {
                const value = Number(e.target.value);
                if (!isNaN(value)) {
                  setStatsPollInterval(value);
                }
              }}
              onBlur={(e) => {
                const value = Math.max(5, Math.min(300, Number(e.target.value) || 10));
                setStatsPollInterval(value);
              }}
              className="threshold-input"
            />
            <span className="threshold-percent">sec</span>
          </div>

        </div>

        <div className="form-group-vertical">
          <label htmlFor="userTimezone">Timezone</label>
          <span className="form-description" id="userTimezone-description">
            Timezone for daily bandwidth statistics, scheduled probe times, and Channel Pipeline and Event Sync rule date windows. "Today" rolls over at midnight in this timezone.
            {!isAdminUser && ' Only an administrator can change the timezone.'}
          </span>
          <CustomSelect
            id="userTimezone"
            value={userTimezone}
            onChange={(val) => setUserTimezone(val)}
            className="timezone-select"
            searchable
            searchPlaceholder="Search timezones..."
            options={[...USER_TIMEZONE_OPTIONS]}
            disabled={!isAdminUser}
            focusableWhenDisabled
            ariaDescribedBy="userTimezone-description"
          />
        </div>
      </div>

      </fieldset>
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">bug_report</span>
          <h3>Logging</h3>
        </div>

        <fieldset className="settings-load-fields" disabled={sharedFieldsLocked}>
        <div className="form-group-vertical">
          <label htmlFor="backendLogLevel">Backend Log Level</label>
          <span className="form-description">
            Controls Python backend logging level. Changes apply immediately.
            Check Docker logs to see backend messages.
          </span>
          <CustomSelect
            value={backendLogLevel}
            onChange={(val) => setBackendLogLevel(val)}
            options={[
              { value: 'DEBUG', label: 'DEBUG - Show all messages including debug info' },
              { value: 'INFO', label: 'INFO - Show informational messages and above' },
              { value: 'WARNING', label: 'WARNING - Show warnings and errors only' },
              { value: 'ERROR', label: 'ERROR - Show errors only' },
              { value: 'CRITICAL', label: 'CRITICAL - Show only critical errors' },
            ]}
          />
        </div>

        <div className="form-group-vertical">
          <label htmlFor="frontendLogLevel">Frontend Log Level</label>
          <span className="form-description">
            Controls browser console logging level. Changes apply immediately.
            Open browser DevTools (F12) to see frontend messages.
          </span>
          <CustomSelect
            value={frontendLogLevel}
            onChange={(val) => setFrontendLogLevel(val)}
            options={[
              { value: 'DEBUG', label: 'DEBUG - Show all messages including debug info' },
              { value: 'INFO', label: 'INFO - Show informational messages and above' },
              { value: 'WARN', label: 'WARN - Show warnings and errors only' },
              { value: 'ERROR', label: 'ERROR - Show errors only' },
            ]}
          />
        </div>

        </fieldset>
        <div className="form-group-vertical">
          <label>App Debug Bundle</label>
          <span className="form-description">
            Download a tar.gz covering the whole app: channels, rules, settings, recent logs, and a
            channel groups diagnostic. Hostnames are replaced, and your provider credentials,
            passwords and tokens are redacted wherever they appear. Redaction is thorough but not
            guaranteed complete — skim the bundle before posting it somewhere public.
            For a Channel Pipeline-only bundle, use the
            Pipeline Debug Bundle button on the Channel Pipeline tab instead.
          </span>
          <button
            className="btn-secondary"
            onClick={handleDownloadDebugBundle}
            disabled={debugBundleLoading}
            style={{ alignSelf: 'flex-start' }}
          >
            <span className="material-icons">{debugBundleLoading ? 'hourglass_empty' : 'bug_report'}</span>
            {debugBundleLoading ? 'Generating...' : 'Generate App Debug Bundle'}
          </button>
        </div>
      </div>

      <div className="settings-actions">
        <div className="settings-actions-left" />
        <button className="btn-primary" onClick={handleSave} disabled={loading || sharedFieldsLocked}>
          <span className="material-icons">save</span>
          {loading ? 'Saving...' : 'Save Settings'}
        </button>
      </div>
    </div>
  );

  const renderAppearancePage = () => (
    <div className="settings-page">
      <fieldset className="settings-load-fields" disabled={sharedFieldsLocked}>
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">palette</span>
          <h3>Theme</h3>
        </div>

        <div className="theme-selector">
          <label className={`theme-option ${theme === 'dark' ? 'active' : ''}`}>
            <input
              type="radio"
              name="theme"
              value="dark"
              checked={theme === 'dark'}
              onChange={() => handleThemeChange('dark')}
            />
            <span className="theme-preview dark-preview">
              <span className="material-icons">dark_mode</span>
            </span>
            <span className="theme-label">Dark</span>
            <span className="theme-description">Default dark theme for low-light environments</span>
          </label>

          <label className={`theme-option ${theme === 'light' ? 'active' : ''}`}>
            <input
              type="radio"
              name="theme"
              value="light"
              checked={theme === 'light'}
              onChange={() => handleThemeChange('light')}
            />
            <span className="theme-preview light-preview">
              <span className="material-icons">light_mode</span>
            </span>
            <span className="theme-label">Light</span>
            <span className="theme-description">Bright theme for well-lit environments</span>
          </label>

          <label className={`theme-option ${theme === 'high-contrast' ? 'active' : ''}`}>
            <input
              type="radio"
              name="theme"
              value="high-contrast"
              checked={theme === 'high-contrast'}
              onChange={() => handleThemeChange('high-contrast')}
            />
            <span className="theme-preview high-contrast-preview">
              <span className="material-icons">contrast</span>
            </span>
            <span className="theme-label">High Contrast</span>
            <span className="theme-description">Maximum contrast for accessibility</span>
          </label>
        </div>
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">calendar_month</span>
          <h3>Date Format</h3>
        </div>

        <div className="form-group">
          <label htmlFor="dateFormat">How dates are displayed</label>
          <CustomSelect
            value={dateFormat}
            onChange={(val) => {
              setDateFormat(val as DateFormatPref);
              // Apply immediately so the preview below and the rest of the
              // UI reflect the choice without waiting for a save/reload.
              setDateFormatLocale(val);
            }}
            options={[
              { value: 'auto', label: 'Automatic — match my device/browser' },
              { value: 'mdy', label: 'Month/Day/Year — 06/04/2026' },
              { value: 'dmy', label: 'Day/Month/Year — 04/06/2026' },
              { value: 'iso', label: 'Year-Month-Day (ISO) — 2026-06-04' },
            ]}
          />
          <p className="form-hint">
            Applies to every date and time shown across the app. This is an
            instance-wide setting shared by all users. "Automatic" uses each
            viewer's own browser locale (which is why dates can look different
            for different people); the other options pin one consistent order.
            <br />
            Preview: <strong>{formatDateCompact('2026-06-04T14:30:00Z')}</strong>
          </p>
        </div>
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">visibility</span>
          <h3>Display Options</h3>
        </div>

        <div className="checkbox-group">
          <input
            id="showStreamUrls"
            type="checkbox"
            checked={showStreamUrls}
            onChange={(e) => setShowStreamUrls(e.target.checked)}
          />
          <div className="checkbox-content">
            <label htmlFor="showStreamUrls">Show stream URLs in the UI</label>
            <p>
              Display the full stream URL below each stream and channel. Disable this for cleaner
              screenshots or to hide sensitive URL information.
            </p>
          </div>
        </div>

        <div className="checkbox-group">
          <input
            id="hideAutoSyncGroups"
            type="checkbox"
            checked={hideAutoSyncGroups}
            onChange={(e) => setHideAutoSyncGroups(e.target.checked)}
          />
          <div className="checkbox-content">
            <label htmlFor="hideAutoSyncGroups">Hide auto-sync groups by default</label>
            <p>
              Automatically hide channel groups that are managed by Dispatcharr's M3U auto-sync feature.
              You can still show them using the filter in the Channel Manager tab.
            </p>
          </div>
        </div>

        <div className="checkbox-group">
          <input
            id="allowMultiProviderAutoSync"
            type="checkbox"
            checked={allowMultiProviderAutoSync}
            onChange={(e) => setAllowMultiProviderAutoSync(e.target.checked)}
            disabled={!user?.is_admin}
          />
          <div className="checkbox-content">
            <label htmlFor="allowMultiProviderAutoSync">Allow multi-provider auto-sync on shared groups</label>
            <p>
              Dispatcharr channel groups are global — a group with the same name on two M3U
              providers shares one underlying group ID. By default, ECM locks a group's Auto-Sync
              controls to whichever account enabled it first, to prevent two providers from
              silently double-creating channels for the same group. Enabling this lets you
              auto-sync the same group from multiple providers, as Dispatcharr itself allows,
              but it <strong>can create duplicate channels</strong> if both providers stream the
              same content. An informational icon still marks groups shared across providers.
              {!user?.is_admin && ' Only an administrator can change this safety setting.'}
            </p>
          </div>
        </div>

        <div className="checkbox-group">
          <input
            id="hideUngroupedStreams"
            type="checkbox"
            checked={hideUngroupedStreams}
            onChange={(e) => setHideUngroupedStreams(e.target.checked)}
          />
          <div className="checkbox-content">
            <label htmlFor="hideUngroupedStreams">Hide ungrouped streams</label>
            <p>
              Hide streams that don't have a group assigned (no group-title in M3U).
              These streams appear under "Ungrouped" in the Streams pane.
            </p>
          </div>
        </div>

        <div className="checkbox-group">
          <input
            id="hideEpgUrls"
            type="checkbox"
            checked={hideEpgUrls}
            onChange={(e) => setHideEpgUrls(e.target.checked)}
          />
          <div className="checkbox-content">
            <label htmlFor="hideEpgUrls">Hide EPG URLs</label>
            <p>
              Hide EPG source URLs in the EPG Manager tab. Enable this to prevent
              accidental exposure of sensitive EPG URLs in screenshots or screen shares.
            </p>
          </div>
        </div>

        <div className="checkbox-group">
          <input
            id="hideM3uUrls"
            type="checkbox"
            checked={hideM3uUrls}
            onChange={(e) => setHideM3uUrls(e.target.checked)}
          />
          <div className="checkbox-content">
            <label htmlFor="hideM3uUrls">Hide M3U URLs</label>
            <p>
              Hide M3U server URLs in the M3U Manager tab. Enable this to prevent
              accidental exposure of sensitive M3U URLs in screenshots or screen shares.
            </p>
          </div>
        </div>

        <div className="form-group">
          <label htmlFor="gracenoteConflictMode">Gracenote ID Conflict Handling</label>
          <CustomSelect
            value={gracenoteConflictMode}
            onChange={(val) => setGracenoteConflictMode(val as GracenoteConflictMode)}
            options={[
              { value: 'ask', label: 'Ask me what to do (show conflict dialog)' },
              { value: 'skip', label: 'Skip channels with existing IDs' },
              { value: 'overwrite', label: 'Automatically overwrite existing IDs' },
            ]}
          />
          <p className="form-hint">
            When assigning Gracenote IDs, this controls what happens if a channel already has a
            different Gracenote ID. Choose "Ask" to review conflicts, "Skip" to leave existing
            IDs unchanged, or "Overwrite" to always replace with new IDs.
          </p>
        </div>
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">play_circle</span>
          <h3>VLC Integration</h3>
        </div>

        <div className="form-group">
          <label htmlFor="vlcOpenBehavior">Open in VLC Behavior</label>
          <CustomSelect
            value={vlcOpenBehavior}
            onChange={(val) => setVlcOpenBehavior(val as 'protocol_only' | 'm3u_fallback' | 'm3u_only')}
            options={[
              { value: 'protocol_only', label: 'Try VLC Protocol (show helper if it fails)' },
              { value: 'm3u_fallback', label: 'Try VLC Protocol, then fallback to M3U download' },
              { value: 'm3u_only', label: 'Always download M3U file' },
            ]}
          />
          <p className="form-hint">
            Controls what happens when you click "Open in VLC". The vlc:// protocol requires
            browser extensions on some platforms. If "protocol_only" fails, a helper modal
            will guide you to install the necessary extension.
          </p>
        </div>
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">play_circle</span>
          <h3>Stream Preview</h3>
        </div>

        <div className="form-group">
          <label htmlFor="streamPreviewMode">Browser Playback Mode</label>
          <CustomSelect
            value={streamPreviewMode}
            onChange={(value) => setStreamPreviewMode(value as StreamPreviewMode)}
            options={[
              { value: 'passthrough', label: 'Direct Playback (may fail on AC-3/E-AC-3 audio)' },
              { value: 'transcode', label: 'Transcode Audio to AAC (CPU intensive, best compatibility)' },
              { value: 'video_only', label: 'Video Only - No Audio (fast preview)' },
            ]}
          />
          <p className="form-hint">
            Controls how streams are played in the browser preview. Many IPTV streams use
            AC-3 or E-AC-3 audio codecs which aren't supported by Chrome. Use "Transcode"
            for best compatibility, or "Video Only" for quick visual previews without audio.
            Transcoding requires FFmpeg on the backend and uses more CPU.
          </p>
        </div>
        <div className="form-group">
          <label htmlFor="streamUserAgent">Stream User-Agent</label>
          <CustomSelect
            id="streamUserAgent"
            ariaLabel="Stream User-Agent"
            value={streamUserAgent}
            onChange={(value) => setStreamUserAgent(value as StreamUserAgent)}
            options={[
              { value: 'dispatcharr', label: 'Use Dispatcharr User-Agent (Default)' },
              { value: 'chrome', label: 'Chrome' },
              { value: 'firefox', label: 'Firefox' },
              { value: 'safari', label: 'Safari' },
              { value: 'vlc', label: 'VLC' },
              { value: 'tivimate', label: 'TiviMate' },
            ]}
          />
          <p className="form-hint">
            Shared by direct stream previews and all ECM probes, including bitrate,
            resolution and black screen scans. Default uses the Dispatcharr M3U account
            User-Agent, then its global default. Presets use fixed browser/player versions
            for compatibility. Channel previews use Dispatcharr's proxy, which controls its own
            provider User-Agent. Save Settings to apply to new previews and probes.
          </p>
        </div>
      </div>

      </fieldset>
      {/* The id is pinned to its pre-rename value (bead 70u0r.5): the rail slugs
          an unpinned id from the label, so renaming the heading would kill
          every shared ?section= link to this section. */}
      <div className="settings-section" data-section-id="settings-appearance-section-notifications">
        <div className="settings-section-header">
          <span className="material-icons">notifications</span>
          <h3>Toast Notifications</h3>
        </div>

        <p className="form-hint" style={{ marginBottom: '1rem' }}>
          ECM displays toast notifications for important events like task completions,
          errors, and system messages. Notification history is accessible via the bell
          icon in the header. Configure alert methods in Settings → Notification Settings to
          receive notifications via Discord, Telegram, or email.
        </p>

        <div className="form-group">
          <label>Notification History</label>
          <p className="form-hint">
            Clear old notifications from the history. This removes notifications from the
            dropdown but does not affect alert methods.
          </p>
          <div style={{ display: 'flex', gap: '0.75rem', marginTop: '0.75rem' }}>
            <button
              type="button"
              className="btn-secondary"
              onClick={async () => {
                try {
                  const result = await api.clearNotifications(true);
                  alert(`Cleared ${result.deleted} read notification(s)`);
                } catch (err) {
                  logger.error('Failed to clear notifications', err);
                  alert('Failed to clear notifications');
                }
              }}
            >
              <span className="material-icons" style={{ fontSize: '18px' }}>done_all</span>
              Clear Read
            </button>
            <button
              type="button"
              className="btn-secondary"
              onClick={async () => {
                if (!confirm('Are you sure you want to clear ALL notifications?')) return;
                try {
                  const result = await api.clearNotifications(false);
                  alert(`Cleared ${result.deleted} notification(s)`);
                } catch (err) {
                  logger.error('Failed to clear notifications', err);
                  alert('Failed to clear notifications');
                }
              }}
              style={{ color: 'var(--danger-text)' }}
            >
              <span className="material-icons" style={{ fontSize: '18px' }}>delete_sweep</span>
              Clear All
            </button>
          </div>
        </div>
      </div>

      <div className="settings-actions">
        <div className="settings-actions-left" />
        <button className="btn-primary" onClick={handleSave} disabled={loading || sharedFieldsLocked}>
          <span className="material-icons">save</span>
          {loading ? 'Saving...' : 'Save Settings'}
        </button>
      </div>
    </div>
  );

  const renderChannelDefaultsPage = () => (
    <div className="settings-page">
      <fieldset className="settings-load-fields" disabled={sharedFieldsLocked}>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">edit</span>
          <h3>Channel Naming</h3>
        </div>

        <div className="checkbox-group">
          <input
            id="autoRename"
            type="checkbox"
            checked={autoRenameChannelNumber}
            onChange={(e) => setAutoRenameChannelNumber(e.target.checked)}
          />
          <div className="checkbox-content">
            <label htmlFor="autoRename">Auto-rename channel when number changes</label>
            <p>
              When enabled, if a channel name contains the old channel number, it will be
              automatically updated to the new number.
            </p>
          </div>
        </div>

        <div className="checkbox-group">
          <input
            id="includeNumber"
            type="checkbox"
            checked={includeChannelNumberInName}
            onChange={(e) => setIncludeChannelNumberInName(e.target.checked)}
          />
          <div className="checkbox-content">
            <label htmlFor="includeNumber">Include channel number in name</label>
            <p>
              Add the channel number as a prefix when creating channels (e.g., "101 - Sports Channel").
            </p>
          </div>
        </div>

        {includeChannelNumberInName && (
          <div className="separator-row indent">
            <span className="separator-row-label">Separator:</span>
            <div className="separator-buttons">
              <button
                type="button"
                className={`separator-btn ${channelNumberSeparator === '-' ? 'active' : ''}`}
                onClick={() => setChannelNumberSeparator('-')}
              >
                -
              </button>
              <button
                type="button"
                className={`separator-btn ${channelNumberSeparator === ':' ? 'active' : ''}`}
                onClick={() => setChannelNumberSeparator(':')}
              >
                :
              </button>
              <button
                type="button"
                className={`separator-btn ${channelNumberSeparator === '|' ? 'active' : ''}`}
                onClick={() => setChannelNumberSeparator('|')}
              >
                |
              </button>
            </div>
            <span className="separator-preview">e.g., "101 {channelNumberSeparator} Sports Channel"</span>
          </div>
        )}
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">schedule</span>
          <h3>Timezone Preference</h3>
        </div>

        <div className="form-group">
          <label htmlFor="timezone">Default timezone for regional channel variants</label>
          <CustomSelect
            value={timezonePreference}
            onChange={(val) => setTimezonePreference(val)}
            options={[
              { value: 'east', label: 'East Coast (prefer East feeds)' },
              { value: 'west', label: 'West Coast (prefer West feeds)' },
              { value: 'both', label: 'Keep Both (create separate channels)' },
            ]}
          />
          <p className="form-hint">
            When streams have East/West variants, this determines which to use by default.
          </p>
        </div>
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">people</span>
          <h3>Channel Profiles</h3>
        </div>

        <div className="form-group">
          <label>Default profiles for new channels</label>
          <p className="form-hint" style={{ marginTop: 0, marginBottom: '0.75rem' }}>
            Newly created channels will automatically be added to the selected profiles.
            {channelProfiles.length === 0 && (
              <span className="form-hint-warning"> No profiles available. Create profiles in the Channel Manager.</span>
            )}
          </p>
          {channelProfiles.length > 0 && (
            <div className="profile-checkbox-list">
              {channelProfiles.map((profile) => (
                <label key={profile.id} className="profile-checkbox">
                  <input
                    type="checkbox"
                    checked={defaultChannelProfileIds.includes(profile.id)}
                    onChange={(e) => {
                      if (e.target.checked) {
                        setDefaultChannelProfileIds([...defaultChannelProfileIds, profile.id]);
                      } else {
                        setDefaultChannelProfileIds(defaultChannelProfileIds.filter(id => id !== profile.id));
                      }
                    }}
                  />
                  <span className="profile-checkbox-label">{profile.name}</span>
                </label>
              ))}
            </div>
          )}
        </div>
      </div>

      <StreamWarningExclusionsSection readOnly={!isAdminUser} />

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">live_tv</span>
          <h3>EPG Matching</h3>
        </div>

        <div className="form-group">
          <div className="threshold-label-row">
            <label htmlFor="epgThreshold">Auto-match confidence threshold</label>
            <div className="threshold-input-group">
              <input
                id="epgThreshold"
                type="number"
                min="0"
                max="100"
                value={epgAutoMatchThreshold}
                onChange={(e) => {
                  const value = Math.max(0, Math.min(100, Number(e.target.value) || 0));
                  setEpgAutoMatchThreshold(value);
                }}
                className="threshold-input"
              />
              <span className="threshold-percent">%</span>
            </div>
          </div>
          <p className="form-hint">
            EPG matches with a confidence score at or above this threshold will be automatically assigned.
            Lower values match more channels automatically but may be less accurate.
            Set to 0 to require manual review for all matches.
          </p>
        </div>
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">merge_type</span>
          <h3>Stream Deduplication</h3>
        </div>

        <div className="form-group">
          <div className="threshold-label-row">
            <label htmlFor="dedupThreshold">Dedup confidence threshold</label>
            <div className="threshold-input-group">
              <input
                id="dedupThreshold"
                type="number"
                min="60"
                max="100"
                value={dedupThreshold}
                onChange={(e) => {
                  const value = Math.max(60, Math.min(100, Number(e.target.value) || 60));
                  setDedupThreshold(value);
                }}
                onBlur={(e) => {
                  const value = Math.max(60, Math.min(100, Number(e.target.value) || 60));
                  setDedupThreshold(value);
                }}
                className="threshold-input"
                data-testid="dedup-threshold-input"
              />
              <span className="threshold-percent">%</span>
            </div>
          </div>
          <p className="form-hint">
            Streams matching an existing channel at or above this confidence score are offered as merge
            candidates. Range: 60–100. Default: 80. Below 60% the matcher will not surface candidates
            (ADR-008 hard floor).
          </p>
        </div>

        <div className="checkbox-group">
          <input
            id="dedupM3uToastSuppressed"
            type="checkbox"
            checked={dedupM3uToastSuppressed}
            onChange={(e) => setDedupM3uToastSuppressed(e.target.checked)}
            data-testid="dedup-toast-suppressed-checkbox"
          />
          <div className="checkbox-content">
            <label htmlFor="dedupM3uToastSuppressed">Suppress &ldquo;pending merges queued&rdquo; toast after M3U refresh</label>
            <p>
              Pending merges are still queued and visible on the Pending Merges page; only the
              post-refresh toast notification is hidden.
            </p>
          </div>
        </div>
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">sort</span>
          <h3>Smart Sort</h3>
          {streamSortStrategy === 'priority' && (
            <button
              type="button"
              className="btn-secondary"
              onClick={() => setIsSortPriorityReorderMode((v) => !v)}
              title={isSortPriorityReorderMode ? 'Exit reorder mode' : 'Reorder priority'}
            >
              <span className="material-icons">
                {isSortPriorityReorderMode ? 'check' : 'reorder'}
              </span>
              {isSortPriorityReorderMode ? 'Done' : 'Reorder'}
            </button>
          )}
        </div>

        <div className="smart-sort-strategy" role="radiogroup" aria-label="Smart Sort strategy">
          <label
            className={`smart-sort-strategy-option ${streamSortStrategy === 'priority' ? 'is-active' : ''}`}
          >
            <input
              type="radio"
              className="sr-only"
              name="stream-sort-strategy"
              value="priority"
              checked={streamSortStrategy === 'priority'}
              onChange={() => setStreamSortStrategy('priority')}
              aria-label="Priority"
            />
            <span className="smart-sort-strategy-title">Priority</span>
            <span className="smart-sort-strategy-description">Rank enabled criteria from first to last.</span>
          </label>
          <label
            className={`smart-sort-strategy-option ${streamSortStrategy === 'points' ? 'is-active' : ''}`}
          >
            <input
              type="radio"
              className="sr-only"
              name="stream-sort-strategy"
              value="points"
              checked={streamSortStrategy === 'points'}
              onChange={() => {
                setStreamSortStrategy('points');
                setIsSortPriorityReorderMode(false);
              }}
              aria-label="Points"
            />
            <span className="smart-sort-strategy-title">Points</span>
            <span className="smart-sort-strategy-description">Add signed scores for every matching rule.</span>
          </label>
        </div>

        {streamSortStrategy === 'priority' ? (
          <>
            <div className="form-group">
              <p className="form-hint" style={{ marginTop: 0, marginBottom: '0.75rem' }}>
                Configure which criteria are used for stream sorting. Check/uncheck to enable/disable.
                Click Reorder to change priority. Enabled criteria appear in the sort dropdown and are used by Smart Sort.
              </p>

              {isSortPriorityReorderMode ? (
                <DndContext
                  sensors={sensors}
                  collisionDetection={closestCenter}
                  onDragEnd={handleSortPriorityDragEnd}
                >
                  <SortableContext items={streamSortPriority} strategy={verticalListSortingStrategy}>
                    <div className="sort-priority-list">
                      {streamSortPriority.map((criterion, index) => (
                        <SortablePriorityItem
                          key={criterion}
                          id={criterion}
                          index={index}
                          enabled={streamSortEnabled[criterion]}
                          onToggleEnabled={(id) => setStreamSortEnabled(prev => ({ ...prev, [id]: !prev[id] }))}
                        />
                      ))}
                    </div>
                  </SortableContext>
                </DndContext>
              ) : (
                <div className="sort-priority-list">
                  {streamSortPriority.map((criterion, index) => (
                    <SortablePriorityItem
                      key={criterion}
                      id={criterion}
                      index={index}
                      enabled={streamSortEnabled[criterion]}
                      onToggleEnabled={(id) => setStreamSortEnabled(prev => ({ ...prev, [id]: !prev[id] }))}
                    />
                  ))}
                </div>
              )}
            </div>

            <div className="form-group">
              <label className="checkbox-label">
                <input
                  type="checkbox"
                  checked={deprioritizeFailedStreams}
                  onChange={(e) => setDeprioritizeFailedStreams(e.target.checked)}
                />
                <span>Deprioritize Failed Streams</span>
              </label>
              <p className="form-hint">
                When enabled, streams that fail probe checks (dead/timeout) will automatically be sorted to the bottom when using stream sorting features.
                This ensures working streams are prioritized for playback.
              </p>
            </div>

            {deprioritizeFailedStreams && (
              <>
              <div className="form-group">
                <label className="checkbox-label">
                  <input
                    type="checkbox"
                    checked={deprioritizeBlackScreen}
                    onChange={(e) => setDeprioritizeBlackScreen(e.target.checked)}
                  />
                  <span>Deprioritize Black Screen Streams</span>
                </label>
                <p className="form-hint">
                  When disabled, streams detected as black screen will be sorted by their actual quality stats (resolution, bitrate, etc.) instead of being pushed to the bottom.
                </p>
              </div>

              <div className="form-group">
                <label className="checkbox-label">
                  <input
                    type="checkbox"
                    checked={deprioritizeLowFps}
                    onChange={(e) => setDeprioritizeLowFps(e.target.checked)}
                  />
                  <span>Deprioritize Low FPS Streams</span>
                </label>
                <p className="form-hint">
                  When disabled, streams with low frame rates will be sorted by their actual quality stats instead of being pushed to the bottom.
                </p>
              </div>

              <div className="form-group">
                <label className="checkbox-label">
                  <input type="checkbox" checked={deprioritizeLowBitrate}
                    onChange={(e) => setDeprioritizeLowBitrate(e.target.checked)} />
                  <span>Deprioritize Low Bitrate Streams</span>
                </label>
                <p className="form-hint">
                  Off by default. In Priority mode, move low-bitrate streams below working streams
                  when Deprioritize Failed Streams is enabled. Classification remains visible when off.
                  In Points mode, use an explicit Low Bitrate rule instead.
                </p>
              </div>

              <div className="form-group">
                <label className="checkbox-label">
                  <input type="checkbox" checked={deprioritizeUnstable}
                    onChange={(e) => setDeprioritizeUnstable(e.target.checked)} />
                  <span>Deprioritize Unstable Streams</span>
                </label>
                <p className="form-hint">
                  Off by default. In Priority mode, move streams that Playback Probe marked unstable below
                  working streams when Deprioritize Failed Streams is enabled. In Points mode, use an
                  explicit Unstable Playback rule instead.
                </p>
              </div>

              <div className="form-group">
                <label className="checkbox-label">
                  <input type="checkbox" checked={deprioritizeStalled}
                    onChange={(e) => setDeprioritizeStalled(e.target.checked)} />
                  <span>Deprioritize Stalled Streams</span>
                </label>
                <p className="form-hint">
                  Off by default. In Priority mode, move streams whose delivery stopped during the probe&apos;s
                  bitrate sample below working streams when Deprioritize Failed Streams is enabled; by default
                  they sort below failed streams too. Slow delivery is not a stall, but a dropout on
                  ECM&apos;s own connection can look like one. In Points mode, use an explicit Stalled rule instead.
                </p>
              </div>

              <div className="form-group">
                <label className="form-label">Failed Stream Ordering</label>
                <p className="form-hint" style={{ marginTop: 0, marginBottom: '0.75rem' }}>
                  Click Reorder above to set the order of deprioritized streams. Streams in the first category sort higher (closer to working streams).
                </p>

                {isSortPriorityReorderMode ? (
                  <DndContext
                    sensors={sensors}
                    collisionDetection={closestCenter}
                    onDragEnd={handleFailedOrderDragEnd}
                  >
                    <SortableContext items={failedStreamSortOrder} strategy={verticalListSortingStrategy}>
                      <div className="sort-priority-list">
                        {failedStreamSortOrder.map((category, index) => (
                          <SortableFailedCategoryItem
                            key={category}
                            id={category}
                            index={index}
                          />
                        ))}
                      </div>
                    </SortableContext>
                  </DndContext>
                ) : (
                  <div className="sort-priority-list">
                    {failedStreamSortOrder.map((category, index) => (
                      <SortableFailedCategoryItem
                        key={category}
                        id={category}
                        index={index}
                      />
                    ))}
                  </div>
                )}
              </div>
              </>
            )}
          </>
        ) : (
          <div ref={pointRulesEditorRef} className="smart-sort-points-editor">
            <p className="form-hint smart-sort-points-copy">
              All matching rules add together. Rule order is organizational only and does not create precedence.
            </p>

            {streamSortPointRules.length === 0 ? (
              <p className="empty-inline">No point rules configured. Every stream will receive a score of 0.</p>
            ) : (
              <div className="smart-sort-point-rules">
                {streamSortPointRules.map((rule, index) => {
                  const config = POINT_CRITERION_CONFIG[rule.criterion];
                  const errors = validatePointRule(rule);
                  const valueErrorId = `smart-sort-rule-${index}-value-error`;
                  const pointsErrorId = `smart-sort-rule-${index}-points-error`;
                  const conditionId = `smart-sort-rule-${index}-condition`;
                  const operatorId = `smart-sort-rule-${index}-operator`;
                  const valueId = `smart-sort-rule-${index}-value`;
                  const pointsId = `smart-sort-rule-${index}-points`;
                  const operatorOptions = config.input === 'boolean'
                    ? BOOLEAN_POINT_OPERATOR_OPTIONS
                    : ORDERED_POINT_OPERATOR_OPTIONS;

                  return (
                    <div
                      key={`${rule.criterion}-${index}`}
                      className="smart-sort-point-rule"
                      data-testid="smart-sort-point-rule"
                    >
                      <div className="smart-sort-point-rule-header">
                        <span className="smart-sort-point-rule-title">Rule {index + 1}</span>
                        <div className="smart-sort-point-rule-actions">
                          <button
                            type="button"
                            className="btn-icon"
                            aria-label={`Move rule ${index + 1} up`}
                            title="Move rule up"
                            disabled={index === 0}
                            onClick={() => movePointRule(index, -1)}
                          >
                            <span className="material-icons" aria-hidden="true">arrow_upward</span>
                          </button>
                          <button
                            type="button"
                            className="btn-icon"
                            aria-label={`Move rule ${index + 1} down`}
                            title="Move rule down"
                            disabled={index === streamSortPointRules.length - 1}
                            onClick={() => movePointRule(index, 1)}
                          >
                            <span className="material-icons" aria-hidden="true">arrow_downward</span>
                          </button>
                          <button
                            type="button"
                            className="btn-icon"
                            aria-label={`Delete rule ${index + 1}`}
                            title="Delete rule"
                            onClick={() => editPointRules((rules) => rules.filter((_, ruleIndex) => ruleIndex !== index))}
                          >
                            <span className="material-icons" aria-hidden="true">delete</span>
                          </button>
                        </div>
                      </div>

                      <div className="smart-sort-point-rule-grid">
                        <div className="smart-sort-point-field">
                          <label htmlFor={conditionId}>Condition</label>
                          <CustomSelect
                            id={conditionId}
                            value={rule.criterion}
                            onChange={(value) => changePointRuleCriterion(index, value as StreamSortPointCriterion)}
                            options={POINT_CRITERION_OPTIONS}
                          />
                        </div>

                        <div className="smart-sort-point-field">
                          <label htmlFor={operatorId}>Operator</label>
                          <CustomSelect
                            id={operatorId}
                            value={rule.operator}
                            onChange={(value) => updatePointRule(index, { operator: value as StreamSortPointOperator })}
                            options={operatorOptions}
                            disabled={config.input === 'boolean'}
                          />
                        </div>

                        <div className="smart-sort-point-field">
                          <label htmlFor={valueId}>{config.valueLabel}</label>
                          {config.input === 'number' ? (
                            <input
                              id={valueId}
                              className="form-input"
                              type="number"
                              step={config.step}
                              value={typeof rule.value === 'number' && Number.isFinite(rule.value)
                                ? rule.value
                                : ''}
                              aria-invalid={Boolean(errors.value)}
                              aria-describedby={errors.value ? valueErrorId : undefined}
                              onChange={(event) => updatePointRule(index, {
                                value: event.target.value === ''
                                  ? Number.NaN
                                  : Number(event.target.value),
                              })}
                            />
                          ) : config.input === 'codec' ? (
                            <CustomSelect
                              id={valueId}
                              value={String(rule.value).toLowerCase()}
                              onChange={(value) => updatePointRule(index, { value })}
                              options={VIDEO_CODEC_OPTIONS}
                            />
                          ) : (
                            <CustomSelect
                              id={valueId}
                              value={String(rule.value)}
                              onChange={(value) => updatePointRule(index, { value: value === 'true' })}
                              options={BOOLEAN_POINT_VALUE_OPTIONS}
                            />
                          )}
                          {errors.value && <span id={valueErrorId} className="field-error">{errors.value}</span>}
                        </div>

                        <div className="smart-sort-point-field">
                          <label htmlFor={pointsId}>Points (signed integer)</label>
                          <input
                            id={pointsId}
                            className="form-input"
                            type="number"
                            step="1"
                            value={Number.isFinite(rule.points) ? rule.points : ''}
                            aria-invalid={Boolean(errors.points)}
                            aria-describedby={errors.points ? pointsErrorId : undefined}
                            onChange={(event) => updatePointRule(index, {
                              points: event.target.value === '' ? Number.NaN : Number(event.target.value),
                            })}
                          />
                          {errors.points && <span id={pointsErrorId} className="field-error">{errors.points}</span>}
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

            <button
              type="button"
              className="btn-secondary smart-sort-add-rule"
              onClick={() => editPointRules((rules) => [...rules, createPointRule()])}
            >
              <span className="material-icons" aria-hidden="true">add</span>
              Add rule
            </button>
          </div>
        )}

        <div className="form-group">
          <label className="form-label" id="smart-sort-tie-order-label">When streams tie</label>
          <p className="form-hint" style={{ marginTop: 0, marginBottom: '0.75rem' }}>
            Applies wherever Smart Sort runs, in both strategies, to streams the chosen criteria cannot
            tell apart.
          </p>
          <div className="smart-sort-strategy" role="radiogroup" aria-labelledby="smart-sort-tie-order-label">
            <label
              className={`smart-sort-strategy-option ${streamSortTieOrder === 'current_order' ? 'is-active' : ''}`}
            >
              <input
                type="radio"
                className="sr-only"
                name="stream-sort-tie-order"
                value="current_order"
                checked={streamSortTieOrder === 'current_order'}
                onChange={() => setStreamSortTieOrder('current_order')}
                aria-label="Keep my current order"
              />
              <span className="smart-sort-strategy-title">Keep my current order</span>
              <span className="smart-sort-strategy-description">
                Default. Tied streams stay in their current order in the channel, so a manual reorder survives
                the next sort.
              </span>
            </label>
            <label
              className={`smart-sort-strategy-option ${streamSortTieOrder === 'stream_id' ? 'is-active' : ''}`}
            >
              <input
                type="radio"
                className="sr-only"
                name="stream-sort-tie-order"
                value="stream_id"
                checked={streamSortTieOrder === 'stream_id'}
                onChange={() => setStreamSortTieOrder('stream_id')}
                aria-label="Sort by stream ID"
              />
              <span className="smart-sort-strategy-title">Sort by stream ID</span>
              <span className="smart-sort-strategy-description">
                Tied streams go lowest stream ID first, Smart Sort's original rule (before 0.18.2). A manual
                reorder of tied streams is undone at the next sort.
              </span>
            </label>
          </div>
        </div>
      </div>

      <div className="settings-actions">
        <div className="settings-actions-left" />
        <button className="btn-primary" onClick={handleSave} disabled={loading || sharedFieldsLocked}>
          <span className="material-icons">save</span>
          {loading ? 'Saving...' : 'Save Settings'}
        </button>
      </div>
      </fieldset>
    </div>
  );

  const renderNormalizationPage = () => (
    <div className="settings-page">
      <fieldset className="settings-load-fields" disabled={sharedFieldsLocked}>
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">auto_fix_high</span>
          <h3>Default Behavior</h3>
        </div>
        <p className="form-hint" style={{ marginBottom: '1rem' }}>
          When this is enabled, the "Apply normalization rules" checkbox will be checked by default
          when creating channels from streams. You can still toggle it per-operation.
        </p>

        <div className="form-group">
          <label className="checkbox-label">
            <input
              type="checkbox"
              checked={normalizeOnChannelCreate}
              onChange={(e) => setNormalizeOnChannelCreate(e.target.checked)}
            />
            <span>Apply normalization by default when creating channels</span>
          </label>
        </div>
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">public</span>
          <h3>Country Prefix Format</h3>
        </div>
        <p className="form-hint" style={{ marginBottom: '1rem' }}>
          Use the Country tag group below to strip country prefixes. Enable this option to instead
          keep them with a consistent separator format.
        </p>

        <div className="form-group">
          <label className="checkbox-label">
            <input
              type="checkbox"
              checked={includeCountryInName}
              onChange={(e) => {
                setIncludeCountryInName(e.target.checked);
                if (e.target.checked) {
                  setRemoveCountryPrefix(false);
                }
              }}
            />
            <span>Normalize country prefix format</span>
          </label>
        </div>

        {includeCountryInName && (
          <div className="separator-row indent">
            <span className="separator-row-label">Separator:</span>
            <div className="separator-buttons">
              <button
                type="button"
                className={`separator-btn ${countrySeparator === '-' ? 'active' : ''}`}
                onClick={() => setCountrySeparator('-')}
              >
                -
              </button>
              <button
                type="button"
                className={`separator-btn ${countrySeparator === ':' ? 'active' : ''}`}
                onClick={() => setCountrySeparator(':')}
              >
                :
              </button>
              <button
                type="button"
                className={`separator-btn ${countrySeparator === '|' ? 'active' : ''}`}
                onClick={() => setCountrySeparator('|')}
              >
                |
              </button>
            </div>
            <span className="separator-preview">e.g., "US {countrySeparator} Sports Channel"</span>
          </div>
        )}
      </div>

      </fieldset>
      {/* Advanced Normalization Rules Engine */}
      <NormalizationEngineSection />

      <div className="settings-section" data-section-id="settings-normalization-section-mapped-channels">
        <div className="settings-section-header">
          <span className="material-icons" aria-hidden="true">link</span>
          <h3>Mapped channels</h3>
        </div>
        <MappedChannels />
      </div>

      <div className="settings-actions">
        <div className="settings-actions-left" />
        <button className="btn-primary" onClick={handleSave} disabled={loading || sharedFieldsLocked}>
          <span className="material-icons">save</span>
          {loading ? 'Saving...' : 'Save Settings'}
        </button>
      </div>
    </div>
  );

  // State for new email input in digest settings
  const [newDigestEmail, setNewDigestEmail] = useState('');

  // Handle SMTP test
  const handleTestSmtp = async () => {
    if (!smtpHost || !smtpFromEmail || !smtpTestEmail) {
      notifications.error('SMTP host, from email, and test recipient are required', 'SMTP Test');
      return;
    }
    // Bead ivxuv: the backend uses the saved password for the saved host only.
    if (smtpPasswordRequired) {
      notifications.error('Enter the SMTP password to test a host other than the saved one.', 'SMTP Test');
      return;
    }
    // Bead sx6mj: nor over an unencrypted connection when it was saved for one.
    if (smtpPasswordRequiredForSecurity) {
      notifications.error('Enter the SMTP password to test with Security set to None.', 'SMTP Test');
      return;
    }
    if (smtpPasswordRequiredForPort) {
      notifications.error('Enter the SMTP password to test a port other than the saved one.', 'SMTP Test');
      return;
    }

    setSmtpTesting(true);

    try {
      const result = await api.testSmtpConnection({
        smtp_host: smtpHost,
        smtp_port: smtpPort,
        smtp_user: smtpUser,
        smtp_password: smtpPassword,
        smtp_from_email: smtpFromEmail,
        smtp_from_name: smtpFromName,
        smtp_use_tls: smtpUseTls,
        smtp_use_ssl: smtpUseSsl,
        to_email: smtpTestEmail,
      });
      if (result.success) {
        notifications.success(result.message, 'SMTP Test');
      } else {
        notifications.error(result.message, 'SMTP Test');
      }
    } catch (err) {
      logger.error('SettingsTab: failed to test SMTP connection', err);
      notifications.error('Failed to test SMTP connection', 'SMTP Test');
    } finally {
      setSmtpTesting(false);
    }
  };

  const renderChannelPipelinePage = () => (
    <div className="settings-page">
      <fieldset className="settings-load-fields" disabled={sharedFieldsLocked}>

      {/* Stream Name Exclusion List */}
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">block</span>
          <h3>Stream Name Exclusion</h3>
        </div>
        <div className="settings-group">
          <div className="form-group-vertical">
            <label>Excluded Terms</label>
            <span className="form-description">
              Streams whose name contains any of these terms (case-insensitive) will be excluded from the pipeline.
            </span>
            <div className="email-recipients-list">
              {channelPipelineExcludedTerms.length === 0 ? (
                <span className="empty-inline">No excluded terms configured</span>
              ) : (
                channelPipelineExcludedTerms.map((term) => (
                  <span key={term} className="email-recipient-tag">
                    {term}
                    <button
                      className="remove-btn"
                      onClick={() => setChannelPipelineExcludedTerms(prev => prev.filter(t => t !== term))}
                      title="Remove term"
                      aria-label="Remove term"
                    >
                      <span className="material-icons" aria-hidden="true">close</span>
                    </button>
                  </span>
                ))
              )}
            </div>
            <div className="add-email-row">
              <input
                type="text"
                placeholder='e.g. PPV, Adult, XXX'
                value={newExcludedTermInput}
                onChange={(e) => setNewExcludedTermInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && newExcludedTermInput.trim()) {
                    const term = newExcludedTermInput.trim();
                    if (!channelPipelineExcludedTerms.includes(term)) {
                      setChannelPipelineExcludedTerms(prev => [...prev, term]);
                    }
                    setNewExcludedTermInput('');
                  }
                }}
              />
              <button
                className="btn-secondary"
                onClick={() => {
                  const term = newExcludedTermInput.trim();
                  if (term && !channelPipelineExcludedTerms.includes(term)) {
                    setChannelPipelineExcludedTerms(prev => [...prev, term]);
                  }
                  setNewExcludedTermInput('');
                }}
                disabled={!newExcludedTermInput.trim()}
              >
                <span className="material-icons">add</span>
                Add
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* M3U Group Exclusion List */}
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">folder_off</span>
          <h3>M3U Group Exclusion</h3>
        </div>
        <div className="settings-group">
          <div className="form-group-vertical">
            <label>Excluded Groups</label>
            <span className="form-description">
              Streams belonging to any of these M3U groups (case-insensitive exact match) will be excluded.
            </span>
            <div className="email-recipients-list">
              {channelPipelineExcludedGroups.length === 0 ? (
                <span className="empty-inline">No excluded groups configured</span>
              ) : (
                channelPipelineExcludedGroups.map((group) => (
                  <span key={group} className="email-recipient-tag">
                    {group}
                    <button
                      className="remove-btn"
                      onClick={() => setChannelPipelineExcludedGroups(prev => prev.filter(g => g !== group))}
                      title="Remove group"
                      aria-label="Remove group"
                    >
                      <span className="material-icons" aria-hidden="true">close</span>
                    </button>
                  </span>
                ))
              )}
            </div>
            <div className="add-email-row">
              <CustomSelect
                value={selectedExcludeGroup}
                onChange={(val) => setSelectedExcludeGroup(val)}
                searchable
                searchPlaceholder="Search groups..."
                placeholder="Select a group to exclude..."
                options={availableStreamGroups
                  .filter(g => !channelPipelineExcludedGroups.some(eg => eg.toLowerCase() === g.toLowerCase()))
                  .map(g => ({ value: g, label: g }))}
              />
              <button
                className="btn-secondary"
                onClick={() => {
                  if (selectedExcludeGroup && !channelPipelineExcludedGroups.includes(selectedExcludeGroup)) {
                    setChannelPipelineExcludedGroups(prev => [...prev, selectedExcludeGroup]);
                  }
                  setSelectedExcludeGroup('');
                }}
                disabled={!selectedExcludeGroup}
              >
                <span className="material-icons">add</span>
                Add
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* Auto-Sync Group Exclusion */}
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">sync_disabled</span>
          <h3>Auto-Sync Group Exclusion</h3>
        </div>
        <div className="settings-group">
          <div className="form-group-vertical">
            <label className="checkbox-label">
              <input
                type="checkbox"
                checked={channelPipelineExcludeAutoSyncGroups}
                onChange={(e) => setChannelPipelineExcludeAutoSyncGroups(e.target.checked)}
              />
              Exclude streams in Auto Channel Sync groups
            </label>
            <span className="form-description">
              When enabled, streams belonging to Dispatcharr channel groups that have Auto Channel Sync
              enabled will be excluded from the channel pipeline.
            </span>
          </div>
        </div>
      </div>

      {/* Runaway Safety Cap (GH #473 OOM safety valve) */}
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">shield</span>
          <h3>Runaway Safety Cap</h3>
        </div>
        <div className="settings-group">
          <div className="form-group-vertical">
            <label htmlFor="maxAutoCreatedChannelsPerRun">Max channels created per run</label>
            <input
              type="number"
              id="maxAutoCreatedChannelsPerRun"
              value={maxAutoCreatedChannelsPerRun}
              onChange={(e) => setMaxAutoCreatedChannelsPerRun(parseInt(e.target.value, 10) || 0)}
              min={0}
              disabled={!user?.is_admin}
            />
            <p className="field-hint">
              The per-run runaway safety cap. If a single channel pipeline run would create
              more than this many channels it stops early (status &quot;capped&quot;), leaving the
              channels it already created in place. Default 500. Set to 0 to disable the cap.
              The channel pipeline is idempotent — running it again continues from where a capped run
              stopped, so you can leave the cap in place and re-run rather than raising it.
              {!user?.is_admin && ' Only an administrator can change this safety setting.'}
            </p>
          </div>
          <div className="form-group-vertical">
            <label htmlFor="maxChannelPipelineLogEntries">Max execution-log entries per run</label>
            <input
              type="number"
              id="maxChannelPipelineLogEntries"
              value={maxChannelPipelineLogEntries}
              onChange={(e) => setMaxChannelPipelineLogEntries(parseInt(e.target.value, 10) || 0)}
              min={0}
              disabled={!user?.is_admin}
            />
            <p className="field-hint">
              Caps how many per-stream trace entries each non-dry-run keeps in memory (the
              dominant memory consumer on a runaway run). Dry-runs always keep the full trace.
              Default 500. Set to 0 to disable the cap.
              {!user?.is_admin && ' Only an administrator can change this safety setting.'}
            </p>
          </div>
        </div>
      </div>

      </fieldset>
      {/* Event Sync team-alias dictionary (bead ti939.4.2). Self-contained:
          loads and saves through its own /api/event-sync/team-aliases
          endpoints — deliberately NOT part of this page's Save Settings
          button below. Admin-only for writes like every setting (bead suwcv). */}
      <EventSyncTeamAliasesSection readOnly={!isAdminUser} />

      <div className="settings-actions">
        <div className="settings-actions-left" />
        <button className="btn-primary" onClick={handleSave} disabled={loading || sharedFieldsLocked}>
          <span className="material-icons">save</span>
          {loading ? 'Saving...' : 'Save Settings'}
        </button>
      </div>
    </div>
  );

  const renderEmailSettingsPage = () => (
    <div className="settings-page">
      <fieldset className="settings-load-fields" disabled={sharedFieldsLocked}>

      {/* bead qsqfv: the origin ECM puts into links it emails out. Lives on
          this page because every link it governs today leaves in an email, and
          it is the first thing to get right for a password-reset email to be
          both usable and safe. */}
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">link</span>
          <h3>Public Base URL</h3>
          <span className={`badge badge-sm ${publicBaseUrl.trim() ? 'badge-success' : 'badge-warning'}`}>
            {publicBaseUrl.trim() ? 'Configured' : 'Not set'}
          </span>
        </div>
        <p className="section-description">
          The address your users reach ECM at. Links ECM emails out, such as the password-reset
          link, are built from it.
        </p>

        <div className="form-group-vertical">
          <label htmlFor="publicBaseUrl">Public Base URL</label>
          <input
            type="text"
            id="publicBaseUrl"
            value={publicBaseUrl}
            onChange={(e) => setPublicBaseUrl(e.target.value)}
            placeholder="https://ecm.example.com"
          />
          <p className="field-hint">
            Scheme and host only, no path (for example <code>https://ecm.example.com</code> or{' '}
            <code>http://192.168.1.10:6100</code>). While this is empty, reset links are built from
            the <code>Host</code> / <code>X-Forwarded-Host</code> header on the incoming request,
            which the sender controls: anyone who knows a user's email address can then have ECM
            mail that user a reset link pointing at a host of their choosing.
          </p>
        </div>
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">mail_outline</span>
          <h3>SMTP Configuration</h3>
          <span className={`badge badge-sm ${smtpConfigured ? 'badge-success' : ''}`}>
            {smtpConfigured ? 'Configured' : 'Unconfigured'}
          </span>
        </div>
        <p className="section-description">
          Configure your SMTP server to enable email features. These settings are used by M3U Digest
          reports and Email alert methods.
        </p>

        <div className="form-group-vertical">
          <label htmlFor="smtpHost">SMTP Host</label>
          <input
            type="text"
            id="smtpHost"
            value={smtpHost}
            onChange={(e) => setSmtpHost(e.target.value)}
            placeholder="smtp.example.com"
          />
          <p className="field-hint">Your email provider's SMTP server address (e.g., smtp.gmail.com)</p>
        </div>

        <div className="form-row">
          <div className="form-group-vertical">
            <label htmlFor="smtpPort">SMTP Port</label>
            <input
              type="number"
              id="smtpPort"
              value={smtpPort}
              onChange={(e) => setSmtpPort(parseInt(e.target.value, 10) || 587)}
              min={1}
              max={65535}
            />
            <p className="field-hint">Usually 587 (TLS), 465 (SSL), or 25 (unencrypted)</p>
          </div>

          <div className="form-group-vertical">
            <label htmlFor="smtpSecurity">Security</label>
            <select
              id="smtpSecurity"
              value={smtpUseSsl ? 'ssl' : smtpUseTls ? 'tls' : 'none'}
              onChange={(e) => {
                const val = e.target.value;
                setSmtpUseTls(val === 'tls');
                setSmtpUseSsl(val === 'ssl');
              }}
            >
              <option value="tls">TLS (STARTTLS)</option>
              <option value="ssl">SSL</option>
              <option value="none">None</option>
            </select>
            <p className="field-hint">TLS is recommended for most providers</p>
          </div>
        </div>

        <div className="form-row">
          <div className="form-group-vertical">
            <label htmlFor="smtpUser">Username (optional)</label>
            <input
              type="text"
              id="smtpUser"
              value={smtpUser}
              onChange={(e) => setSmtpUser(e.target.value)}
              placeholder="user@example.com"
            />
            <p className="field-hint">Usually your email address</p>
          </div>

          <div className="form-group-vertical">
            <label htmlFor="smtpPassword">Password (optional)</label>
            <input
              type="password"
              id="smtpPassword"
              value={smtpPassword}
              onChange={(e) => setSmtpPassword(e.target.value)}
              placeholder="••••••••"
            />
            <p className="field-hint">
              App password recommended for Gmail/OAuth providers.
              {smtpPasswordConfigured && ' A password is stored. Leave blank to keep it, unless you change the SMTP host or port or set Security to None: each needs the password again.'}
            </p>
            {smtpPasswordRequired && (
              <p className="field-error" role="alert" data-testid="smtp-password-required-hint">
                The SMTP host changed, so enter the password again. ECM only sends the saved password to the saved host.
              </p>
            )}
            {smtpPasswordRequiredForSecurity && (
              <p className="field-error" role="alert" data-testid="smtp-password-security-hint">
                Security is set to None, so enter the password again. ECM only sends the saved password over an encrypted connection.
              </p>
            )}
            {smtpPasswordRequiredForPort && (
              <p className="field-error" role="alert" data-testid="smtp-password-port-hint">
                The SMTP port changed, so enter the password again. ECM only sends the saved password to the saved host and port.
              </p>
            )}
          </div>
        </div>

        <div className="form-row">
          <div className="form-group-vertical">
            <label htmlFor="smtpFromEmail">From Email</label>
            <input
              type="email"
              id="smtpFromEmail"
              value={smtpFromEmail}
              onChange={(e) => setSmtpFromEmail(e.target.value)}
              placeholder="noreply@example.com"
            />
            <p className="field-hint">The sender email address</p>
          </div>

          <div className="form-group-vertical">
            <label htmlFor="smtpFromName">From Name</label>
            <input
              type="text"
              id="smtpFromName"
              value={smtpFromName}
              onChange={(e) => setSmtpFromName(e.target.value)}
              placeholder="ECM Alerts"
            />
            <p className="field-hint">Display name for the sender</p>
          </div>
        </div>
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">send</span>
          <h3>Test Connection</h3>
        </div>
        <p className="section-description">
          Send a test email to verify your SMTP settings are configured correctly.
        </p>

        <div className="form-group-vertical">
          <label htmlFor="smtpTestEmail">Test Recipient Email</label>
          <div className="input-with-button">
            <input
              type="email"
              id="smtpTestEmail"
              value={smtpTestEmail}
              onChange={(e) => setSmtpTestEmail(e.target.value)}
              placeholder="your@email.com"
            />
            <button
              className="btn-test"
              onClick={handleTestSmtp}
              disabled={smtpTesting || !smtpHost || !smtpFromEmail || !smtpTestEmail}
            >
              {smtpTesting ? (
                <>
                  <span className="material-icons spinning">sync</span>
                  Testing...
                </>
              ) : (
                <>
                  <span className="material-icons">send</span>
                  Send Test Email
                </>
              )}
            </button>
          </div>
        </div>

      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">alternate_email</span>
          <h3>Email Alert Recipients</h3>
          <span
            className={`badge badge-sm ${(smtpAlertRecipientsPersisted.methodId && smtpAlertRecipientsPersisted.recipients.trim()) ? 'badge-success' : ''}`}
          >
            {(smtpAlertRecipientsPersisted.methodId && smtpAlertRecipientsPersisted.recipients.trim()) ? 'Configured' : 'Unconfigured'}
          </span>
          {smtpAlertRecipientsLastSavedAt && (
            <span className="settings-saved-at">
              Saved at {smtpAlertRecipientsLastSavedAt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
            </span>
          )}
        </div>
        <p className="section-description">
          Scheduled tasks use the Email alert channel to send notifications. Add one or more recipient email addresses here.
        </p>
        {!smtpAlertRecipientsPersisted.methodId && !smtpAlertRecipientsPersisted.recipients.trim() && (
          <p className="empty-inline">
            No recipients configured. Scheduled task email alerts won&apos;t be delivered until you add at least one recipient.
          </p>
        )}

        <div className="form-group-vertical">
          <label htmlFor="smtpAlertRecipients">Email alert recipients</label>
          <div className="input-with-button">
            <input
              type="email"
              multiple
              id="smtpAlertRecipients"
              value={smtpAlertRecipients}
              onChange={(e) => setSmtpAlertRecipients(e.target.value)}
              onBlur={handleBlurSmtpRecipients}
              onPaste={(e) => {
                const text = e.clipboardData.getData('text');
                const { needsRewrite, normalized } = normalizeSmtpRecipientsPaste(text);
                if (needsRewrite) {
                  e.preventDefault();
                  const el = e.currentTarget;
                  const start = el.selectionStart ?? el.value.length;
                  const end = el.selectionEnd ?? el.value.length;
                  const next = el.value.slice(0, start) + normalized + el.value.slice(end);
                  setSmtpAlertRecipients(next);
                }
              }}
              placeholder={smtpAlertRecipientsLoading ? 'Loading recipients…' : 'you@example.com, another@example.com'}
              disabled={smtpAlertRecipientsLoading || !isAdminUser}
              aria-invalid={smtpAlertRecipientsError ? 'true' : 'false'}
              className={`${smtpAlertRecipientsError ? 'is-error' : ''} ${smtpAlertRecipientsFlashState === 'success' ? 'is-success' : ''}`.trim()}
            />
            <button
              className="btn-test"
              onClick={handleSaveSmtpRecipients}
              disabled={smtpAlertRecipientsSaving || smtpAlertRecipientsLoading || !isAdminUser}
            >
              {smtpAlertRecipientsSaving ? (
                <>
                  <span className="material-icons spinning">sync</span>
                  Saving...
                </>
              ) : (
                <>
                  <span className="material-icons">save</span>
                  Save Recipients
                </>
              )}
            </button>
          </div>
          {smtpAlertRecipientsError && (
            <p className="field-error" role="alert">
              {smtpAlertRecipientsError}
            </p>
          )}
          <p className="field-hint">
            Comma-separated list (`,`). Requires SMTP settings above to be configured.
            {smtpAlertRecipientsLoading ? ' Loading recipients…' : ''}
            {!isAdminUser && ' Only an administrator can view or change alert recipients.'}
          </p>
        </div>
      </div>

      </fieldset>
      <AlertMethodsSection isAdmin={isAdminUser} onMethodsChanged={handleAlertMethodsChanged} />

      <div className="settings-actions">
        <button
          className="btn-primary"
          onClick={handleSave}
          disabled={loading || sharedFieldsLocked}
        >
          {loading ? 'Saving...' : 'Save Settings'}
        </button>
      </div>
    </div>
  );

  // Integrations page (bd-8wc6q / bd-r5f0c.5, epic bd-2cenq). Third-party
  // server integrations: Emby, Plex, Jellyfin. Distinct from "Linked
  // Accounts" (ECM-internal M3U account linking) and from the Dispatcharr
  // connection on the General page (the primary upstream).
  const renderIntegrationsPage = () => (
    <div className="settings-page">
      <fieldset className="settings-load-fields" disabled={sharedFieldsLocked}>

      {/* Emby Integration */}
      <div id="emby-integration" className="settings-section" data-testid="emby-integration-section">
        <div className="settings-section-header">
          <span className="material-icons">live_tv</span>
          <h3>Emby Integration</h3>
          <span className={`badge badge-sm ${embyEnabled && embyApiKeyConfigured ? 'badge-success' : ''}`}>
            {embyEnabled && embyApiKeyConfigured ? 'Configured' : 'Unconfigured'}
          </span>
        </div>

        <div className="settings-group">
          <div className="form-group-vertical">
            <span className="form-description">
              When enabled, ECM cross-references active stream sessions against the operator's Emby
              <code> /Sessions </code>feed so Stats can attribute real Emby usernames instead of
              collapsing every Emby-mediated pull to the proxy IP.
            </span>
          </div>

          <div className="checkbox-group">
            <input
              id="embyEnabled"
              type="checkbox"
              checked={embyEnabled}
              onChange={(e) => setEmbyEnabled(e.target.checked)}
              data-testid="emby-enabled-checkbox"
            />
            <div className="checkbox-content">
              <label htmlFor="embyEnabled">Enable Emby user attribution</label>
              <p>Requires base URL and API key below. Disabling stops the cross-reference but does not clear stored values.</p>
            </div>
          </div>

          <div className="form-group-vertical">
            <label htmlFor="embyBaseUrl">Emby base URL</label>
            <span className="form-description">
              Full URL to your Emby server (e.g. <code>http://emby.local:8096</code>). ECM keeps only
              the scheme, host and port, so a reverse proxy must serve Emby at the root of its host or port.
            </span>
            <input
              id="embyBaseUrl"
              type="text"
              value={embyBaseUrl}
              onChange={(e) => setEmbyBaseUrl(e.target.value)}
              placeholder="http://emby.local:8096"
              data-testid="emby-base-url-input"
              className="settings-text-input"
            />
          </div>

          <div className="form-group-vertical">
            <label htmlFor="embyApiKey">Emby API key</label>
            <span className="form-description">
              Generate in Emby: Dashboard → API Keys → New API Key. Stored plaintext at rest, same as the
              Dispatcharr API key. {embyApiKeyConfigured ? 'A key is stored. Leave blank to keep it, unless you change the base URL: a new URL needs the key again.' : 'No key stored.'}
            </span>
            <input
              id="embyApiKey"
              type="password"
              value={embyApiKey}
              onChange={(e) => setEmbyApiKey(e.target.value)}
              placeholder={embyApiKeyConfigured ? '••••••••' : 'Paste your Emby API key'}
              data-testid="emby-api-key-input"
              className="settings-text-input"
              autoComplete="new-password"
            />
            {embyApiKeyRequired && (
              <p className="field-error" role="alert" data-testid="emby-api-key-required-hint">
                The base URL changed, so enter the API key again. ECM only sends the saved key to the saved server.
              </p>
            )}
          </div>

          <div className="integration-test-actions">
            <button
              type="button"
              className="btn-secondary"
              onClick={handleTestEmbyConnection}
              disabled={embyTestStatus === 'testing'}
              data-testid="emby-test-connection-btn"
            >
              <span className="material-icons">
                {embyTestStatus === 'testing' ? 'sync' : 'cable'}
              </span>
              {embyTestStatus === 'testing' ? 'Testing...' : 'Test Connection'}
            </button>
            {embyTestStatus === 'success' && (
              <span
                className="integration-test-result integration-test-result--success"
                data-testid="emby-test-result-success"
              >
                ✓ {embyTestMessage}
              </span>
            )}
            {embyTestStatus === 'error' && (
              <span
                className="integration-test-result integration-test-result--error"
                data-testid="emby-test-result-error"
              >
                ✗ {embyTestMessage}
              </span>
            )}
          </div>

          {/* Clear Emby Logos (GH #475, bd-v9tp7) */}
          <div className="form-group-vertical" data-testid="emby-clear-logos">
            <label className="form-label">Clear Cached Logos</label>
            <span className="form-description">
              Emby caches channel logos and keeps showing the old image even after the logo
              changes in Dispatcharr. This deletes the cached image from every Emby Live TV
              channel for the selected types; Emby re-downloads the logo on next access. Uses
              your saved Emby connection.
            </span>

            <div className="emby-clear-logos-types">
              {EMBY_LOGO_TYPES.map((t) => (
                <label key={t} className="checkbox-inline">
                  <input
                    type="checkbox"
                    checked={embyClearLogoTypes[t]}
                    onChange={(e) =>
                      setEmbyClearLogoTypes((prev) => ({ ...prev, [t]: e.target.checked }))
                    }
                    data-testid={`emby-clear-type-${t}`}
                  />
                  <span>{t}</span>
                </label>
              ))}
            </div>

            <div className="integration-test-actions emby-clear-logos-actions">
              <button
                type="button"
                className="btn-secondary"
                onClick={handleClearEmbyLogos}
                disabled={embyClearStatus === 'running' || !embyApiKeyConfigured}
                title={
                  !embyApiKeyConfigured
                    ? 'Configure and save your Emby connection first'
                    : undefined
                }
                data-testid="emby-clear-logos-btn"
              >
                <span className="material-icons">
                  {embyClearStatus === 'running' ? 'sync' : 'refresh'}
                </span>
                {embyClearStatus === 'running' ? 'Clearing…' : 'Clear Emby Logos'}
              </button>
              {embyClearStatus === 'success' && (
                <span
                  className="integration-test-result integration-test-result--success"
                  data-testid="emby-clear-result-success"
                >
                  ✓ {embyClearMessage}
                </span>
              )}
              {embyClearStatus === 'error' && (
                <span
                  className="integration-test-result integration-test-result--error"
                  data-testid="emby-clear-result-error"
                >
                  ✗ {embyClearMessage}
                </span>
              )}
            </div>
          </div>
        </div>
      </div>

      {/* Plex Integration (bd-r5f0c.5 / W5) */}
      <div id="plex-integration" className="settings-section" data-testid="plex-integration-section">
        <div className="settings-section-header">
          <span className="material-icons">smart_display</span>
          <h3>Plex Integration</h3>
          <span className={`badge badge-sm ${plexEnabled && plexTokenConfigured ? 'badge-success' : ''}`}>
            {plexEnabled && plexTokenConfigured ? 'Configured' : 'Unconfigured'}
          </span>
        </div>

        <div className="settings-group">
          <div className="form-group-vertical">
            <span className="form-description">
              When enabled, ECM cross-references active stream sessions against the operator's Plex
              <code> /status/sessions </code>feed so Stats can attribute real Plex usernames.
            </span>
          </div>

          <div className="checkbox-group">
            <input
              id="plexEnabled"
              type="checkbox"
              checked={plexEnabled}
              onChange={(e) => setPlexEnabled(e.target.checked)}
              data-testid="plex-enabled-checkbox"
            />
            <div className="checkbox-content">
              <label htmlFor="plexEnabled">Enable Plex user attribution</label>
              <p>Requires base URL and token below. Disabling stops the cross-reference but does not clear stored values.</p>
            </div>
          </div>

          <div className="form-group-vertical">
            <label htmlFor="plexBaseUrl">Plex base URL</label>
            <span className="form-description">
              Full URL to your Plex Media Server (e.g. <code>http://plex.local:32400</code>). ECM keeps only
              the scheme, host and port, so a reverse proxy must serve Plex at the root of its host or port.
            </span>
            <input
              id="plexBaseUrl"
              type="text"
              value={plexBaseUrl}
              onChange={(e) => setPlexBaseUrl(e.target.value)}
              placeholder="http://plex.local:32400"
              data-testid="plex-base-url-input"
              className="settings-text-input"
            />
          </div>

          <div className="form-group-vertical">
            <label htmlFor="plexToken">Plex token</label>
            {/* SEC-1: The account-vs-server-local security requirement is surfaced in the
                discovery modal (bd-r5f0c.15 / W15) as a prominent callout. The SEC-1 test
                asserts on the modal callout directly (bd-r5f0c.16 / W16). */}
            <span className="form-description" data-testid="plex-token-helper-text">
              {plexTokenConfigured ? 'A token is stored. Leave blank to keep it, unless you change the base URL: a new URL needs the token again.' : 'No token stored.'}
              {' '}
              <button
                type="button"
                className="link-button"
                onClick={() => setShowPlexTokenHelp(true)}
                data-testid="plex-token-help-link"
              >
                How to find your Plex token
              </button>
            </span>
            <input
              id="plexToken"
              type="password"
              value={plexToken}
              onChange={(e) => setPlexToken(e.target.value)}
              placeholder={plexTokenConfigured ? '••••••••' : 'Paste your server-local Plex token'}
              data-testid="plex-token-input"
              className="settings-text-input"
              autoComplete="new-password"
            />
            {plexTokenRequired && (
              <p className="field-error" role="alert" data-testid="plex-token-required-hint">
                The base URL changed, so enter the token again. ECM only sends the saved token to the saved server.
              </p>
            )}
          </div>

          <div className="integration-test-actions">
            <button
              type="button"
              className="btn-secondary"
              onClick={handleTestPlexConnection}
              disabled={plexTestStatus === 'testing'}
              data-testid="plex-test-connection-btn"
            >
              <span className="material-icons">
                {plexTestStatus === 'testing' ? 'sync' : 'cable'}
              </span>
              {plexTestStatus === 'testing' ? 'Testing...' : 'Test Connection'}
            </button>
            {plexTestStatus === 'success' && (
              <span
                className="integration-test-result integration-test-result--success"
                data-testid="plex-test-result-success"
              >
                ✓ {plexTestMessage}
              </span>
            )}
            {plexTestStatus === 'error' && (
              <span
                className="integration-test-result integration-test-result--error"
                data-testid="plex-test-result-error"
              >
                ✗ {plexTestMessage}
              </span>
            )}
          </div>
        </div>
      </div>

      {/* Jellyfin Integration (bd-r5f0c.5 / W5) */}
      <div id="jellyfin-integration" className="settings-section" data-testid="jellyfin-integration-section">
        <div className="settings-section-header">
          <span className="material-icons">play_circle</span>
          <h3>Jellyfin Integration</h3>
          <span className={`badge badge-sm ${jellyfinEnabled && jellyfinApiKeyConfigured ? 'badge-success' : ''}`}>
            {jellyfinEnabled && jellyfinApiKeyConfigured ? 'Configured' : 'Unconfigured'}
          </span>
        </div>

        <div className="settings-group">
          <div className="form-group-vertical">
            <span className="form-description">
              When enabled, ECM cross-references active stream sessions against the operator's Jellyfin
              <code> /Sessions </code>feed so Stats can attribute real Jellyfin usernames.
            </span>
          </div>

          <div className="checkbox-group">
            <input
              id="jellyfinEnabled"
              type="checkbox"
              checked={jellyfinEnabled}
              onChange={(e) => setJellyfinEnabled(e.target.checked)}
              data-testid="jellyfin-enabled-checkbox"
            />
            <div className="checkbox-content">
              <label htmlFor="jellyfinEnabled">Enable Jellyfin user attribution</label>
              <p>Requires base URL and API key below. Disabling stops the cross-reference but does not clear stored values.</p>
            </div>
          </div>

          <div className="form-group-vertical">
            <label htmlFor="jellyfinBaseUrl">Jellyfin base URL</label>
            <span className="form-description">
              Full URL to your Jellyfin server (e.g. <code>http://jellyfin.local:8096</code>). ECM keeps only
              the scheme, host and port, so a reverse proxy must serve Jellyfin at the root of its host or port.
            </span>
            <input
              id="jellyfinBaseUrl"
              type="text"
              value={jellyfinBaseUrl}
              onChange={(e) => setJellyfinBaseUrl(e.target.value)}
              placeholder="http://jellyfin.local:8096"
              data-testid="jellyfin-base-url-input"
              className="settings-text-input"
            />
          </div>

          <div className="form-group-vertical">
            <label htmlFor="jellyfinApiKey">Jellyfin API key</label>
            <span className="form-description">
              Generate in Jellyfin: Dashboard → API Keys → New API Key. Stored plaintext at rest.
              {jellyfinApiKeyConfigured ? ' A key is stored. Leave blank to keep it, unless you change the base URL: a new URL needs the key again.' : ' No key stored.'}
            </span>
            <input
              id="jellyfinApiKey"
              type="password"
              value={jellyfinApiKey}
              onChange={(e) => setJellyfinApiKey(e.target.value)}
              placeholder={jellyfinApiKeyConfigured ? '••••••••' : 'Paste your Jellyfin API key'}
              data-testid="jellyfin-api-key-input"
              className="settings-text-input"
              autoComplete="new-password"
            />
            {jellyfinApiKeyRequired && (
              <p className="field-error" role="alert" data-testid="jellyfin-api-key-required-hint">
                The base URL changed, so enter the API key again. ECM only sends the saved key to the saved server.
              </p>
            )}
          </div>

          <div className="integration-test-actions">
            <button
              type="button"
              className="btn-secondary"
              onClick={handleTestJellyfinConnection}
              disabled={jellyfinTestStatus === 'testing'}
              data-testid="jellyfin-test-connection-btn"
            >
              <span className="material-icons">
                {jellyfinTestStatus === 'testing' ? 'sync' : 'cable'}
              </span>
              {jellyfinTestStatus === 'testing' ? 'Testing...' : 'Test Connection'}
            </button>
            {jellyfinTestStatus === 'success' && (
              <span
                className="integration-test-result integration-test-result--success"
                data-testid="jellyfin-test-result-success"
              >
                ✓ {jellyfinTestMessage}
              </span>
            )}
            {jellyfinTestStatus === 'error' && (
              <span
                className="integration-test-result integration-test-result--error"
                data-testid="jellyfin-test-result-error"
              >
                ✗ {jellyfinTestMessage}
              </span>
            )}
          </div>
        </div>
      </div>

      {/* Trusted media networks — soft ranking hint for media-server
          attribution (bd-mlcla). Never gates; only breaks ties when
          pairing media-server viewers to connections. */}
      <div id="trusted-media-networks" className="settings-section" data-testid="trusted-media-networks-section">
        <div className="settings-section-header">
          <h3>Trusted Media Networks</h3>
        </div>
        <div className="settings-section-body">
          <div className="form-group-vertical">
            <label htmlFor="trustedMediaNetworks">Trusted media/proxy networks</label>
            <span className="form-description">
              Optional. One CIDR or IP per line (e.g. <code>172.16.0.0/24</code> or
              {' '}<code>172.16.0.19</code>). These are used ONLY to <strong>rank</strong> media-server
              attribution candidates — connections whose source IP falls inside a trusted network are
              treated as most-likely media-mediated and sorted first. They are <strong>never</strong> used
              to reject a connection, so getting this list wrong can only change tie-break order, never
              which user is attributed. Local Docker bridge gateways are auto-detected and added to the
              ranking automatically; leave this empty unless you need to override.
            </span>
            <textarea
              id="trustedMediaNetworks"
              value={trustedMediaNetworks.join('\n')}
              onChange={(e) =>
                setTrustedMediaNetworks(
                  e.target.value
                    .split(/[\n,]/)
                    .map((s) => s.trim())
                    .filter((s) => s.length > 0)
                )
              }
              placeholder={'172.16.0.0/24\n172.16.0.19'}
              rows={4}
              data-testid="trusted-media-networks-input"
              className="form-input"
            />
          </div>
        </div>
      </div>

      <div className="settings-actions">
        <div className="settings-actions-left" />
        <button className="btn-primary" onClick={handleSave} disabled={loading || sharedFieldsLocked}>
          <span className="material-icons">save</span>
          {loading ? 'Saving...' : 'Save Settings'}
        </button>
      </div>
      </fieldset>
    </div>
  );

  const renderM3UDigestPage = () => (
    <div className="settings-page">

      {/* The placeholders are what keep this page's seven rail entries — and
          the anchors a shared `?section=` link names — present while the fetch
          is in flight. Without them the rail appears from nothing when it
          settles, and a deep link scrolls the reader away from wherever they
          were reading (bead enhancedchannelmanager-b32co). The error branch
          below deliberately has none: a failed load has no sections to offer,
          and it only becomes a loaded page through an explicit Retry. */}
      {digestLoading && (
        <>
          <div className="loading-state">
            <span className="material-icons spinning">sync</span>
            <span>Loading digest settings...</span>
          </div>
          <SettingsSectionPlaceholders sections={M3U_DIGEST_ALWAYS_PRESENT} />
        </>
      )}

      {digestError && !digestLoading && (
        <div className="loading-state" role="alert" data-testid="digest-load-error">
          <span className="material-icons">error</span>
          <p>Failed to load digest settings: {digestError}</p>
          <p>Check that the ECM backend is reachable, then retry.</p>
          <button
            className="btn-primary"
            onClick={loadDigestSettings}
            aria-label="Retry loading digest settings"
          >
            <span className="material-icons">refresh</span>
            Retry
          </button>
        </div>
      )}

      {digestSettings && !digestLoading && (
        <>
          {/* Enable/Disable Section */}
          <div className="settings-section">
            <SettingsSectionHeader section={M3U_DIGEST_SECTIONS.notifications} />

            <div className="settings-group">
              <div className="checkbox-group">
                <input
                  id="digestEnabled"
                  type="checkbox"
                  checked={digestSettings.enabled}
                  onChange={(e) => handleDigestSettingChange('enabled', e.target.checked)}
                />
                <div className="checkbox-content">
                  <label htmlFor="digestEnabled">Enable M3U digest emails</label>
                  <p>Send email notifications when M3U playlists change (groups or streams added/removed).</p>
                </div>
              </div>
            </div>
          </div>

          {/* Frequency Section */}
          <div className="settings-section">
            <SettingsSectionHeader section={M3U_DIGEST_SECTIONS.frequency} />

            <div className="settings-group">
              <div className="form-group-vertical">
                <label htmlFor="digestFrequency">Digest frequency</label>
                <span className="form-description">
                  How often to send digest emails. "Immediate" sends right after each M3U refresh.
                </span>
                <CustomSelect
                  className="compact-select"
                  value={digestSettings.frequency}
                  onChange={(val) => handleDigestSettingChange('frequency', val as M3UDigestFrequency)}
                  options={[
                    { value: 'immediate', label: 'Immediate' },
                    { value: 'hourly', label: 'Hourly' },
                    { value: 'daily', label: 'Daily' },
                    { value: 'weekly', label: 'Weekly' },
                  ]}
                />
              </div>

              <div className="form-group-vertical">
                <label htmlFor="digestThreshold">Minimum changes threshold</label>
                <span className="form-description">
                  Only send digest if at least this many changes occurred.
                </span>
                <input
                  id="digestThreshold"
                  type="number"
                  min="1"
                  max="100"
                  value={digestSettings.min_changes_threshold}
                  onChange={(e) => handleDigestSettingChange('min_changes_threshold', e.target.value === '' ? 1 : parseInt(e.target.value))}
                  onBlur={() => handleDigestSettingChange('min_changes_threshold', Math.max(1, Math.min(100, digestSettings.min_changes_threshold || 1)))}
                />
              </div>
            </div>
          </div>

          {/* Content Filters Section */}
          <div className="settings-section">
            <SettingsSectionHeader section={M3U_DIGEST_SECTIONS.contentFilters} />

            <div className="settings-group">
              <div className="checkbox-group">
                <input
                  id="includeGroupChanges"
                  type="checkbox"
                  checked={digestSettings.include_group_changes}
                  onChange={(e) => handleDigestSettingChange('include_group_changes', e.target.checked)}
                />
                <div className="checkbox-content">
                  <label htmlFor="includeGroupChanges">Include group changes</label>
                  <p>Include notifications when groups are added or removed.</p>
                </div>
              </div>

              <div className="checkbox-group">
                <input
                  id="includeStreamChanges"
                  type="checkbox"
                  checked={digestSettings.include_stream_changes}
                  onChange={(e) => handleDigestSettingChange('include_stream_changes', e.target.checked)}
                />
                <div className="checkbox-content">
                  <label htmlFor="includeStreamChanges">Include stream changes</label>
                  <p>Include notifications when streams are added or removed within groups.</p>
                </div>
              </div>

              <div className="checkbox-group">
                <input
                  id="showDetailedList"
                  type="checkbox"
                  checked={digestSettings.show_detailed_list}
                  onChange={(e) => handleDigestSettingChange('show_detailed_list', e.target.checked)}
                />
                <div className="checkbox-content">
                  <label htmlFor="showDetailedList">Show detailed list</label>
                  <p>Include the full list of changed groups and streams in the digest. Disable to show only summary counts.</p>
                </div>
              </div>
            </div>
          </div>

          {/* Account Filter Section */}
          <div className="settings-section">
            <SettingsSectionHeader section={M3U_DIGEST_SECTIONS.accountFilter} />

            <div className="settings-group">
              <div className="form-group-vertical">
                <label>M3U Accounts</label>
                <span className="form-description">
                  Limit digest notifications to changes from these M3U accounts. Change history is always logged for every account regardless of this setting — this only scopes what gets emailed or posted to Discord. Leave empty to include all accounts.
                </span>
                <GroupMultiSelectDropdown
                  options={digestM3uAccounts.map(a => ({ id: a.id, name: a.name }))}
                  selectedIds={digestSettings.account_ids}
                  onChange={(ids) => handleDigestSettingChange('account_ids', ids)}
                  label="M3U Accounts"
                  placeholder="All accounts"
                  emptyMessage="No M3U accounts configured."
                  itemLabelSingular="account"
                  itemLabelPlural="accounts"
                />
              </div>
            </div>
          </div>

          {/* Include Patterns Section (GH #1069) */}
          <div className="settings-section">
            <SettingsSectionHeader section={M3U_DIGEST_SECTIONS.includePatterns} />

            <p className="section-description">
              Limit the digest to the groups and streams you care about. With both lists empty, every
              group and stream is reported. Once any include pattern is set, only matching changes are
              reported. Exclude Patterns below still apply and always win. Case-insensitive.
            </p>
            <div className="settings-group">
              <DigestPatternList
                label="Group Include Patterns"
                description="Regex patterns for the groups to report. Every change in a matching group is reported: the group being added or removed, and all of its added and removed streams."
                patterns={digestSettings.include_group_patterns}
                onChange={(patterns) => handleDigestSettingChange('include_group_patterns', patterns)}
                onInvalid={handleInvalidDigestPattern}
                addLabel="Add group include pattern"
                removeLabel="Remove group include pattern"
                emptyText="No group include patterns: every group is in scope"
                placeholder="e.g. ^Sports or ^(News|Weather)$"
                groupPicker={{ accountNames: digestGroupAccountNames }}
              />
              <DigestPatternList
                label="Stream Include Patterns"
                description="Regex patterns for stream names to report from any other group. Only the matching streams added or removed are listed and counted."
                patterns={digestSettings.include_stream_patterns}
                onChange={(patterns) => handleDigestSettingChange('include_stream_patterns', patterns)}
                onInvalid={handleInvalidDigestPattern}
                addLabel="Add stream include pattern"
                removeLabel="Remove stream include pattern"
                emptyText="No stream include patterns: every stream is in scope"
                placeholder="e.g. ESPN or Premier League"
              />
            </div>
          </div>

          {/* Exclude Patterns Section */}
          <div className="settings-section">
            <SettingsSectionHeader section={M3U_DIGEST_SECTIONS.excludePatterns} />

            <div className="settings-group">
              <DigestPatternList
                label="Group Exclude Patterns"
                description="Regex patterns to exclude groups from the digest. Changes in matching groups will be omitted. Case-insensitive."
                patterns={digestSettings.exclude_group_patterns}
                onChange={(patterns) => handleDigestSettingChange('exclude_group_patterns', patterns)}
                onInvalid={handleInvalidDigestPattern}
                addLabel="Add group exclude pattern"
                removeLabel="Remove group exclude pattern"
                emptyText="No exclude patterns configured"
                placeholder="e.g. ESPN\+ or PPV.*"
                groupPicker={{ accountNames: digestGroupAccountNames }}
              />

              <DigestPatternList
                label="Stream Exclude Patterns"
                description="Regex patterns to exclude individual streams from the digest. Matching stream names will be omitted from added/removed lists. Case-insensitive."
                patterns={digestSettings.exclude_stream_patterns}
                onChange={(patterns) => handleDigestSettingChange('exclude_stream_patterns', patterns)}
                onInvalid={handleInvalidDigestPattern}
                addLabel="Add stream exclude pattern"
                removeLabel="Remove stream exclude pattern"
                emptyText="No exclude patterns configured"
                placeholder="e.g. PPV.* or League Pass"
              />
            </div>
          </div>

          {/* Recipients Section */}
          <div className="settings-section">
            <SettingsSectionHeader section={M3U_DIGEST_SECTIONS.emailRecipients} />

            {!smtpConfigured && (
              <div className="warning-banner">
                <span className="material-icons">warning</span>
                <span>
                  SMTP is not configured. Please configure your email server in{' '}
                  <button
                    className="link-button"
                    onClick={() => setActivePage('email')}
                  >
                    Notification Settings
                  </button>{' '}
                  before sending digests.
                </span>
              </div>
            )}

            <div className="settings-group">
              <div className="form-group-vertical">
                <label>Recipients</label>
                <span className="form-description">
                  Email addresses to receive digest notifications.
                </span>
                <div className="email-recipients-list">
                  {digestSettings.email_recipients.length === 0 ? (
                    <span className="empty-inline">No recipients configured</span>
                  ) : (
                    digestSettings.email_recipients.map((email) => (
                      <span key={email} className="email-recipient-tag">
                        {email}
                        <button
                          className="remove-btn"
                          onClick={() => handleRemoveDigestRecipient(email)}
                          title="Remove recipient"
                          aria-label="Remove recipient"
                        >
                          <span className="material-icons" aria-hidden="true">close</span>
                        </button>
                      </span>
                    ))
                  )}
                </div>
                <div className="add-email-row">
                  <input
                    type="email"
                    placeholder="Enter email address"
                    value={newDigestEmail}
                    onChange={(e) => setNewDigestEmail(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && newDigestEmail.trim()) {
                        handleAddDigestRecipient(newDigestEmail);
                        setNewDigestEmail('');
                      }
                    }}
                  />
                  <button
                    className="btn-secondary"
                    onClick={() => {
                      if (newDigestEmail.trim()) {
                        handleAddDigestRecipient(newDigestEmail);
                        setNewDigestEmail('');
                      }
                    }}
                    disabled={!newDigestEmail.trim()}
                  >
                    <span className="material-icons">add</span>
                    Add
                  </button>
                </div>
              </div>
            </div>
          </div>

          {/* Discord Notification Section */}
          <div className="settings-section">
            <SettingsSectionHeader section={M3U_DIGEST_SECTIONS.discord} />

            {!discordConfigured && (
              <div className="warning-banner">
                <span className="material-icons">warning</span>
                <span>
                  No Discord destination is enabled. Add one under Alert Methods in{' '}
                  <button
                    className="link-button"
                    onClick={() => setActivePage('email')}
                  >
                    Notification Settings
                  </button>{' '}
                  before enabling Discord notifications.
                </span>
              </div>
            )}

            <div className="settings-group">
              <div className="checkbox-group">
                <input
                  id="sendToDiscord"
                  type="checkbox"
                  checked={digestSettings.send_to_discord}
                  onChange={(e) => handleDigestSettingChange('send_to_discord', e.target.checked)}
                  disabled={!discordConfigured}
                />
                <div className="checkbox-content">
                  <label htmlFor="sendToDiscord">Send digest to Discord</label>
                  <p>Post the M3U change digest to every enabled Discord destination in Alert Methods that takes Info alerts in the M3U refreshes category. A destination limited to chosen M3U accounts gets a digest that includes at least one of them.</p>
                </div>
              </div>
            </div>
          </div>

          {/* Generic webhook Notification Section (0m06f.7.2) */}
          <div className="settings-section">
            <SettingsSectionHeader section={M3U_DIGEST_SECTIONS.webhook} />

            {!webhookConfigured && (
              <div className="warning-banner">
                <span className="material-icons">warning</span>
                <span>
                  No webhook destination is enabled. Add a generic webhook under Alert Methods in{' '}
                  <button
                    className="link-button"
                    onClick={() => setActivePage('email')}
                  >
                    Notification Settings
                  </button>{' '}
                  before enabling webhook delivery.
                </span>
              </div>
            )}

            <div className="settings-group">
              <div className="checkbox-group">
                <input
                  id="sendToWebhook"
                  type="checkbox"
                  checked={digestSettings.send_to_webhook ?? false}
                  onChange={(e) => handleDigestSettingChange('send_to_webhook', e.target.checked)}
                  disabled={!webhookConfigured}
                />
                <div className="checkbox-content">
                  <label htmlFor="sendToWebhook">Send digest to webhooks</label>
                  <p>Send the M3U change digest as one JSON document (ecm.alert.v1, category m3u_digest) to every enabled generic webhook destination in Alert Methods that takes Info alerts in the M3U refreshes category, chosen the same way as for Discord.</p>
                </div>
              </div>
            </div>
          </div>

          {/* Last Digest Info */}
          <div className="settings-section">
            <SettingsSectionHeader section={M3U_DIGEST_SECTIONS.lastDigest} />
            <p className="form-hint">
              {digestSettings.last_digest_at
                ? `Last digest sent: ${new Date(digestSettings.last_digest_at).toLocaleString()}`
                : 'No digest sent yet.'}
            </p>
          </div>

          {/* Actions */}
          <div className="settings-actions">
            <button
              className="btn-secondary"
              onClick={handleSendTestDigest}
              disabled={digestSaving || (
                (!smtpConfigured || digestSettings.email_recipients.length === 0)
                && (!discordConfigured || !digestSettings.send_to_discord)
                && (!webhookConfigured || !digestSettings.send_to_webhook)
              )}
            >
              <span className="material-icons">send</span>
              Send Test Digest
            </button>
            <button
              className="btn-primary"
              onClick={handleSaveDigestSettings}
              disabled={digestSaving}
            >
              <span className="material-icons">save</span>
              {digestSaving ? 'Saving...' : 'Save Digest Settings'}
            </button>
          </div>
        </>
      )}
    </div>
  );

  const renderMaintenancePage = () => (
    <div className="settings-page">

      {!isAdminUser && (
        <p className="admin-only-notice" role="note" data-testid="probe-admin-only-notice">
          Only an administrator can start, cancel or reset a probe. Controls you can&apos;t use are disabled.
        </p>
      )}

      {/* Stream Probing Section */}
      <fieldset className="settings-load-fields" disabled={sharedFieldsLocked}>
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">speed</span>
          <h3>Stream Probing</h3>
        </div>
        <p className="form-hint" style={{ marginBottom: '1rem' }}>
          Use ffprobe to gather stream metadata (resolution, FPS, codec, audio channels).
          Scheduled probing is controlled via the Scheduled Tasks section.
        </p>

        <div className="settings-group" style={{ marginTop: '1rem' }}>
            <div className="form-group-vertical">
              <label className="checkbox-label">
                <input
                  type="checkbox"
                  checked={useResdetForResolution}
                  onChange={(e) => setUseResdetForResolution(e.target.checked)}
                />
                Use resdet for resolution detection
              </label>
              <span className="form-description">
                Analyze one video frame to estimate the source resolution before upscaling.
                ffprobe still supplies codec, FPS, audio, and format metadata. If resdet fails,
                the probe fails instead of falling back to ffprobe's displayed dimensions.
              </span>
            </div>

            <div className="form-group-vertical">
              <label htmlFor="probeTimeout">Probe timeout (seconds)</label>
              <span className="form-description">Timeout for each probe attempt (5-120 seconds)</span>
              <input
                id="probeTimeout"
                type="number"
                min="5"
                max="120"
                value={streamProbeTimeout}
                onChange={(e) => setStreamProbeTimeout(e.target.value === '' ? 30 : parseInt(e.target.value))}
                onBlur={() => setStreamProbeTimeout(Math.max(5, Math.min(120, streamProbeTimeout || 30)))}
              />
            </div>

            <div className="form-group-vertical">
              <label htmlFor="bitrateSampleDuration">Bitrate measurement duration</label>
              <span className="form-description">How long to sample streams when measuring bitrate</span>
              <CustomSelect
                className="compact-select"
                value={String(bitrateSampleDuration)}
                onChange={(val) => setBitrateSampleDuration(Number(val))}
                options={[
                  { value: '10', label: '10 seconds' },
                  { value: '20', label: '20 seconds' },
                  { value: '30', label: '30 seconds' },
                ]}
              />
            </div>

            <div className="form-group-vertical">
              <label htmlFor="streamFetchPageLimit">Stream fetch page limit</label>
              <span className="form-description">
                Max pages when fetching streams from Dispatcharr (×500 = max streams).
                Default 200 = 100K streams. Increase if you have more streams.
              </span>
              <input
                id="streamFetchPageLimit"
                type="number"
                min="50"
                max="1000"
                value={streamFetchPageLimit}
                onChange={(e) => setStreamFetchPageLimit(e.target.value === '' ? 200 : parseInt(e.target.value))}
                onBlur={() => setStreamFetchPageLimit(Math.max(50, Math.min(1000, streamFetchPageLimit || 200)))}
              />
            </div>

            <div className="form-group-vertical">
              <label className="checkbox-label">
                <input
                  type="checkbox"
                  checked={parallelProbingEnabled}
                  onChange={(e) => setParallelProbingEnabled(e.target.checked)}
                />
                Enable parallel probing
              </label>
              <span className="form-description">
                When enabled, streams from different M3U accounts are probed simultaneously for faster completion.
                Disable for sequential one-at-a-time probing.
              </span>
            </div>

            {parallelProbingEnabled && (<>
              <div className="form-group-vertical">
                <label htmlFor="maxConcurrentProbes">Max concurrent probes</label>
                <span className="form-description">
                  Maximum number of streams to probe simultaneously (1-16).
                  {m3uAccountsMaxStreams.length > 0 && (
                    <>
                      {' '}Based on your M3U providers:{' '}
                      {m3uAccountsMaxStreams.map((a, i) => (
                        <span key={a.name}>
                          {i > 0 && ', '}
                          <strong>{a.name}</strong>: {a.max_streams} streams
                        </span>
                      ))}
                      . Probing automatically adjusts to each eligible profile's available capacity.
                    </>
                  )}
                </span>
                <input
                  id="maxConcurrentProbes"
                  type="text"
                  inputMode="numeric"
                  pattern="[0-9]*"
                  style={{ minWidth: '70px', maxWidth: '70px' }}
                  value={maxConcurrentProbes}
                  onChange={(e) => {
                    const val = e.target.value.replace(/[^0-9]/g, '');
                    if (val === '') {
                      setMaxConcurrentProbes('' as unknown as number);
                    } else {
                      setMaxConcurrentProbes(parseInt(val, 10));
                    }
                  }}
                  onBlur={(e) => {
                    const val = parseInt(e.target.value, 10);
                    setMaxConcurrentProbes(isNaN(val) ? 8 : Math.max(1, Math.min(16, val)));
                  }}
                />
              </div>

              {hasMultipleProfiles && (
              <div className="form-group-vertical">
                <label>Profile distribution strategy</label>
                <span className="form-description">
                  Controls how probe connections are spread across M3U profiles within the same account.{' '}
                  <strong>Fill First</strong> uses the default profile until it hits its connection limit, then spills over to the next profile — best when you want to minimize the number of profiles in use.{' '}
                  <strong>Round Robin</strong> cycles through profiles one at a time so each gets an equal share of probes — good for even wear across profiles.{' '}
                  <strong>Least Loaded</strong> always picks the profile with the most remaining capacity — best for maximizing throughput when profiles have different connection limits.
                </span>
                <CustomSelect
                  className="compact-select"
                  value={profileDistributionStrategy}
                  onChange={(value) => setProfileDistributionStrategy(value)}
                  options={[
                    { value: 'fill_first', label: 'Fill First' },
                    { value: 'round_robin', label: 'Round Robin' },
                    { value: 'least_loaded', label: 'Least Loaded' },
                  ]}
                />
              </div>
              )}
            </>)}

            <div className="form-group-vertical">
              <label htmlFor="probeCapacityWaitTimeout">Capacity wait timeout (seconds)</label>
              <span className="form-description">
                Wait up to this long for an eligible profile, then defer without marking the stream failed.
                Other providers can continue. Default 300 seconds; 0 skips waiting. This is separate from the probe timeout.
                Checks are best effort, not viewer reservations: a new viewer can compete for the last slot.
                If live status is unavailable, ECM uses last verified connection counts for up to 30 seconds, then waits or defers.
              </span>
              <input
                id="probeCapacityWaitTimeout"
                type="number"
                min="0"
                max="3600"
                value={probeCapacityWaitTimeout}
                onChange={(e) => setProbeCapacityWaitTimeout(e.target.value === '' ? 0 : parseInt(e.target.value, 10))}
                onBlur={() => setProbeCapacityWaitTimeout(Math.max(0, Math.min(3600, probeCapacityWaitTimeout || 0)))}
              />
            </div>

            <div className="form-group-vertical">
              <label htmlFor="skipRecentlyProbedHours">Skip recently probed streams (hours)</label>
              <span className="form-description">
                Skip streams that were successfully probed within the last N hours. Set to 0 to always probe all streams.
                This prevents excessive probing requests when running multiple checks in succession.
              </span>
              <input
                id="skipRecentlyProbedHours"
                type="number"
                min="0"
                max="168"
                value={skipRecentlyProbedHours}
                onChange={(e) => setSkipRecentlyProbedHours(e.target.value === '' ? 0 : parseInt(e.target.value))}
                onBlur={() => setSkipRecentlyProbedHours(Math.max(0, Math.min(168, skipRecentlyProbedHours || 0)))}
              />
            </div>

            <div className="form-group-vertical">
              <label className="checkbox-label">
                <input
                  type="checkbox"
                  checked={refreshM3usBeforeProbe}
                  onChange={(e) => setRefreshM3usBeforeProbe(e.target.checked)}
                />
                Refresh M3Us before probing
              </label>
              <span className="form-description">
                When enabled, all M3U accounts will be refreshed before starting the probe to ensure latest stream information is used.
              </span>
            </div>

            <div className="form-group-vertical">
              <label className="checkbox-label">
                <input
                  type="checkbox"
                  checked={autoReorderAfterProbe}
                  onChange={(e) => setAutoReorderAfterProbe(e.target.checked)}
                />
                Auto-reorder streams after probe
              </label>
              <span className="form-description">
                When enabled, streams within channels will be automatically reordered using smart sort after probe completes.
                Failed streams are deprioritized, and working streams are sorted by resolution, bitrate, and framerate.
              </span>
            </div>

            <div className="form-group-vertical">
              <label className="checkbox-label">
                <input
                  type="checkbox"
                  checked={pushStreamStatsToDispatcharr}
                  onChange={(e) => setPushStreamStatsToDispatcharr(e.target.checked)}
                />
                Reflect stream stats to Dispatcharr
              </label>
              <span className="form-description">
                After each successful probe, push resolution, codec, fps, and bitrate back to
                Dispatcharr so its UI shows them without needing playback. Also records stream
                health for stream-ordering rules: alive (false once failures reach the strike
                threshold) and blank_detected (from black screen detection). Existing keys set by
                Dispatcharr are preserved.
              </span>
            </div>

            <div className="form-group-vertical">
              <label htmlFor="probeRetryCount">Probe retry count</label>
              <span className="form-description">
                Number of times to retry when ffprobe fails but the stream URL is reachable (HTTP 200).
                Handles transient provider glitches. Set to 0 to disable retries.
              </span>
              <input
                id="probeRetryCount"
                type="number"
                min="0"
                max="5"
                value={probeRetryCount}
                onChange={(e) => setProbeRetryCount(e.target.value === '' ? 0 : parseInt(e.target.value))}
                onBlur={() => setProbeRetryCount(Math.max(0, Math.min(5, probeRetryCount || 0)))}
              />
            </div>

            <div className="form-group-vertical">
              <label htmlFor="probeRetryDelay">Probe retry delay (seconds)</label>
              <span className="form-description">
                Seconds to wait between retries. Longer delays give providers more time to recover from transient errors.
              </span>
              <input
                id="probeRetryDelay"
                type="number"
                min="1"
                max="30"
                value={probeRetryDelay}
                onChange={(e) => setProbeRetryDelay(e.target.value === '' ? 1 : parseInt(e.target.value))}
                onBlur={() => setProbeRetryDelay(Math.max(1, Math.min(30, probeRetryDelay || 1)))}
              />
            </div>

            <div className="form-group-vertical">
              <label className="checkbox-label" htmlFor="blackScreenDetection">
                <input
                  id="blackScreenDetection"
                  type="checkbox"
                  checked={blackScreenDetectionEnabled}
                  onChange={(e) => setBlackScreenDetectionEnabled(e.target.checked)}
                />
                Black screen detection
              </label>
              <span className="form-description">
                After a successful probe, run ffmpeg blackdetect to check if the stream is showing a black screen.
                Adds ~5-10s per stream. Black screen streams are deprioritized in Smart Sort.
              </span>
            </div>

            {blackScreenDetectionEnabled && (
              <div className="form-group-vertical">
                <label htmlFor="blackScreenSampleDuration">Black screen sample duration (seconds)</label>
                <span className="form-description">
                  How long to sample the stream to detect black screen content. Longer samples are more accurate but slower.
                </span>
                <input
                  id="blackScreenSampleDuration"
                  type="number"
                  min="3"
                  max="30"
                  value={blackScreenSampleDuration}
                  onChange={(e) => setBlackScreenSampleDuration(e.target.value === '' ? 5 : parseInt(e.target.value))}
                  onBlur={() => setBlackScreenSampleDuration(Math.max(3, Math.min(30, blackScreenSampleDuration || 5)))}
                />
              </div>
            )}

            <div className="form-group-vertical">
              <label htmlFor="lowFpsThreshold">Low FPS threshold</label>
              <span className="form-description">
                Streams with FPS below this value are flagged as low FPS and deprioritized in Smart Sort.
              </span>
              <CustomSelect
                className="compact-select"
                value={String(lowFpsThreshold)}
                onChange={(val) => setLowFpsThreshold(parseInt(val))}
                options={[
                  { value: '5', label: '5 FPS' },
                  { value: '10', label: '10 FPS' },
                  { value: '15', label: '15 FPS' },
                  { value: '20', label: '20 FPS' },
                ]}
              />
            </div>

            <div className="form-group-vertical">
              <label htmlFor="lowBitrateThreshold">Low bitrate threshold (bits/pixel/second)</label>
              <span className="form-description">
                Flag fresh bitrate below width x height x threshold, independent of FPS.
                Default 1.0: 1080p needs 2,073,600 bps. Applies to future probes only.
                This is a heuristic, not a watchability guarantee; missing measurements clear the flag.
              </span>
              <input id="lowBitrateThreshold" type="number" step="any" min="0"
                value={Number.isFinite(lowBitrateThreshold) ? lowBitrateThreshold : ''}
                onChange={(e) => setLowBitrateThreshold(e.target.valueAsNumber)} />
            </div>
            <div className="form-group-vertical">
              <label htmlFor="playbackReconnectThreshold">Playback reconnect threshold (per played hour)</label>
              <span className="form-description">
                Playback Probe marks a stream unstable when its in-place reconnects per played hour,
                over the last three samples, reach this value. Streams with under 10 minutes sampled stay unclassified unless they fail to start repeatedly.
                Changing it re-classifies every sampled stream.
              </span>
              <input id="playbackReconnectThreshold" type="number" step="any" min="0"
                value={Number.isFinite(playbackReconnectThreshold) ? playbackReconnectThreshold : ''}
                onChange={(e) => setPlaybackReconnectThreshold(e.target.valueAsNumber)} />
            </div>
            <div className="form-group-vertical">
              <label htmlFor="playbackStartFailureThreshold">Playback start-failure threshold</label>
              <span className="form-description">
                Consecutive Playback Probe samples that failed to start before the stream is marked unstable,
                regardless of how long it has been sampled. A completed sample resets the count.
              </span>
              <input id="playbackStartFailureThreshold" type="number" step="1" min="1"
                value={Number.isFinite(playbackStartFailureThreshold) ? playbackStartFailureThreshold : ''}
                onChange={(e) => setPlaybackStartFailureThreshold(e.target.valueAsNumber)} />
            </div>

          </div>
        </div>

      </fieldset>
      {/* Probe Status Indicator - shows when probing.
          NOT a `.settings-section`: it is a transient status card with no
          heading, present only while a probe runs. `.settings-section` is the
          section rail's selector, so wearing it for card chrome put an
          unlabelled element inside the rail's query — one that could never be
          given an id and so could never be linked to or jumped to. Labelling
          it instead would be worse: a rail entry that appears when a
          background probe starts and vanishes when it finishes is exactly the
          reflow bead enhancedchannelmanager-b32co exists to remove, and a
          shared `?section=` link to it would be dead whenever no probe is
          running. `.probe-progress-banner` carries the same card chrome and no
          rail membership. */}
      {probingAll && (
        <div className="probe-progress-banner">
            <div style={{
              display: 'flex',
              flexDirection: 'column',
              gap: '0.5rem',
              padding: '0.75rem 1rem',
              backgroundColor: 'var(--bg-tertiary)',
              borderRadius: '6px',
              border: '1px solid var(--accent-primary)'
            }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
                <span className="material-icons spinning" style={{ color: 'var(--accent-primary)' }}>sync</span>
                <span>
                  {probeProgress
                    ? `Probing streams... ${probeProgress.current}/${probeProgress.total} (${probeProgress.percentage}%)`
                    : 'Starting probe...'}
                </span>
              </div>
              {probeProgress && (
                <div style={{ fontSize: '0.85rem', color: 'var(--text-secondary)', marginLeft: '2rem' }}>
                  Success: {probeProgress.success_count} | Failed: {probeProgress.failed_count}
                  {probeProgress.black_screen_count > 0 && ` | Black Screen: ${probeProgress.black_screen_count}`}
                  {probeProgress.low_fps_count > 0 && ` | Low FPS: ${probeProgress.low_fps_count}`}
                  {(probeProgress.low_bitrate_count ?? 0) > 0 && ` | Low Bitrate: ${probeProgress.low_bitrate_count}`}
                  {probeProgress.skipped_count > 0 && ` | Skipped: ${probeProgress.skipped_count}`}
                </div>
              )}
              {probeProgress?.rate_limited && probeProgress.rate_limited_hosts && probeProgress.rate_limited_hosts.length > 0 && (
                <div style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: '0.5rem',
                  marginTop: '0.25rem',
                  padding: '0.5rem 0.75rem',
                  backgroundColor: 'rgba(243, 156, 18, 0.1)',
                  borderRadius: '4px',
                  border: '1px solid rgba(243, 156, 18, 0.3)',
                  fontSize: '0.85rem',
                  color: '#f39c12'
                }}>
                  <span className="material-icons" style={{ fontSize: '1rem' }}>warning</span>
                  <span>
                    Rate limited by provider{probeProgress.rate_limited_hosts.length > 1 ? 's' : ''}: {' '}
                    {probeProgress.rate_limited_hosts.map((h, i) => (
                      <span key={h.host}>
                        {i > 0 && ', '}
                        {h.host} (waiting {Math.ceil(h.backoff_remaining)}s)
                      </span>
                    ))}
                    {' '}— Consider reducing max concurrent probes
                  </span>
                </div>
              )}
              <div style={{ marginTop: '0.5rem', display: 'flex', justifyContent: 'flex-end' }}>
                <button
                  type="button"
                  className="btn-secondary"
                  onClick={handleCancelProbe}
                  disabled={!isAdminUser}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '0.25rem',
                    padding: '0.4rem 0.8rem',
                    fontSize: '0.85rem'
                  }}
                >
                  <span className="material-icons" style={{ fontSize: '1rem' }}>stop</span>
                  Cancel
                </button>
              </div>
            </div>
        </div>
      )}

      {!probingAll && probeProgress?.status === 'deferred' && (
        <p role="status" aria-label="Stream probe deferred" className="form-hint">
          {probeProgress.deferred_reason || PROBE_DEFERRED_MESSAGE}
        </p>
      )}

      {/* bead vw2e3: hide channels whose streams all fail probes. */}
      <AutoHideBrokenChannelsSection readOnly={!isAdminUser} />

      {/* Reset Probe State — rendered UNCONDITIONALLY, and that is the whole
          point (bead enhancedchannelmanager-xg9gp).

          It used to be `{!probingAll && …}`, which closed a loop: "Reset Stuck
          Probe" calls `force_reset_probe_state()`, the only thing that clears
          `StreamProber._probing_in_progress`; that flag is what the
          probe-progress poll reports as `in_progress`; and that is what drives
          `probingAll`. So a probe that wedged reported itself as running
          forever and the one control that clears the flag was never rendered —
          the section was hidden by exactly the condition its own copy says it
          recovers from. The banner's Cancel is not a way out either:
          `cancel_probe()` only sets `_probe_cancelled` for the probe loop to
          observe, and a wedged loop never observes it.

          So the recovery control stays ENABLED during a probe and the ordinary
          one is disabled with the reason on screen. Reset takes no
          confirmation: on a healthy probe its effect is the same stop that the
          Cancel button one card above already performs unconfirmed, it
          destroys no data (results already written stay written, and the run
          can be started again), and a recovery control that argues with the
          operator is worst exactly when they need it. */}
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">restart_alt</span>
          <h3>Reset Probe State</h3>
        </div>
        <p className="form-hint" style={{ marginBottom: '1rem' }}>
          If a probe appears stuck or was interrupted (e.g., browser closed during probe),
          use this button to clear the probe state and allow starting a new probe.
        </p>
        {probingAll && (
          <p className="form-hint" id="probe-running-reason" style={{ marginBottom: '1rem' }}>
            A probe is running. &quot;Reset Stuck Probe&quot; stays available because a stuck
            probe still reports itself as running — if this probe is healthy, resetting it
            stops the run, the same as Cancel above. &quot;Clear All Probe Stats&quot; is
            unavailable until the probe finishes.
          </p>
        )}
        <div className="settings-group">
          <div style={{ display: 'flex', justifyContent: 'flex-start', gap: '0.75rem' }}>
            <button
              type="button"
              className="btn-secondary"
              onClick={handleResetProbeState}
              disabled={!isAdminUser}
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: '0.5rem'
              }}
            >
              <span className="material-icons">refresh</span>
              Reset Stuck Probe
            </button>
            <button
              type="button"
              className="btn-secondary"
              onClick={handleClearAllProbeStats}
              disabled={probingAll || !isAdminUser}
              aria-describedby={probingAll ? 'probe-running-reason' : undefined}
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: '0.5rem'
              }}
              title="Delete all probe statistics from the database"
            >
              <span className="material-icons">delete_sweep</span>
              Clear All Probe Stats
            </button>
          </div>
        </div>
      </div>

      {/* Probe History Section — always listed in the rail (policy decision
          2026-11-29, bead ue130); an empty history says so in the section. */}
        <div className="settings-section">
          <div className="settings-section-header">
            <span className="material-icons">history</span>
            <h3>Probe History</h3>
          </div>
          <p className="form-hint" style={{ marginBottom: '1rem' }}>
            {probeHistory.length > 0
              ? 'Recent probe runs. Click on success/failed counts to view stream details.'
              : probeHistoryStatus === 'loading'
                ? 'Loading…'
                : probeHistoryStatus === 'error'
                  ? 'Probe history could not be loaded.'
                  : 'No probe runs yet.'}
          </p>
          {probeHistoryStatus === 'error' && probeHistory.length > 0 && (
            <p className="form-hint" role="status" style={{ marginBottom: '1rem' }}>
              Could not refresh probe history.
            </p>
          )}

          <div className="probe-history-list">
            {probeHistory.map((entry, index) => (
              <div key={index} className="probe-history-item" style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                padding: '0.75rem 1rem',
                backgroundColor: 'var(--bg-tertiary)',
                borderRadius: '6px',
                marginBottom: '0.5rem',
                border: '1px solid var(--border-primary)'
              }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '1rem' }}>
                  <span className="material-icons" style={{
                    color: entry.status === 'completed' ? '#2ecc71' : entry.status === 'failed' ? '#e74c3c' : '#f39c12'
                  }}>
                    {entry.status === 'completed' ? 'check_circle' : entry.status === 'failed' ? 'error' : 'warning'}
                  </span>
                  <div>
                    <div style={{ fontWeight: '500', fontSize: '14px' }}>
                      {formatTimestamp(entry.timestamp)}
                    </div>
                    <div style={{ fontSize: '12px', color: 'var(--text-secondary)' }}>
                      {entry.total} streams in {formatDuration(entry.duration_seconds)}
                      {entry.error && <span style={{ color: '#e74c3c' }}> - {entry.error}</span>}
                    </div>
                    {entry.status === 'deferred' && (
                      <div className="form-hint">{entry.deferred_reason || PROBE_DEFERRED_MESSAGE}</div>
                    )}
                  </div>
                </div>
                <div style={{ display: 'flex', gap: '0.5rem' }}>
                  <button
                    className="probe-history-btn success"
                    onClick={() => handleShowHistoryResults(entry, 'success')}
                    style={{
                      padding: '0.4rem 0.8rem',
                      fontSize: '13px',
                      backgroundColor: 'rgba(46, 204, 113, 0.15)',
                      color: '#2ecc71',
                      border: '1px solid rgba(46, 204, 113, 0.3)',
                      borderRadius: '4px',
                      cursor: 'pointer',
                      display: 'flex',
                      alignItems: 'center',
                      gap: '0.3rem'
                    }}
                    title="View successful streams"
                  >
                    <span className="material-icons" style={{ fontSize: '16px' }}>check</span>
                    {entry.success_count}
                  </button>
                  <button
                    className="probe-history-btn failed"
                    onClick={() => handleShowHistoryResults(entry, 'failed')}
                    style={{
                      padding: '0.4rem 0.8rem',
                      fontSize: '13px',
                      backgroundColor: 'rgba(231, 76, 60, 0.15)',
                      color: '#e74c3c',
                      border: '1px solid rgba(231, 76, 60, 0.3)',
                      borderRadius: '4px',
                      cursor: 'pointer',
                      display: 'flex',
                      alignItems: 'center',
                      gap: '0.3rem'
                    }}
                    title="View failed streams"
                  >
                    <span className="material-icons" style={{ fontSize: '16px' }}>close</span>
                    {entry.failed_count}
                  </button>
                  {(entry.skipped_count ?? 0) > 0 && (
                    <button
                      className="probe-history-btn skipped"
                      onClick={() => handleShowHistoryResults(entry, 'skipped')}
                      style={{
                        padding: '0.4rem 0.8rem',
                        fontSize: '13px',
                        backgroundColor: 'rgba(243, 156, 18, 0.15)',
                        color: '#f39c12',
                        border: '1px solid rgba(243, 156, 18, 0.3)',
                        borderRadius: '4px',
                        cursor: 'pointer',
                        display: 'flex',
                        alignItems: 'center',
                        gap: '0.3rem'
                      }}
                      title="View skipped streams"
                    >
                      <span className="material-icons" style={{ fontSize: '16px' }}>block</span>
                      {entry.skipped_count}
                    </button>
                  )}
                  {(entry.black_screen_count ?? 0) > 0 && (
                    <button
                      className="probe-history-btn black-screen"
                      onClick={() => handleShowHistoryResults(entry, 'black_screen')}
                      style={{
                        padding: '0.4rem 0.8rem',
                        fontSize: '13px',
                        backgroundColor: 'rgba(168, 85, 247, 0.15)',
                        color: '#a855f7',
                        border: '1px solid rgba(168, 85, 247, 0.3)',
                        borderRadius: '4px',
                        cursor: 'pointer',
                        display: 'flex',
                        alignItems: 'center',
                        gap: '0.3rem'
                      }}
                      title="View black screen streams"
                    >
                      <span className="material-icons" style={{ fontSize: '16px' }}>videocam_off</span>
                      {entry.black_screen_count}
                    </button>
                  )}
                  {(entry.low_fps_count ?? 0) > 0 && (
                    <button
                      className="probe-history-btn low-fps"
                      onClick={() => handleShowHistoryResults(entry, 'low_fps')}
                      style={{
                        padding: '0.4rem 0.8rem',
                        fontSize: '13px',
                        backgroundColor: 'rgba(245, 158, 11, 0.15)',
                        color: '#f59e0b',
                        border: '1px solid rgba(245, 158, 11, 0.3)',
                        borderRadius: '4px',
                        cursor: 'pointer',
                        display: 'flex',
                        alignItems: 'center',
                        gap: '0.3rem'
                      }}
                      title="View low FPS streams"
                    >
                      <span className="material-icons" style={{ fontSize: '16px' }}>slow_motion_video</span>
                      {entry.low_fps_count}
                    </button>
                  )}
                  {(entry.low_bitrate_count ?? 0) > 0 && (
                    <button className="probe-history-btn low-bitrate" title="View low bitrate streams"
                      onClick={() => handleShowHistoryResults(entry, 'low_bitrate')}>
                      <span className="material-icons">speed</span>
                      {entry.low_bitrate_count}
                    </button>
                  )}
                  {(entry.reordered_channels && entry.reordered_channels.length > 0) && (
                    <button
                      className="probe-history-btn reordered"
                      onClick={() => handleShowReorderResults(entry)}
                      style={{
                        padding: '0.4rem 0.8rem',
                        fontSize: '13px',
                        backgroundColor: 'rgba(52, 152, 219, 0.15)',
                        color: '#3498db',
                        border: '1px solid rgba(52, 152, 219, 0.3)',
                        borderRadius: '4px',
                        cursor: 'pointer',
                        display: 'flex',
                        alignItems: 'center',
                        gap: '0.3rem'
                      }}
                      title="View reordered channels"
                    >
                      <span className="material-icons" style={{ fontSize: '16px' }}>sort</span>
                      {entry.reordered_channels.length}
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">folder_delete</span>
          <h3>Orphaned Channel Groups</h3>
        </div>
        <p className="form-hint" style={{ marginBottom: '1rem' }}>
          Channel groups that are not associated with any M3U account and have no content (no streams or channels). These are typically leftover from deleted M3U accounts and are safe to delete.
        </p>

        <div className="settings-group">
          <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
            <button
              className="btn-secondary"
              onClick={handleLoadOrphanedGroups}
              disabled={loadingOrphaned || cleaningOrphaned}
            >
              <span className="material-icons">search</span>
              {loadingOrphaned ? 'Scanning...' : 'Scan for Orphaned Groups'}
            </button>
          </div>

          {orphanedGroups.length > 0 && (
            <div style={{ marginTop: '1rem' }}>
              <p><strong>Found {orphanedGroups.length} orphaned group(s):</strong></p>
              <ul style={{ marginLeft: '1.5rem', marginTop: '0.5rem' }}>
                {orphanedGroups.map(group => (
                  <li key={group.id}>
                    <strong>{group.name}</strong> (ID: {group.id})
                    {group.reason && <span style={{ color: '#888', marginLeft: '0.5rem' }}>- {group.reason}</span>}
                  </li>
                ))}
              </ul>
              <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: '1rem' }}>
                <button
                  className="btn-danger"
                  onClick={handleCleanupOrphanedGroups}
                  disabled={cleaningOrphaned || loadingOrphaned || !isAdminUser}
                >
                  <span className="material-icons">delete_forever</span>
                  {cleaningOrphaned ? 'Cleaning...' : `Delete ${orphanedGroups.length} Orphaned Group(s)`}
                </button>
              </div>
            </div>
          )}

        </div>
      </div>

      {/* Strike Rule Section */}
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">gavel</span>
          <h3>Strike Rule</h3>
        </div>
        <p className="form-hint" style={{ marginBottom: '1rem' }}>
          Flag streams that repeatedly fail probing. When a stream reaches the threshold of consecutive failures,
          it is marked as "struck out" and can be bulk-removed from all channels.
        </p>

        <div className="settings-group">
          <div className="form-group-vertical">
            <label htmlFor="strikeThreshold">Strike threshold</label>
            <span className="form-description">
              Number of consecutive probe failures before a stream is flagged. Set to 0 to disable.
            </span>
            <input
              id="strikeThreshold"
              type="number"
              disabled={sharedFieldsLocked}
              min="0"
              max="20"
              value={strikeThreshold}
              onChange={(e) => setStrikeThreshold(e.target.value === '' ? 3 : parseInt(e.target.value))}
              onBlur={() => setStrikeThreshold(Math.max(0, Math.min(20, strikeThreshold || 0)))}
              style={{ width: '80px' }}
            />
          </div>
        </div>

        {strikeThreshold > 0 && (
          <div className="settings-group" style={{ marginTop: '1rem' }}>
            <div className="settings-section-header" style={{ marginBottom: '0.5rem' }}>
              <span className="material-icons">warning_amber</span>
              <h3 style={{ fontSize: 'var(--type-section-size)' }}>Struck Out Streams</h3>
            </div>

            <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
              <button
                className="btn-secondary"
                onClick={handleScanStruckOut}
                disabled={loadingStruckOut || removingStruckOut}
              >
                <span className="material-icons">search</span>
                {loadingStruckOut ? 'Scanning...' : 'Scan for Struck Out Streams'}
              </button>
            </div>

            {struckOutScanned && struckOutStreams.length > 0 && (
              <div style={{ marginTop: '1rem' }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '0.75rem' }}>
                  <p style={{ margin: 0 }}>
                    Found <strong>{struckOutStreams.length}</strong> struck-out stream(s)
                  </p>
                  <div style={{ display: 'flex', gap: '0.5rem' }}>
                    <button
                      className="btn-secondary"
                      style={{ fontSize: '0.75rem', padding: '0.25rem 0.5rem' }}
                      onClick={() => setSelectedStruckOut(new Set(struckOutStreams.map(s => s.stream_id)))}
                    >
                      Select All
                    </button>
                    <button
                      className="btn-secondary"
                      style={{ fontSize: '0.75rem', padding: '0.25rem 0.5rem' }}
                      onClick={() => setSelectedStruckOut(new Set())}
                    >
                      Select None
                    </button>
                  </div>
                </div>

                <div style={{ maxHeight: '300px', overflowY: 'auto', border: '1px solid var(--border-primary)', borderRadius: '6px' }}>
                  {struckOutStreams.map((stream) => (
                    <label
                      key={stream.stream_id}
                      className="checkbox-label"
                      style={{
                        display: 'flex',
                        alignItems: 'flex-start',
                        gap: '0.5rem',
                        padding: '0.5rem 0.75rem',
                        borderBottom: '1px solid var(--border-primary)',
                        cursor: 'pointer',
                      }}
                    >
                      <input
                        type="checkbox"
                        checked={selectedStruckOut.has(stream.stream_id)}
                        onChange={(e) => {
                          const next = new Set(selectedStruckOut);
                          if (e.target.checked) next.add(stream.stream_id);
                          else next.delete(stream.stream_id);
                          setSelectedStruckOut(next);
                        }}
                        style={{ marginTop: '2px' }}
                      />
                      <div style={{ flex: 1, minWidth: 0 }}>
                        <div style={{ fontWeight: 500 }}>{stream.stream_name || `Stream #${stream.stream_id}`}</div>
                        <div style={{ fontSize: '0.8rem', color: 'var(--text-secondary)', display: 'flex', flexWrap: 'wrap', gap: '0.5rem', marginTop: '2px' }}>
                          <span style={{ color: '#f87171' }}>
                            {stream.consecutive_failures}/{strikeThreshold} strikes
                          </span>
                          {stream.error_message && (
                            <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', maxWidth: '300px' }} title={stream.error_message}>
                              {stream.error_message}
                            </span>
                          )}
                          {stream.last_probed && (
                            <span>Last probed: {formatTimestamp(stream.last_probed)}</span>
                          )}
                        </div>
                        {stream.channels.length > 0 && (
                          <div style={{ fontSize: '0.75rem', color: 'var(--text-secondary)', marginTop: '2px' }}>
                            In channels: {stream.channels.map(c => c.name).join(', ')}
                          </div>
                        )}
                      </div>
                    </label>
                  ))}
                </div>

                <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: '1rem' }}>
                  <button
                    className="btn-danger"
                    onClick={handleRemoveStruckOut}
                    disabled={selectedStruckOut.size === 0 || removingStruckOut || !isAdminUser}
                  >
                    <span className="material-icons">delete_forever</span>
                    {removingStruckOut ? 'Removing...' : `Remove ${selectedStruckOut.size} Stream(s) from All Channels`}
                  </button>
                </div>
              </div>
            )}
          </div>
        )}
      </div>

      {/* Stale Streams Section */}
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">schedule</span>
          <h3>Stale Streams</h3>
        </div>
        <p className="form-hint" style={{ marginBottom: '1rem' }}>
          Flag streams that haven't been re-checked recently, or that the provider's own M3U
          refresh no longer lists. Unlike struck-out streams, a stale stream may still be
          playable — it just hasn't been confirmed lately.
        </p>

        <div className="settings-group">
          <div className="form-group-vertical">
            <label htmlFor="staleStreamDays">Not probed in (days)</label>
            <span className="form-description">
              Streams last probed longer ago than this, or never probed, are flagged.
              Provider-reported stale streams are always flagged regardless of this value.
            </span>
            <input
              id="staleStreamDays"
              type="number"
              min="1"
              value={staleStreamDays}
              onChange={(e) => setStaleStreamDays(e.target.value === '' ? 7 : parseInt(e.target.value))}
              onBlur={() => setStaleStreamDays(Math.max(1, staleStreamDays || 1))}
              style={{ width: '80px' }}
            />
          </div>
        </div>

        <div className="settings-group" style={{ marginTop: '1rem' }}>
          <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
            <button
              className="btn-secondary"
              onClick={handleScanStaleStreams}
              disabled={loadingStaleStreams || probingStaleStreams}
            >
              <span className="material-icons">search</span>
              {loadingStaleStreams ? 'Scanning...' : 'Scan for Stale Streams'}
            </button>
          </div>

          {staleStreamsScanned && staleStreams.length > 0 && (
            <div style={{ marginTop: '1rem' }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '0.75rem' }}>
                <p style={{ margin: 0 }}>
                  Found <strong>{staleStreams.length}</strong> stale stream(s)
                </p>
                <div style={{ display: 'flex', gap: '0.5rem' }}>
                  <button
                    className="btn-secondary"
                    style={{ fontSize: '0.75rem', padding: '0.25rem 0.5rem' }}
                    onClick={() => setSelectedStaleStreams(new Set(staleStreams.map(s => s.stream_id)))}
                  >
                    Select All
                  </button>
                  <button
                    className="btn-secondary"
                    style={{ fontSize: '0.75rem', padding: '0.25rem 0.5rem' }}
                    onClick={() => setSelectedStaleStreams(new Set())}
                  >
                    Select None
                  </button>
                </div>
              </div>

              <div style={{ maxHeight: '300px', overflowY: 'auto', border: '1px solid var(--border-primary)', borderRadius: '6px' }}>
                {staleStreams.map((stream) => (
                  <label
                    key={stream.stream_id}
                    className="checkbox-label"
                    style={{
                      display: 'flex',
                      alignItems: 'flex-start',
                      gap: '0.5rem',
                      padding: '0.5rem 0.75rem',
                      borderBottom: '1px solid var(--border-primary)',
                      cursor: 'pointer',
                    }}
                  >
                    <input
                      type="checkbox"
                      checked={selectedStaleStreams.has(stream.stream_id)}
                      onChange={(e) => {
                        const next = new Set(selectedStaleStreams);
                        if (e.target.checked) next.add(stream.stream_id);
                        else next.delete(stream.stream_id);
                        setSelectedStaleStreams(next);
                      }}
                      style={{ marginTop: '2px' }}
                    />
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <div style={{ fontWeight: 500 }}>{stream.stream_name || `Stream #${stream.stream_id}`}</div>
                      <div style={{ fontSize: '0.8rem', color: 'var(--text-secondary)', display: 'flex', flexWrap: 'wrap', gap: '0.5rem', marginTop: '2px' }}>
                        {stream.reasons.includes('not_probed_recently') && (
                          <span className="badge badge-warning badge-sm badge-pill">
                            {stream.last_probed ? `Last probed: ${formatTimestamp(stream.last_probed)}` : 'Never probed'}
                          </span>
                        )}
                        {stream.reasons.includes('provider_stale') && (
                          <span className="badge badge-error badge-sm badge-pill">
                            {stream.provider_last_seen ? `Provider last saw: ${formatTimestamp(stream.provider_last_seen)}` : 'Provider reports missing'}
                          </span>
                        )}
                      </div>
                      {stream.channels.length > 0 && (
                        <div style={{ fontSize: '0.75rem', color: 'var(--text-secondary)', marginTop: '2px' }}>
                          In channels: {stream.channels.map(c => c.name).join(', ')}
                        </div>
                      )}
                    </div>
                  </label>
                ))}
              </div>

              <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: '1rem' }}>
                <button
                  className="btn-secondary"
                  onClick={handleProbeSelectedStale}
                  disabled={selectedStaleStreams.size === 0 || probingStaleStreams || !isAdminUser}
                >
                  <span className="material-icons">refresh</span>
                  {probingStaleStreams ? 'Probing...' : `Probe ${selectedStaleStreams.size} Stream(s)`}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Auto-Created Channels Section */}
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">auto_fix_high</span>
          <h3>Auto-Created Channels</h3>
        </div>
        <p className="form-hint" style={{ marginBottom: '1rem' }}>
          Channels marked as "auto_created" are hidden from the Channel Manager unless their group has Auto Channel Sync enabled.
          Use this tool to convert auto_created channels to manual channels, making them visible in all groups.
        </p>

        <div className="settings-group">
          <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
            <button
              className="btn-secondary"
              onClick={handleLoadAutoCreatedGroups}
              disabled={loadingAutoCreated || clearingAutoCreated}
            >
              <span className="material-icons">search</span>
              {loadingAutoCreated ? 'Scanning...' : 'Scan for Auto-Created Channels'}
            </button>
          </div>

          {autoCreatedGroups.length > 0 && (
            <div style={{ marginTop: '1rem' }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '0.75rem' }}>
                <p style={{ margin: 0 }}>
                  <strong>Found {totalAutoCreatedChannels} auto_created channel(s) in {autoCreatedGroups.length} group(s):</strong>
                </p>
                <button
                  type="button"
                  className="btn-secondary"
                  onClick={handleSelectAllAutoCreatedGroups}
                  style={{ padding: '0.4rem 0.8rem', fontSize: '0.85rem' }}
                >
                  {selectedAutoCreatedGroups.size === autoCreatedGroups.length ? 'Deselect All' : 'Select All'}
                </button>
              </div>

              <div style={{
                maxHeight: '300px',
                overflowY: 'auto',
                border: '1px solid var(--border-primary)',
                borderRadius: '6px',
                backgroundColor: 'var(--bg-secondary)'
              }}>
                {autoCreatedGroups.map(group => (
                  <div
                    key={group.id}
                    style={{
                      display: 'flex',
                      alignItems: 'flex-start',
                      padding: '0.75rem 1rem',
                      borderBottom: '1px solid var(--border-primary)',
                      cursor: 'pointer',
                      backgroundColor: selectedAutoCreatedGroups.has(group.id) ? 'var(--bg-tertiary)' : 'transparent'
                    }}
                    onClick={() => handleToggleAutoCreatedGroup(group.id)}
                  >
                    <input
                      type="checkbox"
                      checked={selectedAutoCreatedGroups.has(group.id)}
                      onChange={() => handleToggleAutoCreatedGroup(group.id)}
                      onClick={(e) => e.stopPropagation()}
                      style={{ marginRight: '0.75rem', marginTop: '0.2rem' }}
                    />
                    <div style={{ flex: 1 }}>
                      <div style={{ fontWeight: 500 }}>
                        {group.name}
                        <span style={{ color: 'var(--text-secondary)', marginLeft: '0.5rem', fontWeight: 400 }}>
                          ({group.auto_created_count} channel{group.auto_created_count !== 1 ? 's' : ''})
                        </span>
                      </div>
                      {group.sample_channels.length > 0 && (
                        <div style={{ fontSize: '0.85rem', color: 'var(--text-secondary)', marginTop: '0.25rem' }}>
                          {group.sample_channels.slice(0, 3).map((ch, i) => (
                            <span key={ch.id}>
                              {i > 0 && ', '}
                              #{ch.channel_number} {ch.name}
                            </span>
                          ))}
                          {group.auto_created_count > 3 && <span>, ...</span>}
                        </div>
                      )}
                    </div>
                  </div>
                ))}
              </div>

              <div style={{ display: 'flex', alignItems: 'center', gap: '1rem', marginTop: '1rem' }}>
                <button
                  className="btn-primary"
                  onClick={handleClearAutoCreatedFlag}
                  disabled={clearingAutoCreated || loadingAutoCreated || selectedAutoCreatedGroups.size === 0}
                >
                  <span className="material-icons">
                    {clearingAutoCreated ? 'sync' : 'check_circle'}
                  </span>
                  {clearingAutoCreated
                    ? 'Converting...'
                    : `Convert ${selectedAutoCreatedGroups.size > 0
                        ? autoCreatedGroups
                            .filter(g => selectedAutoCreatedGroups.has(g.id))
                            .reduce((sum, g) => sum + g.auto_created_count, 0)
                        : 0} Channel(s) to Manual`}
                </button>
                {selectedAutoCreatedGroups.size > 0 && (
                  <span style={{ color: 'var(--text-secondary)', fontSize: '0.9rem' }}>
                    {selectedAutoCreatedGroups.size} group{selectedAutoCreatedGroups.size !== 1 ? 's' : ''} selected
                  </span>
                )}
              </div>
            </div>
          )}

        </div>
      </div>

      {/* Channel Groups Diagnostic + With-Streams Views (bead hq3de.b) */}
      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">troubleshoot</span>
          <h3>Channel Groups Diagnostic</h3>
        </div>
        <p className="form-hint" style={{ marginBottom: '1rem' }}>
          Read-only report: duplicate group names, stale hidden-group records, and channels whose
          group reference doesn't resolve. Same data the debug bundle generator writes.
        </p>

        <div className="settings-group">
          <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
            <button
              className="btn-secondary"
              onClick={handleLoadGroupsDiagnostic}
              disabled={loadingGroupsDiagnostic}
            >
              <span className="material-icons">search</span>
              {loadingGroupsDiagnostic ? 'Running...' : 'Run Diagnostic'}
            </button>
          </div>

          {groupsDiagnostic && (
            <div style={{ marginTop: '1rem', display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
              <div className="header-stats" style={{ display: 'flex', gap: '1.5rem', flexWrap: 'wrap' }}>
                <span>Dispatcharr groups: <strong>{groupsDiagnostic.dispatcharr_group_count}</strong></span>
                <span>Channels scanned: <strong>{groupsDiagnostic.channel_count}</strong></span>
                <span>Duplicate names: <strong>{Object.keys(groupsDiagnostic.duplicate_group_names).length}</strong></span>
                <span>Orphaned group refs: <strong>{groupsDiagnostic.orphaned_channel_group_id_count}</strong></span>
                <span>Null-id-with-name: <strong>{groupsDiagnostic.null_id_with_name_count}</strong></span>
              </div>

              {Object.keys(groupsDiagnostic.duplicate_group_names).length > 0 && (
                <div>
                  <strong>Duplicate group names:</strong>
                  <ul style={{ marginLeft: '1.5rem', marginTop: '0.25rem' }}>
                    {Object.entries(groupsDiagnostic.duplicate_group_names).map(([name, count]) => (
                      <li key={name}>{name} &times;{count}</li>
                    ))}
                  </ul>
                </div>
              )}

              {groupsDiagnostic.orphaned_sample.length > 0 && (
                <div>
                  <strong>Channels with an unresolved group (sample):</strong>
                  <ul style={{ marginLeft: '1.5rem', marginTop: '0.25rem' }}>
                    {groupsDiagnostic.orphaned_sample.slice(0, 10).map((c) => (
                      <li key={c.id}>#{c.channel_number} {c.name} &rarr; group_id {c.channel_group_id}</li>
                    ))}
                  </ul>
                </div>
              )}

              {groupsDiagnostic.hidden_records.some((h) => h.status !== 'VALID') && (
                <div>
                  <strong>Stale hidden-group records:</strong>
                  <ul style={{ marginLeft: '1.5rem', marginTop: '0.25rem' }}>
                    {groupsDiagnostic.hidden_records.filter((h) => h.status !== 'VALID').map((h) => (
                      <li key={h.id}>id {h.id} ({h.stored_name}) — {h.status}</li>
                    ))}
                  </ul>
                </div>
              )}

              {Object.keys(groupsDiagnostic.duplicate_group_names).length === 0 &&
                groupsDiagnostic.orphaned_channel_group_id_count === 0 &&
                groupsDiagnostic.null_id_with_name_count === 0 &&
                groupsDiagnostic.hidden_records.every((h) => h.status === 'VALID') && (
                <p style={{ color: 'var(--text-secondary)' }}>No issues found.</p>
              )}
            </div>
          )}
        </div>
      </div>

      <div className="settings-section">
        <div className="settings-section-header">
          <span className="material-icons">stream</span>
          <h3>Channel Groups With Streams</h3>
        </div>
        <p className="form-hint" style={{ marginBottom: '1rem' }}>
          Channel groups that have at least one channel with a stream — the groups that can be
          probed.
        </p>

        <div className="settings-group">
          <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
            <button
              className="btn-secondary"
              onClick={handleLoadGroupsWithStreams}
              disabled={loadingGroupsWithStreams}
            >
              <span className="material-icons">search</span>
              {loadingGroupsWithStreams ? 'Scanning...' : 'Scan for Groups With Streams'}
            </button>
          </div>

          {groupsWithStreams && (
            <div style={{ marginTop: '1rem' }}>
              <p>
                <strong>{groupsWithStreams.length} of {totalGroupsForStreams} group(s) have streams:</strong>
              </p>
              {groupsWithStreams.length > 0 && (
                <ul style={{ marginLeft: '1.5rem', marginTop: '0.5rem', maxHeight: '240px', overflowY: 'auto' }}>
                  {groupsWithStreams.map((g) => (
                    <li key={g.id}>{g.name} (ID: {g.id})</li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      </div>

      <div className="settings-actions">
        <div className="settings-actions-left" />
        <button className="btn-primary" onClick={handleSave} disabled={loading || sharedFieldsLocked}>
          <span className="material-icons">save</span>
          {loading ? 'Saving...' : 'Save Settings'}
        </button>
      </div>
    </div>
  );

  return (
    <div className="settings-tab">
      {/* Settings sections moved into the primary sidebar drill-in view
          (see TabNavigation + settingsSections.ts). */}

      <div
        className="settings-content"
        ref={settingsContentRef}
      >
        <div className="settings-content-main" data-settings-page={activePage}>
        {usesSharedSettings && !isAdminUser && <div className="settings-load-status" role="note" data-testid="settings-admin-only-notice">
          Only an administrator can change these settings. They apply to every ECM user, so they are read-only for your account.
        </div>}
        {usesSharedSettings && settingsLoading && <div className="settings-load-status" role="status" aria-label="Settings loading">
          Loading shared settings… Please wait before editing shared fields.
        </div>}
        {usesSharedSettings && !settingsInitialized && settingsLoadError && <div className="settings-load-status" role="alert">
          Could not load shared settings. Retry before editing shared fields.
          <button type="button" className="btn-secondary" onClick={() => { void loadSettings().catch(() => {}); }}>
            Retry loading settings
          </button>
        </div>}
        {/* Each mixed page gates its shared fields locally. Independent API
            sections and recovery actions stay usable while that baseline loads. */}
        {activePage === 'general' && renderGeneralPage()}
        {activePage === 'channel-defaults' && renderChannelDefaultsPage()}
        {activePage === 'normalization' && renderNormalizationPage()}
        {activePage === 'tag-engine' && <TagEngineSection />}
        {activePage === 'appearance' && renderAppearancePage()}
        {activePage === 'email' && renderEmailSettingsPage()}
        {activePage === 'integrations' && renderIntegrationsPage()}
        {activePage === 'scheduled-tasks' && <ScheduledTasksSection userTimezone={userTimezone} isAdmin={isAdminUser} />}
        {activePage === 'channel-pipeline' && renderChannelPipelinePage()}
        {activePage === 'm3u-digest' && renderM3UDigestPage()}
        {activePage === 'maintenance' && renderMaintenancePage()}
        {activePage === 'linked-accounts' && <LinkedAccountsSection />}
        {activePage === 'auth-settings' && <AuthSettingsSection isAdmin={user?.is_admin ?? false} />}
        {activePage === 'user-management' && <UserManagementSection isAdmin={user?.is_admin ?? false} currentUserId={user?.id ?? 0} />}
        {activePage === 'tls-settings' && <TLSSettingsSection isAdmin={user?.is_admin ?? false} />}
        {activePage === 'mcp-settings' && <MCPSettingsSection isAdmin={user?.is_admin ?? false} />}
        {activePage === 'backup-restore' && <BackupRestoreSection isAdmin={!user || user.is_admin} />}
        {supportsPageSave && hasPendingChanges && <div className="settings-pending-actions" role="status" aria-label="Unsaved settings">
          <span><span className="material-icons" aria-hidden="true">edit</span>Unsaved changes</span>
          <button type="button" className="btn-secondary" disabled={loading || settingsLoading} onClick={() => {
            void loadSettings()
              .then((accepted) => {
                if (!accepted) return;
                setHasPendingChanges(false);
                setSaveFeedback('idle');
              })
              .catch(() => setSaveFeedback('revert-error'));
          }}>Cancel changes</button>
          <button type="button" className="btn-primary" disabled={loading || sharedFieldsLocked} onClick={() => void handleSave()}>
            {loading ? 'Saving…' : 'Save changes'}
          </button>
        </div>}
        <div className="sr-only" role="status" aria-live="polite">
          {saveFeedback === 'success'
            ? 'Settings saved successfully'
            : saveFeedback === 'error'
              ? 'Settings could not be saved. Your changes are still available.'
              : saveFeedback === 'revert-error'
                ? 'Could not reload saved settings. Your changes are still available; retry Cancel or save them.'
                : ''}
        </div>
        </div>
        {/* Rail, not a top bar: the section list sits in the otherwise unused
            right column so the content pane keeps its full height. */}
        {/* Every section on every page, not just the audited-long allow-list:
            as a rail the nav costs no vertical space, so the only reason to
            withhold it is having too little to navigate. StickySectionNav
            renders nothing below two sections, which handles that itself.
            Deliberately NOT auditedLongSettingsPages — that set still gates
            supportsPageSave, which is a different contract. */}
        <StickySectionNav
          placement="rail"
          containerRef={settingsContentRef}
          selector=".settings-section, [data-settings-section]"
          routeKey={`settings-${activePage}`}
        />
      </div>

      <DeleteOrphanedGroupsModal
        isOpen={showDeleteModal}
        onClose={() => setShowDeleteModal(false)}
        onConfirm={handleConfirmDelete}
        groups={orphanedGroups}
      />

      {showProbeResultsModal && probeResults && (
        <ModalOverlay onClose={() => setShowProbeResultsModal(false)} role="dialog" aria-modal="true" aria-labelledby={probeResultsTitleId}>
          <div
            className="modal-container modal-lg probe-results-modal"
            ref={probeResultsContainerRef}
          >
            <div className="modal-header">
              <h2 id={probeResultsTitleId} className={probeResultsType === 'success' ? 'success' : probeResultsType === 'skipped' ? 'skipped' : probeResultsType === 'black_screen' ? 'black-screen' : ['low_fps', 'low_bitrate'].includes(probeResultsType) ? 'low-fps' : 'failed'}>
                {probeResultsType === 'success' ? 'Successful Streams' : probeResultsType === 'skipped' ? 'Skipped Streams' : probeResultsType === 'black_screen' ? 'Black Screen Streams' : probeResultsType === 'low_fps' ? 'Low FPS Streams' : probeResultsType === 'low_bitrate' ? 'Low Bitrate Streams' : 'Failed Streams'} (
                {probeResultsType === 'success' ? probeResults.success_count : probeResultsType === 'skipped' ? probeResults.skipped_count : probeResultsType === 'black_screen' ? probeResults.black_screen_count : probeResultsType === 'low_fps' ? probeResults.low_fps_count : probeResultsType === 'low_bitrate' ? probeResults.low_bitrate_count : probeResults.failed_count})
              </h2>
              <button
                onClick={() => setShowProbeResultsModal(false)}
                className="modal-close-btn"
                aria-label="Close"
                title="Close"
              >
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>

            <div className="modal-body probe-results-body">
              {(() => {
                const streams = probeResultsType === 'success'
                  ? probeResults.success_streams
                  : probeResultsType === 'skipped'
                  ? probeResults.skipped_streams
                  : probeResultsType === 'black_screen'
                  ? probeResults.black_screen_streams
                  : probeResultsType === 'low_fps'
                  ? probeResults.low_fps_streams
                  : probeResultsType === 'low_bitrate'
                  ? probeResults.low_bitrate_streams ?? []
                  : probeResults.failed_streams;
                const emptyText = probeResultsType === 'success'
                  ? 'successful'
                  : probeResultsType === 'skipped'
                  ? 'skipped'
                  : probeResultsType === 'black_screen'
                  ? 'black screen'
                  : probeResultsType === 'low_fps'
                  ? 'low FPS'
                  : probeResultsType === 'low_bitrate'
                  ? 'low bitrate'
                  : 'failed';

                return streams.length === 0 ? (
                  <div className="empty-state">
                    No {emptyText} streams yet
                  </div>
                ) : (
                  <>
                    <div className="probe-results-list">
                      {streams.map((stream) => (
                        <div
                          key={stream.id}
                          className={`probe-result-item ${probeResultsType === 'success' ? 'success' : probeResultsType === 'skipped' ? 'skipped' : probeResultsType === 'black_screen' ? 'black-screen' : ['low_fps', 'low_bitrate'].includes(probeResultsType) ? 'low-fps' : 'failed'}`}
                        >
                          <div className="probe-result-item-info">
                            <div className="probe-result-item-name">{stream.name}</div>
                            <div className="probe-result-item-id">ID: {stream.id}</div>
                            {probeResultsType === 'skipped' && 'reason' in stream && (stream as { reason?: string }).reason && (
                              <div className="probe-result-item-reason" style={{ fontSize: '11px', color: '#f39c12', marginTop: '2px' }}>
                                {(stream as { reason?: string }).reason}
                              </div>
                            )}
                            {probeResultsType === 'failed' && 'error' in stream && (stream as { error?: string }).error && (
                              <div className="probe-result-item-error" style={{
                                fontSize: '12px',
                                color: '#e74c3c',
                                marginTop: '4px',
                                padding: '4px 8px',
                                backgroundColor: 'rgba(231, 76, 60, 0.1)',
                                borderRadius: '4px',
                                borderLeft: '3px solid #e74c3c'
                              }}>
                                <strong>Error:</strong> {(stream as { error?: string }).error}
                              </div>
                            )}
                          </div>
                          <div style={{ display: 'flex', gap: '0.25rem', flexShrink: 0 }}>
                            {probeResultsType === 'failed' && (
                              <button
                                onClick={() => handleClearStream(stream.id)}
                                disabled={!isAdminUser}
                                title={isAdminUser ? 'Clear probe stats for this stream' : 'Only an administrator can clear stream probe results.'}
                                style={{
                                  padding: '0.3rem 0.6rem',
                                  fontSize: '12px',
                                  backgroundColor: 'var(--bg-secondary)',
                                  color: 'var(--text-secondary)',
                                  border: '1px solid var(--border-primary)',
                                  borderRadius: '4px',
                                  cursor: 'pointer',
                                  display: 'flex',
                                  alignItems: 'center',
                                  gap: '0.25rem'
                                }}
                              >
                                <span className="material-icons" style={{ fontSize: '14px' }}>delete_outline</span>
                                Clear
                              </button>
                            )}
                            {stream.url && (
                              <button
                                className="probe-result-copy-btn"
                                onClick={() => handleCopyUrl(stream.url!)}
                                title={copiedUrl === stream.url ? 'Copied!' : 'Copy stream URL'}
                                style={{
                                  padding: '0.3rem 0.6rem',
                                  fontSize: '12px',
                                  backgroundColor: copiedUrl === stream.url ? 'rgba(46, 204, 113, 0.2)' : 'var(--bg-secondary)',
                                  color: copiedUrl === stream.url ? '#2ecc71' : 'var(--text-secondary)',
                                  border: '1px solid var(--border-primary)',
                                  borderRadius: '4px',
                                  cursor: 'pointer',
                                  display: 'flex',
                                  alignItems: 'center',
                                  gap: '0.25rem'
                                }}
                              >
                            <span className="material-icons" style={{ fontSize: '14px' }}>
                              {copiedUrl === stream.url ? 'check' : 'content_copy'}
                            </span>
                            {copiedUrl === stream.url ? 'Copied' : 'Copy URL'}
                          </button>
                        )}
                          </div>
                        </div>
                      ))}
                    </div>
                  </>
                );
              })()}
            </div>

            {probeResultsType === 'failed' && probeResults.failed_streams.length > 0 && (
              <div className="modal-footer">
                <button
                  onClick={handleRerunFailed}
                  className="btn-primary"
                  disabled={probingAll || !isAdminUser}
                >
                  {probingAll ? 'Re-probing...' : 'Re-probe Failed Streams'}
                </button>
              </div>
            )}
          </div>
        </ModalOverlay>
      )}

      {/* Reordered Channels Modal */}
      {showReorderModal && reorderData && (
        <ModalOverlay onClose={() => setShowReorderModal(false)} role="dialog" aria-modal="true" aria-labelledby={reorderTitleId}>
          <div
            className="modal-container modal-xl reorder-modal"
            ref={reorderContainerRef}
          >
            <div className="modal-header">
              <h2 id={reorderTitleId}>
                Reordered Channels ({reorderData.length})
              </h2>
              <button
                onClick={() => setShowReorderModal(false)}
                className="modal-close-btn"
                aria-label="Close"
                title="Close"
              >
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>

            {/* Sort Configuration Summary */}
            {reorderSortConfig && (
              <div style={{
                padding: '0.75rem 1rem',
                backgroundColor: 'rgba(52, 152, 219, 0.1)',
                borderBottom: '1px solid rgba(52, 152, 219, 0.2)',
                fontSize: '13px',
              }}>
                <div style={{ fontWeight: 600, marginBottom: '0.5rem', color: 'var(--text-primary)' }}>
                  Sort Configuration Used:
                </div>
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem 1rem', color: 'var(--text-secondary)' }}>
                  <span>
                    <strong>Priority:</strong>{' '}
                    {reorderSortConfig.priority
                      .filter(criterion => reorderSortConfig.enabled[criterion])
                      .map(c => c.charAt(0).toUpperCase() + c.slice(1))
                      .join(' → ') || 'None'}
                  </span>
                  <span>
                    <strong>Deprioritize failed:</strong>{' '}
                    {reorderSortConfig.deprioritize_failed ? 'Yes' : 'No'}
                  </span>
                </div>
              </div>
            )}

            <div className="modal-body reorder-body">
              {reorderData.length === 0 ? (
                <div className="empty-state">
                  No channels were reordered
                </div>
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
                  {reorderData.map((channel) => (
                    <div
                      key={channel.channel_id}
                      style={{
                        padding: '1rem',
                        backgroundColor: 'rgba(52, 152, 219, 0.05)',
                        border: '1px solid rgba(52, 152, 219, 0.2)',
                        borderRadius: '8px',
                      }}
                    >
                      <div style={{
                        fontSize: '14px',
                        fontWeight: 600,
                        marginBottom: '0.75rem',
                        color: 'var(--text-primary)',
                      }}>
                        {channel.channel_name} ({channel.stream_count} streams)
                      </div>

                      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '1rem' }}>
                        {/* Before */}
                        <div>
                          <div style={{
                            fontSize: '12px',
                            fontWeight: 600,
                            marginBottom: '0.5rem',
                            color: 'var(--text-secondary)',
                          }}>
                            Before
                          </div>
                          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem' }}>
                            {channel.streams_before.map((stream, idx) => (
                              <div
                                key={stream.id}
                                style={{
                                  fontSize: '12px',
                                  padding: '0.4rem',
                                  backgroundColor: stream.status === 'failed' ? 'rgba(231, 76, 60, 0.1)' : 'var(--bg-secondary)',
                                  borderLeft: `3px solid ${stream.status === 'failed' ? '#e74c3c' : stream.status === 'success' ? '#2ecc71' : '#95a5a6'}`,
                                  borderRadius: '3px',
                                  display: 'flex',
                                  justifyContent: 'space-between',
                                  alignItems: 'center',
                                }}
                              >
                                <span>
                                  {idx + 1}. {stream.name}
                                </span>
                                <span style={{
                                  fontSize: '11px',
                                  color: 'var(--text-secondary)',
                                  fontFamily: 'monospace',
                                }}>
                                  {stream.resolution || '—'} {stream.bitrate ? `| ${(stream.bitrate / 1000000).toFixed(1)}Mbps` : ''}
                                </span>
                              </div>
                            ))}
                          </div>
                        </div>

                        {/* After */}
                        <div>
                          <div style={{
                            fontSize: '12px',
                            fontWeight: 600,
                            marginBottom: '0.5rem',
                            color: '#3498db',
                          }}>
                            After (Smart Sorted)
                          </div>
                          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem' }}>
                            {channel.streams_after.map((stream, idx) => (
                              <div
                                key={stream.id}
                                style={{
                                  fontSize: '12px',
                                  padding: '0.4rem',
                                  backgroundColor: stream.status === 'failed' ? 'rgba(231, 76, 60, 0.1)' : 'var(--bg-secondary)',
                                  borderLeft: `3px solid ${stream.status === 'failed' ? '#e74c3c' : stream.status === 'success' ? '#2ecc71' : '#95a5a6'}`,
                                  borderRadius: '3px',
                                  display: 'flex',
                                  justifyContent: 'space-between',
                                  alignItems: 'center',
                                }}
                              >
                                <span>
                                  {idx + 1}. {stream.name}
                                </span>
                                <span style={{
                                  fontSize: '11px',
                                  color: 'var(--text-secondary)',
                                  fontFamily: 'monospace',
                                }}>
                                  {stream.resolution || '—'} {stream.bitrate ? `| ${(stream.bitrate / 1000000).toFixed(1)}Mbps` : ''}
                                </span>
                              </div>
                            ))}
                          </div>
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>

          </div>
        </ModalOverlay>
      )}

      {/* bd-r5f0c.15 / W15: Plex token discovery modal */}
      {showPlexTokenHelp && (
        <ModalOverlay onClose={() => setShowPlexTokenHelp(false)}>
          <div
            className="modal-container modal-md plex-token-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="plex-token-help-title"
            data-testid="plex-token-help-modal"
          >
            <div className="modal-header">
              <h2 id="plex-token-help-title">How to find your Plex token</h2>
              <button
                type="button"
                className="modal-close-btn"
                onClick={() => setShowPlexTokenHelp(false)}
                data-testid="plex-token-help-close"
                aria-label="Close"
              >
                <span className="material-icons">close</span>
              </button>
            </div>

            <div className="modal-body">
              <ol className="plex-token-steps">
                <li>
                  Open Plex Web in your browser — typically{' '}
                  <code>{'http://<your-plex-host>:32400/web'}</code>.
                </li>
                <li>
                  Play any media item (a movie, TV episode, or live channel — anything in your library).
                </li>
                <li>
                  While the item is playing, click the three-dot (&ldquo;&#8943;&rdquo;) menu on the
                  now-playing item and select <strong>Get Info</strong>.
                </li>
                <li>
                  In the info dialog, click <strong>View XML</strong>. A new browser tab opens showing
                  the item&apos;s XML metadata.
                </li>
                <li>
                  Look at the URL of that new tab. At the end of the URL you&apos;ll see{' '}
                  <code>X-Plex-Token=&lt;long-string&gt;</code>. The value after the{' '}
                  <code>=</code> is your <strong>server-local Plex token</strong>. Copy it.
                </li>
              </ol>

              {/* SEC-1: Account-token vs server-local security callout.
                  This warning is a security requirement — do not remove it. */}
              <div className="modal-warning-banner" data-testid="plex-token-security-callout">
                <span className="material-icons" aria-hidden="true">warning</span>
                <p>
                  <strong>Important:</strong> use the server-local token from the steps above — NOT
                  your plex.tv account token. Account tokens have full plex.tv scope (server
                  management, account changes, payment surface). Server-local tokens are scoped to
                  the specific server. If you obtained your token from{' '}
                  <code>https://plex.tv/users/sign_in.xml</code> or a similar endpoint, that is the
                  account token — do not use it.
                </p>
              </div>

              <p className="plex-token-ref-link">
                Official Plex support article:{' '}
                <a
                  href="https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  Finding an authentication token (X-Plex-Token)
                </a>
              </p>
            </div>

            <div className="modal-footer">
              <button
                type="button"
                className="modal-btn modal-btn-secondary"
                onClick={() => setShowPlexTokenHelp(false)}
              >
                Close
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}

      <SettingsModal
        isOpen={showConnectionModal}
        onClose={() => setShowConnectionModal(false)}
        onSaved={() => {
          // No reload here — the modal invalidates `settings` on a successful
          // save and the subscription above refetches exactly once, whichever
          // copy of this modal the operator used.
          setShowConnectionModal(false);
        }}
      />
    </div>
  );
}

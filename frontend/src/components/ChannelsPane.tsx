import React, { useState, useEffect, useRef, useMemo, memo, useCallback } from 'react';
import { createPortal } from 'react-dom';
import {
  DndContext,
  DragOverlay,
  closestCenter,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
  DragEndEvent,
  DragOverEvent,
  DragStartEvent,
  useDroppable,
} from '@dnd-kit/core';
import type { DraggableAttributes, DraggableSyntheticListeners } from '@dnd-kit/core';
import {
  arrayMove,
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import type { Channel, ChannelGroup, ChannelGroupCapabilities, ChannelProfile, Stream, StreamStats, M3UAccount, M3UGroupSetting, Logo, SavePointSummary, EPGData, EPGSource, StreamProfile, ChannelListFilterSettings, SortMode, StagedSideEffects, StageUpdateChannelOptions, StageDeleteChannelOptions, DuplicateNumberAcknowledgement } from '../types';
import { EMPTY_STAGED_SIDE_EFFECTS } from '../types/editMode';
import { ImmediateActionNote } from './ImmediateActionNote';
import {
  CUSTOM_GROUP_BADGE,
  CUSTOM_GROUP_BADGE_TITLE,
  customGroupAction,
  type CustomGroupAction,
} from './channelGroupCustom';
import { compareGroupsForPane, moveGroupInOrder } from './channelGroupOrder';
import { logger } from '../utils/logger';
import { uploadLogoConfirmingReplace } from '../utils/logoUpload';
import { getStreamDragData, hasStreamDragData, clearStreamDragData } from '../utils/dragStore';
import { computeAutoRename, nameCarriesChannelNumber } from '../utils/channelRename';
import { planChannelNumberShift, channelNumberSlot } from '../utils/channelNumberShift';
import {
  CHANNEL_NUMBER_RANGE_RULE_MESSAGE,
  channelsHoldingAnyNumber,
  channelsHoldingNumber,
  channelNumberRangeError,
  freeChannelNumbersFrom,
} from '../utils/channelNumberPlan';
import { groupRenumberUpdates } from '../utils/groupReorderRenumber';
import {
  parseChannelNumberInput,
  parseWholeChannelNumberInput,
  wholeChannelNumberInputError,
} from '../utils/channelNumber';
import { ChannelProfilesListModal } from './ChannelProfilesListModal';
import type { ChannelDefaults } from './StreamsPane';
import * as api from '../services/api';
import type { GracenoteConflictMode } from '../services/api';
import { HistoryToolbar } from './HistoryToolbar';
import { BulkEPGAssignModal, type EPGAssignment } from './BulkEPGAssignModal';
import { BulkLCNFetchModal, type LCNAssignment } from './BulkLCNFetchModal';
import { GracenoteConflictModal, type GracenoteConflict } from './GracenoteConflictModal';
import {
  EditChannelModal,
  type ChannelMetadataChanges,
  type ChannelMetadataSaveOptions,
} from './EditChannelModal';
import { NormalizeNamesModal } from './NormalizeNamesModal';
import { FindDuplicatesModal } from './FindDuplicatesModal';
import { naturalCompare } from '../utils/naturalSort';
import { compareChannelNames, type ChannelSortOrder } from '../utils/channelSort';
import { getDateLocale } from '../utils/formatting';
import { useCopyFeedback } from '../hooks/useCopyFeedback';
import { streamRadioDisabledReason } from '../utils/radioFlag';
import { useNotifications } from '../contexts/NotificationContext';
import { describeDedupDropReport } from './dedupDropMessages';
import type { DedupDropReport } from '../hooks/useDedupOnDrop';
import { useDropdown } from '../hooks/useDropdown';
import { useModal } from '../hooks/useModal';
import { useNormalizePreview } from '../hooks/useNormalizePreview';
import { useStreamWarningExclusions } from '../hooks/useStreamWarningExclusions';
import { computeMissingStreamsWarning } from '../utils/missingStreamsWarning';
import { ChannelListItem } from './ChannelListItem';
import { StreamListItem } from './StreamListItem';
import { ShowMoreRows } from './ShowMoreRows';
import { PreviewStreamModal } from './PreviewStreamModal';
import { CSVImportModal } from './CSVImportModal';
import { MergeChannelsModal } from './MergeChannelsModal';
import { SelectionActionBar } from './SelectionActionBar';
import { resolveChannelArtwork } from './channelRowPresentation';
import { channelCapabilityTiers } from './channelCapabilities';
import {
  DEFAULT_NUMBERING_OPTION,
  defaultNumberingOption,
  resolveMoveNumbering,
  type MoveNumberingResolution,
  type NumberingOption,
} from './moveChannelNumbering';
import {
  UNGROUPED_TARGET_GROUP_NAME,
  findUngroupedTargetGroup,
} from '../utils/ungroupedTargetGroup';
import { exportChannelsToCSV, downloadCSVTemplate } from '../services/api';
import './ChannelsPane.css';
import './ModalBase.css';

// Incremental rendering for large groups (bd-bed9r). Expanding a group
// renders at most this many channel rows initially; a ShowMoreRows sentinel
// renders the next chunk on scroll or click. Bounds the DOM cost of huge
// groups (427-channel group previously ≈ 2,000+ nodes on expand) without a
// virtualization dependency and without unmounting rows @dnd-kit is using.
const GROUP_RENDER_CHUNK_SIZE = 100;

/**
 * Window-level event that navigates to Settings → Maintenance → Orphaned
 * Channel Groups (bead 09x38.15 item 3). Follows the same cross-tree
 * navigation pattern as `ecm:open-task-editor` (App.tsx listens and calls
 * `setHash`) rather than prop-drilling the hash-route setter down through
 * ChannelManagerTab — ChannelsPane has no other reason to know about
 * Settings sub-pages.
 */
export const NAVIGATE_TO_ORPHANED_GROUPS_EVENT = 'ecm:navigate-settings-maintenance';

/**
 * The whole number a renumber-start field resolves to, or `null` when the field
 * is empty or carries something the renumber cannot honour
 * (bead `enhancedchannelmanager-j3pyx`).
 *
 * Every renumber dialog in this pane derives three things from its start field:
 * the number the operation actually uses, the range shown in the preview, and
 * whether the confirm button is enabled. Deriving them independently is how a
 * field could show "Channels will be numbered 1 - 12" over a live button for a
 * typed `1.5`, then renumber from `1`. They all read this instead, so a value
 * the operation will not honour cannot be previewed or confirmed.
 */
function renumberStartValue(text: string): number | null {
  const parsed = parseWholeChannelNumberInput(text);
  return parsed.ok ? parsed.value : null;
}

/**
 * Sub-label for the Reorder Group dialog's "Keep current numbers" option
 * (bead `enhancedchannelmanager-zll44`).
 *
 * Dragging a group open this dialog, and every option except this one stages
 * `channel_number` updates — which IS durable through Apply All, because the
 * group list is re-sorted by lowest channel number on load. "Keep current
 * numbers" is the exception: it writes nothing at all, only local `groupOrder`
 * state, so the arrangement is gone on the next page load with no unsaved-
 * changes indicator and nothing counted as an Edit Mode change.
 *
 * The old sub-label read "Don't change channel numbers", which is true and
 * beside the point: it described the numbers and said nothing about the move
 * the operator just made. The PO decided against persisting `groupOrder`, so
 * this text is the whole fix — it has to name the consequence (the position is
 * not saved), when it is lost (on reload), and what the durable alternative is
 * (renumbering).
 */
/**
 * What the three delete dialogs say when Edit Mode is on
 * (bead enhancedchannelmanager-kz089).
 *
 * They used to say "Changes can be undone while in edit mode." That sentence
 * was about the MODE, not about the delete, and as a claim about the mode it
 * was false: eleven actions staged and ten wrote through immediately, so the
 * one place ECM made an explicit reversibility promise was also the place it
 * was least able to keep it. An operator who read it, then merged twenty
 * channels and hit Discard, had lost the originals.
 *
 * The replacement claims only what this dialog's own button does, and says how
 * to reverse it. That stays true whatever else the mode gains or loses, which
 * is the property the old sentence lacked.
 */
export const EDIT_MODE_DELETE_STAGED_NOTE =
  'This delete is staged: nothing is removed until you choose Apply All, and ' +
  'Undo or Discard reverses it.';

/**
 * Shown at the point of action by the two operations Edit Mode cannot stage
 * (bead enhancedchannelmanager-kz089).
 *
 * The PO accepted Merge and Import CSV as genuine staging exceptions: a merge
 * reconciles records across providers and would need server-side support to be
 * represented as a reversible diff, and that work is explicitly out of scope.
 * What is not acceptable is the mode implying otherwise by silence. These
 * actions therefore say plainly, before they run, that they apply immediately
 * and Discard will not reach them.
 */
export const IRREVERSIBLE_IN_EDIT_MODE_NOTE =
  'This applies immediately and is NOT staged. Unlike the rest of Edit Mode, ' +
  'it cannot be undone by Discard, Cancel or Undo.';

export const KEEP_CURRENT_NUMBERS_SUBLABEL =
  'Display only: the new group position is not saved, and a page reload puts ' +
  'it back. Renumber to make the move durable.';

/**
 * Bead enhancedchannelmanager-cajrr. Policy (replaces zll44's choice not to
 * persist the group order): on a Dispatcharr that
 * can save the group order (0.35+), a group move is saved to Dispatcharr's
 * `sort_order` when it is dropped, and the Reorder Group dialog stays as an
 * option for renumbering. "Keep current numbers" then writes nothing more, and
 * the position it shows IS saved. {@link KEEP_CURRENT_NUMBERS_SUBLABEL} stays
 * for a Dispatcharr that cannot save the order, where the zll44 claims still
 * hold.
 */
export const KEEP_CURRENT_NUMBERS_SAVED_SUBLABEL =
  'Channel numbers stay as they are. The new group position is already saved ' +
  'to Dispatcharr, so it survives a reload.';

/** Dialog note when the move was saved on drop (bead cajrr). */
export const GROUP_ORDER_SAVED_NOTE =
  'The new group position is saved to Dispatcharr when you drop the group, ' +
  'and IPTV apps list their categories in this order. Discard and Cancel do ' +
  'not move it back. Renumbering below is optional and staged.';


interface ChannelsPaneProps {
  channelGroups: ChannelGroup[];
  channels: Channel[];
  streams: Stream[];
  seenStreamsMap?: Map<number, Stream>;
  providers: M3UAccount[];
  selectedChannelId: number | null;
  onChannelSelect: (channel: Channel | null) => void;
  onChannelDrop: (channelId: number, streamId: number) => void;
  onBulkStreamDrop: (channelId: number, streamIds: number[]) => void;
  onDeleteChannel: (channelId: number) => Promise<void>;
  searchTerm: string;
  onSearchChange: (term: string) => void;
  selectedGroups: number[];
  onSelectedGroupsChange: (groupIds: number[]) => void;
  loading: boolean;
  autoRenameChannelNumber: boolean;
  // Edit mode props
  isEditMode?: boolean;
  modifiedChannelIds?: Set<number>;
  onStageUpdateChannel?: (
    channelId: number,
    data: Partial<Channel>,
    description: string,
    options?: StageUpdateChannelOptions,
  ) => void;
  onStageAddStream?: (channelId: number, streamId: number, description: string) => void;
  onStageRemoveStream?: (channelId: number, streamId: number, description: string) => void;
  onStageReorderStreams?: (channelId: number, streamIds: number[], description: string) => void;
  onStageBulkAssignNumbers?: (channelIds: number[], startingNumber: number, description: string) => void;
  onStageDeleteChannel?: (channelId: number, description: string, options?: StageDeleteChannelOptions) => void;
  onStageDeleteChannelGroup?: (groupId: number, description: string) => void;
  onStageRenameChannelGroup?: (groupId: number, newName: string, description: string) => void;
  /** Stage a new channel group; returns its negative temp id (bd-vtapf). */
  onStageCreateGroup?: (name: string) => number;
  /**
   * Staging hooks for the actions Edit Mode used to write through itself
   * (bead enhancedchannelmanager-kz089). Optional like their neighbours: when
   * absent, or when Edit Mode is off, each handler falls back to the immediate
   * write it has always done outside the mode.
   */
  onStageSetProfileMembership?: (profileId: number, channelIds: number[], enabled: boolean, description: string) => void;
  onStageRestoreChannelGroup?: (groupId: number, description: string) => void;
  onStageClearStreamStats?: (streamIds: number[], description: string) => void;
  /**
   * Working-copy view of those staged operations. Profile membership,
   * hidden-group state and probe stats do not live on a Channel record, so this
   * is what the pane renders instead of the server value while they are pending
   * (bead …-kz089, fix round 2). Defaults to empty, which is exactly how it
   * reads outside Edit Mode.
   */
  stagedSideEffects?: StagedSideEffects;
  onStartBatch?: (description: string) => void;
  onEndBatch?: () => void;
  isCommitting?: boolean;
  // History toolbar props (only shown in edit mode)
  canUndo?: boolean;
  canRedo?: boolean;
  undoCount?: number;
  redoCount?: number;
  savePoints?: SavePointSummary[];
  hasUnsavedChanges?: boolean;
  onUndo?: () => void;
  onRedo?: () => void;
  onCreateSavePoint?: (name?: string) => void;
  onRevertToSavePoint?: (id: string) => void;
  onDeleteSavePoint?: (id: string) => void;
  // Logo props
  logos?: Logo[];
  onLogosChange?: () => void;
  // Channel group callback
  onChannelGroupsChange?: () => void;
  onChannelsChange?: () => void;
  onCSVImportComplete?: () => Promise<void>;
  onDeleteChannelGroup?: (groupId: number) => Promise<void>;
  // EPG and Stream Profile props
  epgData?: EPGData[];
  epgSources?: EPGSource[];
  streamProfiles?: StreamProfile[];
  epgDataLoading?: boolean;
  // Channel Profiles props
  channelProfiles?: ChannelProfile[];
  onChannelProfilesChange?: () => Promise<void>;
  /**
   * False for a signed-in non-admin (bead 5k016). Channel groups and channel
   * profiles are shared by every user, so their writes are admin-only: group
   * create, rename, delete and restore, and profile changes, are disabled or
   * left out, and Channel Profiles opens read-only.
   */
  canChangeGroupsAndProfiles?: boolean;
  /**
   * False for a signed-in non-admin (bead n9vo6). The probe routes and the
   * stream-stats clear routes are admin-only on the server, so the bulk,
   * group and per-channel probe controls and the reset-probe-status button
   * are disabled, with a notice, rather than failing on click. Defaults to
   * `true`, matching an auth-disabled install.
   */
  isAdmin?: boolean;
  // Channel defaults from settings (naming options, default profile, etc.)
  channelDefaults?: ChannelDefaults;
  // Channel list filter props
  providerGroupSettings?: Record<number, M3UGroupSetting>;
  renamedGroupNames?: Map<number, string>;
  channelListFilters?: ChannelListFilterSettings;
  onChannelListFiltersChange?: (updates: Partial<ChannelListFilterSettings>) => void;
  newlyCreatedGroupIds?: Set<number>;
  onTrackNewlyCreatedGroup?: (groupId: number) => void;
  // Multi-select props
  selectedChannelIds?: Set<number>;
  lastSelectedChannelId?: number | null;
  onToggleChannelSelection?: (channelId: number, addToSelection: boolean) => void;
  onClearChannelSelection?: () => void;
  onSelectChannelRange?: (fromId: number, toId: number, groupChannelIds: number[]) => void;
  onSelectGroupChannels?: (channelIds: number[], select: boolean) => void;
  // Dispatcharr URL for constructing channel stream URLs
  dispatcharrUrl?: string;
  // Stream group drop callback (for bulk channel creation) - supports multiple groups
  // Now includes optional target group ID and suggested starting number for positional drops
  onStreamGroupDrop?: (groupNames: string[], streamIds: number[], targetGroupId?: number, suggestedStartingNumber?: number) => void;
  // Bulk streams drop callback (for opening bulk create modal when dropping multiple streams)
  // Includes target group ID and starting channel number for pre-filling the modal.
  // May resolve with what the duplicate check did, which this pane turns into an
  // operator-visible message (bead enhancedchannelmanager-ok8tj). Callers that do
  // not run a dedup check — the dev harness and the pane's own tests — return void
  // and simply say nothing, exactly as before.
  onBulkStreamsDrop?: (
    streamIds: number[],
    groupId: number | null,
    startingNumber: number,
  ) => void | Promise<DedupDropReport | void>;
  // Callback to open create channel modal (routes to bulk create modal in manual entry mode)
  onOpenCreateChannelModal?: () => void;
  // Appearance settings
  showStreamUrls?: boolean;
  strikeThreshold?: number;
  // EPG matching settings
  epgAutoMatchThreshold?: number;
  // Gracenote conflict handling
  gracenoteConflictMode?: GracenoteConflictMode;
}

interface GroupState {
  [groupId: number]: boolean;
}

/**
 * A channel-number change the operator has been warned about and has not yet
 * answered (beads enhancedchannelmanager-vdxbx and …-ic884.5).
 *
 * Carries the whole decided change, not the inputs to it. The warning is about
 * a state of the lineup at a moment in time; recomputing the update from the
 * raw text on confirmation would answer a different question than the one the
 * operator was asked.
 */
interface PendingNumberChange {
  channelId: number;
  channelName: string;
  /** The proposed number; `null` when the operator is clearing it. */
  newNumber: number | null;
  updateData: { channel_number: number | null; name?: string };
  description: string;
  /** Channels already on `newNumber`, excluding the one being edited. */
  conflicts: { id: number; name: string }[];
  /** Clearing would leave a number stranded inside the channel's own name. */
  strandsNumberInName: boolean;
  /** Exactly what was typed, so backing out reopens the editor on it. */
  rawText: string;
}

// ChannelListItem component extracted to ChannelListItem.tsx
// StreamListItem component extracted to StreamListItem.tsx

// Reusable Sort Dropdown Button component
interface SortDropdownButtonProps {
  onSortByMode: (mode: SortMode) => void;
  disabled?: boolean;
  isLoading?: boolean;
  className?: string;
  showLabel?: boolean;
  labelText?: string;
  enabledCriteria?: Record<'resolution' | 'bitrate' | 'framerate' | 'video_codec' | 'm3u_priority' | 'audio_channels' | 'custom_streams' | 'catchup', boolean>;
}

// Sort mode labels for journal/description. Module-scoped so it's stable
// across renders and doesn't need to appear in useCallback dep arrays.
const SORT_MODE_LABELS: Record<SortMode, string> = {
  smart: 'Smart Sort',
  resolution: 'resolution',
  bitrate: 'bitrate',
  framerate: 'framerate',
  video_codec: 'video codec',
  m3u_priority: 'M3U priority',
  audio_channels: 'audio channels',
  custom_streams: 'Custom streams',
  catchup: 'Catch-up',
};

const SortDropdownButton = memo(function SortDropdownButton({
  onSortByMode,
  disabled = false,
  isLoading = false,
  className = '',
  showLabel = false,
  labelText = 'Sort',
  enabledCriteria = { resolution: true, bitrate: true, framerate: true, video_codec: false, m3u_priority: false, audio_channels: false, custom_streams: false, catchup: false },
}: SortDropdownButtonProps) {
  const [isOpen, setIsOpen] = useState(false);
  const dropdownRef = useRef<HTMLDivElement>(null);

  // Check if any criteria are enabled (for Smart Sort to be useful)
  const anyEnabled = enabledCriteria.resolution || enabledCriteria.bitrate || enabledCriteria.framerate || enabledCriteria.video_codec || enabledCriteria.m3u_priority || enabledCriteria.audio_channels || enabledCriteria.custom_streams || enabledCriteria.catchup;

  // Close on outside click
  useEffect(() => {
    if (!isOpen) return;
    const handleClickOutside = (e: MouseEvent) => {
      if (dropdownRef.current && !dropdownRef.current.contains(e.target as Node)) {
        setIsOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, [isOpen]);

  const handleModeClick = (mode: SortMode) => {
    setIsOpen(false);
    onSortByMode(mode);
  };

  return (
    <div className={`sort-dropdown-container ${className}`} ref={dropdownRef}>
      <button
        className={`sort-dropdown-btn ${isLoading ? 'loading' : ''}`}
        onClick={() => setIsOpen(!isOpen)}
        disabled={disabled || isLoading || !anyEnabled}
        title={isLoading ? 'Sorting streams...' : !anyEnabled ? 'No sort criteria enabled' : 'Sort streams'}
        aria-label={isLoading ? 'Sorting streams...' : !anyEnabled ? 'No sort criteria enabled' : 'Sort streams'}
      >
        <span className={`material-icons ${isLoading ? 'spinning' : ''}`} aria-hidden="true">
          {isLoading ? 'sync' : 'sort'}
        </span>
        {showLabel && <span>{labelText}</span>}
        <span className="material-icons sort-dropdown-arrow" aria-hidden="true">arrow_drop_down</span>
      </button>
      {isOpen && (
        <div className="sort-dropdown-menu">
          {anyEnabled && (
            <>
              <button className="sort-dropdown-item" onClick={() => handleModeClick('smart')}>
                <span className="material-icons">auto_awesome</span>
                <span>Smart Sort</span>
              </button>
              <div className="sort-dropdown-divider" />
            </>
          )}
          {enabledCriteria.resolution && (
            <button className="sort-dropdown-item" onClick={() => handleModeClick('resolution')}>
              <span className="material-icons">aspect_ratio</span>
              <span>By Resolution</span>
            </button>
          )}
          {enabledCriteria.bitrate && (
            <button className="sort-dropdown-item" onClick={() => handleModeClick('bitrate')}>
              <span className="material-icons">speed</span>
              <span>By Bitrate</span>
            </button>
          )}
          {enabledCriteria.framerate && (
            <button className="sort-dropdown-item" onClick={() => handleModeClick('framerate')}>
              <span className="material-icons">slow_motion_video</span>
              <span>By Framerate</span>
            </button>
          )}
          {enabledCriteria.video_codec && (
            <button className="sort-dropdown-item" onClick={() => handleModeClick('video_codec')}>
              <span className="material-icons">movie_filter</span>
              <span>By Video Codec</span>
            </button>
          )}
          {enabledCriteria.m3u_priority && (
            <button className="sort-dropdown-item" onClick={() => handleModeClick('m3u_priority')}>
              <span className="material-icons">low_priority</span>
              <span>By M3U Priority</span>
            </button>
          )}
          {enabledCriteria.audio_channels && (
            <button className="sort-dropdown-item" onClick={() => handleModeClick('audio_channels')}>
              <span className="material-icons">surround_sound</span>
              <span>By Audio Channels</span>
            </button>
          )}
          {enabledCriteria.custom_streams && (
            <button className="sort-dropdown-item" onClick={() => handleModeClick('custom_streams')}>
              <span className="material-icons">edit_note</span>
              <span>By Custom Streams</span>
            </button>
          )}
          {enabledCriteria.catchup && (
            <button className="sort-dropdown-item" onClick={() => handleModeClick('catchup')}>
              <span className="material-icons">history</span>
              <span>By Catch-up</span>
            </button>
          )}
        </div>
      )}
    </div>
  );
});

// Pane-level three-dot menu for toolbar actions.
// Selection-dependent bulk actions live in SelectionActionBar (bead
// 09x38.17) — this menu holds ONLY pane-level items: Channel Profiles,
// Hidden Groups, Sort All Streams, Renumber All Groups, and the CSV trio.
interface PaneToolbarMenuProps {
  isEditMode: boolean;
  onExportCSV: () => void;
  onDownloadTemplate: () => void;
  onOpenProfiles: () => void;
  onShowHiddenGroups: () => void;
  onImportCSV: () => void;
  onSortAllByMode: (mode: SortMode) => void;
  bulkSortingByQuality: boolean;
  sortEnabledCriteria?: Record<'resolution' | 'bitrate' | 'framerate' | 'm3u_priority' | 'audio_channels' | 'custom_streams' | 'catchup', boolean>;
  onRenumberAllGroups: () => void;
}

export const PaneToolbarMenu = memo(function PaneToolbarMenu({
  isEditMode,
  onExportCSV,
  onDownloadTemplate,
  onOpenProfiles,
  onShowHiddenGroups,
  onImportCSV,
  onSortAllByMode,
  bulkSortingByQuality,
  sortEnabledCriteria = { resolution: true, bitrate: true, framerate: true, m3u_priority: false, audio_channels: false, custom_streams: false, catchup: false },
  onRenumberAllGroups,
}: PaneToolbarMenuProps) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [sortSubMenuOpen, setSortSubMenuOpen] = useState(false);
  const [activeMenuItem, setActiveMenuItem] = useState('profiles');
  const [menuPosition, setMenuPosition] = useState<{ top: number; left: number } | null>(null);
  const btnRef = useRef<HTMLButtonElement>(null);
  const dropdownRef = useRef<HTMLDivElement>(null);

  const anyLoading = bulkSortingByQuality;
  const anySortEnabled = sortEnabledCriteria.resolution || sortEnabledCriteria.bitrate || sortEnabledCriteria.framerate || sortEnabledCriteria.m3u_priority || sortEnabledCriteria.audio_channels || sortEnabledCriteria.custom_streams || sortEnabledCriteria.catchup;

  useEffect(() => {
    if (!menuOpen) return;
    const handleClickOutside = (e: MouseEvent) => {
      const target = e.target as Node;
      if (
        btnRef.current && !btnRef.current.contains(target) &&
        dropdownRef.current && !dropdownRef.current.contains(target)
      ) {
        setMenuOpen(false);
        setSortSubMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, [menuOpen]);

  const close = (returnFocus = false) => {
    setMenuOpen(false);
    setSortSubMenuOpen(false);
    if (returnFocus) btnRef.current?.focus();
  };

  const runAction = (action: () => void, returnFocus: boolean) => {
    action();
    close(returnFocus);
  };

  const rovingProps = (id: string) => ({
    'data-menu-id': id,
    tabIndex: activeMenuItem === id ? 0 : -1,
  });

  useEffect(() => {
    if (menuOpen && menuPosition) {
      dropdownRef.current?.querySelector<HTMLButtonElement>('[role="menuitem"]:not(:disabled)')?.focus();
    }
  }, [menuOpen, menuPosition]);

  useEffect(() => {
    if (sortSubMenuOpen) {
      dropdownRef.current
        ?.querySelector<HTMLButtonElement>('.pane-toolbar-menu-submenu [role="menuitem"]:not(:disabled)')
        ?.focus();
    }
  }, [sortSubMenuOpen]);

  const handleMenuKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    const scope = (event.target as HTMLElement).closest<HTMLElement>('[role="menu"]') ?? dropdownRef.current;
    const items = [...(scope?.querySelectorAll<HTMLButtonElement>(':scope > [role="menuitem"]:not(:disabled)') ?? [])];
    const current = items.indexOf(document.activeElement as HTMLButtonElement);
    if (event.key === 'Escape') {
      event.preventDefault();
      close(true);
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      const delta = event.key === 'ArrowDown' ? 1 : -1;
      items[(current + delta + items.length) % items.length]?.focus();
    } else if (event.key === 'Home') {
      event.preventDefault();
      items[0]?.focus();
    } else if (event.key === 'End') {
      event.preventDefault();
      items[items.length - 1]?.focus();
    } else if (event.key === 'ArrowRight' && (event.target as HTMLElement).classList.contains('has-submenu')) {
      event.preventDefault();
      setSortSubMenuOpen(true);
    } else if (event.key === 'ArrowLeft' && (event.target as HTMLElement).classList.contains('submenu-item')) {
      event.preventDefault();
      setSortSubMenuOpen(false);
      dropdownRef.current?.querySelector<HTMLButtonElement>('.has-submenu')?.focus();
    }
  };

  const handleSortAllClick = (mode: SortMode) => {
    runAction(() => onSortAllByMode(mode), true);
  };

  return (
    <>
      <button
        className={`pane-toolbar-menu-btn ${anyLoading ? 'loading' : ''}`}
        ref={btnRef}
        onClick={(e) => {
          e.stopPropagation();
          if (menuOpen) {
            close();
          } else {
            const rect = (e.currentTarget as HTMLElement).getBoundingClientRect();
            setMenuPosition({ top: rect.bottom + 2, left: rect.right });
            setActiveMenuItem('profiles');
            setMenuOpen(true);
          }
        }}
        title="More actions"
        aria-label="More actions"
        aria-haspopup="menu"
        aria-expanded={menuOpen}
      >
        <span className={`material-icons ${anyLoading ? 'spinning' : ''}`} aria-hidden="true">
          {anyLoading ? 'sync' : 'more_vert'}
        </span>
      </button>
      {menuOpen && menuPosition && createPortal(
        <div
          className="pane-toolbar-menu-dropdown"
          role="menu"
          aria-label="Channel pane actions"
          ref={dropdownRef}
          style={{ top: menuPosition.top, left: menuPosition.left }}
          onClick={(e) => e.stopPropagation()}
          onFocus={(event) => {
            const id = (event.target as HTMLElement).dataset.menuId;
            if (id) setActiveMenuItem(id);
          }}
          onKeyDown={handleMenuKeyDown}
        >
          {/* Manage & Groups */}
          <button {...rovingProps('profiles')} role="menuitem" className="pane-toolbar-menu-item" onClick={() => runAction(onOpenProfiles, false)}>
            <span className="material-icons" aria-hidden="true">group</span>
            <span>Channel Profiles</span>
          </button>
          {isEditMode && (
            <button {...rovingProps('hidden')} role="menuitem" className="pane-toolbar-menu-item" onClick={() => runAction(onShowHiddenGroups, false)}>
              <span className="material-icons" aria-hidden="true">visibility_off</span>
              <span>Hidden Groups</span>
            </button>
          )}

          {/* Sort & Renumber (edit mode) */}
          {isEditMode && (
            <>
              <div className="pane-toolbar-menu-divider" />
              {anySortEnabled && (
                <>
                  <button
                    {...rovingProps('sort')}
                    role="menuitem"
                    aria-haspopup="menu"
                    aria-expanded={sortSubMenuOpen}
                    className={`pane-toolbar-menu-item has-submenu ${sortSubMenuOpen ? 'submenu-open' : ''} ${bulkSortingByQuality ? 'loading' : ''}`}
                    onClick={() => setSortSubMenuOpen(!sortSubMenuOpen)}
                    disabled={bulkSortingByQuality}
                  >
                    <span className={`material-icons ${bulkSortingByQuality ? 'spinning' : ''}`} aria-hidden="true">
                      {bulkSortingByQuality ? 'sync' : 'sort'}
                    </span>
                    <span>{bulkSortingByQuality ? 'Sorting...' : 'Sort All Streams'}</span>
                    <span className="material-icons submenu-arrow" aria-hidden="true">
                      {sortSubMenuOpen ? 'expand_less' : 'expand_more'}
                    </span>
                  </button>
                  {sortSubMenuOpen && (
                    <div className="pane-toolbar-menu-submenu" role="menu" aria-label="Sort all streams">
                      <button {...rovingProps('sort-smart')} role="menuitem" className="pane-toolbar-menu-item submenu-item" onClick={() => handleSortAllClick('smart')}>
                        <span className="material-icons" aria-hidden="true">auto_awesome</span>
                        <span>Smart Sort</span>
                      </button>
                      {sortEnabledCriteria.resolution && (
                        <button {...rovingProps('sort-resolution')} role="menuitem" className="pane-toolbar-menu-item submenu-item" onClick={() => handleSortAllClick('resolution')}>
                          <span className="material-icons" aria-hidden="true">aspect_ratio</span>
                          <span>By Resolution</span>
                        </button>
                      )}
                      {sortEnabledCriteria.bitrate && (
                        <button {...rovingProps('sort-bitrate')} role="menuitem" className="pane-toolbar-menu-item submenu-item" onClick={() => handleSortAllClick('bitrate')}>
                          <span className="material-icons" aria-hidden="true">speed</span>
                          <span>By Bitrate</span>
                        </button>
                      )}
                      {sortEnabledCriteria.framerate && (
                        <button {...rovingProps('sort-framerate')} role="menuitem" className="pane-toolbar-menu-item submenu-item" onClick={() => handleSortAllClick('framerate')}>
                          <span className="material-icons" aria-hidden="true">slow_motion_video</span>
                          <span>By Framerate</span>
                        </button>
                      )}
                      {sortEnabledCriteria.m3u_priority && (
                        <button {...rovingProps('sort-priority')} role="menuitem" className="pane-toolbar-menu-item submenu-item" onClick={() => handleSortAllClick('m3u_priority')}>
                          <span className="material-icons" aria-hidden="true">low_priority</span>
                          <span>By M3U Priority</span>
                        </button>
                      )}
                      {sortEnabledCriteria.audio_channels && (
                        <button {...rovingProps('sort-audio')} role="menuitem" className="pane-toolbar-menu-item submenu-item" onClick={() => handleSortAllClick('audio_channels')}>
                          <span className="material-icons" aria-hidden="true">surround_sound</span>
                          <span>By Audio Channels</span>
                        </button>
                      )}
                      {sortEnabledCriteria.custom_streams && (
                        <button {...rovingProps('sort-custom')} role="menuitem" className="pane-toolbar-menu-item submenu-item" onClick={() => handleSortAllClick('custom_streams')}>
                          <span className="material-icons" aria-hidden="true">edit_note</span>
                          <span>By Custom Streams</span>
                        </button>
                      )}
                      {sortEnabledCriteria.catchup && (
                        <button {...rovingProps('sort-catchup')} role="menuitem" className="pane-toolbar-menu-item submenu-item" onClick={() => handleSortAllClick('catchup')}>
                          <span className="material-icons" aria-hidden="true">history</span>
                          <span>By Catch-up</span>
                        </button>
                      )}
                    </div>
                  )}
                </>
              )}
              <button {...rovingProps('renumber')} role="menuitem" className="pane-toolbar-menu-item" onClick={() => runAction(onRenumberAllGroups, true)}>
                <span className="material-icons" aria-hidden="true">format_list_numbered</span>
                <span>Renumber All Groups</span>
              </button>
            </>
          )}

          {/* CSV */}
          <div className="pane-toolbar-menu-divider" />
          <button {...rovingProps('template')} role="menuitem" className="pane-toolbar-menu-item" onClick={() => runAction(onDownloadTemplate, true)}>
            <span className="material-icons" aria-hidden="true">description</span>
            <span>CSV Template</span>
          </button>
          <button {...rovingProps('export')} role="menuitem" className="pane-toolbar-menu-item" onClick={() => runAction(onExportCSV, true)}>
            <span className="material-icons" aria-hidden="true">download</span>
            <span>Export CSV</span>
          </button>
          {isEditMode && (
            <button {...rovingProps('import')} role="menuitem" className="pane-toolbar-menu-item" onClick={() => runAction(onImportCSV, false)}>
              <span className="material-icons" aria-hidden="true">upload_file</span>
              <span>Import CSV</span>
            </button>
          )}
        </div>,
        document.body
      )}
    </>
  );
});

// Sortable Group Header wrapper for drag-and-drop group reordering
interface SortableGroupHeaderProps extends Omit<DroppableGroupHeaderProps, 'groupId'> {
  groupId: number | 'ungrouped';
}

const SortableGroupHeader = memo(function SortableGroupHeader(props: SortableGroupHeaderProps) {
  const { groupId, isEditMode } = props;

  // Don't make ungrouped sortable
  const isSortable = groupId !== 'ungrouped' && isEditMode;

  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({
    id: `group-${groupId}`,
    disabled: !isSortable,
  });

  const style = {
    transform: CSS.Transform.toString(transform),
    transition,
    opacity: isDragging ? 0.5 : 1,
  };

  return (
    <div ref={setNodeRef} style={style}>
      <DroppableGroupHeader
        {...props}
        dragHandleProps={isSortable ? { ...attributes, ...listeners } : undefined}
      />
    </div>
  );
});

// Droppable Group Header component for cross-group channel dragging
interface DroppableGroupHeaderProps {
  groupId: number | 'ungrouped';
  groupName: string;
  channelCount: number;
  channelRange: { min: number | null; max: number | null } | null;
  isEmpty: boolean;
  isExpanded: boolean;
  isEditMode: boolean;
  isAutoSync: boolean;
  isManualGroup: boolean;
  selectedCount: number;
  onToggle: () => void;
  onSortAndRenumber?: () => void;
  onDeleteGroup?: () => void;
  onRenameGroup?: () => void;
  onSelectAll?: () => void;
  onStreamDropOnGroup?: (groupId: number | 'ungrouped', streamIds: number[]) => void;
  // Drag handle props: `{ ...attributes, ...listeners }` from @dnd-kit/sortable's
  // useSortable(). `attributes` is ARIA/a11y metadata (strings/booleans) and `listeners`
  // is a map of DOM event handlers. dnd-kit's SyntheticListenerMap (Record<string, Function>)
  // doesn't compose cleanly with DraggableAttributes, so we widen to the spread shape.
  dragHandleProps?: DraggableAttributes | (DraggableAttributes & NonNullable<DraggableSyntheticListeners>);
  onProbeGroup?: () => void;
  /** Disables the group probe entries for a non-admin (bead n9vo6). */
  probeDisabled?: boolean;
  isProbing?: boolean;
  onSortStreamsByQuality?: () => void;
  onSortStreamsByMode?: (mode: SortMode) => void;
  isSortingByQuality?: boolean;
  enabledCriteria?: Record<'resolution' | 'bitrate' | 'framerate' | 'video_codec' | 'm3u_priority' | 'audio_channels' | 'custom_streams' | 'catchup', boolean>;
  failedChannelCount?: number;
  successChannelCount?: number;
  /** Dispatcharr keeps the group on M3U refresh (bead 7bn6e). */
  isCustom?: boolean;
  /** The claim or release item this group's menu offers (bead 7bn6e). */
  customAction?: CustomGroupAction;
  onCustomAction?: () => void;
  /** Keyboard alternative to dragging, and Reset (bead cajrr). */
  orderActions?: GroupOrderActions;
}

/** The group menu's order items (bead cajrr). */
interface GroupOrderActions {
  canMoveUp: boolean;
  canMoveDown: boolean;
  /** Why the order cannot be saved on this Dispatcharr; null when it can. */
  disabledReason: string | null;
  onMove: (delta: -1 | 1) => void;
  onReset: () => void;
}

const DroppableGroupHeader = memo(function DroppableGroupHeader({
  groupId,
  groupName,
  channelCount,
  channelRange,
  isEmpty,
  isExpanded,
  isEditMode,
  isAutoSync,
  isManualGroup,
  selectedCount,
  onToggle,
  onSortAndRenumber,
  onDeleteGroup,
  onRenameGroup,
  onSelectAll,
  onStreamDropOnGroup,
  dragHandleProps,
  onProbeGroup,
  probeDisabled = false,
  isProbing = false,
  onSortStreamsByQuality,
  onSortStreamsByMode,
  isSortingByQuality = false,
  enabledCriteria = { resolution: true, bitrate: true, framerate: true, video_codec: false, m3u_priority: false, audio_channels: false, custom_streams: false, catchup: false },
  failedChannelCount = 0,
  successChannelCount = 0,
  isCustom = false,
  customAction,
  onCustomAction,
  orderActions,
}: DroppableGroupHeaderProps) {
  const droppableId = `group-${groupId}`;
  const { isOver, setNodeRef } = useDroppable({
    id: droppableId,
    disabled: !isEditMode,
  });

  const [streamDragOver, setStreamDragOver] = useState(false);
  const [groupMenuOpen, setGroupMenuOpen] = useState(false);
  const [sortSubMenuOpen, setSortSubMenuOpen] = useState(false);
  // Reset asks twice: the first click arms it and says what it does (bead cajrr).
  const [resetOrderArmed, setResetOrderArmed] = useState(false);
  useEffect(() => { if (!groupMenuOpen) setResetOrderArmed(false); }, [groupMenuOpen]);
  const groupMenuBtnRef = useRef<HTMLButtonElement>(null);
  const groupMenuDropdownRef = useRef<HTMLDivElement>(null);
  const [menuPosition, setMenuPosition] = useState<{ top: number; left: number } | null>(null);

  // Close menu on outside click
  useEffect(() => {
    if (!groupMenuOpen) return;
    const handleClickOutside = (e: MouseEvent) => {
      const target = e.target as Node;
      if (
        groupMenuBtnRef.current && !groupMenuBtnRef.current.contains(target) &&
        groupMenuDropdownRef.current && !groupMenuDropdownRef.current.contains(target)
      ) {
        setGroupMenuOpen(false);
        setSortSubMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, [groupMenuOpen]);

  // Flip group menu upward if it would overflow the viewport bottom
  useEffect(() => {
    if (!groupMenuOpen || !groupMenuDropdownRef.current || !menuPosition) return;
    const el = groupMenuDropdownRef.current;
    const rect = el.getBoundingClientRect();
    const viewportHeight = window.innerHeight;
    if (rect.bottom > viewportHeight) {
      el.style.top = `${Math.max(0, menuPosition.top - rect.height)}px`;
    }
  }, [groupMenuOpen, menuPosition]);

  const handleCheckboxClick = (e: React.MouseEvent) => {
    e.stopPropagation();
    onSelectAll?.();
  };

  const handleSortModeClick = (mode: SortMode) => {
    setGroupMenuOpen(false);
    setSortSubMenuOpen(false);
    if (onSortStreamsByMode) {
      onSortStreamsByMode(mode);
    } else if (onSortStreamsByQuality) {
      onSortStreamsByQuality();
    }
  };


  const handleStreamDragOver = (e: React.DragEvent) => {
    const types = e.dataTransfer.types.map(t => t.toLowerCase());
    if (types.includes('streamid')) {
      e.preventDefault();
      e.stopPropagation();
      setStreamDragOver(true);
    }
  };

  const handleStreamDragLeave = (e: React.DragEvent) => {
    e.stopPropagation();
    setStreamDragOver(false);
  };

  const handleStreamDrop = (e: React.DragEvent) => {
    e.stopPropagation();
    setStreamDragOver(false);

    e.preventDefault();

    // Check for multiple streams first (streamIds), fall back to single (streamId)
    const streamIdsJson = e.dataTransfer.getData('streamIds');
    const streamId = e.dataTransfer.getData('streamId');

    if (onStreamDropOnGroup) {
      if (streamIdsJson) {
        try {
          const streamIds = JSON.parse(streamIdsJson) as number[];
          if (streamIds.length > 0) {
            clearStreamDragData();
            onStreamDropOnGroup(groupId, streamIds);
            return;
          }
        } catch {
          // Fall through to single stream handling
        }
      }

      // Fallback to single stream from dataTransfer
      if (streamId) {
        clearStreamDragData();
        onStreamDropOnGroup(groupId, [parseInt(streamId, 10)]);
        return;
      }

      // Fallback: use drag store (for browsers that clear dataTransfer during cross-component drags)
      const dragData = getStreamDragData();
      if (dragData && dragData.type === 'stream' && dragData.streamIds.length > 0) {
        clearStreamDragData();
        onStreamDropOnGroup(groupId, dragData.streamIds);
      }
    }
  };

  // Determine checkbox state: all selected, some selected, or none selected
  const allSelected = channelCount > 0 && selectedCount === channelCount;
  const someSelected = selectedCount > 0 && selectedCount < channelCount;

  // Which Group-actions items this group actually offers (bead
  // enhancedchannelmanager-o88e9). The whole menu used to be gated on
  // `!isEmpty`, a guard inherited from the standalone "sort streams by
  // quality" button this menu replaced in v0.14.0-0021. Sorting needs
  // members, so the guard was correct for that button and wrong for the
  // menu that later absorbed Rename Group and Delete Group. An empty group
  // was therefore un-renamable and un-deletable from the very screen that
  // creates empty groups. The split below keeps the member-dependent items
  // gated on membership and lets the member-independent ones through.
  // Delete stays gated on isManualGroup, not on membership: an empty group
  // backed by an M3U provider is still recreated by the next refresh, so
  // deleting it is pointless churn rather than a safe cleanup.
  const canProbe = !isEmpty && !!onProbeGroup;
  const canSortStreams =
    !isEmpty &&
    (!!onSortStreamsByQuality || !!onSortStreamsByMode) &&
    (enabledCriteria.resolution || enabledCriteria.bitrate || enabledCriteria.framerate ||
      enabledCriteria.custom_streams || enabledCriteria.catchup);
  const canSortAndRenumber = !isEmpty && !!onSortAndRenumber;
  const canRename = groupId !== 'ungrouped' && !!onRenameGroup;
  const canDelete = isManualGroup && !!onDeleteGroup;
  const hasMemberActions = canProbe || canSortStreams || canSortAndRenumber;
  // Claim/release (bead 7bn6e): offered whenever the group has an action,
  // disabled with its reason rather than hidden.
  const canCustom = groupId !== 'ungrouped' && !!customAction && !!onCustomAction;
  const canOrder = groupId !== 'ungrouped' && !!orderActions;
  const hasGroupMenuItems = hasMemberActions || canRename || canDelete || canCustom || canOrder;

  return (
    <div
      ref={setNodeRef}
      className={`group-header ${isOver && isEditMode ? 'drop-target' : ''} ${streamDragOver ? 'stream-drag-over' : ''}`}
      onClick={onToggle}
      onDragOver={handleStreamDragOver}
      onDragLeave={handleStreamDragLeave}
      onDrop={handleStreamDrop}
    >
      {isEditMode && !isEmpty && (
        /* Semantic, keyboard-operable group select-all (bead
           enhancedchannelmanager-s8xpd, tri-state fix from the round-2
           review of that bead's PR): a real <button role="checkbox"> is
           natively focusable and Space/Enter fire click; aria-checked
           carries the true tri-state (true/false/"mixed") instead of the
           boolean aria-pressed the first pass shipped, which announced
           "none selected" and "some selected" identically. StreamsPane's
           equivalent group-selection-checkbox got the same fix in the same
           round, so the two panes' group-header semantics stay consistent. */
        <button
          type="button"
          role="checkbox"
          aria-checked={allSelected ? true : someSelected ? 'mixed' : false}
          className={`group-checkbox ${allSelected ? 'checked' : ''} ${someSelected ? 'indeterminate' : ''}`}
          onClick={handleCheckboxClick}
          onPointerDown={(e) => e.stopPropagation()}
          onMouseDown={(e) => e.stopPropagation()}
          onTouchStart={(e) => e.stopPropagation()}
          draggable={false}
          title={allSelected ? 'Deselect all channels in group' : 'Select all channels in group'}
          aria-label={allSelected ? 'Deselect all channels in group' : 'Select all channels in group'}
        >
          <span className="material-icons" aria-hidden="true">
            {allSelected ? 'check_box' : someSelected ? 'indeterminate_check_box' : 'check_box_outline_blank'}
          </span>
        </button>
      )}
      {isEditMode && groupId !== 'ungrouped' && (
        <span
          className="group-drag-handle"
          {...dragHandleProps}
          aria-label={`Drag channel group ${groupName} to reorder`}
          title={`Drag channel group ${groupName} to reorder`}
        >
          <span className="material-icons" aria-hidden="true">drag_indicator</span>
        </span>
      )}
      {/* Expand/collapse toggle, restructured to a sibling <button> (round-2
          review of bead enhancedchannelmanager-s8xpd's PR): the group select-
          all button above used to be nested inside this row's own
          role="button" div, which is two conflicting interactive elements
          one inside the other -- a nesting the accessibility tree and some
          assistive tech handle poorly regardless of the click-guard below.
          Pulling expand/collapse out into its own real <button> (native
          Enter/Space handling, no manual keydown needed) makes it a sibling
          of the select-all button instead of an ancestor, which removes the
          nesting outright. The outer row keeps onClick={onToggle} as a
          mouse-only "click anywhere in the row" convenience; every
          interactive child (this button, the select-all checkbox, the probe
          button, the group menu button) stops propagation on click so that
          convenience handler can't double-fire. Because the row itself is
          no longer focusable (no role="button"/tabIndex), it can never be
          the keydown event's own target, which is the structurally safer
          replacement for the old bd-6n14l target-check guard: that guard
          existed only to stop this row's keydown handler reacting to
          Enter/Space bubbling up from a focused nested button, and a
          non-focusable row can't receive a keydown of its own to react to. */}
      <button
        type="button"
        className="group-toggle-btn"
        aria-expanded={isExpanded}
        onClick={(e) => {
          e.stopPropagation();
          onToggle();
        }}
      >
        <span className="group-toggle">{isExpanded ? '▼︎' : '▶︎'}</span>
        <span className="group-name">
          {groupName}
          {groupId === 'ungrouped' && (
            <span className="group-subtext"> – Channels without a specific group</span>
          )}
        </span>
      </button>
      {isAutoSync && (
        <span className="group-auto-sync-badge" title="Auto-populated by channel sync">
          Auto-Sync
        </span>
      )}
      {isCustom && (
        <span
          className="group-custom-badge"
          title={CUSTOM_GROUP_BADGE_TITLE}
          data-testid="group-custom-badge"
        >
          {CUSTOM_GROUP_BADGE}
        </span>
      )}
      <span className="group-count">{channelCount}</span>
      {successChannelCount > 0 && (
        <span className="group-good-indicator" title={`${successChannelCount} channel${successChannelCount !== 1 ? 's' : ''} with working streams`}>
          <span className="material-icons">check_circle</span>
          <span className="good-count">{successChannelCount}</span>
        </span>
      )}
      {failedChannelCount > 0 && (
        <span className="group-failed-indicator" title={`${failedChannelCount} channel${failedChannelCount !== 1 ? 's' : ''} with failed streams`}>
          <span className="material-icons">error</span>
          <span className="failed-count">{failedChannelCount}</span>
        </span>
      )}
      {channelRange && channelRange.min !== null && channelRange.max !== null && (
        <span className="group-range" title="Channel number range">
          {channelRange.min === channelRange.max
            ? `#${channelRange.min}`
            : `#${channelRange.min}–${channelRange.max}`}
        </span>
      )}
      {isEmpty && <span className="group-empty-badge">Empty</span>}
      {/* Probe button shown standalone outside edit mode */}
      {!isEditMode && onProbeGroup && !isEmpty && (
        <button
          className={`probe-group-btn ${isProbing ? 'probing' : ''}`}
          onClick={(e) => {
            e.stopPropagation();
            onProbeGroup();
          }}
          disabled={isProbing || probeDisabled}
          title={probeDisabled
            ? 'Only an administrator can probe streams.'
            : isProbing ? 'Probing streams...' : 'Probe all streams in this group'}
          aria-label={isProbing ? 'Probing streams...' : 'Probe all streams in this group'}
        >
          <span className={`material-icons ${isProbing ? 'spinning' : ''}`} aria-hidden="true">
            {isProbing ? 'sync' : 'speed'}
          </span>
        </button>
      )}
      {/* Three-dot menu in edit mode */}
      {isEditMode && hasGroupMenuItems && (
        <>
          <button
            className="group-menu-btn"
            ref={groupMenuBtnRef}
            onClick={(e) => {
              e.stopPropagation();
              if (groupMenuOpen) {
                setGroupMenuOpen(false);
                setSortSubMenuOpen(false);
              } else {
                const rect = (e.currentTarget as HTMLElement).getBoundingClientRect();
                setMenuPosition({ top: rect.bottom + 2, left: rect.right });
                setGroupMenuOpen(true);
              }
            }}
            title="Group actions"
            aria-label="Group actions"
          >
            <span className="material-icons" aria-hidden="true">more_vert</span>
          </button>
          {groupMenuOpen && menuPosition && createPortal(
            <div
              className="group-menu-dropdown"
              ref={groupMenuDropdownRef}
              style={{ top: menuPosition.top, left: menuPosition.left }}
              onClick={(e) => e.stopPropagation()}
            >
              {/* Probe */}
              {canProbe && onProbeGroup && (
                <button
                  className={`group-menu-item ${isProbing ? 'loading' : ''}`}
                  onClick={() => { setGroupMenuOpen(false); onProbeGroup(); }}
                  disabled={isProbing || probeDisabled}
                  title={probeDisabled ? 'Only an administrator can probe streams.' : undefined}
                >
                  <span className={`material-icons ${isProbing ? 'spinning' : ''}`}>
                    {isProbing ? 'sync' : 'speed'}
                  </span>
                  <span>{isProbing ? 'Probing...' : 'Probe Group'}</span>
                </button>
              )}
              {/* Third probe entry point, and the only one that is Edit-Mode
                  ONLY: this whole menu is. Found by re-enumerating Edit Mode's
                  actions in fix round 2 rather than by the review, which named
                  the per-channel and bulk probes. Same policy decision, same
                  affordance (bead enhancedchannelmanager-kz089). */}
              {canProbe && (
                <ImmediateActionNote
                  what="Probing"
                  detail="It writes the stream stats it measures."
                  compact
                  testId="probe-immediate-note-group"
                />
              )}
              {/* Sort Streams sub-menu */}
              {canSortStreams && (
                <>
                  <div className="group-menu-divider" />
                  <button
                    className={`group-menu-item has-submenu ${sortSubMenuOpen ? 'submenu-open' : ''} ${isSortingByQuality ? 'loading' : ''}`}
                    onClick={() => setSortSubMenuOpen(!sortSubMenuOpen)}
                    disabled={isSortingByQuality}
                  >
                    <span className={`material-icons ${isSortingByQuality ? 'spinning' : ''}`}>
                      {isSortingByQuality ? 'sync' : 'sort'}
                    </span>
                    <span>{isSortingByQuality ? 'Sorting...' : 'Sort Streams'}</span>
                    <span className="material-icons submenu-arrow">
                      {sortSubMenuOpen ? 'expand_less' : 'expand_more'}
                    </span>
                  </button>
                  {sortSubMenuOpen && (
                    <div className="group-menu-submenu">
                      <button className="group-menu-item submenu-item" onClick={() => handleSortModeClick('smart')}>
                        <span className="material-icons">auto_awesome</span>
                        <span>Smart Sort</span>
                      </button>
                      {enabledCriteria.resolution && (
                        <button className="group-menu-item submenu-item" onClick={() => handleSortModeClick('resolution')}>
                          <span className="material-icons">aspect_ratio</span>
                          <span>By Resolution</span>
                        </button>
                      )}
                      {enabledCriteria.bitrate && (
                        <button className="group-menu-item submenu-item" onClick={() => handleSortModeClick('bitrate')}>
                          <span className="material-icons">speed</span>
                          <span>By Bitrate</span>
                        </button>
                      )}
                      {enabledCriteria.framerate && (
                        <button className="group-menu-item submenu-item" onClick={() => handleSortModeClick('framerate')}>
                          <span className="material-icons">slow_motion_video</span>
                          <span>By Framerate</span>
                        </button>
                      )}
                      {enabledCriteria.m3u_priority && (
                        <button className="group-menu-item submenu-item" onClick={() => handleSortModeClick('m3u_priority')}>
                          <span className="material-icons">low_priority</span>
                          <span>By M3U Priority</span>
                        </button>
                      )}
                      {enabledCriteria.audio_channels && (
                        <button className="group-menu-item submenu-item" onClick={() => handleSortModeClick('audio_channels')}>
                          <span className="material-icons">surround_sound</span>
                          <span>By Audio Channels</span>
                        </button>
                      )}
                      {enabledCriteria.custom_streams && (
                        <button className="group-menu-item submenu-item" onClick={() => handleSortModeClick('custom_streams')}>
                          <span className="material-icons">edit_note</span>
                          <span>By Custom Streams</span>
                        </button>
                      )}
                      {enabledCriteria.catchup && (
                        <button className="group-menu-item submenu-item" onClick={() => handleSortModeClick('catchup')}>
                          <span className="material-icons">history</span>
                          <span>By Catch-up</span>
                        </button>
                      )}
                    </div>
                  )}
                </>
              )}
              {/* Sort & Renumber */}
              {canSortAndRenumber && onSortAndRenumber && (
                <button
                  className="group-menu-item"
                  onClick={() => { setGroupMenuOpen(false); onSortAndRenumber(); }}
                >
                  <span className="material-icons">sort_by_alpha</span>
                  <span>Sort &amp; Renumber</span>
                </button>
              )}
              {/* Rename */}
              {canRename && onRenameGroup && (
                <>
                  {/* Separators only separate: an empty group's menu starts
                      at Rename, so a leading divider would be a stray rule. */}
                  {hasMemberActions && <div className="group-menu-divider" />}
                  <button
                    className="group-menu-item"
                    onClick={() => { setGroupMenuOpen(false); onRenameGroup(); }}
                  >
                    <span className="material-icons">edit</span>
                    <span>Rename Group</span>
                  </button>
                </>
              )}
              {/* Delete */}
              {/* Keep on M3U refresh / Release (bead 7bn6e). Disabled with
                  the reason, never hidden: an old Dispatcharr, or a group
                  that still has channels. */}
              {canCustom && customAction && onCustomAction && (
                <>
                  {(hasMemberActions || canRename) && <div className="group-menu-divider" />}
                  <button
                    className="group-menu-item"
                    onClick={() => { setGroupMenuOpen(false); onCustomAction(); }}
                    disabled={customAction.disabledReason !== null}
                    title={customAction.disabledReason ?? undefined}
                    data-testid={`group-custom-${customAction.kind}`}
                  >
                    <span className="material-icons">
                      {customAction.kind === 'claim' ? 'push_pin' : 'remove_circle_outline'}
                    </span>
                    <span>{customAction.label}</span>
                  </button>
                  {customAction.disabledReason !== null ? (
                    <div className="group-menu-reason" data-testid="group-custom-reason">
                      {customAction.disabledReason}
                    </div>
                  ) : (
                    <ImmediateActionNote
                      what={customAction.kind === 'claim' ? 'Keeping a group' : 'Releasing a group'}
                      detail="It is written to Dispatcharr when you choose it."
                      compact
                      testId="custom-group-immediate-note"
                    />
                  )}
                </>
              )}
              {/* Move Up / Move Down / Reset (bead cajrr): the keyboard
                  alternative to dragging a group. Saved to Dispatcharr when
                  chosen; disabled with the reason on an older Dispatcharr. */}
              {canOrder && orderActions && (
                <>
                  {(hasMemberActions || canRename || canCustom) && <div className="group-menu-divider" />}
                  <button
                    className="group-menu-item"
                    onClick={() => { setGroupMenuOpen(false); orderActions.onMove(-1); }}
                    disabled={orderActions.disabledReason !== null || !orderActions.canMoveUp}
                    title={orderActions.disabledReason ?? (orderActions.canMoveUp ? undefined : 'Already the first group.')}
                    data-testid="group-order-move-up"
                  >
                    <span className="material-icons">arrow_upward</span>
                    <span>Move Group Up</span>
                  </button>
                  <button
                    className="group-menu-item"
                    onClick={() => { setGroupMenuOpen(false); orderActions.onMove(1); }}
                    disabled={orderActions.disabledReason !== null || !orderActions.canMoveDown}
                    title={orderActions.disabledReason ?? (orderActions.canMoveDown ? undefined : 'Already the last group.')}
                    data-testid="group-order-move-down"
                  >
                    <span className="material-icons">arrow_downward</span>
                    <span>Move Group Down</span>
                  </button>
                  {resetOrderArmed ? (
                    <>
                      <div className="group-menu-reason" data-testid="group-order-reset-warning">
                        Every group loses its saved position and follows its lowest channel number, in ECM and in IPTV apps.
                      </div>
                      <button
                        className="group-menu-item danger"
                        onClick={() => { setGroupMenuOpen(false); orderActions.onReset(); }}
                        data-testid="group-order-reset-confirm"
                      >
                        <span className="material-icons">restart_alt</span>
                        <span>Reset Order of All Groups</span>
                      </button>
                    </>
                  ) : (
                    <button
                      className="group-menu-item"
                      onClick={() => setResetOrderArmed(true)}
                      disabled={orderActions.disabledReason !== null}
                      title={orderActions.disabledReason ?? undefined}
                      data-testid="group-order-reset"
                    >
                      <span className="material-icons">restart_alt</span>
                      <span>Reset Group Order…</span>
                    </button>
                  )}
                  {orderActions.disabledReason !== null ? (
                    <div className="group-menu-reason" data-testid="group-order-reason">
                      {orderActions.disabledReason}
                    </div>
                  ) : (
                    <ImmediateActionNote
                      what="Moving or resetting groups"
                      detail="The order is written to Dispatcharr when you choose it."
                      compact
                      testId="group-order-immediate-note"
                    />
                  )}
                </>
              )}
              {canDelete && onDeleteGroup && (
                <>
                  {(hasMemberActions || canRename || canCustom || canOrder) && <div className="group-menu-divider" />}
                  <button
                    className="group-menu-item danger"
                    onClick={() => { setGroupMenuOpen(false); onDeleteGroup(); }}
                  >
                    <span className="material-icons">delete</span>
                    <span>Delete Group</span>
                  </button>
                </>
              )}
            </div>,
            document.body
          )}
        </>
      )}
    </div>
  );
});

// Droppable zone at the end of a group (for dropping below the last channel)
interface DroppableGroupEndProps {
  groupId: number | 'ungrouped';
  isEditMode: boolean;
  showDropIndicator: boolean;
}

const DroppableGroupEnd = memo(function DroppableGroupEnd({
  groupId,
  isEditMode,
  showDropIndicator,
}: DroppableGroupEndProps) {
  const droppableId = `group-end-${groupId}`;
  const { isOver, setNodeRef } = useDroppable({
    id: droppableId,
    disabled: !isEditMode,
  });

  return (
    <div
      ref={setNodeRef}
      className={`group-end-dropzone ${isOver && isEditMode ? 'drop-target-active' : ''}`}
    >
      {(showDropIndicator || (isOver && isEditMode)) && (
        <div className="channel-drop-indicator">
          <div className="drop-indicator-line" />
        </div>
      )}
    </div>
  );
});

export function ChannelsPane({
  channelGroups,
  channels,
  streams: allStreams,
  seenStreamsMap,
  providers,
  selectedChannelId,
  onChannelSelect,
  onChannelDrop,
  onBulkStreamDrop,
  onDeleteChannel,
  searchTerm,
  onSearchChange,
  selectedGroups,
  onSelectedGroupsChange,
  loading,
  autoRenameChannelNumber,
  isEditMode = false,
  modifiedChannelIds,
  onStageUpdateChannel,
  onStageAddStream, // Used for stream assignment after channel creation
  onStageRemoveStream,
  onStageReorderStreams,
  onStageBulkAssignNumbers: _onStageBulkAssignNumbers, // Handled in App.tsx for channel reorder
  onStageDeleteChannel,
  onStageDeleteChannelGroup,
  onStageRenameChannelGroup,
  onStageCreateGroup,
  onStageSetProfileMembership,
  onStageRestoreChannelGroup,
  onStageClearStreamStats,
  stagedSideEffects = EMPTY_STAGED_SIDE_EFFECTS,
  onStartBatch,
  onEndBatch,
  isCommitting = false,
  // History toolbar props
  canUndo = false,
  canRedo = false,
  undoCount = 0,
  redoCount = 0,
  savePoints = [],
  hasUnsavedChanges = false,
  onUndo,
  onRedo,
  onCreateSavePoint,
  onRevertToSavePoint,
  onDeleteSavePoint,
  // Logo props
  logos = [],
  onLogosChange,
  // Channel group callback
  onChannelGroupsChange,
  onChannelsChange,
  onCSVImportComplete,
  onDeleteChannelGroup,
  // EPG and Stream Profile props
  epgData = [],
  epgSources = [],
  streamProfiles = [],
  epgDataLoading = false,
  // Channel Profiles props
  channelProfiles = [],
  onChannelProfilesChange,
  canChangeGroupsAndProfiles = true,
  isAdmin = true,
  // Channel defaults from settings
  channelDefaults,
  // Channel list filter props
  providerGroupSettings = {},
  renamedGroupNames = new Map(),
  channelListFilters,
  onChannelListFiltersChange,
  newlyCreatedGroupIds = new Set(),
  onTrackNewlyCreatedGroup,
  // Multi-select props
  selectedChannelIds = new Set(),
  lastSelectedChannelId = null,
  onToggleChannelSelection,
  onClearChannelSelection,
  onSelectChannelRange,
  onSelectGroupChannels,
  // Dispatcharr URL
  dispatcharrUrl = '',
  // Stream group drop
  onStreamGroupDrop,
  // Bulk streams drop
  onBulkStreamsDrop,
  // Create channel modal
  onOpenCreateChannelModal,
  // Appearance settings
  showStreamUrls = true,
  strikeThreshold = 3,
  // EPG matching settings
  epgAutoMatchThreshold = 80,
  // Gracenote conflict handling
  gracenoteConflictMode = 'ask',
}: ChannelsPaneProps) {
  // Suppress unused variable warnings - these are passed through but handled in parent
  void _onStageBulkAssignNumbers;
  void onStageAddStream;
  const [expandedGroups, setExpandedGroups] = useState<GroupState>({});
  // Per-group render limit for incremental rendering (bd-bed9r). Absent key
  // means the initial chunk size; reset when the group is toggled.
  const [groupRenderLimits, setGroupRenderLimits] = useState<Record<number, number>>({});
  const [groupOrder, setGroupOrder] = useState<number[]>([]); // Custom order for groups
  const [dragOverChannelId, setDragOverChannelId] = useState<number | null>(null);
  const [localChannels, setLocalChannels] = useState<Channel[]>(channels);
  const [groupFilterSearch, setGroupFilterSearch] = useState('');
  const groupFilterSearchRef = useRef<HTMLInputElement>(null);

  // Dropdown management with useDropdown hook
  const {
    isOpen: groupDropdownOpen,
    setIsOpen: setGroupDropdownOpen,
    dropdownRef,
  } = useDropdown();

  const {
    isOpen: filterSettingsOpen,
    setIsOpen: setFilterSettingsOpen,
    dropdownRef: filterSettingsRef,
  } = useDropdown();

  // Modal management with useModal hook
  const profilesModal = useModal();

  // Edit channel number state
  const [editingChannelId, setEditingChannelId] = useState<number | null>(null);
  const [editingChannelNumber, setEditingChannelNumber] = useState('');

  /**
   * A channel-number change the operator has been asked about but has not yet
   * answered (beads enhancedchannelmanager-vdxbx and …-ic884.5).
   *
   * Held whole rather than recomputed on confirmation: the conflict was
   * decided against the channel list as it stood when the operator hit save,
   * and re-deriving it in the confirm handler would let a background refresh
   * change the question between asking it and answering it.
   */
  const [pendingNumberChange, setPendingNumberChange] = useState<PendingNumberChange | null>(null);

  // Edit channel name state
  const [editingNameChannelId, setEditingNameChannelId] = useState<number | null>(null);
  const [editingChannelName, setEditingChannelName] = useState('');

  // Inline stream display state
  const [channelStreams, setChannelStreams] = useState<Stream[]>([]);
  const [streamsLoading, setStreamsLoading] = useState(false);

  // Stream/Channel preview modal state
  const [previewStream, setPreviewStream] = useState<Stream | null>(null);
  const [previewChannel, setPreviewChannel] = useState<Channel | null>(null);
  const [previewChannelName, setPreviewChannelName] = useState<string | undefined>(undefined);

  // Stream stats state for displaying probe metadata. The SERVER's view —
  // every read below goes through `streamStatsMap`, which subtracts the clears
  // this Edit Mode session has staged.
  const [serverStreamStatsMap, setStreamStatsMap] = useState<Map<number, StreamStats>>(new Map());
  /**
   * Probe stats as the operator should see them right now: the server's, minus
   * the streams whose stats are staged to be cleared.
   *
   * This used to be done by deleting from the state map at staging time, which
   * Discard and Undo could not reach — so Discard dropped the change count
   * while the stats stayed visually gone, and Redo could not put them back
   * (bead …-kz089, fix round 2). Derived from the operation queue, all three
   * work.
   */
  const streamStatsMap = useMemo(() => {
    const cleared = stagedSideEffects.clearedStreamIds;
    if (cleared.size === 0) return serverStreamStatsMap;
    const next = new Map(serverStreamStatsMap);
    for (const streamId of cleared) next.delete(streamId);
    return next;
  }, [serverStreamStatsMap, stagedSideEffects.clearedStreamIds]);
  // Dispatcharr-stale stream ids (bead enhancedchannelmanager-po78p / GH
  // #696) — the single source of truth for stale-stream decoration in this
  // pane. Populated best-effort by the mount effect below; an empty set
  // just means no decorations render, not an error state.
  const [staleStreamIds, setStaleStreamIds] = useState<Set<number>>(new Set());
  const [probingChannels, setProbingChannels] = useState<Set<number>>(new Set());
  const [probingGroups, setProbingGroups] = useState<Set<number | 'ungrouped'>>(new Set());

  // Delete channel state
  const deleteConfirmModal = useModal();
  const [channelToDelete, setChannelToDelete] = useState<Channel | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [renumberAfterDelete, setRenumberAfterDelete] = useState(true);
  const [subsequentChannels, setSubsequentChannels] = useState<Channel[]>([]);

  // Edit channel modal state
  const editChannelModal = useModal();
  const [channelToEdit, setChannelToEdit] = useState<Channel | null>(null);

  // Every edit these hold is staged, so none of them may outlive Edit Mode.
  // Done with nothing staged ends the mode without leaving this tab, and the
  // header's Done button is reachable by keyboard while a dialog is open.
  // Left open, a later Save or "Use It Anyway" would have nowhere to stage.
  const closeEditChannelModal = editChannelModal.close;
  useEffect(() => {
    if (isEditMode) return;
    closeEditChannelModal();
    setChannelToEdit(null);
    setPendingNumberChange(null);
    setEditingChannelId(null);
    setEditingNameChannelId(null);
  }, [isEditMode, closeEditChannelModal]);

  // Copy to clipboard feedback state
  const { copySuccess, copyError, handleCopy } = useCopyFeedback();
  const notifications = useNotifications();

  // Which group features this Dispatcharr has (beads 7bn6e, cajrr). Null until
  // read, or when the read failed: the controls then show that reason.
  const [groupCapabilities, setGroupCapabilities] = useState<ChannelGroupCapabilities | null>(null);
  useEffect(() => {
    let cancelled = false;
    Promise.resolve()
      .then(() => api.getChannelGroupCapabilities())
      .then((caps) => { if (!cancelled) setGroupCapabilities(caps ?? null); })
      .catch((err) => {
        logger.warn('Could not read channel group capabilities:', err);
        if (!cancelled) setGroupCapabilities(null);
      });
    return () => { cancelled = true; };
  }, []);

  // Claim or release a group's custom mark (bead 7bn6e). Written to
  // Dispatcharr immediately; a refused release's message names the channels.
  const handleCustomGroupAction = async (group: ChannelGroup, kind: 'claim' | 'release') => {
    try {
      if (kind === 'claim') {
        await api.claimCustomChannelGroup(group.id);
        notifications.success(`'${group.name}' is kept on M3U refresh.`, 'Group Kept');
      } else {
        await api.releaseCustomChannelGroup(group.id);
        notifications.success(`'${group.name}' is no longer kept on M3U refresh.`, 'Group Released');
      }
      await onChannelGroupsChange?.();
    } catch (err) {
      logger.error(`Failed to ${kind} custom group:`, err);
      const message = err instanceof Error ? err.message : String(err);
      notifications.error(message, kind === 'claim' ? 'Could Not Keep Group' : 'Could Not Release Group');
    }
  };

  // Group order (bead cajrr). Policy: every group move saves
  // Dispatcharr's sort_order. The pane sends the groups it shows; the backend
  // keeps every other group in its place and sends Dispatcharr the full list.
  const groupOrderSupport = groupCapabilities?.group_order ?? null;
  const groupOrderBlockedReason: string | null = groupOrderSupport?.supported
    ? null
    : groupOrderSupport?.reason
      ?? 'ECM could not check whether this Dispatcharr can save the group order.';

  /** Show `nextOrder`, save it, and put `previousOrder` back if the save fails. */
  const saveGroupOrder = async (nextOrder: number[], previousOrder: number[]): Promise<boolean> => {
    setGroupOrder(nextOrder);
    try {
      await api.saveChannelGroupOrder(nextOrder);
    } catch (err) {
      logger.error('Failed to save the channel group order:', err);
      setGroupOrder(previousOrder);
      const message = err instanceof Error ? err.message : String(err);
      notifications.error(`${message} The previous group order is back.`, 'Group Order Not Saved');
      return false;
    }
    try {
      await onChannelGroupsChange?.();
    } catch (err) {
      logger.warn('Saved the group order but could not reload the groups:', err);
    }
    return true;
  };

  const handleResetGroupOrder = async () => {
    try {
      await api.resetChannelGroupOrder();
      setGroupOrder([]);
      notifications.success('Groups now follow their lowest channel number.', 'Group Order Reset');
      await onChannelGroupsChange?.();
    } catch (err) {
      logger.error('Failed to reset the channel group order:', err);
      const message = err instanceof Error ? err.message : String(err);
      notifications.error(message, 'Group Order Not Reset');
    }
  };

  // Stream group drop state (for bulk channel creation)
  const [streamGroupDragOver, setStreamGroupDragOver] = useState(false);
  // Track which group drop zone is being hovered (for positional drops)
  const [streamGroupDropTarget, setStreamGroupDropTarget] = useState<{ afterGroupId: number | 'ungrouped' | null } | null>(null);

  // Create channel group modal state
  const createGroupModal = useModal();
  const [newGroupName, setNewGroupName] = useState('');
  const [creatingGroup, setCreatingGroup] = useState(false);
  const [createGroupShouldMoveChannels, setCreateGroupShouldMoveChannels] = useState(false);

  // Delete group state
  const deleteGroupConfirmModal = useModal();
  const [groupToDelete, setGroupToDelete] = useState<ChannelGroup | null>(null);
  const [deletingGroup, setDeletingGroup] = useState(false);
  const [deleteGroupChannels, setDeleteGroupChannels] = useState(false);
  // Where the confirm dialog can honestly say the channels will land.
  const ungroupedTargetGroup = useMemo(
    () => findUngroupedTargetGroup(channelGroups),
    [channelGroups],
  );

  // Rename group state
  const renameGroupModal = useModal();
  const [groupToRename, setGroupToRename] = useState<ChannelGroup | null>(null);
  const [renameGroupName, setRenameGroupName] = useState('');
  const [renamingGroup, setRenamingGroup] = useState(false);

  // Bulk delete channels state
  const bulkDeleteConfirmModal = useModal();
  const [bulkDeleting, setBulkDeleting] = useState(false);
  const [deleteEmptyGroups, setDeleteEmptyGroups] = useState(true); // Default to true since user is deleting all channels in group

  // Bulk EPG assignment modal state
  const bulkEPGModal = useModal();
  const [bulkEPGLoading, setBulkEPGLoading] = useState(false);

  // Bulk logo from M3U state
  const [bulkLogoLoading, setBulkLogoLoading] = useState(false);

  // Clear EPG loading spinner when modal opens
  useEffect(() => {
    if (bulkEPGModal.isOpen && bulkEPGLoading) {
      setBulkEPGLoading(false);
    }
  }, [bulkEPGModal.isOpen, bulkEPGLoading]);

  // Bulk LCN fetch modal state
  const bulkLCNModal = useModal();
  const [bulkLCNLoading, setBulkLCNLoading] = useState(false);

  // Clear LCN loading spinner when modal opens
  useEffect(() => {
    if (bulkLCNModal.isOpen && bulkLCNLoading) {
      setBulkLCNLoading(false);
    }
  }, [bulkLCNModal.isOpen, bulkLCNLoading]);

  // Gracenote conflict modal state
  const gracenoteConflictModal = useModal();
  const [gracenoteConflicts, setGracenoteConflicts] = useState<GracenoteConflict[]>([]);
  const [pendingLCNAssignments, setPendingLCNAssignments] = useState<LCNAssignment[]>([]);

  // Normalize names modal state
  const normalizeModal = useModal();
  // bead r8wd3: groups the "channels without streams" warning skips.
  const streamWarningExcludedGroups = useStreamWarningExclusions();
  const streamWarningExcludedIds = useMemo(
    () => new Set(streamWarningExcludedGroups.map(group => group.id)),
    [streamWarningExcludedGroups],
  );
  const findDuplicatesModal = useModal();

  // bd-eio04.13 — per-row would-normalize indicator deep-link target.
  // When set, the NormalizeNamesModal opens filtered to this single
  // channel instead of the current selection. Cleared when the modal
  // closes.
  const [normalizePreviewChannelId, setNormalizePreviewChannelId] = useState<number | null>(null);

  // CSV import modal state
  const csvImportModal = useModal();

  // Merge channels modal state
  const mergeModal = useModal();
  const [mergeChannelIds, setMergeChannelIds] = useState<number[]>([]);

  // Cross-group move modal state
  const crossGroupMoveModal = useModal();
  const [crossGroupMoveData, setCrossGroupMoveData] = useState<{
    channels: Channel[];  // Changed from single channel to array
    targetGroupId: number | null;
    targetGroupName: string;
    sourceGroupId: number | null;  // Added to track source group for renumbering
    sourceGroupName: string;
    isTargetAutoSync: boolean;
    suggestedChannelNumber: number | null;
    minChannelInGroup: number | null;
    maxChannelInGroup: number | null;
    insertAtPosition: boolean;  // true if dropped on a specific channel (not group header)
    sourceGroupHasGaps: boolean;  // true if removing channels would create gaps
    sourceGroupMinChannel: number | null;  // Min channel in source group (for renumber preview)
  } | null>(null);
  const [customStartingNumber, setCustomStartingNumber] = useState<string>('');
  const [renumberSourceGroup, setRenumberSourceGroup] = useState<boolean>(false);
  // Selected numbering option: 'keep' | 'suggested' | 'custom'
  const [selectedNumberingOption, setSelectedNumberingOption] =
    useState<NumberingOption>(DEFAULT_NUMBERING_OPTION);

  // Sort and Renumber modal state
  const sortRenumberModal = useModal();
  const [sortRenumberData, setSortRenumberData] = useState<{
    groupId: number | 'ungrouped';
    groupName: string;
    channels: Channel[];
    currentMinNumber: number | null;
  } | null>(null);
  const [sortRenumberStartingNumber, setSortRenumberStartingNumber] = useState<string>('');
  const [sortStripNumbers, setSortStripNumbers] = useState<boolean>(true);
  const [sortIgnoreCountry, setSortIgnoreCountry] = useState<boolean>(false);
  // enhancedchannelmanager-hf8t9: asc/desc order toggle. Semantics shared
  // with the sort_group pipeline action (backend/channel_pipeline_sort.py)
  // via frontend/src/utils/channelSort.ts.
  const [sortRenumberOrder, setSortRenumberOrder] = useState<ChannelSortOrder>('asc');
  const [sortRenumberUpdateNames, setSortRenumberUpdateNames] = useState<boolean>(true);

  // Mass Renumber modal state
  const massRenumberModal = useModal();
  const [massRenumberStartingNumber, setMassRenumberStartingNumber] = useState<string>('');
  const [massRenumberChannels, setMassRenumberChannels] = useState<Channel[]>([]);
  const [massRenumberUpdateNames, setMassRenumberUpdateNames] = useState<boolean>(true);

  // Renumber All Groups modal state
  const renumberAllGroupsModal = useModal();
  const [renumberAllStartingNumber, setRenumberAllStartingNumber] = useState<string>('1');
  const [renumberAllUpdateNames, setRenumberAllUpdateNames] = useState<boolean>(true);
  const [renumberAllGroupOverrides, setRenumberAllGroupOverrides] = useState<Record<string, string>>({});

  // Hidden groups state. As above: the server's list, minus the restores this
  // session has staged, so Discard and Undo put a row back.
  const hiddenGroupsModal = useModal();
  const [serverHiddenGroups, setHiddenGroups] = useState<{ id: number; name: string; hidden_at: string }[]>([]);
  const hiddenGroups = useMemo(
    () => serverHiddenGroups.filter((g) => !stagedSideEffects.restoredGroupIds.has(g.id)),
    [serverHiddenGroups, stagedSideEffects.restoredGroupIds],
  );

  // Group reorder modal state
  const groupReorderModal = useModal();
  const [groupReorderData, setGroupReorderData] = useState<{
    groupId: number;
    groupName: string;
    channels: Channel[];
    newPosition: number;  // Index in the group order
    suggestedStartingNumber: number | null;
    precedingGroupName: string | null;
    precedingGroupMaxChannel: number | null;
    /** The move was saved to Dispatcharr on drop (bead cajrr). */
    orderSaved: boolean;
  } | null>(null);
  const [groupReorderNumberingOption, setGroupReorderNumberingOption] = useState<'keep' | 'suggested' | 'custom'>('suggested');
  const [groupReorderCustomNumber, setGroupReorderCustomNumber] = useState<string>('');

  // Drag overlay state
  const [activeDragId, setActiveDragId] = useState<number | null>(null);
  // Drop indicator state - tracks where to show the drop indicator line
  const [dropIndicator, setDropIndicator] = useState<{
    channelId: number;
    position: 'before' | 'after';
    groupId: number | 'ungrouped';
    atGroupEnd?: boolean;  // When true, indicates dropping at end of group
  } | null>(null);

  // Stream insert indicator - tracks where a stream is being dragged to create a new channel
  const [streamInsertIndicator, setStreamInsertIndicator] = useState<{
    channelId: number;  // The channel before/after which to insert
    position: 'before' | 'after';
    groupId: number | 'ungrouped';
    channelNumber: number;  // The channel number to insert at
  } | null>(null);

  // Stream reorder sensors (separate from channel reorder)
  const streamSensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates })
  );


  // Sync local channels with props
  // In edit mode, we sync when:
  // 1. Entering edit mode (to pick up latest channels)
  // 2. When channels prop changes AND we're not actively dragging (for undo/redo)
  // We DON'T sync during drag operations to preserve local reordering state
  useEffect(() => {
    if (!isEditMode) {
      // Not in edit mode - always sync with props
      setLocalChannels(channels);
    } else if (activeDragId === null) {
      // In edit mode and not dragging - sync for undo/redo
      setLocalChannels(channels);
    }
    // When actively dragging, don't sync to preserve drag state
  }, [channels, isEditMode, activeDragId]);

  // Clear group filter search when dropdown closes
  useEffect(() => {
    if (!groupDropdownOpen) {
      setGroupFilterSearch('');
    }
  }, [groupDropdownOpen]);

  // Create a Map for O(1) logo lookups instead of O(n) array.find()
  const logoMap = useMemo(() => {
    const map = new Map<number, Logo>();
    for (const logo of logos) {
      map.set(logo.id, logo);
    }
    return map;
  }, [logos]);

  const epgDataById = useMemo(
    () => new Map((epgData || []).map((e) => [e.id, e])),
    [epgData]
  );

  const epgSourceById = useMemo(
    () => new Map((epgSources || []).map((s) => [s.id, s])),
    [epgSources]
  );

  // Load streams when a channel is selected
  // In edit mode, staged streams may not exist in the API yet, so we need to
  // look them up from allStreams prop as well as fetching from API
  useEffect(() => {
    const loadStreams = async () => {
      if (!selectedChannelId) {
        setChannelStreams([]);
        return;
      }

      const selectedChannel = channels.find((c) => c.id === selectedChannelId);
      if (!selectedChannel || selectedChannel.streams.length === 0) {
        setChannelStreams([]);
        return;
      }

      // Build a map of locally available streams (for edit mode staged streams).
      // Seed with streams previously seen in any search so staged streams whose
      // objects only appeared in a prior search term still resolve correctly.
      const localStreamMap = new Map<number, Stream>(
        seenStreamsMap ? Array.from(seenStreamsMap) : []
      );
      for (const s of allStreams) {
        localStreamMap.set(s.id, s);
      }

      // For new channels (negative IDs), never call API - only use local streams
      // The channel doesn't exist on the server yet
      if (selectedChannelId < 0) {
        const orderedStreams = selectedChannel.streams
          .map((id) => localStreamMap.get(id))
          .filter((s): s is Stream => s !== undefined);
        setChannelStreams(orderedStreams);
        return;
      }

      // Check if all needed streams are available locally
      const missingFromLocal = selectedChannel.streams.filter(id => !localStreamMap.has(id));

      // If all streams are available locally, use them without API call
      if (missingFromLocal.length === 0) {
        const orderedStreams = selectedChannel.streams
          .map((id) => localStreamMap.get(id))
          .filter((s): s is Stream => s !== undefined);
        setChannelStreams(orderedStreams);
        return;
      }

      // Fetch from API for streams not available locally
      setStreamsLoading(true);
      try {
        const streamDetails = await api.getChannelStreams(selectedChannelId);
        // Combine API results with local streams (local takes precedence for staged changes)
        const combinedMap = new Map<number, Stream>([
          ...(seenStreamsMap ? Array.from(seenStreamsMap) : []),
          ...streamDetails.map((s: Stream) => [s.id, s] as [number, Stream]),
          ...allStreams.map((s) => [s.id, s] as [number, Stream]),
        ]);
        // Sort streams to match the order in channel.streams
        const orderedStreams = selectedChannel.streams
          .map((id) => combinedMap.get(id))
          .filter((s): s is Stream => s !== undefined);
        setChannelStreams(orderedStreams);
      } catch (err) {
        logger.error('Failed to load streams:', err);
      } finally {
        setStreamsLoading(false);
      }
    };
    loadStreams();
  }, [selectedChannelId, channels, allStreams, seenStreamsMap]);

  // Fetch stream stats when channelStreams changes
  useEffect(() => {
    const fetchStreamStats = async () => {
      if (channelStreams.length === 0) return;

      const streamIds = channelStreams.map((s) => s.id);
      try {
        const stats = await api.getStreamStatsByIds(streamIds);
        setStreamStatsMap((prev) => {
          const next = new Map(prev);
          for (const [idStr, stat] of Object.entries(stats)) {
            next.set(parseInt(idStr, 10), stat);
          }
          return next;
        });
      } catch (err) {
        // Stats not available is OK - they may not have been probed yet
        logger.debug('Failed to fetch stream stats:', err);
      }
    };
    fetchStreamStats();
  }, [channelStreams]);

  // Pre-load stream stats for all streams assigned to channels (for failed streams indicators)
  useEffect(() => {
    const preloadAllStreamStats = async () => {
      // Collect all unique stream IDs from all channels
      const allStreamIds = new Set<number>();
      for (const channel of channels) {
        for (const streamId of channel.streams) {
          allStreamIds.add(streamId);
        }
      }

      if (allStreamIds.size === 0) return;

      try {
        const stats = await api.getStreamStatsByIds(Array.from(allStreamIds));
        setStreamStatsMap((prev) => {
          const next = new Map(prev);
          for (const [idStr, stat] of Object.entries(stats)) {
            next.set(parseInt(idStr, 10), stat);
          }
          return next;
        });
      } catch (err) {
        // Stats not available is OK - they may not have been probed yet
        logger.debug('Failed to pre-load stream stats:', err);
      }
    };
    preloadAllStreamStats();
  }, [channels]);

  // Fetch Dispatcharr-stale stream ids once on mount (bead
  // enhancedchannelmanager-po78p / GH #696). Best-effort decoration — a
  // failure here just means stale streams render undecorated, same posture
  // as the stream-stats preload above.
  // A cold-cache 503 is retried inside getStaleStreamIds (bead 3s8xh.2), so
  // the badges appear once the server's first scan finishes; aborted on
  // unmount so no retry or state update outlives the pane.
  useEffect(() => {
    const controller = new AbortController();
    const loadStaleStreamIds = async () => {
      try {
        const response = await api.getStaleStreamIds(false, controller.signal);
        if (controller.signal.aborted) return;
        setStaleStreamIds(new Set(response.stale_stream_ids));
      } catch (err) {
        if (controller.signal.aborted) return;
        logger.debug('Failed to load stale stream ids:', err);
      }
    };
    loadStaleStreamIds();
    return () => controller.abort();
  }, []);

  // Handle probe channel request - probes all streams in a channel
  const handleProbeChannel = useCallback(async (channel: Channel) => {
    if (!isAdmin) return;
    // channel.streams is an array of stream IDs (numbers)
    const streamIds = channel.streams;
    logger.debug(`[ChannelsPane] handleProbeChannel called for channel ${channel.id} (${channel.name}) with ${streamIds.length} streams`);

    if (streamIds.length === 0) {
      logger.debug(`[ChannelsPane] No streams to probe for channel ${channel.id}`);
      return;
    }

    setProbingChannels((prev) => new Set(prev).add(channel.id));
    try {
      logger.debug(`[ChannelsPane] Calling probeBulkStreams for channel ${channel.id}`);
      const result = await api.probeBulkStreams(streamIds);
      logger.debug(`[ChannelsPane] probeBulkStreams succeeded for channel ${channel.id}, probed ${result.probed} streams`);

      // Update stats map with results
      if (result.results) {
        setStreamStatsMap((prev) => {
          const next = new Map(prev);
          for (const stats of result.results) {
            next.set(stats.stream_id, stats);
          }
          return next;
        });
      }
    } catch (err) {
      logger.error(`[ChannelsPane] Failed to probe channel ${channel.id} streams:`, err);
    } finally {
      setProbingChannels((prev) => {
        const next = new Set(prev);
        next.delete(channel.id);
        return next;
      });
    }
  }, [isAdmin]);

  // Handle bulk probe - probes all streams for all selected channels
  const handleBulkProbe = useCallback(async () => {
    if (!isAdmin) return;
    const streamIds: number[] = [];
    for (const channelId of selectedChannelIds) {
      const channel = channels.find(c => c.id === channelId);
      if (channel) {
        streamIds.push(...channel.streams);
      }
    }
    if (streamIds.length === 0) return;

    const channelCount = selectedChannelIds.size;
    notifications.info(`Probing ${streamIds.length} stream${streamIds.length !== 1 ? 's' : ''} across ${channelCount} channel${channelCount !== 1 ? 's' : ''}...`, 'Probe Started');

    setProbingChannels(prev => {
      const next = new Set(prev);
      selectedChannelIds.forEach(id => next.add(id));
      return next;
    });

    try {
      const result = await api.probeBulkStreams(streamIds);
      if (result.results) {
        setStreamStatsMap(prev => {
          const next = new Map(prev);
          for (const stats of result.results) {
            next.set(stats.stream_id, stats);
          }
          return next;
        });
        const successCount = result.results.filter((s: StreamStats) => s.probe_status === 'success').length;
        notifications.success(`Probed ${result.results.length} stream${result.results.length !== 1 ? 's' : ''}: ${successCount} succeeded`, 'Probe Complete');
      }
    } catch (err) {
      logger.error('[ChannelsPane] Bulk probe failed:', err);
      notifications.error('Failed to probe streams', 'Probe Error');
    } finally {
      setProbingChannels(prev => {
        const next = new Set(prev);
        selectedChannelIds.forEach(id => next.delete(id));
        return next;
      });
    }
  }, [isAdmin, selectedChannelIds, channels, notifications]);

  /**
   * Assign a logo to a channel, staging the assignment in Edit Mode.
   *
   * Bead enhancedchannelmanager-kz089 / enhancedchannelmanager-i4yk1: "Set Logo
   * from M3U" and "Set Logo from EPG" sit in the Edit Mode selection toolbar
   * beside Move to group, Normalize Names and Sort Streams, all of which stage
   * — and they PATCHed every selected channel immediately. Applied across a
   * large selection that was not recoverable through the UI.
   *
   * The `logo_id` assignment is what the operator is deciding, and it stages as
   * an ordinary `updateChannel`. Resolving the URL to a Logo record still
   * happens now, because the picker and the row preview need a real id: that
   * call is additive to the shared logo catalog, changes no channel, and is
   * exactly what the Edit Channel modal's own "add logo by URL" already does
   * while staging its assignment.
   */
  const assignLogoToChannel = useCallback(async (
    channel: Channel,
    logoUrl: string,
    logoCache: Map<string, import('../types').Logo>,
  ) => {
    const logo = await api.getOrCreateLogo(channel.name, logoUrl, logoCache);
    if (isEditMode && onStageUpdateChannel) {
      onStageUpdateChannel(
        channel.id,
        { logo_id: logo.id },
        `Set logo for "${channel.name}"`,
      );
      return;
    }
    await api.updateChannel(channel.id, { logo_id: logo.id });
  }, [isEditMode, onStageUpdateChannel]);

  // Handle bulk set logo from M3U streams
  const handleBulkSetLogoFromM3U = useCallback(async () => {
    setBulkLogoLoading(true);
    const logoCache = new Map<string, import('../types').Logo>();
    let assigned = 0, skipped = 0;

    logger.info(`[BulkLogoM3U] Starting bulk logo assignment for ${selectedChannelIds.size} channels`);
    const staging = isEditMode && !!onStageUpdateChannel;
    if (staging) onStartBatch?.(`Set logos from M3U for ${selectedChannelIds.size} channels`);

    try {
      for (const channelId of selectedChannelIds) {
        const channel = channels.find(c => c.id === channelId);
        if (!channel) continue;

        try {
          const streams = await api.getChannelStreams(channelId);
          const logoUrl = streams.find(s => s.logo_url)?.logo_url;

          if (!logoUrl) {
            logger.debug(`[BulkLogoM3U] No logo_url found in streams for channel ${channel.name} (${channelId})`);
            skipped++;
            continue;
          }

          logger.debug(`[BulkLogoM3U] Assigning logo to channel ${channel.name} (${channelId}) from ${logoUrl}`);
          await assignLogoToChannel(channel, logoUrl, logoCache);
          assigned++;
        } catch (err) {
          logger.warn(`[BulkLogoM3U] Failed to assign logo for channel ${channelId}:`, err);
          skipped++;
        }
      }

      logger.info(`[BulkLogoM3U] Complete: ${assigned} assigned, ${skipped} skipped`);
      notifications.success(
        staging
          ? `Staged logos: ${assigned} to assign, ${skipped} skipped (no M3U logo)`
          : `Set logos: ${assigned} assigned, ${skipped} skipped (no M3U logo)`
      );
      if (!staging) onChannelsChange?.();
      onLogosChange?.();
    } catch (err) {
      logger.error('[BulkLogoM3U] Bulk set logo from M3U failed:', err);
      notifications.error('Failed to set logos from M3U');
    } finally {
      if (staging) onEndBatch?.();
      setBulkLogoLoading(false);
    }
  }, [selectedChannelIds, channels, notifications, onChannelsChange, onLogosChange, assignLogoToChannel, isEditMode, onStageUpdateChannel, onStartBatch, onEndBatch]);

  // Handle bulk set logo from linked EPG entry's icon_url
  const handleBulkSetLogoFromEPG = useCallback(async () => {
    setBulkLogoLoading(true);
    const logoCache = new Map<string, import('../types').Logo>();
    const epgById = new Map((epgData || []).map((e) => [e.id, e]));
    let assigned = 0, skipped = 0;

    logger.info(`[BulkLogoEPG] Starting bulk EPG-logo assignment for ${selectedChannelIds.size} channels`);
    const staging = isEditMode && !!onStageUpdateChannel;
    if (staging) onStartBatch?.(`Set logos from EPG for ${selectedChannelIds.size} channels`);

    try {
      for (const channelId of selectedChannelIds) {
        const channel = channels.find(c => c.id === channelId);
        if (!channel) continue;

        try {
          if (channel.epg_data_id == null) {
            logger.debug(`[BulkLogoEPG] Channel ${channel.name} (${channelId}) has no epg_data_id`);
            skipped++;
            continue;
          }

          const epgEntry = epgById.get(channel.epg_data_id);
          const logoUrl = epgEntry?.icon_url || null;

          if (!logoUrl) {
            logger.debug(`[BulkLogoEPG] No icon_url on EPG entry ${channel.epg_data_id} for channel ${channel.name} (${channelId})`);
            skipped++;
            continue;
          }

          logger.debug(`[BulkLogoEPG] Assigning EPG logo to channel ${channel.name} (${channelId}) from ${logoUrl}`);
          await assignLogoToChannel(channel, logoUrl, logoCache);
          assigned++;
        } catch (err) {
          logger.warn(`[BulkLogoEPG] Failed to assign EPG logo for channel ${channelId}:`, err);
          skipped++;
        }
      }

      logger.info(`[BulkLogoEPG] Complete: ${assigned} assigned, ${skipped} skipped`);
      notifications.success(
        staging
          ? `Staged logos: ${assigned} to assign, ${skipped} skipped (no EPG logo)`
          : `Set logos: ${assigned} assigned, ${skipped} skipped (no EPG logo)`
      );
      if (!staging) onChannelsChange?.();
      onLogosChange?.();
    } catch (err) {
      logger.error('[BulkLogoEPG] Bulk set logo from EPG failed:', err);
      notifications.error('Failed to set logos from EPG');
    } finally {
      if (staging) onEndBatch?.();
      setBulkLogoLoading(false);
    }
  }, [selectedChannelIds, channels, epgData, notifications, onChannelsChange, onLogosChange, assignLogoToChannel, isEditMode, onStageUpdateChannel, onStartBatch, onEndBatch]);

  // Handle probe group request - probes all streams in all channels of a group
  // Uses the same backend probe logic as "Probe All Streams Now" but filtered to a single group
  const handleProbeGroup = useCallback(async (groupId: number | 'ungrouped', groupName: string) => {
    if (!isAdmin) return;
    logger.debug(`[ChannelsPane] handleProbeGroup called for group ${groupId} (${groupName})`);

    if (groupId === 'ungrouped') {
      logger.debug(`[ChannelsPane] Cannot probe ungrouped channels via group probe`);
      return;
    }

    setProbingGroups((prev) => new Set(prev).add(groupId));
    try {
      // Use the same backend probe logic as Settings -> Probe All Streams Now
      // This ensures consistent filtering, logging, and channel discovery
      // Pass skipM3uRefresh=true since this is an on-demand probe from UI
      logger.debug(`[ChannelsPane] Calling probeAllStreams for group '${groupName}' (skipping M3U refresh)`);
      const result = await api.probeAllStreams([groupName], true);
      if (result.status !== 'started') {
        notifications.warning(result.message || 'The probe could not be started; try again.', result.status === 'already_running' ? 'Probe In Progress' : 'Probe Not Started');
        setProbingGroups((prev) => {
          const next = new Set(prev);
          next.delete(groupId);
          return next;
        });
        return;
      }
      logger.debug(`[ChannelsPane] probeAllStreams started for group '${groupName}':`, result);

      // Poll for probe completion to keep the spinner active
      const pollInterval = setInterval(async () => {
        try {
          const progress = await api.getProbeProgress();
          logger.debug(`[ChannelsPane] Probe progress for '${groupName}':`, progress);

          if (!progress.in_progress) {
            // Terminal includes deferred runs that deliberately started no media.
            clearInterval(pollInterval);
            setProbingGroups((prev) => {
              const next = new Set(prev);
              next.delete(groupId);
              return next;
            });
            if (progress.status === 'deferred') {
              notifications.warning(progress.deferred_reason || 'Probe deferred: provider capacity was unavailable or could not be verified; see skipped stream reasons', 'Stream Probe Deferred');
            }
            logger.info(`[ChannelsPane] Probe stopped for group '${groupName}': ${progress.status}`);
          }
        } catch (err) {
          // If we can't get progress, stop polling and clear spinner
          logger.error(`[ChannelsPane] Failed to get probe progress:`, err);
          clearInterval(pollInterval);
          setProbingGroups((prev) => {
            const next = new Set(prev);
            next.delete(groupId);
            return next;
          });
        }
      }, 2000); // Poll every 2 seconds

    } catch (err) {
      logger.error(`[ChannelsPane] Failed to start probe for group '${groupName}':`, err);
      // Clear spinner on error
      setProbingGroups((prev) => {
        const next = new Set(prev);
        next.delete(groupId);
        return next;
      });
    }
  }, [isAdmin, notifications]);

  // Handle channel row click - in edit mode handles multi-select, outside edit mode expands
  const handleChannelClick = (channel: Channel, e: React.MouseEvent, groupChannelIds: number[]) => {
    // In edit mode, clicking the row handles selection (Ctrl/Shift modifiers)
    if (isEditMode) {
      const isCtrlOrCmd = e.ctrlKey || e.metaKey;
      const isShift = e.shiftKey;

      if (isShift && lastSelectedChannelId !== null && onSelectChannelRange) {
        // Shift+click: select range from last selected to current
        onSelectChannelRange(lastSelectedChannelId, channel.id, groupChannelIds);
        return;
      }

      if (isCtrlOrCmd && onToggleChannelSelection) {
        // Ctrl/Cmd+click: toggle selection
        onToggleChannelSelection(channel.id, true);
        return;
      }

      // Regular click in edit mode: just select this one channel (clear others)
      if (onToggleChannelSelection) {
        onToggleChannelSelection(channel.id, false);
      }
      return;
    }

    // Outside edit mode: toggle expand/collapse
    if (selectedChannelId === channel.id) {
      onChannelSelect(null); // Collapse if already selected
    } else {
      onChannelSelect(channel);
    }
  };

  // Handle expand icon click - toggle expand/collapse
  const handleToggleExpand = (channel: Channel) => {
    if (selectedChannelId === channel.id) {
      onChannelSelect(null); // Collapse
    } else {
      onChannelSelect(channel); // Expand
    }
  };

  // Handle checkbox click - toggle selection
  const handleToggleSelect = (channel: Channel, e: React.MouseEvent, groupChannelIds: number[]) => {
    e.stopPropagation();

    const isCtrlOrCmd = e.ctrlKey || e.metaKey;
    const isShift = e.shiftKey;

    if (isShift && lastSelectedChannelId !== null && onSelectChannelRange) {
      // Shift+click: select range
      onSelectChannelRange(lastSelectedChannelId, channel.id, groupChannelIds);
      return;
    }

    if (onToggleChannelSelection) {
      // Toggle this channel's selection (add to existing if Ctrl held, otherwise just this one)
      onToggleChannelSelection(channel.id, isCtrlOrCmd || selectedChannelIds.size > 0);
    }
  };

  // Move the current selection to a group (invoked from the selection action
  // bar's "Move to group" submenu — was previously the right-click menu).
  const handleMoveToGroup = (targetGroupId: number | null) => {
    const channelsToMove = localChannels
      .filter(ch => selectedChannelIds.has(ch.id))
      .sort((a, b) => naturalCompare(a.name, b.name));
    if (channelsToMove.length === 0) return;

    const targetGroupName = targetGroupId === null
      ? 'Uncategorized'
      : channelGroups.find((g) => g.id === targetGroupId)?.name ?? 'Unknown Group';

    const sourceGroupId = channelsToMove[0].channel_group_id;
    const sourceGroupName = sourceGroupId === null
      ? 'Uncategorized'
      : channelGroups.find((g) => g.id === sourceGroupId)?.name ?? 'Unknown Group';

    // Check if target group is an auto-sync group
    const isTargetAutoSync = targetGroupId !== null && autoSyncRelatedGroups.has(targetGroupId);

    // Calculate channel number range in target group
    const targetGroupChannels = targetGroupId === null
      ? channelsByGroup.ungrouped || []
      : channelsByGroup[targetGroupId] || [];

    let minChannelInGroup: number | null = null;
    let maxChannelInGroup: number | null = null;
    let suggestedChannelNumber: number | null = null;

    if (targetGroupChannels.length > 0) {
      const channelNumbers = targetGroupChannels
        .map(ch => ch.channel_number)
        .filter((n): n is number => n !== null)
        .sort((a, b) => a - b);

      if (channelNumbers.length > 0) {
        minChannelInGroup = channelNumbers[0];
        maxChannelInGroup = channelNumbers[channelNumbers.length - 1];
        suggestedChannelNumber = maxChannelInGroup + 1;
      }
    }

    // Calculate source group info for renumbering option
    const sourceGroupChannels = sourceGroupId === null
      ? channelsByGroup.ungrouped || []
      : channelsByGroup[sourceGroupId] || [];

    const movedChannelIds = new Set(channelsToMove.map(ch => ch.id));
    const remainingSourceChannelNumbers = sourceGroupChannels
      .filter(ch => !movedChannelIds.has(ch.id))
      .map(ch => ch.channel_number)
      .filter((n): n is number => n !== null)
      .sort((a, b) => a - b);

    let sourceGroupHasGaps = false;
    let sourceGroupMinChannel: number | null = null;
    if (remainingSourceChannelNumbers.length > 1) {
      sourceGroupMinChannel = remainingSourceChannelNumbers[0];
      for (let i = 1; i < remainingSourceChannelNumbers.length; i++) {
        if (remainingSourceChannelNumbers[i] - remainingSourceChannelNumbers[i - 1] > 1) {
          sourceGroupHasGaps = true;
          break;
        }
      }
    }

    setCrossGroupMoveData({
      channels: channelsToMove,
      targetGroupId,
      targetGroupName,
      sourceGroupId,
      sourceGroupName,
      isTargetAutoSync,
      suggestedChannelNumber,
      minChannelInGroup,
      maxChannelInGroup,
      insertAtPosition: false,
      sourceGroupHasGaps,
      sourceGroupMinChannel,
    });
    crossGroupMoveModal.open();
  };

  const handleCreateGroupAndMove = () => {
    setCreateGroupShouldMoveChannels(true);  // Flag to move channels after creating group
    createGroupModal.open();
    setNewGroupName('');
  };

  // Move-to-group targets for the selection action bar, sorted by name.
  // Lists every group (the old right-click menu only listed groups in the
  // active group filter, which showed nothing with the default empty filter).
  const sortedMoveTargetGroups = useMemo(
    () => [...channelGroups]
      .sort((a, b) => naturalCompare(a.name, b.name))
      .map((g) => ({ id: g.id, name: g.name })),
    [channelGroups],
  );

  const handleBulkAssignProfile = useCallback(async (
    profileId: number,
    channelIds: number[],
    enable: boolean,
  ) => {
    const profile = channelProfiles.find(p => p.id === profileId);
    if (!profile || channelIds.length === 0) return;

    // In Edit Mode this stages like every other selection action (bead
    // enhancedchannelmanager-kz089). It used to PATCH each membership straight
    // through the staging area: the change was not counted, Discard did not
    // touch it, and Undo could not reach it, in a mode whose whole promise is
    // that nothing is real until Apply All.
    if (isEditMode && onStageSetProfileMembership) {
      const description =
        `${enable ? 'Enable' : 'Disable'} ${channelIds.length} channel` +
        `${channelIds.length !== 1 ? 's' : ''} in profile "${profile.name}"`;
      onStartBatch?.(description);
      onStageSetProfileMembership(profileId, channelIds, enable, description);
      onEndBatch?.();
      return;
    }

    const verb = enable ? 'Enabling' : 'Disabling';
    notifications.info(
      `${verb} ${channelIds.length} channel${channelIds.length !== 1 ? 's' : ''} in profile "${profile.name}"...`,
      'Channel Profile',
    );

    const BATCH_SIZE = 10;
    let succeeded = 0;
    let failed = 0;
    for (let i = 0; i < channelIds.length; i += BATCH_SIZE) {
      const batch = channelIds.slice(i, i + BATCH_SIZE);
      const results = await Promise.allSettled(
        batch.map(chId => api.updateProfileChannel(profileId, chId, { enabled: enable })),
      );
      for (const r of results) {
        if (r.status === 'fulfilled') succeeded++;
        else failed++;
      }
    }

    if (failed === 0) {
      notifications.success(
        `${enable ? 'Enabled' : 'Disabled'} ${succeeded} channel${succeeded !== 1 ? 's' : ''} in profile "${profile.name}"`,
        'Channel Profile',
      );
    } else {
      notifications.error(
        `${enable ? 'Enabled' : 'Disabled'} ${succeeded}, ${failed} failed in profile "${profile.name}"`,
        'Channel Profile',
      );
    }

    if (onChannelProfilesChange) {
      await onChannelProfilesChange();
    }
  }, [channelProfiles, notifications, onChannelProfilesChange, isEditMode, onStageSetProfileMembership, onStartBatch, onEndBatch]);

  // Handle copying channel URL to clipboard
  const handleCopyChannelUrl = async (url: string, channelName: string) => {
    await handleCopy(url, `channel URL for "${channelName}"`);
  };

  // Handle copying stream URL to clipboard
  const handleCopyStreamUrl = async (url: string, streamName: string) => {
    await handleCopy(url, `stream URL for "${streamName}"`);
  };

  // Handle opening stream preview modal
  const handlePreviewStream = useCallback((stream: Stream, channelName?: string) => {
    setPreviewStream(stream);
    setPreviewChannel(null);
    setPreviewChannelName(channelName);
  }, []);

  // Handle opening channel preview modal
  const handlePreviewChannel = useCallback((channel: Channel) => {
    setPreviewChannel(channel);
    setPreviewStream(null);
    setPreviewChannelName(undefined);
  }, []);

  // Handle closing preview modal
  const handleClosePreview = useCallback(() => {
    setPreviewStream(null);
    setPreviewChannel(null);
    setPreviewChannelName(undefined);
  }, []);

  // Handle removing a stream from the selected channel
  const handleRemoveStream = async (streamId: number) => {
    if (!selectedChannelId) return;
    // Require edit mode for stream removal
    if (!isEditMode || !onStageRemoveStream) return;

    const channel = channels.find((c) => c.id === selectedChannelId);
    const stream = channelStreams.find((s) => s.id === streamId);
    const description = `Removed "${stream?.name || 'stream'}" from "${channel?.name || 'channel'}"`;

    // Stage the operation locally
    onStageRemoveStream(selectedChannelId, streamId, description);
    setChannelStreams((prev) => prev.filter((s) => s.id !== streamId));
  };

  // Handle clearing probe stats for a stream
  const handleClearStreamStats = async (streamId: number) => {
    if (!isAdmin) return;
    logger.debug('handleClearStreamStats called with streamId:', streamId);
    // Stage in Edit Mode (bead enhancedchannelmanager-kz089). Clearing probe
    // stats destroys probe history that only a re-probe can rebuild, and it
    // used to happen the instant the operator clicked, inside a mode that says
    // it is staging. The row reads the same as it will after Apply All either
    // way — in Edit Mode because `streamStatsMap` subtracts the staged clears.
    if (isEditMode && onStageClearStreamStats) {
      const stream = channelStreams.find((s) => s.id === streamId);
      onStageClearStreamStats(
        [streamId],
        `Clear probe stats for "${stream?.name || 'a stream whose name ECM could not read'}"`,
      );
      // Nothing local to update: `streamStatsMap` already subtracts the staged
      // clears, so the row reads as cleared now AND comes back on Discard or
      // Undo. Deleting from the state map here is what made Discard leave the
      // stats gone (bead …-kz089, fix round 2).
      return;
    }
    try {
      const result = await api.clearStreamStats([streamId]);
      logger.debug('clearStreamStats result:', result);
      // Remove from local stats map so UI updates immediately
      setStreamStatsMap((prev) => {
        const next = new Map(prev);
        next.delete(streamId);
        logger.debug('Removed streamId from stats map:', streamId);
        return next;
      });
    } catch (err) {
      logger.error('Failed to clear stream stats:', err);
    }
  };

  // Bead svpj0: mark a custom stream as radio, or not. Saved at once (a
  // stream is not part of Edit Mode's staged channel edits), so the button is
  // disabled in Edit Mode; ECM refuses provider streams with the reason.
  const handleToggleStreamRadio = async (stream: Stream) => {
    const next = stream.is_radio !== true;
    try {
      const updated = await api.setStreamRadio(stream.id, next);
      const value = typeof updated?.is_radio === 'boolean' ? updated.is_radio : next;
      setChannelStreams((prev) => prev.map((s) => (s.id === stream.id ? { ...s, is_radio: value } : s)));
      notifications.success(
        `"${stream.name}" is ${value ? 'now marked as radio' : 'no longer marked as radio'}.`,
        'Radio flag',
      );
    } catch (err) {
      logger.error('Failed to set the stream radio flag:', err);
      notifications.error(
        err instanceof Error ? err.message : 'ECM could not change the radio flag.',
        'Radio flag not changed',
      );
    }
  };

  // Handle initiating channel deletion
  const handleDeleteChannelClick = (channel: Channel) => {
    setChannelToDelete(channel);

    // Find subsequent contiguous channels in the same group
    const groupId = channel.channel_group_id ?? 'ungrouped';
    const groupChannels = channelsByGroup[groupId] || [];
    const channelNumber = channel.channel_number;

    if (channelNumber !== null) {
      // Find channels that come after the deleted one and are contiguous
      const subsequent: Channel[] = [];
      let expectedNumber = channelNumber + 1;

      // Sort channels by number to ensure we check in order
      const sortedGroupChannels = [...groupChannels].sort(
        (a, b) => (a.channel_number ?? 9999) - (b.channel_number ?? 9999)
      );

      // Find the index of the channel being deleted
      const deleteIndex = sortedGroupChannels.findIndex((ch) => ch.id === channel.id);

      // Check channels after the deleted one for contiguity
      for (let i = deleteIndex + 1; i < sortedGroupChannels.length; i++) {
        const ch = sortedGroupChannels[i];
        if (ch.channel_number === expectedNumber) {
          subsequent.push(ch);
          expectedNumber++;
        } else {
          // Gap found, stop checking
          break;
        }
      }

      setSubsequentChannels(subsequent);
      setRenumberAfterDelete(subsequent.length > 0); // Default to renumber if there are subsequent channels
    } else {
      setSubsequentChannels([]);
      setRenumberAfterDelete(false);
    }

    deleteConfirmModal.open();
  };

  // Handle opening edit channel modal
  const handleEditChannel = (channel: Channel) => {
    setChannelToEdit(channel);
    editChannelModal.open();
  };

  // Helper to get logo URL for a channel - uses logoMap for O(1) lookup
  const getChannelLogoUrl = useCallback((channel: Channel): string | null => {
    return resolveChannelArtwork(channel, logoMap, isEditMode);
  }, [isEditMode, logoMap]);

  // Handle confirming channel deletion
  const handleConfirmDelete = async () => {
    if (!channelToDelete) return;

    setDeleting(true);
    try {
      // If renumbering is enabled and there are subsequent channels, renumber them first
      if (renumberAfterDelete && subsequentChannels.length > 0 && isEditMode && onStageUpdateChannel) {
        // Renumber each subsequent channel (move up by 1)
        for (const ch of subsequentChannels) {
          const newNumber = ch.channel_number! - 1;
          const newName = autoRenameChannelNumber ? computeAutoRename(ch.name, ch.channel_number, newNumber) : undefined;
          const description = newName
            ? `Changed "${ch.name}" to "${newName}"`
            : `Changed channel number from ${ch.channel_number} to ${newNumber}`;
          onStageUpdateChannel(ch.id, {
            channel_number: newNumber,
            ...(newName ? { name: newName } : {}),
          }, description);
        }

        // Update local state for the renumbered channels
        setLocalChannels((prev) =>
          prev.map((ch) => {
            const subsequent = subsequentChannels.find((s) => s.id === ch.id);
            if (subsequent) {
              const newNumber = ch.channel_number! - 1;
              const newName = autoRenameChannelNumber ? computeAutoRename(ch.name, ch.channel_number, newNumber) : undefined;
              return {
                ...ch,
                channel_number: newNumber,
                ...(newName ? { name: newName } : {}),
              };
            }
            return ch;
          })
        );
      }

      // In edit mode, stage the delete operation for undo support
      if (isEditMode && onStageDeleteChannel) {
        const description = `Delete channel "${channelToDelete.name}"`;
        onStageDeleteChannel(channelToDelete.id, description);
        // Local state is updated via displayChannels from working copy
      } else {
        // Not in edit mode, delete immediately via API
        await onDeleteChannel(channelToDelete.id);
        // Remove from local state
        setLocalChannels((prev) => prev.filter((ch) => ch.id !== channelToDelete.id));
      }

      // Clear selection if deleted channel was selected
      if (selectedChannelId === channelToDelete.id) {
        onChannelSelect(null);
      }
      deleteConfirmModal.close();
      setChannelToDelete(null);
      setSubsequentChannels([]);
    } catch (err) {
      logger.error('Failed to delete channel:', err);
    } finally {
      setDeleting(false);
    }
  };

  // Handle canceling channel deletion
  const handleCancelDelete = () => {
    deleteConfirmModal.close();
    setChannelToDelete(null);
    setSubsequentChannels([]);
    setRenumberAfterDelete(true);
  };

  // Handle initiating group deletion
  const handleDeleteGroupClick = (group: ChannelGroup) => {
    setGroupToDelete(group);
    deleteGroupConfirmModal.open();
  };

  // Handle confirming group deletion
  const handleConfirmDeleteGroup = async () => {
    if (!groupToDelete) return;

    setDeletingGroup(true);
    try {
      // "Also delete the N channels". Delete Group is offered only in Edit
      // Mode (the group menu is), so this only ever STAGES. It used to fall
      // back to deleting each channel immediately and then the group, an
      // unreachable branch with the ordering bead
      // enhancedchannelmanager-hjtln.11 removed from MCP: the channels went
      // even when the group was only hidden. It is gone (bead hjtln.14).
      if (deleteGroupChannels && groupToDelete.channel_count > 0) {
        if (!(isEditMode && onStageDeleteChannel && onStageDeleteChannelGroup && onStartBatch && onEndBatch)) {
          logger.error('Delete group with its channels is only available in Edit Mode');
          return;
        }
        const channelsInGroup = channels.filter((ch) => ch.channel_group_id === groupToDelete.id);
        // One undo step. Each channel delete names the group it rides on, so
        // Apply All can refuse it when an M3U account has been associated
        // with the group since the page loaded and the group would only be
        // hidden.
        onStartBatch(`Delete group "${groupToDelete.name}" and ${channelsInGroup.length} channels`);
        for (const channel of channelsInGroup) {
          onStageDeleteChannel(channel.id, `Delete channel "${channel.name}"`, {
            withGroupId: groupToDelete.id,
          });
        }
        onStageDeleteChannelGroup(groupToDelete.id, `Delete group "${groupToDelete.name}"`);
        onEndBatch();
      } else {
        // Just delete the group (channels will be moved to ungrouped)
        if (isEditMode && onStageDeleteChannelGroup) {
          const description = `Delete group "${groupToDelete.name}"`;
          onStageDeleteChannelGroup(groupToDelete.id, description);
        } else if (onDeleteChannelGroup) {
          await onDeleteChannelGroup(groupToDelete.id);
        }
      }

      deleteGroupConfirmModal.close();
      setGroupToDelete(null);
      setDeleteGroupChannels(false);
    } catch (err) {
      logger.error('Failed to delete group:', err);
    } finally {
      setDeletingGroup(false);
    }
  };

  // Handle canceling group deletion
  const handleCancelDeleteGroup = () => {
    deleteGroupConfirmModal.close();
    setGroupToDelete(null);
    setDeleteGroupChannels(false);
  };

  // Handle initiating group rename
  const handleRenameGroupClick = (group: ChannelGroup) => {
    setGroupToRename(group);
    setRenameGroupName(group.name);
    renameGroupModal.open();
  };

  // Handle confirming group rename
  const handleConfirmRenameGroup = async () => {
    if (!groupToRename || !renameGroupName.trim()) return;

    const newName = renameGroupName.trim();
    if (newName === groupToRename.name) {
      // No change, just close
      renameGroupModal.close();
      setGroupToRename(null);
      setRenameGroupName('');
      return;
    }

    // In edit mode, stage the rename operation instead of calling API directly
    if (isEditMode && onStageRenameChannelGroup) {
      onStageRenameChannelGroup(
        groupToRename.id,
        newName,
        `Rename group "${groupToRename.name}" to "${newName}"`
      );
      renameGroupModal.close();
      setGroupToRename(null);
      setRenameGroupName('');
      return;
    }

    // Not in edit mode - call API directly
    setRenamingGroup(true);
    try {
      await api.updateChannelGroup(groupToRename.id, { name: newName });
      // Refresh the channel groups to pick up the new name
      if (onChannelGroupsChange) {
        await onChannelGroupsChange();
      }
      renameGroupModal.close();
      setGroupToRename(null);
      setRenameGroupName('');
    } catch (err) {
      logger.error('Failed to rename group:', err);
    } finally {
      setRenamingGroup(false);
    }
  };

  // Handle canceling group rename
  const handleCancelRenameGroup = () => {
    renameGroupModal.close();
    setGroupToRename(null);
    setRenameGroupName('');
  };

  // Handle bulk delete channels
  const handleBulkDeleteClick = () => {
    if (selectedChannelIds.size === 0) return;
    bulkDeleteConfirmModal.open();
  };

  const handleConfirmBulkDelete = async () => {
    if (selectedChannelIds.size === 0) return;

    setBulkDeleting(true);
    try {
      const channelIdsToDelete = Array.from(selectedChannelIds);

      // In edit mode, stage the delete operations for undo support
      if (isEditMode && onStageDeleteChannel && onStartBatch && onEndBatch) {
        // Find groups that would be emptied by this delete (if checkbox is checked)
        // Only check when no search filter is active (otherwise user can't select all channels in a group)
        const groupsToDelete: ChannelGroup[] = [];
        if (deleteEmptyGroups && onStageDeleteChannelGroup && !searchTerm) {
          for (const group of channelGroups) {
            const channelsInGroup = channels.filter(ch => ch.channel_group_id === group.id);
            if (channelsInGroup.length > 0) {
              const allSelected = channelsInGroup.every(ch => selectedChannelIds.has(ch.id));
              if (allSelected) {
                groupsToDelete.push(group);
              }
            }
          }
        }

        // Use batch to group all deletes as a single undo operation
        const batchDescription = groupsToDelete.length > 0
          ? `Delete ${channelIdsToDelete.length} channels and ${groupsToDelete.length} group${groupsToDelete.length !== 1 ? 's' : ''}`
          : `Delete ${channelIdsToDelete.length} channels`;
        onStartBatch(batchDescription);

        // Stage channel deletions
        for (const channelId of channelIdsToDelete) {
          const channel = channels.find((ch) => ch.id === channelId);
          const description = `Delete channel "${channel?.name || channelId}"`;
          onStageDeleteChannel(channelId, description);
        }

        // Stage group deletions if checkbox is checked
        if (deleteEmptyGroups && onStageDeleteChannelGroup) {
          for (const group of groupsToDelete) {
            onStageDeleteChannelGroup(group.id, `Delete group "${group.name}"`);
          }
        }

        onEndBatch();
        // Local state is updated via displayChannels from working copy
      } else {
        // Not in edit mode, delete immediately via API
        for (const channelId of channelIdsToDelete) {
          await onDeleteChannel(channelId);
        }
        // Update local state
        setLocalChannels((prev) => prev.filter((ch) => !selectedChannelIds.has(ch.id)));
      }

      // Clear selection
      if (onClearChannelSelection) {
        onClearChannelSelection();
      }

      // Clear selected channel if it was deleted
      if (selectedChannelId && selectedChannelIds.has(selectedChannelId)) {
        onChannelSelect(null);
      }

      bulkDeleteConfirmModal.close();
    } catch (err) {
      logger.error('Failed to bulk delete channels:', err);
    } finally {
      setBulkDeleting(false);
    }
  };

  const handleCancelBulkDelete = () => {
    bulkDeleteConfirmModal.close();
  };

  // Handle bulk EPG assignment
  const handleBulkEPGAssign = (assignments: EPGAssignment[]) => {
    if (!isEditMode || !onStageUpdateChannel || !onStartBatch || !onEndBatch) {
      return;
    }

    // Use batch to group all assignments as a single undo operation
    onStartBatch(`Assign EPG to ${assignments.length} channels`);
    for (const assignment of assignments) {
      const description = `Assign EPG "${assignment.tvg_id}" to "${assignment.channelName}"`;
      onStageUpdateChannel(assignment.channelId, {
        tvg_id: assignment.tvg_id,
        epg_data_id: assignment.epg_data_id,
      }, description);
    }
    onEndBatch();

    // Close modal and clear selection
    bulkEPGModal.close();
    if (onClearChannelSelection) {
      onClearChannelSelection();
    }
  };

  // Handle bulk LCN assignment
  const handleBulkLCNAssign = (assignments: LCNAssignment[]) => {
    if (!isEditMode || !onStageUpdateChannel || !onStartBatch || !onEndBatch) {
      return;
    }

    // Detect conflicts: channels that already have a different gracenote ID
    const conflicts: GracenoteConflict[] = [];
    const nonConflicts: LCNAssignment[] = [];

    for (const assignment of assignments) {
      const channel = channels.find(c => c.id === assignment.channelId);
      if (channel?.tvc_guide_stationid && channel.tvc_guide_stationid !== assignment.tvc_guide_stationid) {
        // Conflict: channel has a different gracenote ID
        conflicts.push({
          channelId: assignment.channelId,
          channelName: assignment.channelName,
          oldGracenoteId: channel.tvc_guide_stationid,
          newGracenoteId: assignment.tvc_guide_stationid,
        });
      } else {
        // No conflict: either no existing ID or same ID
        nonConflicts.push(assignment);
      }
    }

    // Handle based on conflict mode
    if (conflicts.length > 0) {
      if (gracenoteConflictMode === 'ask') {
        // Show conflict modal for user to decide
        setGracenoteConflicts(conflicts);
        setPendingLCNAssignments(assignments);
        gracenoteConflictModal.open();
        return; // Don't process yet, wait for user input
      } else if (gracenoteConflictMode === 'skip') {
        // Skip conflicted assignments, only process non-conflicts
        processLCNAssignments(nonConflicts);
        return;
      }
      // If 'overwrite', fall through to process all assignments
    }

    // No conflicts or mode is 'overwrite': process all assignments
    processLCNAssignments(assignments);
  };

  // Process LCN assignments (extracted for reuse)
  const processLCNAssignments = (assignments: LCNAssignment[]) => {
    if (!onStageUpdateChannel || !onStartBatch || !onEndBatch) {
      return;
    }

    if (assignments.length === 0) {
      // Close modal and clear selection
      bulkLCNModal.close();
      if (onClearChannelSelection) {
        onClearChannelSelection();
      }
      return;
    }

    // Use batch to group all assignments as a single undo operation
    onStartBatch(`Assign Gracenote ID to ${assignments.length} channels`);
    for (const assignment of assignments) {
      const description = `Assign Gracenote ID "${assignment.tvc_guide_stationid}" to "${assignment.channelName}"`;
      onStageUpdateChannel(assignment.channelId, {
        tvc_guide_stationid: assignment.tvc_guide_stationid,
      }, description);
    }
    onEndBatch();

    // Close modal and clear selection
    bulkLCNModal.close();
    if (onClearChannelSelection) {
      onClearChannelSelection();
    }
  };

  // Handle conflict resolution from modal
  const handleGracenoteConflictResolve = (channelsToUpdate: number[]) => {
    // User selected which channels to overwrite
    const selectedAssignments = pendingLCNAssignments.filter(assignment =>
      channelsToUpdate.includes(assignment.channelId)
    );

    // Also include non-conflicted assignments
    const nonConflicts = pendingLCNAssignments.filter(assignment => {
      const isConflict = gracenoteConflicts.some(c => c.channelId === assignment.channelId);
      return !isConflict;
    });

    const allAssignments = [...nonConflicts, ...selectedAssignments];

    // Close conflict modal and process assignments
    gracenoteConflictModal.close();
    setGracenoteConflicts([]);
    setPendingLCNAssignments([]);

    processLCNAssignments(allAssignments);
  };

  // Handle conflict modal cancel
  const handleGracenoteConflictCancel = () => {
    gracenoteConflictModal.close();
    setGracenoteConflicts([]);
    setPendingLCNAssignments([]);
  };

  // Handle normalize names
  const handleNormalizeNames = (channelUpdates: Array<{ id: number; newName: string }>) => {
    if (!isEditMode || !onStageUpdateChannel) return;

    if (channelUpdates.length > 1 && onStartBatch && onEndBatch) {
      onStartBatch(`Normalize ${channelUpdates.length} channel names`);
    }

    for (const update of channelUpdates) {
      onStageUpdateChannel(update.id, { name: update.newName }, `Normalize name to "${update.newName}"`);
    }

    if (channelUpdates.length > 1 && onStartBatch && onEndBatch) {
      onEndBatch();
    }

    normalizeModal.close();
    if (onClearChannelSelection) {
      onClearChannelSelection();
    }
  };

  // Handle reordering streams within the channel
  const handleStreamDragEnd = async (event: DragEndEvent) => {
    if (!selectedChannelId) return;
    // Require edit mode for stream reordering
    if (!isEditMode || !onStageReorderStreams) return;

    const { active, over } = event;
    const channel = channels.find((c) => c.id === selectedChannelId);

    if (over && active.id !== over.id) {
      const oldIndex = channelStreams.findIndex((s) => s.id === active.id);
      const newIndex = channelStreams.findIndex((s) => s.id === over.id);

      const newStreams = arrayMove(channelStreams, oldIndex, newIndex);
      const newStreamIds = newStreams.map((s) => s.id);
      const description = `Reordered streams in "${channel?.name || 'channel'}"`;

      setChannelStreams(newStreams);
      // Stage the operation locally
      onStageReorderStreams(selectedChannelId, newStreamIds, description);
    }
  };



  // SORT_MODE_LABELS is at module scope above.

  // Sort streams by specified mode (single channel) — delegates to backend
  const handleSortStreamsByMode = useCallback(async (mode: SortMode) => {
    logger.info(`[SmartSort] handleSortStreamsByMode called with mode=${mode}`);

    if (!selectedChannelId || !isEditMode || !onStageReorderStreams) {
      return;
    }

    const channel = channels.find((c) => c.id === selectedChannelId);
    const streamIds = channelStreams.map(s => s.id);

    try {
      const response = await api.computeSort(
        [{ channel_id: selectedChannelId, stream_ids: streamIds }],
        mode
      );

      const result = response.results[0];
      if (!result || !result.changed) {
        logger.info(`[SmartSort] No change needed - streams already in sorted order`);
        notifications.info(
          'No reorder needed: stream order already matches this sort (or all streams tie on the same metrics). Enable more criteria in Settings → Smart Sort, or probe streams for quality data.',
          'Sort Complete'
        );
        return;
      }

      const newStreamIds = result.sorted_stream_ids;
      const sortedStreams = newStreamIds.map(id => channelStreams.find(s => s.id === id)).filter((s): s is Stream => !!s);
      const description = `Sorted streams by ${SORT_MODE_LABELS[mode]} in "${channel?.name || 'channel'}"`;

      logger.info(`[SmartSort] Applying new stream order: ${newStreamIds.join(', ')}`);
      setChannelStreams(sortedStreams);
      onStageReorderStreams(selectedChannelId, newStreamIds, description);
    } catch (err) {
      logger.error(`[SmartSort] Failed to sort streams:`, err);
      notifications.error(`Failed to sort streams by ${SORT_MODE_LABELS[mode]}`, 'Sort Error');
    }
  }, [selectedChannelId, isEditMode, onStageReorderStreams, channelStreams, channels, notifications]);

  // State for bulk sort operation
  const [bulkSortingByQuality, setBulkSortingByQuality] = useState(false);

  // Bulk sort streams by mode for multiple channels — delegates to backend
  const handleBulkSortStreamsByMode = useCallback(async (channelIds: number[], mode: SortMode) => {
    if (!isEditMode || !onStageReorderStreams || channelIds.length === 0) return;

    const scope = channelIds.length === channels.length ? 'all channels' :
      channelIds.length === 1 ? channels.find(ch => ch.id === channelIds[0])?.name || '1 channel' :
      `${channelIds.length} channels`;

    notifications.info(`Sorting streams by ${SORT_MODE_LABELS[mode]} in ${scope}...`, 'Sort Started');
    setBulkSortingByQuality(true);
    try {
      // Get all channels to process (need >1 stream to sort)
      const channelsToProcess = channels.filter(ch => channelIds.includes(ch.id) && ch.streams.length > 1);
      if (channelsToProcess.length === 0) {
        setBulkSortingByQuality(false);
        notifications.info('No channels with multiple streams to sort', 'Sort Complete');
        return;
      }

      // Single API call for all channels
      const sortInput = channelsToProcess.map(ch => ({
        channel_id: ch.id,
        stream_ids: ch.streams,
      }));
      const response = await api.computeSort(sortInput, mode);

      // Start batch operation
      if (onStartBatch) {
        const batchScope = channelIds.length === channels.length ? 'all channels' :
          channelIds.length === 1 ? `"${channelsToProcess[0]?.name}"` :
          `${channelsToProcess.length} channels`;
        onStartBatch(`Sort streams by ${SORT_MODE_LABELS[mode]} in ${batchScope}`);
      }

      let changesCount = 0;
      for (const result of response.results) {
        if (result.changed) {
          changesCount++;
          const channel = channelsToProcess.find(ch => ch.id === result.channel_id);
          onStageReorderStreams(result.channel_id, result.sorted_stream_ids,
            `Sorted streams by ${SORT_MODE_LABELS[mode]} in "${channel?.name || 'channel'}"`);
        }
      }

      if (onEndBatch) {
        onEndBatch();
      }

      // Update local channelStreams if current channel was affected
      if (selectedChannelId && channelIds.includes(selectedChannelId)) {
        const result = response.results.find(r => r.channel_id === selectedChannelId);
        if (result && result.changed) {
          const newStreams = result.sorted_stream_ids
            .map(id => channelStreams.find(s => s.id === id))
            .filter((s): s is Stream => !!s);
          if (newStreams.length === channelStreams.length) {
            setChannelStreams(newStreams);
          }
        }
      }

      if (changesCount > 0) {
        notifications.success(`Sorted ${changesCount} of ${channelsToProcess.length} channel${channelsToProcess.length !== 1 ? 's' : ''} by ${SORT_MODE_LABELS[mode]}`, 'Sort Complete');
      } else {
        notifications.info(
          `No channels reordered: order already matches ${SORT_MODE_LABELS[mode]} (or all streams tie). Check Settings → Smart Sort, or probe streams.`,
          'Sort Complete'
        );
      }
      logger.info(`Bulk sort by ${SORT_MODE_LABELS[mode]}: ${changesCount} of ${channelsToProcess.length} channels reordered`);
    } catch (err) {
      logger.error(`Failed to bulk sort streams by ${SORT_MODE_LABELS[mode]}:`, err);
      notifications.error(`Failed to sort streams by ${SORT_MODE_LABELS[mode]}`, 'Sort Error');
    } finally {
      setBulkSortingByQuality(false);
    }
  }, [isEditMode, onStageReorderStreams, channels, onStartBatch, onEndBatch, selectedChannelId, channelStreams, notifications]);

  // Sort all channels' streams by mode
  const handleSortAllStreamsByMode = useCallback((mode: SortMode) => {
    const allChannelIds = channels.map(ch => ch.id);
    handleBulkSortStreamsByMode(allChannelIds, mode);
  }, [channels, handleBulkSortStreamsByMode]);

  // Sort selected channels' streams by mode
  const handleSortSelectedStreamsByMode = useCallback((mode: SortMode) => {
    handleBulkSortStreamsByMode(Array.from(selectedChannelIds), mode);
  }, [selectedChannelIds, handleBulkSortStreamsByMode]);

  // Sort a group's channels' streams by mode
  const handleSortGroupStreamsByMode = useCallback((groupId: number | 'ungrouped', mode: SortMode) => {
    const groupChannelIds = channels
      .filter(ch => (groupId === 'ungrouped' ? ch.channel_group_id === null : ch.channel_group_id === groupId))
      .map(ch => ch.id);
    handleBulkSortStreamsByMode(groupChannelIds, mode);
  }, [channels, handleBulkSortStreamsByMode]);

  // Legacy handler
  const handleSortGroupStreamsByQuality = useCallback((groupId: number | 'ungrouped') => {
    handleSortGroupStreamsByMode(groupId, 'smart');
  }, [handleSortGroupStreamsByMode]);

  const sensors = useSensors(
    useSensor(PointerSensor, {
      activationConstraint: {
        distance: 8,
      },
    }),
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
    })
  );

  // Close the create group modal and reset form state
  const handleCloseCreateGroupModal = () => {
    createGroupModal.close();
    setNewGroupName('');
    setCreateGroupShouldMoveChannels(false);  // Reset the flag
  };

  /**
   * Create a channel group from the Channels pane.
   *
   * Inside Edit Mode this STAGES the group rather than writing it straight to
   * Dispatcharr. Writing it immediately put the group outside the session's
   * ledger entirely: the Exit Edit Mode summary never named it, the undo
   * counter never moved for it, and Discard could not take it back — while a
   * duplicate name produced a `400` that the catch below swallowed into a log
   * line no operator sees (bead enhancedchannelmanager-vtapf).
   */
  const handleCreateGroup = async () => {
    const groupName = newGroupName.trim();
    if (!groupName) return;

    setCreatingGroup(true);
    try {
      let createdGroupId: number;
      let createdGroupName: string;

      if (isEditMode && onStageCreateGroup) {
        // `channelGroups` already carries this session's staged groups.
        const duplicate = channelGroups.find(
          (g) => g.name.toLowerCase() === groupName.toLowerCase()
        );
        if (duplicate) {
          notifications.error(`A channel group named "${duplicate.name}" already exists.`, 'Create Group');
          return;
        }
        createdGroupId = onStageCreateGroup(groupName);
        createdGroupName = groupName;
      } else {
        const newGroup = await api.createChannelGroup(groupName);
        createdGroupId = newGroup.id;
        createdGroupName = newGroup.name;
        if (onChannelGroupsChange) {
          onChannelGroupsChange();
        }
        // Track the newly created group
        if (onTrackNewlyCreatedGroup) {
          onTrackNewlyCreatedGroup(createdGroupId);
        }
      }

      // Auto-select the new group so it appears in the channel list
      if (!selectedGroups.includes(createdGroupId)) {
        onSelectedGroupsChange([...selectedGroups, createdGroupId]);
      }

      // If we have selected channels AND this was triggered from context menu, move them to the new group
      if (createGroupShouldMoveChannels && selectedChannelIds.size > 0) {
        const channelsToMove = localChannels
          .filter(ch => selectedChannelIds.has(ch.id))
          .sort((a, b) => naturalCompare(a.name, b.name));
        if (channelsToMove.length > 0) {
          const sourceGroupId = channelsToMove[0].channel_group_id;
          const sourceGroupName = sourceGroupId === null
            ? 'Uncategorized'
            : channelGroups.find((g) => g.id === sourceGroupId)?.name ?? 'Unknown Group';

          // Calculate target group info (new group is empty, so no existing channels)
          const minChannelInGroup: number | null = null;
          const maxChannelInGroup: number | null = null;
          const suggestedChannelNumber: number | null = null;

          setCrossGroupMoveData({
            channels: channelsToMove,
            targetGroupId: createdGroupId,
            targetGroupName: createdGroupName,
            sourceGroupId,
            sourceGroupName,
            isTargetAutoSync: false,
            suggestedChannelNumber,
            minChannelInGroup,
            maxChannelInGroup,
            insertAtPosition: false,
            sourceGroupHasGaps: false,
            sourceGroupMinChannel: null,
          });
          setRenumberSourceGroup(false);
          // With no channels in the destination there is no suggested number,
          // so the "suggested" radio is not rendered — see bd-gddai.
          setSelectedNumberingOption(defaultNumberingOption(suggestedChannelNumber));
          setCustomStartingNumber('');
          crossGroupMoveModal.open();
        }
      }

      handleCloseCreateGroupModal();
    } catch (err) {
      logger.error('Failed to create channel group:', err);
      notifications.error(
        err instanceof Error ? err.message : 'Failed to create channel group',
        'Create Group'
      );
    } finally {
      setCreatingGroup(false);
    }
  };

  // Load hidden groups
  const loadHiddenGroups = async () => {
    try {
      const groups = await api.getHiddenChannelGroups();
      setHiddenGroups(groups);
    } catch (error) {
      logger.error('Failed to load hidden groups:', error);
    }
  };

  // Restore a hidden group
  const handleRestoreGroup = async (groupId: number) => {
    // Hidden Groups is an Edit-Mode-only menu item, so this restore was an
    // immediate write with no way out of it short of hiding the group again
    // (bead enhancedchannelmanager-kz089). Staged, it is discardable like the
    // delete that hid the group in the first place. The row leaves the modal
    // list immediately so the list reflects the staged intent.
    if (isEditMode && onStageRestoreChannelGroup) {
      const hidden = hiddenGroups.find((g) => g.id === groupId);
      onStageRestoreChannelGroup(
        groupId,
        `Restore hidden group "${hidden?.name || groupId}"`,
      );
      // As with the stats clear: `hiddenGroups` already subtracts the staged
      // restores, so the row leaves the list now and returns on Discard or Undo.
      return;
    }
    try {
      await api.restoreChannelGroup(groupId);
      // Reload hidden groups list
      await loadHiddenGroups();
      // Reload channel groups to show the restored group
      if (onChannelGroupsChange) {
        onChannelGroupsChange();
      }
    } catch (error) {
      logger.error('Failed to restore group:', error);
    }
  };

  // Open hidden groups modal and load the list
  const handleShowHiddenGroups = () => {
    hiddenGroupsModal.open();
    loadHiddenGroups();
  };

  // CSV Export - download channels as CSV
  const handleExportCSV = useCallback(async () => {
    try {
      const blob = await exportChannelsToCSV();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `channels-${new Date().toISOString().split('T')[0]}.csv`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } catch (err) {
      logger.error('Failed to export CSV', err);
    }
  }, []);

  // CSV Template Download
  const handleDownloadTemplate = useCallback(async () => {
    try {
      const blob = await downloadCSVTemplate();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'channel-import-template.csv';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } catch (err) {
      logger.error('Failed to download template', err);
    }
  }, []);

  // Get the next available channel number at the end of a group
  // Use localChannels in edit mode since it may have been modified
  const getNextChannelNumberForGroup = (groupId: number | ''): number => {
    const sourceChannels = isEditMode ? localChannels : channels;
    const groupChannels = groupId !== ''
      ? sourceChannels.filter((ch) => ch.channel_group_id === groupId)
      : sourceChannels.filter((ch) => ch.channel_group_id === null);

    if (groupChannels.length === 0) {
      // No channels in group, start at 1 (or find a reasonable default)
      return 1;
    }

    // Find the max channel number in the group and add 1
    const maxNumber = Math.max(...groupChannels.map((ch) => ch.channel_number ?? 0));
    return maxNumber + 1;
  };

  // Get the suggested starting number based on the group that would precede the drop location
  // This is used for smart channel number inference when dropping stream groups between/after channel groups
  const getSuggestedStartingNumberAfterGroup = (precedingGroupId: number | 'ungrouped' | null): number => {
    const sourceChannels = isEditMode ? localChannels : channels;

    if (precedingGroupId === null) {
      // Dropped at the very beginning - suggest starting at 1
      return 1;
    }

    // Get all channels from the preceding group
    const precedingGroupChannels = precedingGroupId === 'ungrouped'
      ? sourceChannels.filter((ch) => ch.channel_group_id === null)
      : sourceChannels.filter((ch) => ch.channel_group_id === precedingGroupId);

    if (precedingGroupChannels.length === 0) {
      // Empty preceding group - find the highest number before this point
      // Get all groups in order and find the preceding group's position
      const groupIndex = filteredChannelGroups.findIndex(g =>
        precedingGroupId === 'ungrouped' ? false : g.id === precedingGroupId
      );

      if (groupIndex <= 0) {
        return 1;
      }

      // Look at all channels in groups before this one
      const precedingGroupIds = filteredChannelGroups.slice(0, groupIndex).map(g => g.id);
      const channelsBeforeThisGroup = sourceChannels.filter(ch =>
        ch.channel_group_id !== null && precedingGroupIds.includes(ch.channel_group_id)
      );

      if (channelsBeforeThisGroup.length === 0) {
        return 1;
      }

      const maxBeforeNumber = Math.max(...channelsBeforeThisGroup.map((ch) => ch.channel_number ?? 0));
      return maxBeforeNumber + 1;
    }

    // Find the max channel number in the preceding group and suggest next number
    const maxNumber = Math.max(...precedingGroupChannels.map((ch) => ch.channel_number ?? 0));
    return maxNumber + 1;
  };

  // Say what the duplicate check did on a drop (bead
  // enhancedchannelmanager-ok8tj). The drop handler resolves with the outcome;
  // a `candidate` outcome resolves to no message, because the StreamDedupModal
  // it just opened IS the message. Callers that return void — the dev harness,
  // this pane's own tests — say nothing, exactly as before.
  const reportDedupDropOutcome = (
    groupId: number | 'ungrouped',
    result: void | Promise<DedupDropReport | void>,
  ) => {
    if (!result) return;
    const groupLabel = groupId === 'ungrouped'
      ? 'the ungrouped list'
      : `"${channelGroups.find((g) => g.id === groupId)?.name ?? 'Unknown Group'}"`;
    void Promise.resolve(result).then((report) => {
      if (!report) return;
      const message = describeDedupDropReport(report, groupLabel);
      if (!message) return;
      notifications[message.type](message.message, message.title);
    });
  };

  // Handle stream dropped on group header - creates new channel(s) with stream name(s)
  // Always routes to bulk create modal for consistent UX (works for 1 or many streams)
  const handleStreamDropOnGroup = (groupId: number | 'ungrouped', streamIds: number[]) => {
    if (streamIds.length === 0 || !onBulkStreamsDrop) return;

    // Calculate the starting channel number for this group
    const numericGroupId = groupId === 'ungrouped' ? '' : groupId;
    const nextNumber = getNextChannelNumberForGroup(numericGroupId);
    const targetGroupId = groupId === 'ungrouped' ? null : groupId;

    // Route to bulk create modal (handles single or multiple streams)
    reportDedupDropOutcome(groupId, onBulkStreamsDrop(streamIds, targetGroupId, nextNumber));
  };

  // Handle stream dropped between channels - creates new channel(s) at specific position
  // Always routes to bulk create modal for consistent UX (works for 1 or many streams)
  const handleStreamDropAtPosition = (
    groupId: number | 'ungrouped',
    streamIds: number[],
    insertAtChannelNumber: number
  ) => {
    if (streamIds.length === 0 || !onBulkStreamsDrop) return;

    const targetGroupId = groupId === 'ungrouped' ? null : groupId;

    // Route to bulk create modal (handles single or multiple streams)
    reportDedupDropOutcome(
      groupId,
      onBulkStreamsDrop(streamIds, targetGroupId, insertAtChannelNumber),
    );
  };

  // getNameForSorting / stripCountryPrefix used to live here as local
  // useCallback pure functions — extracted to frontend/src/utils/
  // channelSort.ts (enhancedchannelmanager-hf8t9) so the Channel Pipeline
  // sort_group action's backend port (backend/channel_pipeline_sort.py)
  // has one frontend source of truth to mirror. Imported above.

  // Handle editing channel number
  const handleStartEditNumber = (e: React.MouseEvent, channel: Channel) => {
    e.stopPropagation();
    // Block channel number editing when not in edit mode
    if (!isEditMode) return;
    setEditingChannelId(channel.id);
    setEditingChannelNumber(channel.channel_number?.toString() ?? '');
  };

  /**
   * Stage a decided channel-number change.
   *
   * Split out of `handleSaveChannelNumber` so the confirmation dialog lands on
   * exactly the same path an unconfirmed change takes: the ONLY difference a
   * confirmation makes is the acknowledgement it carries.
   *
   * The acknowledgement is passed as a fourth argument only when there is one.
   * That is not cosmetic — it keeps a plain edit's call shape identical to what
   * it has always been, so nothing downstream has to learn a new signature to
   * keep behaving the way it did.
   *
   * The editor and the confirmation only exist in Edit Mode, and both are
   * closed when it ends, so there is no immediate write here.
   */
  const applyChannelNumberChange = (
    channelId: number,
    updateData: { channel_number: number | null; name?: string },
    description: string,
    acknowledgedDuplicate?: DuplicateNumberAcknowledgement,
  ) => {
    if (!isEditMode || !onStageUpdateChannel) return;
    if (acknowledgedDuplicate === undefined) {
      onStageUpdateChannel(channelId, updateData, description);
    } else {
      onStageUpdateChannel(channelId, updateData, description, { acknowledgedDuplicate });
    }
  };

  const handleSaveChannelNumber = (channelId: number) => {
    // The canonical contract gates the inline editor: an out-of-contract entry
    // is refused with the same sentence the API would return, and the editor
    // stays open on the offending value so the operator can correct it rather
    // than having it silently rounded onto a neighbouring tenth.
    // Bead enhancedchannelmanager-ic884.1.
    //
    // Note the ORDER. Malformed input is refused before anything else is asked,
    // so a duplicate warning can never appear for a value that is not a channel
    // number, and `NaN` has no route to a staged operation.
    const parsed = parseChannelNumberInput(editingChannelNumber);
    if (!parsed.ok) {
      notifications.error(parsed.message, 'Invalid Channel Number');
      return;
    }
    const newNumber = parsed.value;
    const channel = channels.find((c) => c.id === channelId);

    const updateData: { channel_number: number | null; name?: string } = { channel_number: newNumber };
    let nameChanged = false;

    // If auto-rename is enabled, check if we should update the channel name
    if (channel && autoRenameChannelNumber) {
      const newName = computeAutoRename(channel.name, channel.channel_number, newNumber);
      if (newName) {
        updateData.name = newName;
        nameChanged = true;
      }
    }

    // Determine description (preview what will change)
    const description = nameChanged
      ? `Changed "${channel?.name}" to "${updateData.name}"`
      : `Changed channel number from ${channel?.channel_number ?? '-'} to ${newNumber ?? '-'}`;

    // Bead enhancedchannelmanager-vdxbx. `channels` is Edit Mode's working
    // copy, so this is the EFFECTIVE lineup — it already carries the numbers
    // staged earlier in this session and the channels created in it, and no
    // longer carries the ones deleted in it. The edited channel is excluded, so
    // retaining its own number never warns.
    const conflicts = channelsHoldingNumber(channels, newNumber, [channelId]);
    // Bead enhancedchannelmanager-ic884.5. Clearing a number cannot rewrite the
    // name — there is no new number to write — so a name like "1 | Alpha" keeps
    // a number the channel no longer has. That is a downstream effect of the
    // clear, so the operator is asked rather than told afterwards.
    const strandsNumberInName =
      newNumber === null &&
      channel !== undefined &&
      channel.channel_number !== null &&
      nameCarriesChannelNumber(channel.name);

    if (conflicts.length > 0 || strandsNumberInName) {
      setPendingNumberChange({
        channelId,
        channelName: channel?.name ?? `Channel ${channelId}`,
        newNumber,
        updateData,
        description,
        conflicts: conflicts.map((c) => ({ id: c.id, name: c.name })),
        strandsNumberInName,
        rawText: editingChannelNumber,
      });
      setEditingChannelId(null);
      return;
    }

    applyChannelNumberChange(channelId, updateData, description);
    setEditingChannelId(null);
  };

  /** Proceed with the change the operator was warned about. */
  const handleConfirmPendingNumberChange = () => {
    const pending = pendingNumberChange;
    if (!pending) return;
    setPendingNumberChange(null);
    applyChannelNumberChange(
      pending.channelId,
      pending.updateData,
      pending.description,
      // Only a duplicate is acknowledged. Confirming a clear says nothing
      // about any number, and recording one would tell the preflight the
      // operator accepted a collision they were never shown.
      //
      // The occupants travel with the number, and they are the ones the dialog
      // NAMED — `pending.conflicts` is what was rendered, not a fresh lookup —
      // so what is recorded is exactly what the operator was asked about.
      pending.conflicts.length > 0 && pending.newNumber !== null
        ? {
            number: pending.newNumber,
            occupantChannelIds: pending.conflicts.map((conflict) => conflict.id),
          }
        : undefined,
    );
  };

  /**
   * Back out, and put the operator back where they were.
   *
   * Reopening the editor on the refused text rather than discarding it: the
   * warning exists to let them pick a different number, and dropping what they
   * typed would make them start over to act on the advice.
   */
  const handleCancelPendingNumberChange = () => {
    const pending = pendingNumberChange;
    setPendingNumberChange(null);
    if (!pending) return;
    setEditingChannelId(pending.channelId);
    setEditingChannelNumber(pending.rawText);
  };

  const handleCancelEditNumber = () => {
    setEditingChannelId(null);
    setEditingChannelNumber('');
  };

  /**
   * Refuse a renumbering RUN whose numbers cannot all exist, before a single
   * operation is staged (bead enhancedchannelmanager-ic884.5).
   *
   * The start of a run is already held to the whole-number rule field by field.
   * That is not the same property: a start can be a perfectly valid channel
   * number and still describe a run that runs out of representable numbers
   * before it ends, and the tail then piles several channels silently onto one
   * number. The check is over the run, so it catches the case a per-value check
   * cannot see.
   *
   * A run of nothing is refused by nothing: an empty selection is not an error,
   * it is a no-op, and the callers below already treat it as one.
   */
  const refuseUnnumberableRange = (start: number, count: number, action: string): boolean => {
    if (count < 1) return false;
    const error = channelNumberRangeError(start, count);
    if (!error) return false;
    notifications.error(
      `${error} Starting at ${start} would need ${count} consecutive numbers.`,
      `Cannot ${action}`,
    );
    return true;
  };

  // Handle editing channel name
  const handleStartEditName = (e: React.MouseEvent, channel: Channel) => {
    e.stopPropagation();
    // Block channel name editing when not in edit mode
    if (!isEditMode) return;
    setEditingNameChannelId(channel.id);
    setEditingChannelName(channel.name);
  };

  const handleSaveChannelName = (channelId: number) => {
    const newName = editingChannelName.trim();
    const channel = channels.find((c) => c.id === channelId);

    if (!newName || newName === channel?.name) {
      // No change or empty name, just cancel
      setEditingNameChannelId(null);
      return;
    }

    const description = `Renamed channel "${channel?.name}" to "${newName}"`;

    // The name editor only opens in Edit Mode and is closed when it ends.
    if (isEditMode && onStageUpdateChannel) {
      onStageUpdateChannel(channelId, { name: newName }, description);
    }
    setEditingNameChannelId(null);
  };

  const handleCancelEditName = () => {
    setEditingNameChannelId(null);
    setEditingChannelName('');
  };

  const toggleGroup = (groupId: number) => {
    setExpandedGroups((prev) => ({ ...prev, [groupId]: !prev[groupId] }));
    // Reset incremental rendering so a re-expanded group starts at the
    // initial chunk again (bd-bed9r).
    setGroupRenderLimits((prev) => {
      if (!(groupId in prev)) return prev;
      const next = { ...prev };
      delete next[groupId];
      return next;
    });
  };

  const handleStreamDragOver = (e: React.DragEvent, channelId: number) => {
    // Check dataTransfer types first
    const rawTypes = Array.from(e.dataTransfer.types);
    const types = rawTypes.map(t => t.toLowerCase());
    const hasStreamIdFromTypes = types.includes('streamid') || types.includes('streamids');

    // Fallback: check drag store (workaround for browsers that clear dataTransfer.types)
    const hasStreamIdFromStore = hasStreamDragData();
    const hasStreamId = hasStreamIdFromTypes || hasStreamIdFromStore;

    // Log every dragover call to help debug (use warn for visibility in console)
    logger.debug(`[DRAG-DEBUG] handleStreamDragOver called`, {
      channelId,
      isEditMode,
      rawTypes,
      hasStreamIdFromTypes,
      hasStreamIdFromStore,
      hasStreamId,
    });

    // Block stream drag-over when not in edit mode
    if (!isEditMode) {
      logger.debug(`[DRAG-DEBUG] Blocked: not in edit mode`);
      return;
    }

    // Allow drop if we have stream data from either source
    if (hasStreamId) {
      logger.debug(`[DRAG-DEBUG] Allowing drop - calling preventDefault`);
      e.preventDefault();
      setDragOverChannelId(channelId);
    } else {
      logger.debug(`[DRAG-DEBUG] No stream drag data found, drop not allowed`);
    }
  };

  const handleStreamDragLeave = () => {
    setDragOverChannelId(null);
  };

  const handleStreamDrop = (e: React.DragEvent, channelId: number) => {
    setDragOverChannelId(null);

    // Block stream drops when not in edit mode
    if (!isEditMode) return;

    e.preventDefault();

    // Try to get data from dataTransfer first
    const bulkDrag = e.dataTransfer.getData('bulkDrag');
    const streamIdsJson = e.dataTransfer.getData('streamIds');
    const streamIdStr = e.dataTransfer.getData('streamId');

    // Check for bulk drag from dataTransfer
    if (bulkDrag === 'true' && streamIdsJson) {
      try {
        const streamIds = JSON.parse(streamIdsJson) as number[];
        logger.debug('[DRAG-DEBUG] Drop: using dataTransfer bulk data', { channelId, streamIds });
        clearStreamDragData();
        onBulkStreamDrop(channelId, streamIds);
        return;
      } catch {
        // Fall through
      }
    }

    // Single stream from dataTransfer
    if (streamIdStr) {
      logger.debug('[DRAG-DEBUG] Drop: using dataTransfer single data', { channelId, streamId: streamIdStr });
      clearStreamDragData();
      onChannelDrop(channelId, parseInt(streamIdStr, 10));
      return;
    }

    // Fallback: use drag store (for browsers that clear dataTransfer)
    const dragData = getStreamDragData();
    if (dragData && dragData.type === 'stream' && dragData.streamIds.length > 0) {
      logger.debug('[DRAG-DEBUG] Drop: using drag store fallback', { channelId, streamIds: dragData.streamIds });
      clearStreamDragData();
      if (dragData.streamIds.length > 1) {
        onBulkStreamDrop(channelId, dragData.streamIds);
      } else {
        onChannelDrop(channelId, dragData.streamIds[0]);
      }
      return;
    }

    logger.debug('[DRAG-DEBUG] Drop: no stream data found');
  };

  // Handle stream group drag over the pane (for bulk channel creation)
  const handlePaneDragOver = (e: React.DragEvent) => {
    // Check if this is a stream group drag
    if (e.dataTransfer.types.includes('streamgroupdrag')) {
      e.preventDefault();
      e.dataTransfer.dropEffect = 'copy';
      setStreamGroupDragOver(true);
    }
  };

  const handlePaneDragLeave = (e: React.DragEvent) => {
    // Only trigger if leaving the pane (not entering a child element)
    if (!e.currentTarget.contains(e.relatedTarget as Node)) {
      setStreamGroupDragOver(false);
    }
  };

  const handlePaneDrop = (e: React.DragEvent) => {
    setStreamGroupDragOver(false);

    // Determine drop target and suggested number
    // Note: targetGroupId is intentionally always undefined here -- user picks
    // the group in the modal. Kept as a positional argument for clarity at the
    // call sites below.
    const targetGroupId: number | undefined = undefined;
    let suggestedStartingNumber: number | undefined;

    if (streamGroupDropTarget) {
      // Calculate based on the drop zone that was hovered
      const precedingGroupId = streamGroupDropTarget.afterGroupId;
      suggestedStartingNumber = getSuggestedStartingNumberAfterGroup(precedingGroupId);
      // For now, we don't set a target group ID (user will choose in modal)
      // But we could default to creating in a new group or the next group
    }

    // Clear drop target state
    setStreamGroupDropTarget(null);

    // Check for stream group drop (supports multiple groups)
    const isStreamGroupDrag = e.dataTransfer.getData('streamGroupDrag');
    if (isStreamGroupDrag === 'true' && isEditMode && onStreamGroupDrop) {
      e.preventDefault();
      const streamIdsJson = e.dataTransfer.getData('streamGroupStreamIds');
      // Check for multiple groups first (new format)
      const groupNamesJson = e.dataTransfer.getData('streamGroupNames');
      if (groupNamesJson && streamIdsJson) {
        try {
          const groupNames = JSON.parse(groupNamesJson) as string[];
          const streamIds = JSON.parse(streamIdsJson) as number[];
          onStreamGroupDrop(groupNames, streamIds, targetGroupId, suggestedStartingNumber);
        } catch {
          logger.error('Failed to parse stream group drop data');
        }
      } else {
        // Fallback to single group (backward compatibility)
        const groupName = e.dataTransfer.getData('streamGroupName');
        if (groupName && streamIdsJson) {
          try {
            const streamIds = JSON.parse(streamIdsJson) as number[];
            onStreamGroupDrop([groupName], streamIds, targetGroupId, suggestedStartingNumber);
          } catch {
            logger.error('Failed to parse stream IDs from stream group drop');
          }
        }
      }
    }
  };

  // Filter channels: show manual channels always, show auto-created only if their group is related to auto_channel_sync
  // Note: providerGroupSettings keys are strings from JSON even though typed as number
  const providerSettingsMap = providerGroupSettings as unknown as Record<string, M3UGroupSetting> | undefined;

  // Build a set of group IDs that are related to auto_channel_sync:
  // 1. Groups that have auto_channel_sync: true directly
  // 2. Groups that are group_override targets of auto_channel_sync groups
  // Memoized so downstream useMemo deps are stable across renders.
  const autoSyncRelatedGroups = useMemo(() => {
    const result = new Set<number>();
    if (providerSettingsMap) {
      for (const setting of Object.values(providerSettingsMap)) {
        if (setting.auto_channel_sync) {
          // Add the source group itself
          result.add(setting.channel_group);
          // Also add the group_override target if set
          if (setting.custom_properties?.group_override) {
            result.add(setting.custom_properties.group_override);
          }
        }
      }
    }
    return result;
  }, [providerSettingsMap]);

  // Memoize expensive channel filtering and grouping operations
  const channelsByGroup = useMemo(() => {
    // Filter channels based on search term and auto-created filter
    const visibleChannels = localChannels.filter((ch) => {
      // First, apply search filter if there's a search term
      if (searchTerm) {
        const searchLower = searchTerm.toLowerCase();
        const nameMatch = ch.name?.toLowerCase().includes(searchLower);
        const numberMatch = ch.channel_number?.toString().includes(searchTerm);
        if (!nameMatch && !numberMatch) return false;
      }

      if (!ch.auto_created) return true; // Always show manual channels
      // For auto-created channels in active auto-sync groups, respect the showAutoChannelGroups filter
      const groupId = ch.channel_group_id;
      if (groupId && autoSyncRelatedGroups.has(groupId)) {
        return channelListFilters?.showAutoChannelGroups !== false;
      }
      // Auto-created channels whose group no longer has auto-sync enabled are always shown.
      // When a user turns off auto-channel-sync in Dispatcharr, the channels still exist
      // and should remain visible in ECM.
      return true;
    });

    // Apply missing data filters
    const hasMissingDataFilters = channelListFilters?.filterMissingLogo
      || channelListFilters?.filterMissingTvgId
      || channelListFilters?.filterMissingEpgData
      || channelListFilters?.filterMissingGracenote;

    const afterMissingDataFilter = hasMissingDataFilters
      ? visibleChannels.filter((ch) => {
          if (channelListFilters?.filterMissingLogo && ch.logo_id === null) return true;
          if (channelListFilters?.filterMissingTvgId && (!ch.tvg_id || ch.tvg_id === '')) return true;
          if (channelListFilters?.filterMissingEpgData && ch.epg_data_id === null) return true;
          if (channelListFilters?.filterMissingGracenote && (!ch.tvc_guide_stationid || ch.tvc_guide_stationid === '')) return true;
          return false;
        })
      : visibleChannels;

    // Apply stream status filters (all checked = show all, all unchecked = show all)
    const showFailed = channelListFilters?.filterFailedStreams ?? true;
    const showWorking = channelListFilters?.filterWorkingStreams ?? true;
    const showUnprobed = channelListFilters?.filterUnprobedStreams ?? true;
    const allSame = showFailed === showWorking && showWorking === showUnprobed;

    const filteredChannels = !allSame
      ? afterMissingDataFilter.filter((ch) => {
          const hasFailed = ch.streams.some(streamId => {
            const stats = streamStatsMap.get(streamId);
            return stats && (stats.probe_status === 'failed' || stats.probe_status === 'timeout');
          });
          const hasWorking = ch.streams.some(streamId => {
            const stats = streamStatsMap.get(streamId);
            return stats && stats.probe_status === 'success';
          });
          const hasUnprobed = ch.streams.length === 0 || ch.streams.some(streamId => {
            const stats = streamStatsMap.get(streamId);
            return !stats || !stats.probe_status;
          });
          if (showFailed && hasFailed) return true;
          if (showWorking && hasWorking) return true;
          if (showUnprobed && hasUnprobed) return true;
          return false;
        })
      : afterMissingDataFilter;

    // Group channels by channel_group_id
    const grouped = filteredChannels.reduce<Record<number | 'ungrouped', Channel[]>>(
      (acc, channel) => {
        const key = channel.channel_group_id ?? 'ungrouped';
        if (!acc[key]) acc[key] = [];
        acc[key].push(channel);
        return acc;
      },
      { ungrouped: [] }
    );

    // Sort channels within each group by channel_number
    Object.values(grouped).forEach((group) => {
      group.sort((a, b) => (a.channel_number ?? 9999) - (b.channel_number ?? 9999));
    });

    return grouped;
  }, [localChannels, searchTerm, channelListFilters, autoSyncRelatedGroups, streamStatsMap]);

  // bd-eio04.13 — flatten the visible channels into a stable (id, name)
  // list so useNormalizePreview can batch-fetch would_normalize state
  // for currently-rendered rows. Reorders alone don't change the
  // signature (the hook keys on id+name), so this won't refetch when
  // the user drags a channel within a group.
  const visibleChannelsForPreview = useMemo(
    () => Object.values(channelsByGroup)
      .flat()
      .map(ch => ({ id: ch.id, name: ch.name })),
    [channelsByGroup],
  );
  const { previews: normalizePreviews } = useNormalizePreview(visibleChannelsForPreview);

  // Sort channel groups by their lowest channel number (only groups with channels)
  const sortedChannelGroups = useMemo(() => {
    return [...channelGroups]
      .filter((g) => channelsByGroup[g.id]?.length > 0)
      .sort((a, b) => {
        // If custom order exists, use it
        if (groupOrder.length > 0) {
          const aIndex = groupOrder.indexOf(a.id);
          const bIndex = groupOrder.indexOf(b.id);
          // If both in order array, use order
          if (aIndex !== -1 && bIndex !== -1) {
            return aIndex - bIndex;
          }
          // If only one is in order, prioritize the one in order
          if (aIndex !== -1) return -1;
          if (bIndex !== -1) return 1;
        }
        // Default: Dispatcharr's saved order, then lowest channel number
        // (bead cajrr) -- the order IPTV apps list the categories in.
        return compareGroupsForPane(a, b, (g) => channelsByGroup[g.id]?.[0]?.channel_number ?? null);
      });
  }, [channelGroups, channelsByGroup, groupOrder]);

  // The groups the pane orders, in the order shown (bead cajrr).
  const shownGroupIds = useMemo(() => sortedChannelGroups.map((g) => g.id), [sortedChannelGroups]);

  // Every staged channel by group, ignoring search and filters: a release is
  // refused while ANY channel remains, so its reason must count them all
  // (bead 7bn6e).
  const allChannelsByGroupId = useMemo(() => {
    const byGroup = new Map<number, Channel[]>();
    for (const channel of localChannels) {
      if (channel.channel_group_id == null) continue;
      const list = byGroup.get(channel.channel_group_id);
      if (list) list.push(channel);
      else byGroup.set(channel.channel_group_id, [channel]);
    }
    return byGroup;
  }, [localChannels]);

  // All groups sorted alphabetically with natural sort (for filter dropdown - includes empty groups)
  const allGroupsSorted = useMemo(() => {
    return [...channelGroups].sort((a, b) => naturalCompare(a.name, b.name));
  }, [channelGroups]);

  // Helper function to determine if a group should be visible based on filter settings
  const shouldShowGroup = useCallback((groupId: number): boolean => {
    if (!channelListFilters) return true;

    const groupHasChannels = (channelsByGroup[groupId]?.length ?? 0) > 0;
    const isNewlyCreated = newlyCreatedGroupIds.has(groupId);
    // Check if this group is related to auto_channel_sync (source or target)
    const isAutoSyncRelated = autoSyncRelatedGroups.has(groupId);
    // Note: providerGroupSettings keys are strings from JSON, so we use String(groupId)
    const groupIdStr = String(groupId);
    const isProviderGroup = groupIdStr in (providerSettingsMap ?? {});
    const isManualGroup = !isProviderGroup && !isAutoSyncRelated;

    // Empty group checks
    if (!groupHasChannels) {
      // If showEmptyGroups is off, only show if newly created and showNewlyCreatedGroups is on,
      // or if the user explicitly checked this group in the group filter dropdown — an explicit
      // selection is a deliberate request to see (and drop into) that group.
      if (!channelListFilters.showEmptyGroups) {
        const isExplicitlySelected = selectedGroups.includes(groupId);
        if (isExplicitlySelected) {
          // Allow explicitly selected empty groups
        } else if (isNewlyCreated && channelListFilters.showNewlyCreatedGroups) {
          // Allow newly created empty groups
        } else {
          return false;
        }
      }
    }

    // Auto channel group filter - applies to groups related to auto_channel_sync
    if (isAutoSyncRelated && !channelListFilters.showAutoChannelGroups) {
      return false;
    }

    // Provider group filter (groups linked to an M3U provider, but not auto-sync related)
    if (isProviderGroup && !isAutoSyncRelated && !channelListFilters.showProviderGroups) {
      return false;
    }

    // Manual group filter (groups not linked to any M3U provider)
    if (isManualGroup && !channelListFilters.showManualGroups) {
      return false;
    }

    return true;
  }, [channelListFilters, channelsByGroup, newlyCreatedGroupIds, autoSyncRelatedGroups, providerSettingsMap, selectedGroups]);

  // Filter sorted channel groups based on filter settings
  const filteredChannelGroups = useMemo(() => {
    return sortedChannelGroups.filter((g) => shouldShowGroup(g.id));
  }, [sortedChannelGroups, shouldShowGroup]);

  const handleDragStart = (event: DragStartEvent) => {
    const activeId = event.active.id;
    if (typeof activeId === 'number') {
      setActiveDragId(activeId);
    }
  };

  const handleDragOver = (event: DragOverEvent) => {
    if (!isEditMode) {
      setDropIndicator(null);
      return;
    }

    const { active, over } = event;

    if (!over) {
      setDropIndicator(null);
      return;
    }

    const activeChannel = localChannels.find((c) => c.id === active.id);
    if (!activeChannel) {
      setDropIndicator(null);
      return;
    }

    const overId = String(over.id);

    // If hovering over a group-end drop zone, show indicator at end of that group
    if (overId.startsWith('group-end-')) {
      const targetGroupIdStr = overId.replace('group-end-', '');
      const targetGroupId: number | 'ungrouped' = targetGroupIdStr === 'ungrouped'
        ? 'ungrouped'
        : parseInt(targetGroupIdStr, 10);
      const targetGroupChannels = channelsByGroup[targetGroupId] || [];

      if (targetGroupChannels.length > 0) {
        const lastChannel = targetGroupChannels[targetGroupChannels.length - 1];
        setDropIndicator({
          channelId: lastChannel.id,
          position: 'after',
          groupId: targetGroupId,
          atGroupEnd: true,
        });
      } else {
        setDropIndicator(null);
      }
      return;
    }

    // If hovering over a group header, don't show channel drop indicator
    if (overId.startsWith('group-')) {
      setDropIndicator(null);
      return;
    }

    // Find the channel being hovered over
    const overChannel = localChannels.find((c) => c.id === over.id);
    if (!overChannel) {
      setDropIndicator(null);
      return;
    }

    // Don't show indicator if hovering over the same channel being dragged
    if (activeChannel.id === overChannel.id) {
      setDropIndicator(null);
      return;
    }

    // Determine the group
    const groupId = overChannel.channel_group_id ?? 'ungrouped';

    // Determine if we're in the same group or a different group
    const isSameGroup = activeChannel.channel_group_id === overChannel.channel_group_id;

    // Get group channels to determine position
    const groupChannels = channelsByGroup[groupId] || [];
    const overIndex = groupChannels.findIndex((c) => c.id === over.id);

    if (isSameGroup) {
      // Within same group - determine if dropping before or after based on indices
      const activeIndex = groupChannels.findIndex((c) => c.id === active.id);
      const position = overIndex > activeIndex ? 'after' : 'before';

      setDropIndicator({
        channelId: overChannel.id,
        position,
        groupId,
      });
    } else {
      // Cross-group move - show indicator before the target channel
      setDropIndicator({
        channelId: overChannel.id,
        position: 'before',
        groupId,
      });
    }
  };

  const handleDragEnd = (event: DragEndEvent) => {
    // Clear drag overlay state
    setActiveDragId(null);
    setDropIndicator(null);

    // Block channel reordering when not in edit mode
    if (!isEditMode) return;

    const { active, over } = event;

    if (!over || active.id === over.id) return;

    // Check if this is a group drag (not a channel drag)
    const activeIdStr = String(active.id);
    const overIdStr = String(over.id);

    if (activeIdStr.startsWith('group-') && overIdStr.startsWith('group-')) {
      // Extract group IDs
      const activeGroupId = activeIdStr.replace('group-', '');
      const overGroupId = overIdStr.replace('group-', '');

      // Don't allow reordering ungrouped
      if (activeGroupId === 'ungrouped' || overGroupId === 'ungrouped') return;

      const activeGroupNumId = parseInt(activeGroupId, 10);
      const overGroupNumId = parseInt(overGroupId, 10);

      // If groupOrder is empty, initialize it with current sorted group order
      let currentOrder = groupOrder;
      if (currentOrder.length === 0) {
        currentOrder = sortedChannelGroups.map(g => g.id);
      }

      // Find indices in current order
      const oldIndex = currentOrder.indexOf(activeGroupNumId);
      const newIndex = currentOrder.indexOf(overGroupNumId);

      if (oldIndex !== -1 && newIndex !== -1 && oldIndex !== newIndex) {
        // Calculate the new order to find the preceding group
        const newOrder = arrayMove(currentOrder, oldIndex, newIndex);
        const newPositionInOrder = newOrder.indexOf(activeGroupNumId);

        // Get the group being moved and its channels
        const movedGroup = channelGroups.find(g => g.id === activeGroupNumId);
        const movedGroupChannels = channelsByGroup[activeGroupNumId] || [];

        // Find the preceding group (if any) to calculate suggested starting number
        let precedingGroupName: string | null = null;
        let precedingGroupMaxChannel: number | null = null;
        let suggestedStartingNumber: number | null = null;

        if (newPositionInOrder > 0) {
          const precedingGroupId = newOrder[newPositionInOrder - 1];
          const precedingGroup = channelGroups.find(g => g.id === precedingGroupId);
          const precedingGroupChannels = channelsByGroup[precedingGroupId] || [];

          if (precedingGroup) {
            precedingGroupName = precedingGroup.name;

            // Find the max channel number in the preceding group
            const precedingChannelNumbers = precedingGroupChannels
              .map(ch => ch.channel_number)
              .filter((n): n is number => n !== null);

            if (precedingChannelNumbers.length > 0) {
              precedingGroupMaxChannel = Math.max(...precedingChannelNumbers);
              suggestedStartingNumber = precedingGroupMaxChannel + 1;
            }
          }
        } else {
          // First position - suggest starting at 1
          suggestedStartingNumber = 1;
        }

        // Save the move to Dispatcharr now (bead cajrr); the dialog below is
        // only for renumbering. A failed save puts the order back and closes it.
        const orderSaved = groupOrderBlockedReason === null;
        if (orderSaved) {
          void saveGroupOrder(newOrder, groupOrder).then((ok) => {
            if (!ok) handleGroupReorderCancel();
          });
        }

        // Show the group reorder modal
        setGroupReorderData({
          groupId: activeGroupNumId,
          groupName: movedGroup?.name ?? 'Unknown Group',
          channels: movedGroupChannels,
          newPosition: newPositionInOrder,
          suggestedStartingNumber,
          precedingGroupName,
          precedingGroupMaxChannel,
          orderSaved,
        });
        setGroupReorderNumberingOption('suggested');
        setGroupReorderCustomNumber(suggestedStartingNumber?.toString() ?? '');
        groupReorderModal.open();

        // Store the pending new order to apply when confirmed
        // We'll use the modal data to track this
      }
      return;
    }

    const activeChannel = localChannels.find((c) => c.id === active.id);
    if (!activeChannel) return;

    // Check if dropped on a group header (cross-group move) or on a channel in a different group
    const overId = String(over.id);
    const overChannel = localChannels.find((c) => c.id === over.id);

    // Determine if this is a cross-group move
    let isCrossGroupMove = false;
    let newGroupId: number | null = null;
    let insertAtChannelNumber: number | null = null;
    let droppedAtGroupEnd = false;

    if (overId.startsWith('group-end-')) {
      // Dropped at the end of a group
      const targetGroupIdStr = overId.replace('group-end-', '');
      newGroupId = targetGroupIdStr === 'ungrouped' ? null : parseInt(targetGroupIdStr, 10);
      droppedAtGroupEnd = true;

      // Get the target group's channels to find the last channel number
      const targetGroupChannels = newGroupId === null
        ? channelsByGroup.ungrouped || []
        : channelsByGroup[newGroupId] || [];

      if (targetGroupChannels.length > 0) {
        const lastChannel = targetGroupChannels[targetGroupChannels.length - 1];
        // For end of group, we'll insert after the last channel
        insertAtChannelNumber = lastChannel.channel_number !== null
          ? lastChannel.channel_number + 1
          : null;
      }

      // Check if it's actually a different group
      if ((newGroupId === null && activeChannel.channel_group_id !== null) ||
          (newGroupId !== null && activeChannel.channel_group_id !== newGroupId)) {
        isCrossGroupMove = true;
      }
    } else if (overId.startsWith('group-')) {
      // Dropped on a group header
      const targetGroupId = overId.replace('group-', '');
      newGroupId = targetGroupId === 'ungrouped' ? null : parseInt(targetGroupId, 10);

      // Check if it's actually a different group
      if ((newGroupId === null && activeChannel.channel_group_id !== null) ||
          (newGroupId !== null && activeChannel.channel_group_id !== newGroupId)) {
        isCrossGroupMove = true;
      }
    } else if (overChannel && overChannel.channel_group_id !== activeChannel.channel_group_id) {
      // Dropped on a channel in a different group
      isCrossGroupMove = true;
      newGroupId = overChannel.channel_group_id;
      // Use the channel number of the drop target as the suggested insertion point
      insertAtChannelNumber = overChannel.channel_number;
    }

    // Additional check: if this is a multi-selection and some selected channels are in different groups
    // than the target, treat this as a cross-group move even if the dragged channel is in the target group
    if (!isCrossGroupMove && selectedChannelIds.has(activeChannel.id) && selectedChannelIds.size > 1) {
      // Determine the effective target group (either from overChannel or group-end target)
      const effectiveTargetGroupId = overChannel?.channel_group_id ?? activeChannel.channel_group_id;
      // Check if any selected channel is in a different group than the target
      const hasChannelsFromOtherGroups = localChannels.some(
        (ch) => selectedChannelIds.has(ch.id) && ch.channel_group_id !== effectiveTargetGroupId
      );
      if (hasChannelsFromOtherGroups) {
        isCrossGroupMove = true;
        newGroupId = effectiveTargetGroupId;
        if (overChannel) {
          insertAtChannelNumber = overChannel.channel_number;
        }
      }
    }

    if (isCrossGroupMove) {
      // Collect channels to move: if the dragged channel is part of multi-selection, move all selected
      // Otherwise, just move the single dragged channel
      let channelsToMove: Channel[];
      if (selectedChannelIds.has(activeChannel.id) && selectedChannelIds.size > 1) {
        // Multi-selection: collect ALL selected channels (from any group, not just the dragged channel's group)
        // Exclude channels that are already in the target group
        channelsToMove = localChannels.filter(
          (ch) => selectedChannelIds.has(ch.id) && ch.channel_group_id !== newGroupId
        );
        // Sort by channel number for consistent ordering
        channelsToMove.sort((a, b) => (a.channel_number ?? 0) - (b.channel_number ?? 0));
      } else {
        channelsToMove = [activeChannel];
      }

      // Get the target group's name for the description
      const targetGroupName = newGroupId === null
        ? 'Uncategorized'
        : channelGroups.find((g) => g.id === newGroupId)?.name ?? 'Unknown Group';

      // Determine source group(s) - could be multiple groups in multi-select
      const sourceGroupIds = new Set(channelsToMove.map(ch => ch.channel_group_id));
      const isMultiSourceGroup = sourceGroupIds.size > 1;
      let sourceGroupName: string;
      if (isMultiSourceGroup) {
        sourceGroupName = 'multiple groups';
      } else {
        const singleSourceGroupId = channelsToMove[0]?.channel_group_id;
        sourceGroupName = singleSourceGroupId === null
          ? 'Uncategorized'
          : channelGroups.find((g) => g.id === singleSourceGroupId)?.name ?? 'Unknown Group';
      }

      // Check if target group is an auto-sync group
      const isTargetAutoSync = newGroupId !== null && autoSyncRelatedGroups.has(newGroupId);

      // Calculate channel number range in target group
      const targetGroupChannels = newGroupId === null
        ? channelsByGroup.ungrouped || []
        : channelsByGroup[newGroupId] || [];

      let minChannelInGroup: number | null = null;
      let maxChannelInGroup: number | null = null;
      let suggestedChannelNumber: number | null = null;

      if (targetGroupChannels.length > 0) {
        const channelNumbers = targetGroupChannels
          .map(ch => ch.channel_number)
          .filter((n): n is number => n !== null)
          .sort((a, b) => a - b);

        if (channelNumbers.length > 0) {
          minChannelInGroup = channelNumbers[0];
          maxChannelInGroup = channelNumbers[channelNumbers.length - 1];

          // If we dropped on a specific channel, suggest that channel's number
          // Otherwise suggest the next number after the max
          if (insertAtChannelNumber !== null) {
            suggestedChannelNumber = insertAtChannelNumber;
          } else {
            suggestedChannelNumber = maxChannelInGroup + 1;
          }
        }
      }

      // Calculate source group info for renumbering option
      // For multi-source-group moves, source renumbering is disabled (too complex)
      let sourceGroupHasGaps = false;
      let sourceGroupMinChannel: number | null = null;
      const sourceGroupId = isMultiSourceGroup ? null : (channelsToMove[0]?.channel_group_id ?? null);

      if (!isMultiSourceGroup) {
        const sourceGroupChannels = sourceGroupId === null
          ? channelsByGroup.ungrouped || []
          : channelsByGroup[sourceGroupId] || [];

        // Get channel numbers from source group (excluding channels being moved)
        const movedChannelIds = new Set(channelsToMove.map(ch => ch.id));
        const remainingSourceChannelNumbers = sourceGroupChannels
          .filter(ch => !movedChannelIds.has(ch.id))
          .map(ch => ch.channel_number)
          .filter((n): n is number => n !== null)
          .sort((a, b) => a - b);

        // Check if there will be gaps after the move
        if (remainingSourceChannelNumbers.length > 1) {
          sourceGroupMinChannel = remainingSourceChannelNumbers[0];
          // Check for gaps in the remaining channels
          for (let i = 1; i < remainingSourceChannelNumbers.length; i++) {
            if (remainingSourceChannelNumbers[i] - remainingSourceChannelNumbers[i - 1] > 1) {
              sourceGroupHasGaps = true;
              break;
            }
          }
        }
      }

      // Show the modal instead of immediately moving
      setCrossGroupMoveData({
        channels: channelsToMove,
        targetGroupId: newGroupId,
        targetGroupName,
        sourceGroupId,
        sourceGroupName,
        isTargetAutoSync,
        suggestedChannelNumber,
        minChannelInGroup,
        maxChannelInGroup,
        insertAtPosition: insertAtChannelNumber !== null,
        sourceGroupHasGaps,
        sourceGroupMinChannel,
      });
      setRenumberSourceGroup(false);  // Reset the checkbox when showing modal
      // Preselect an option that is actually RENDERED: an empty destination
      // group has no suggested number, so the suggested radio is absent and
      // defaulting to it left nothing checked (bd-gddai).
      setSelectedNumberingOption(defaultNumberingOption(suggestedChannelNumber));
      setCustomStartingNumber('');  // Clear custom number input
      crossGroupMoveModal.open();

      return;
    }

    // Otherwise, this is a within-group reorder
    // Get the group for the channels
    const groupId = activeChannel.channel_group_id ?? 'ungrouped';
    const groupChannels = channelsByGroup[groupId] || [];

    const oldIndex = groupChannels.findIndex((c) => c.id === active.id);

    // Determine the new index: either from the overChannel or end of group
    let newIndex: number;
    if (droppedAtGroupEnd) {
      // Dropped at end of same group - move to the last position
      newIndex = groupChannels.length - 1;
    } else if (overChannel) {
      newIndex = groupChannels.findIndex((c) => c.id === over.id);
    } else {
      return;
    }

    if (oldIndex === -1 || newIndex === -1) return;

    // Check if channels in this group are contiguous (each differs by 1 from the next)
    // Channels are sorted by channel_number, so we check if each consecutive pair differs by 1
    const isContiguous = groupChannels.every((ch, i) => {
      if (i === 0) return true;
      const prev = groupChannels[i - 1];
      const prevNum = prev.channel_number ?? 0;
      const currNum = ch.channel_number ?? 0;
      return currNum - prevNum === 1;
    });

    // Check if this is a multi-selection move within the same group
    const isMultiSelectMove = selectedChannelIds.has(activeChannel.id) && selectedChannelIds.size > 1;

    // Get the selected channels that are in this group, sorted by their current position
    const selectedInGroup = isMultiSelectMove
      ? groupChannels.filter((ch) => selectedChannelIds.has(ch.id))
      : [activeChannel];

    // Reorder locally for immediate feedback
    const reorderedGroup = [...groupChannels];

    if (isMultiSelectMove && selectedInGroup.length > 1) {
      // Multi-select: remove all selected channels first, then insert them at target position
      // Get indices of all selected channels (in reverse order to splice correctly)
      const selectedIndices = selectedInGroup
        .map((ch) => reorderedGroup.findIndex((c) => c.id === ch.id))
        .filter((idx) => idx !== -1)
        .sort((a, b) => b - a); // Sort descending to remove from end first

      // Remove all selected channels
      const removedChannels: Channel[] = [];
      for (const idx of selectedIndices) {
        const [removed] = reorderedGroup.splice(idx, 1);
        removedChannels.unshift(removed); // unshift to maintain original order
      }

      // Calculate the insertion index after removals
      // Count how many selected channels were before the target position
      const selectedBeforeTarget = selectedInGroup.filter((ch) => {
        const chIdx = groupChannels.findIndex((c) => c.id === ch.id);
        return chIdx < newIndex;
      }).length;

      // Adjust target index: subtract the number of selected channels that were before it
      const adjustedNewIndex = Math.min(newIndex - selectedBeforeTarget, reorderedGroup.length);

      // Insert all removed channels at the target position
      reorderedGroup.splice(adjustedNewIndex, 0, ...removedChannels);
    } else {
      // Single channel move
      const [removed] = reorderedGroup.splice(oldIndex, 1);
      reorderedGroup.splice(newIndex, 0, removed);
    }

    if (isContiguous) {
      // Channels are contiguous - renumber them sequentially
      // Use the starting number from the original group (before reorder)
      const startingNumber = groupChannels[0]?.channel_number ?? 1;

      // Calculate new numbers and auto-rename for each channel
      const channelUpdates: Array<{ id: number; newNumber: number; newName?: string; oldName: string }> = [];
      reorderedGroup.forEach((ch, index) => {
        const newNumber = startingNumber + index;
        const newName = autoRenameChannelNumber ? computeAutoRename(ch.name, ch.channel_number, newNumber) : undefined;
        channelUpdates.push({ id: ch.id, newNumber, newName, oldName: ch.name });
      });

      // Update local state immediately (with auto-renamed names)
      const updatedChannels = localChannels.map((ch) => {
        const update = channelUpdates.find((u) => u.id === ch.id);
        if (update) {
          return {
            ...ch,
            channel_number: update.newNumber,
            ...(update.newName ? { name: update.newName } : {}),
          };
        }
        return ch;
      });
      setLocalChannels(updatedChannels);

      // Stage individual updates for channels that need renaming
      if (onStageUpdateChannel) {
        // Start a batch if there are multiple updates
        if (channelUpdates.length > 1 && onStartBatch) {
          onStartBatch(`Reorder channels within group`);
        }

        for (const update of channelUpdates) {
          if (update.newName) {
            // Channel needs both number and name update
            const description = `Changed "${update.oldName}" to "${update.newName}"`;
            onStageUpdateChannel(update.id, { channel_number: update.newNumber, name: update.newName }, description);
          } else {
            // Just number update
            const ch = reorderedGroup.find((c) => c.id === update.id);
            const description = `Changed channel number from ${ch?.channel_number ?? '-'} to ${update.newNumber}`;
            onStageUpdateChannel(update.id, { channel_number: update.newNumber }, description);
          }
        }

        // End the batch
        if (channelUpdates.length > 1 && onEndBatch) {
          onEndBatch();
        }
      }
    } else {
      // Channels are NOT contiguous - insert and shift channel numbers
      // The dragged channel(s) take the target position, and channels in between shift
      // All channels must have a number, so we can safely use them

      // For multi-select, use the reorderedGroup which already has the correct order
      // and assign new channel numbers based on the new positions while preserving gaps
      if (isMultiSelectMove && selectedInGroup.length > 1) {
        // Multi-select non-contiguous: assign numbers based on new position in reorderedGroup
        // We'll use the existing channel numbers and shift as needed

        // Get channel numbers from reorderedGroup to determine new assignments
        // Find where the selected channels ended up and what numbers they should get
        // Calculate updates based on new positions
        const channelUpdates: Array<{ id: number; oldNumber: number; newNumber: number; oldName: string; newName?: string }> = [];

        // Get the existing channel numbers and their positions
        const existingNumbers = groupChannels
          .map(ch => ch.channel_number!)
          .sort((a, b) => a - b);

        // Assign numbers based on the new order in reorderedGroup
        reorderedGroup.forEach((ch, index) => {
          const oldNumber = ch.channel_number!;
          const newNumber = existingNumbers[index];

          if (oldNumber !== newNumber) {
            const newName = autoRenameChannelNumber ? computeAutoRename(ch.name, oldNumber, newNumber) : undefined;
            channelUpdates.push({
              id: ch.id,
              oldNumber,
              newNumber,
              oldName: ch.name,
              newName,
            });
          }
        });

        // Update local state with new numbers and names
        const updatedChannels = localChannels.map((ch) => {
          const update = channelUpdates.find((u) => u.id === ch.id);
          if (update) {
            return {
              ...ch,
              channel_number: update.newNumber,
              ...(update.newName ? { name: update.newName } : {}),
            };
          }
          return ch;
        });
        setLocalChannels(updatedChannels);

        // Stage updates for all affected channels
        if (onStageUpdateChannel) {
          if (channelUpdates.length > 1 && onStartBatch) {
            onStartBatch(`Move ${selectedInGroup.length} channels`);
          }

          for (const update of channelUpdates) {
            const updateData: { channel_number: number; name?: string } = { channel_number: update.newNumber };
            let description: string;

            if (update.newName) {
              updateData.name = update.newName;
              description = `Changed "${update.oldName}" to "${update.newName}"`;
            } else {
              description = `Changed channel number from ${update.oldNumber} to ${update.newNumber}`;
            }

            onStageUpdateChannel(update.id, updateData, description);
          }

          if (channelUpdates.length > 1 && onEndBatch) {
            onEndBatch();
          }
        }
        return;
      }

      // Single channel move in non-contiguous group
      const activeNum = activeChannel.channel_number!;

      // For group end drop, use the last channel's number + 1
      // Otherwise use the overChannel's number
      let overNum: number;
      if (droppedAtGroupEnd) {
        const lastChannel = groupChannels[groupChannels.length - 1];
        overNum = (lastChannel?.channel_number ?? 0) + 1;
      } else if (overChannel) {
        overNum = overChannel.channel_number!;
      } else {
        return;
      }

      // Determine direction and range
      const movingDown = overNum > activeNum;
      const minNum = Math.min(activeNum, overNum);
      const maxNum = Math.max(activeNum, overNum);

      // Get all channels in this group that are within the affected range
      // All channels must have a number
      const affectedChannels = groupChannels.filter((ch) => {
        const num = ch.channel_number!;
        return num >= minNum && num <= maxNum;
      });

      // Calculate new numbers for each affected channel
      const channelUpdates: Array<{ id: number; oldNumber: number; newNumber: number; oldName: string; newName?: string }> = [];

      for (const ch of affectedChannels) {
        const chNum = ch.channel_number!;
        let newNumber: number;

        if (ch.id === activeChannel.id) {
          // The dragged channel moves to the target position
          newNumber = overNum;
        } else if (movingDown) {
          // Moving down: channels in range shift up by 1 (toward smaller numbers)
          newNumber = chNum - 1;
        } else {
          // Moving up: channels in range shift down by 1 (toward larger numbers)
          newNumber = chNum + 1;
        }

        const newName = autoRenameChannelNumber ? computeAutoRename(ch.name, chNum, newNumber) : undefined;
        channelUpdates.push({
          id: ch.id,
          oldNumber: chNum,
          newNumber,
          oldName: ch.name,
          newName,
        });
      }

      // Update local state with new numbers and names
      const updatedChannels = localChannels.map((ch) => {
        const update = channelUpdates.find((u) => u.id === ch.id);
        if (update) {
          return {
            ...ch,
            channel_number: update.newNumber,
            ...(update.newName ? { name: update.newName } : {}),
          };
        }
        return ch;
      });
      setLocalChannels(updatedChannels);

      // Stage updates for all affected channels
      if (onStageUpdateChannel) {
        // Start a batch if there are multiple updates
        if (channelUpdates.length > 1 && onStartBatch) {
          onStartBatch(`Move channel and shift others`);
        }

        for (const update of channelUpdates) {
          const updateData: { channel_number: number; name?: string } = { channel_number: update.newNumber };
          let description: string;

          if (update.newName) {
            updateData.name = update.newName;
            description = `Changed "${update.oldName}" to "${update.newName}"`;
          } else {
            description = `Changed channel number from ${update.oldNumber} to ${update.newNumber}`;
          }

          onStageUpdateChannel(update.id, updateData, description);
        }

        // End the batch
        if (channelUpdates.length > 1 && onEndBatch) {
          onEndBatch();
        }
      }
    }
  };

  // Renumber start fields, resolved once each (bead
  // enhancedchannelmanager-j3pyx). `...StartNumber` is the number the operation
  // will use, `null` when there is nothing usable; `...StartError` is the
  // sentence to show under the input, `null` while the field is empty or
  // acceptable. Preview strings, `disabled` expressions and the confirm
  // handlers all read these, so none of them can disagree with the others.
  const groupReorderCustomStartNumber = renumberStartValue(groupReorderCustomNumber);
  const groupReorderCustomStartError = wholeChannelNumberInputError(groupReorderCustomNumber);
  const sortRenumberStartNumber = renumberStartValue(sortRenumberStartingNumber);
  const sortRenumberStartError = wholeChannelNumberInputError(sortRenumberStartingNumber);
  const massRenumberStartNumber = renumberStartValue(massRenumberStartingNumber);
  const massRenumberStartError = wholeChannelNumberInputError(massRenumberStartingNumber);
  const renumberAllStartNumber = renumberStartValue(renumberAllStartingNumber);
  const renumberAllStartError = wholeChannelNumberInputError(renumberAllStartingNumber);

  /**
   * The per-group override each Renumber All group carries, or `null` for a
   * group with no override. A group whose entry is out of contract maps to an
   * error rather than to a number, so a typed `1.5` there is refused with the
   * same sentence instead of starting that group's run at `1`.
   */
  const renumberAllOverrideErrors = useMemo(() => {
    const errors = new Map<string, string>();
    for (const [key, value] of Object.entries(renumberAllGroupOverrides)) {
      const message = wholeChannelNumberInputError(value);
      if (message) errors.set(key, message);
    }
    return errors;
  }, [renumberAllGroupOverrides]);

  // Handle group reorder confirmation
  const handleGroupReorderConfirm = () => {
    if (!groupReorderData) return;
    // Refuse before anything is applied, so a rejected start number cannot
    // leave the group reordered but not renumbered. The Confirm button is
    // disabled in this state, so this is the second lock on the same door
    // (bead enhancedchannelmanager-j3pyx).
    if (groupReorderNumberingOption === 'custom' && groupReorderCustomStartNumber === null) return;

    const { groupId, channels, newPosition } = groupReorderData;

    // Whether the requested run can exist is decided BEFORE the reorder is
    // applied (bead enhancedchannelmanager-ic884.5). Checking it later would
    // leave the group moved but not renumbered, which is the partial state the
    // guard above already exists to prevent for a refused start number.
    if (groupReorderNumberingOption !== 'keep' && channels.length > 0) {
      const plannedStart =
        groupReorderNumberingOption === 'custom'
          ? (groupReorderCustomStartNumber as number)
          : groupReorderData.suggestedStartingNumber ?? 1;
      if (refuseUnnumberableRange(plannedStart, channels.length, 'Reorder Group')) return;
    }

    // First, apply the group reorder
    let currentOrder = groupOrder;
    if (currentOrder.length === 0) {
      currentOrder = sortedChannelGroups.map(g => g.id);
    }

    const oldIndex = currentOrder.indexOf(groupId);
    if (oldIndex !== -1) {
      // We need to calculate the new order based on newPosition
      // Remove from old position
      const withoutGroup = currentOrder.filter(id => id !== groupId);
      // Insert at new position
      const newOrder = [
        ...withoutGroup.slice(0, newPosition),
        groupId,
        ...withoutGroup.slice(newPosition),
      ];
      setGroupOrder(newOrder);
    }

    // Then, renumber channels if requested
    if (groupReorderNumberingOption !== 'keep' && channels.length > 0) {
      let startingNumber: number;

      if (groupReorderNumberingOption === 'custom') {
        // Non-null: the guard at the top of this handler already refused the
        // alternative. It used to fall back to the suggestion when `parseInt`
        // returned NaN, which renumbered from a number nobody typed.
        startingNumber = groupReorderCustomStartNumber as number;
      } else {
        startingNumber = groupReorderData.suggestedStartingNumber ?? 1;
      }

      // Use batch operation for renumbering
      onStartBatch?.(`Renumber "${groupReorderData.groupName}" starting at ${startingNumber}`);

      // Same automatic rename as every other renumber path
      // (bead enhancedchannelmanager-v3wr1).
      for (const { channelId, updates, description } of groupRenumberUpdates(
        channels, startingNumber, autoRenameChannelNumber,
      )) {
        onStageUpdateChannel?.(channelId, updates, description);
      }

      onEndBatch?.();
    }

    // Close modal and reset state
    groupReorderModal.close();
    setGroupReorderData(null);
    setGroupReorderNumberingOption('suggested');
    setGroupReorderCustomNumber('');
  };

  // Handle group reorder cancel
  const handleGroupReorderCancel = () => {
    groupReorderModal.close();
    setGroupReorderData(null);
    setGroupReorderNumberingOption('suggested');
    setGroupReorderCustomNumber('');
  };

  // Handle cross-group move confirmation (supports multiple channels)
  const handleCrossGroupMoveConfirm = (keepChannelNumber: boolean, startingChannelNumber?: number, shouldRenumberSource?: boolean) => {
    if (!crossGroupMoveData) return;

    const { channels: channelsToMove, targetGroupId, targetGroupName, sourceGroupId, sourceGroupName, sourceGroupMinChannel } = crossGroupMoveData;

    // Build updates for moved channels
    const channelUpdates: Array<{
      channel: Channel;
      finalChannelNumber: number | null;
      finalName: string;
    }> = [];

    // Build updates for existing channels that need to be shifted out of the way
    const shiftUpdates: Array<{
      channel: Channel;
      finalChannelNumber: number;
      finalName: string;
    }> = [];

    // Build updates for source group renumbering
    const sourceRenumberUpdates: Array<{
      channel: Channel;
      finalChannelNumber: number;
      finalName: string;
    }> = [];

    // Check if we need to shift existing channels to avoid duplicates.
    // This applies when assigning new numbers (not keeping current).
    //
    // Occupancy is read across the whole staged lineup, not just the target
    // group: channel numbers are global, so shifting the target group's tail
    // used to push it silently onto the next group's numbers. The channels
    // being moved vacate their own numbers as part of this same operation, so
    // they are excluded from occupancy (beads enhancedchannelmanager-nzwtw,
    // enhancedchannelmanager-i85dg).
    if (!keepChannelNumber && startingChannelNumber !== undefined) {
      const shiftPlan = planChannelNumberShift({
        channels: localChannels,
        startingNumber: startingChannelNumber,
        count: channelsToMove.length,
        excludeIds: channelsToMove.map((ch) => ch.id),
      });

      for (const { channel, toNumber } of shiftPlan.shifts) {
        let finalName = channel.name;

        // Apply auto-rename if enabled
        if (autoRenameChannelNumber) {
          const newName = computeAutoRename(channel.name, channel.channel_number, toNumber);
          if (newName) {
            finalName = newName;
          }
        }

        shiftUpdates.push({ channel, finalChannelNumber: toNumber, finalName });
      }
    }

    channelsToMove.forEach((channel, index) => {
      // Determine the final channel number
      let finalChannelNumber = channel.channel_number;
      if (!keepChannelNumber && startingChannelNumber !== undefined) {
        // Assign sequential numbers starting from the suggested number
        finalChannelNumber = startingChannelNumber + index;
      }

      // Check if auto-rename applies when changing channel number
      let finalName = channel.name;
      if (autoRenameChannelNumber && !keepChannelNumber && finalChannelNumber !== null && finalChannelNumber !== channel.channel_number) {
        const newName = computeAutoRename(channel.name, channel.channel_number, finalChannelNumber);
        if (newName) {
          finalName = newName;
        }
      }

      channelUpdates.push({ channel, finalChannelNumber, finalName });
    });

    // Handle source group renumbering (close gaps).
    //
    // This runs LAST and against the numbers the two phases above have already
    // claimed, because it used to run against `localChannels` alone and so
    // could not see them. Moving channel 15 out to a custom number 11, with 10
    // and 30 left behind, compacted 30 onto 11 as well: a duplicate produced
    // two phases after a planner whose whole purpose is to prevent them
    // (bead enhancedchannelmanager-i85dg, Codex pre-merge review).
    //
    // The push-down plan and this compaction are separate operations. One
    // makes room at an insertion point, the other closes holes in a group, so
    // they are not merged into one planner; `utils/channelNumberShift.ts`
    // deliberately knows nothing about groups. They share the thing that made
    // them collide instead: one occupancy set, which this phase reads and
    // extends as it allocates, so the second phase cannot land on the first.
    if (shouldRenumberSource && sourceGroupMinChannel !== null) {
      const movedChannelIds = new Set(channelsToMove.map(ch => ch.id));
      // A channel the push-down has already moved keeps that number. It was
      // chosen to keep the insert collision-free, so this phase allocates
      // around it rather than handing the same channel a second, different
      // number, which also staged two conflicting updates for one channel.
      const shiftedChannelIds = new Set(shiftUpdates.map(u => u.channel.id));

      const remainingSourceChannels = localChannels
        .filter((ch) => {
          if (movedChannelIds.has(ch.id) || shiftedChannelIds.has(ch.id)) return false;
          if (sourceGroupId === null) {
            return ch.channel_group_id === null;
          }
          return ch.channel_group_id === sourceGroupId;
        })
        .filter(ch => ch.channel_number !== null)
        .sort((a, b) => (a.channel_number ?? 0) - (b.channel_number ?? 0));

      const renumberedIds = new Set(remainingSourceChannels.map(ch => ch.id));
      const movedFinalNumbers = new Map(channelUpdates.map(u => [u.channel.id, u.finalChannelNumber]));
      const shiftedFinalNumbers = new Map(shiftUpdates.map(u => [u.channel.id, u.finalChannelNumber]));

      // Every number that will be occupied once the move and the push-down are
      // applied, minus the ones this phase is about to reassign.
      const claimedSlots = new Set<number>();
      for (const ch of localChannels) {
        if (renumberedIds.has(ch.id)) continue;
        const finalNumber = movedFinalNumbers.has(ch.id)
          ? movedFinalNumbers.get(ch.id) as number | null
          : shiftedFinalNumbers.get(ch.id) ?? ch.channel_number;
        if (finalNumber !== null) claimedSlots.add(channelNumberSlot(finalNumber));
      }

      // Compact from the source group's original minimum, skipping anything
      // already claimed. Ascending order is preserved, so the gap close never
      // reorders the channels it leaves behind.
      let nextNumber = sourceGroupMinChannel;
      for (const channel of remainingSourceChannels) {
        while (claimedSlots.has(channelNumberSlot(nextNumber))) nextNumber += 1;
        const newNumber = nextNumber;
        claimedSlots.add(channelNumberSlot(newNumber));
        nextNumber += 1;

        if (newNumber !== channel.channel_number) {
          let finalName = channel.name;
          if (autoRenameChannelNumber) {
            const newName = computeAutoRename(channel.name, channel.channel_number, newNumber);
            if (newName) {
              finalName = newName;
            }
          }
          sourceRenumberUpdates.push({ channel, finalChannelNumber: newNumber, finalName });
        }
      }
    }

    // Update local state immediately (moved, shifted, and source-renumbered channels)
    const updatedChannels = localChannels.map((ch) => {
      // Check if this is a moved channel
      const moveUpdate = channelUpdates.find((u) => u.channel.id === ch.id);
      if (moveUpdate) {
        return {
          ...ch,
          channel_group_id: targetGroupId,
          channel_number: moveUpdate.finalChannelNumber,
          name: moveUpdate.finalName,
        };
      }

      // Check if this is a shifted channel (target group)
      const shiftUpdate = shiftUpdates.find((u) => u.channel.id === ch.id);
      if (shiftUpdate) {
        return {
          ...ch,
          channel_number: shiftUpdate.finalChannelNumber,
          name: shiftUpdate.finalName,
        };
      }

      // Check if this is a source group renumbered channel
      const sourceUpdate = sourceRenumberUpdates.find((u) => u.channel.id === ch.id);
      if (sourceUpdate) {
        return {
          ...ch,
          channel_number: sourceUpdate.finalChannelNumber,
          name: sourceUpdate.finalName,
        };
      }

      return ch;
    });
    setLocalChannels(updatedChannels);

    // Stage the changes in separate batches for each logical phase:
    // 1. Move channels to target group (with new numbers if applicable)
    // 2. Shift existing channels in target group (if inserting at position)
    // 3. Renumber remaining channels in source group (if closing gaps)
    if (onStageUpdateChannel) {
      const channelNames = channelsToMove.length <= 3
        ? channelsToMove.map(ch => ch.name).join(', ')
        : `${channelsToMove.length} channels`;

      // Batch 1: Move the channels to target group
      if (channelUpdates.length > 1 && onStartBatch) {
        onStartBatch(`Move ${channelNames} to "${targetGroupName}"`);
      }

      for (const update of channelUpdates) {
        const { channel, finalChannelNumber, finalName } = update;
        const updates: Partial<Channel> = { channel_group_id: targetGroupId };
        let description = `Moved "${channel.name}" from "${sourceGroupName}" to "${targetGroupName}"`;

        if (!keepChannelNumber && finalChannelNumber !== null && finalChannelNumber !== channel.channel_number) {
          updates.channel_number = finalChannelNumber;
          description += ` (channel ${channel.channel_number ?? '-'} → ${finalChannelNumber})`;

          // Include name update if auto-rename applied
          if (finalName !== channel.name) {
            updates.name = finalName;
            description += `, renamed to "${finalName}"`;
          }
        }

        onStageUpdateChannel(channel.id, updates, description);
      }

      if (channelUpdates.length > 1 && onEndBatch) {
        onEndBatch();
      }

      // Batch 2: Shift existing channels in target group
      if (shiftUpdates.length > 0) {
        if (shiftUpdates.length > 1 && onStartBatch) {
          onStartBatch(`Shift ${shiftUpdates.length} channels in "${targetGroupName}"`);
        }

        for (const update of shiftUpdates) {
          const { channel, finalChannelNumber, finalName } = update;
          const updates: Partial<Channel> = { channel_number: finalChannelNumber };
          let description = `Shifted "${channel.name}" from channel ${channel.channel_number} to ${finalChannelNumber}`;

          if (finalName !== channel.name) {
            updates.name = finalName;
            description += `, renamed to "${finalName}"`;
          }

          onStageUpdateChannel(channel.id, updates, description);
        }

        if (shiftUpdates.length > 1 && onEndBatch) {
          onEndBatch();
        }
      }

      // Batch 3: Renumber remaining channels in source group
      if (sourceRenumberUpdates.length > 0) {
        if (sourceRenumberUpdates.length > 1 && onStartBatch) {
          onStartBatch(`Renumber ${sourceRenumberUpdates.length} channels in "${sourceGroupName}"`);
        }

        for (const update of sourceRenumberUpdates) {
          const { channel, finalChannelNumber, finalName } = update;
          const updates: Partial<Channel> = { channel_number: finalChannelNumber };
          let description = `Renumbered "${channel.name}" in "${sourceGroupName}" from ${channel.channel_number} to ${finalChannelNumber}`;

          if (finalName !== channel.name) {
            updates.name = finalName;
            description += `, renamed to "${finalName}"`;
          }

          onStageUpdateChannel(channel.id, updates, description);
        }

        if (sourceRenumberUpdates.length > 1 && onEndBatch) {
          onEndBatch();
        }
      }
    }

    // Clear multi-selection after move
    if (onClearChannelSelection) {
      onClearChannelSelection();
    }

    // Close modal
    crossGroupMoveModal.close();
    setCrossGroupMoveData(null);
  };

  const handleCrossGroupMoveCancel = () => {
    crossGroupMoveModal.close();
    setCrossGroupMoveData(null);
    setCustomStartingNumber('');
  };

  // What the Move button would do with the numbering currently selected.
  // Drives both `disabled` and the click handler so the two cannot disagree.
  const moveNumbering: MoveNumberingResolution | null = crossGroupMoveData
    ? resolveMoveNumbering(
      selectedNumberingOption,
      crossGroupMoveData.suggestedChannelNumber,
      customStartingNumber
    )
    : null;

  // Handle the Move button click based on selected option
  const handleMoveButtonClick = () => {
    if (!crossGroupMoveData || !moveNumbering) return;

    if (!moveNumbering.ok) {
      // Unreachable while the button is correctly disabled; kept so a future
      // regression surfaces as a message rather than a dead click.
      notifications.warning(moveNumbering.reason, 'Move Channel');
      return;
    }

    handleCrossGroupMoveConfirm(
      moveNumbering.keepCurrentNumbers,
      moveNumbering.startingNumber,
      renumberSourceGroup
    );
  };

  // Compute conflicts for cross-group move based on selected numbering option
  const getMoveConflicts = useMemo(() => {
    if (!crossGroupMoveData) return { hasConflicts: false, conflicts: [], startNumber: 0 };

    const { channels: channelsToMove, targetGroupId } = crossGroupMoveData;

    // Get the starting number based on selected option
    let startNumber: number | null = null;
    if (selectedNumberingOption === 'keep') {
      // When keeping numbers, check each channel individually for conflicts
      const keptNumbers = channelsToMove.map(ch => ch.channel_number).filter((n): n is number => n !== null);
      if (keptNumbers.length === 0) return { hasConflicts: false, conflicts: [], startNumber: 0 };

      // Get existing channels in target group (excluding the ones being moved)
      const movedIds = new Set(channelsToMove.map(ch => ch.id));
      const targetGroupChannels = localChannels.filter(ch => {
        if (movedIds.has(ch.id)) return false;
        if (targetGroupId === null) return ch.channel_group_id === null;
        return ch.channel_group_id === targetGroupId;
      });

      // Find conflicts for "keep current" option
      const conflicts = targetGroupChannels.filter(ch =>
        ch.channel_number !== null && keptNumbers.includes(ch.channel_number)
      ).sort((a, b) => (a.channel_number ?? 0) - (b.channel_number ?? 0));

      return { hasConflicts: conflicts.length > 0, conflicts, startNumber: null };
    } else if (selectedNumberingOption === 'suggested') {
      startNumber = crossGroupMoveData.suggestedChannelNumber;
    } else if (selectedNumberingOption === 'custom') {
      // Read through the same rule the Move button resolves on, so the conflict
      // list cannot be computed from a truncated `1.5` while the button is
      // refusing that very value (bead enhancedchannelmanager-j3pyx).
      startNumber = renumberStartValue(customStartingNumber);
    }

    if (startNumber === null) return { hasConflicts: false, conflicts: [], startNumber: 0 };

    // Get existing channels in target group (excluding the ones being moved)
    const movedIds = new Set(channelsToMove.map(ch => ch.id));
    const targetGroupChannels = localChannels.filter(ch => {
      if (movedIds.has(ch.id)) return false;
      if (targetGroupId === null) return ch.channel_group_id === null;
      return ch.channel_group_id === targetGroupId;
    });

    // Calculate the range of numbers that will be used
    const endNumber = startNumber + channelsToMove.length - 1;

    // Find channels with numbers in this range
    const conflicts = targetGroupChannels.filter(ch =>
      ch.channel_number !== null &&
      ch.channel_number >= startNumber! &&
      ch.channel_number <= endNumber
    ).sort((a, b) => (a.channel_number ?? 0) - (b.channel_number ?? 0));

    return { hasConflicts: conflicts.length > 0, conflicts, startNumber };
  }, [crossGroupMoveData, selectedNumberingOption, customStartingNumber, localChannels]);

  // Check if Move button should be enabled. Enabled means "clicking this
  // performs the move" — never "looks live but no-ops" (bd-gddai).
  const isMoveButtonEnabled = () => moveNumbering?.ok === true;

  // Sort & Renumber handlers
  const handleOpenSortRenumber = (groupId: number | 'ungrouped', groupName: string, groupChannels: Channel[]) => {
    const channelNumbers = groupChannels
      .map((ch) => ch.channel_number)
      .filter((n): n is number => n !== null);
    const minNumber = channelNumbers.length > 0 ? Math.min(...channelNumbers) : null;

    setSortRenumberData({
      groupId,
      groupName,
      channels: groupChannels,
      currentMinNumber: minNumber,
    });
    setSortRenumberStartingNumber(minNumber !== null ? String(minNumber) : '1');
    sortRenumberModal.open();
  };

  const handleSortRenumberCancel = () => {
    sortRenumberModal.close();
    setSortRenumberData(null);
    setSortRenumberStartingNumber('');
    setSortStripNumbers(true);
    setSortIgnoreCountry(false);
    setSortRenumberOrder('asc');
  };

  const handleSortRenumberConfirm = () => {
    if (!sortRenumberData || !onStageUpdateChannel) return;

    const startingNumber = sortRenumberStartNumber;
    if (startingNumber === null) return;
    if (refuseUnnumberableRange(startingNumber, sortRenumberData.channels.length, 'Sort and Renumber')) {
      return;
    }

    // Sort channels alphabetically by name (case-insensitive, natural sort
    // for numbers), applying the same optional transforms + order as the
    // sort_group pipeline action (backend/channel_pipeline_sort.py) —
    // shared semantics live in utils/channelSort.ts.
    const sortedChannels = [...sortRenumberData.channels].sort((a, b) =>
      compareChannelNames(a.name, b.name, {
        stripNumbers: sortStripNumbers,
        ignoreCountry: sortIgnoreCountry,
        order: sortRenumberOrder,
      })
    );

    // Start a batch for the entire operation
    if (sortedChannels.length > 1 && onStartBatch) {
      onStartBatch(`Sort and renumber ${sortedChannels.length} channels in "${sortRenumberData.groupName}"`);
    }

    // Renumber each channel
    sortedChannels.forEach((channel, index) => {
      const newNumber = startingNumber + index;
      if (channel.channel_number !== newNumber) {
        // Apply auto-rename if enabled in dialog
        const updates: Partial<Channel> = { channel_number: newNumber };
        if (sortRenumberUpdateNames && channel.channel_number !== null) {
          const newName = computeAutoRename(channel.name, channel.channel_number, newNumber);
          if (newName && newName !== channel.name) {
            updates.name = newName;
          }
        }
        const description = updates.name
          ? `Renumber and rename "${channel.name}" to ch.${newNumber} "${updates.name}"`
          : `Renumber "${channel.name}" to ch.${newNumber}`;
        onStageUpdateChannel(channel.id, updates, description);
      }
    });

    if (sortedChannels.length > 1 && onEndBatch) {
      onEndBatch();
    }

    // Close modal
    sortRenumberModal.close();
    setSortRenumberData(null);
    setSortRenumberStartingNumber('');
    setSortStripNumbers(true);
    setSortIgnoreCountry(false);
    setSortRenumberUpdateNames(true);
  };

  // Mass Renumber handlers
  const handleMassRenumberClick = () => {
    // Get selected channels, sorted by current channel number
    const channelsToRenumber = localChannels
      .filter(ch => selectedChannelIds.has(ch.id))
      .sort((a, b) => (a.channel_number ?? 9999) - (b.channel_number ?? 9999));

    if (channelsToRenumber.length === 0) return;

    // Default starting number: minimum of selected channel numbers, or 1
    const minNumber = channelsToRenumber
      .map(ch => ch.channel_number)
      .filter((n): n is number => n !== null)
      .sort((a, b) => a - b)[0] ?? 1;

    setMassRenumberChannels(channelsToRenumber);
    setMassRenumberStartingNumber(String(minNumber));
    massRenumberModal.open();
  };

  // Calculate conflicts for mass renumber
  const getMassRenumberConflicts = useMemo(() => {
    if (!massRenumberModal.isOpen || massRenumberChannels.length === 0) {
      return { hasConflicts: false, conflicts: [] as Channel[], shiftRequired: 0 };
    }

    const startNum = massRenumberStartNumber;
    if (startNum === null) {
      return { hasConflicts: false, conflicts: [] as Channel[], shiftRequired: 0 };
    }

    const endNum = startNum + massRenumberChannels.length - 1;
    const renumberingIds = massRenumberChannels.map(ch => ch.id);

    // Every channel NOT being renumbered that holds one of the numbers the run
    // lands on, compared on canonical slots: a raw `>= start && <= end` missed
    // an off-grid 31.04 or 30.96 sharing 31's slot (review N1, bead v3wr1).
    // `runNumbers` is bounded: the start passed the whole-number rule and the
    // run is the selection's length.
    const runNumbers = massRenumberChannels.map((_, index) => startNum + index);
    const conflicts = channelsHoldingAnyNumber(localChannels, runNumbers, renumberingIds)
      .sort((a, b) => (a.channel_number ?? 0) - (b.channel_number ?? 0));

    // Calculate how much to shift: move conflicting channels past the end of renumbered range
    const shiftRequired = conflicts.length > 0 ? endNum - (conflicts[0].channel_number ?? 0) + 1 : 0;

    return { hasConflicts: conflicts.length > 0, conflicts, shiftRequired };
  }, [massRenumberModal.isOpen, massRenumberChannels, massRenumberStartNumber, localChannels]);

  // Renumber All Groups preview memo
  const renumberAllGroupsPreview = useMemo(() => {
    if (!renumberAllGroupsModal.isOpen) {
      return { groups: [] as { key: string; name: string; count: number; from: number; to: number; hasOverride: boolean }[], totalChannels: 0 };
    }

    const startNum = renumberAllStartNumber;
    if (startNum === null) {
      return { groups: [] as { key: string; name: string; count: number; from: number; to: number; hasOverride: boolean }[], totalChannels: 0 };
    }

    // Build channel lists per group from localChannels (unfiltered), sorted by current channel_number
    const channelsByGroupId: Record<string, Channel[]> = {};
    localChannels.forEach(ch => {
      const key = ch.channel_group_id !== null ? String(ch.channel_group_id) : 'ungrouped';
      if (!channelsByGroupId[key]) channelsByGroupId[key] = [];
      channelsByGroupId[key].push(ch);
    });
    // Sort channels within each group by channel_number
    Object.values(channelsByGroupId).forEach(arr =>
      arr.sort((a, b) => (a.channel_number ?? 9999) - (b.channel_number ?? 9999))
    );

    // Collect group keys in order
    const groupEntries: { key: string; name: string; channels: Channel[] }[] = [];
    for (const group of sortedChannelGroups) {
      if (autoSyncRelatedGroups.has(group.id)) continue;
      const chs = channelsByGroupId[String(group.id)];
      if (!chs || chs.length === 0) continue;
      groupEntries.push({ key: String(group.id), name: group.name, channels: chs });
    }
    const ungrouped = channelsByGroupId['ungrouped'];
    if (ungrouped && ungrouped.length > 0) {
      groupEntries.push({ key: 'ungrouped', name: 'Ungrouped', channels: ungrouped });
    }

    // Compute per-group ranges respecting overrides
    const groups: { key: string; name: string; count: number; from: number; to: number; hasOverride: boolean }[] = [];
    let currentNum = startNum;

    for (const entry of groupEntries) {
      // A per-group override is a renumber start of its own, so it is held to
      // the same whole-number rule. An override the rule refuses shows its
      // message in place of this group's range and blocks the Renumber All
      // button, rather than being truncated (bead enhancedchannelmanager-j3pyx).
      const overrideNum = renumberStartValue(renumberAllGroupOverrides[entry.key] ?? '');
      const hasOverride = overrideNum !== null;
      const groupStart = hasOverride ? overrideNum : currentNum;
      groups.push({ key: entry.key, name: entry.name, count: entry.channels.length, from: groupStart, to: groupStart + entry.channels.length - 1, hasOverride });
      currentNum = groupStart + entry.channels.length;
    }

    const totalChannels = groupEntries.reduce((sum, e) => sum + e.channels.length, 0);
    return { groups, totalChannels };
  }, [renumberAllGroupsModal.isOpen, renumberAllStartNumber, renumberAllGroupOverrides, localChannels, sortedChannelGroups, autoSyncRelatedGroups]);

  const handleRenumberAllGroupsConfirm = () => {
    if (!onStageUpdateChannel) return;

    const startNum = renumberAllStartNumber;
    if (startNum === null) return;
    // An override the whole-number rule refuses would otherwise be dropped and
    // the group renumbered from the running position instead: a number the
    // operator did not ask for (bead enhancedchannelmanager-j3pyx). The
    // Renumber All button is disabled in this state.
    if (renumberAllOverrideErrors.size > 0) return;

    // Build channel lists per group from localChannels (unfiltered)
    const channelsByGroupId: Record<string, Channel[]> = {};
    localChannels.forEach(ch => {
      const key = ch.channel_group_id !== null ? String(ch.channel_group_id) : 'ungrouped';
      if (!channelsByGroupId[key]) channelsByGroupId[key] = [];
      channelsByGroupId[key].push(ch);
    });
    Object.values(channelsByGroupId).forEach(arr =>
      arr.sort((a, b) => (a.channel_number ?? 9999) - (b.channel_number ?? 9999))
    );

    // Collect group entries in order
    const groupEntries: { key: string; channels: Channel[] }[] = [];
    for (const group of sortedChannelGroups) {
      if (autoSyncRelatedGroups.has(group.id)) continue;
      const chs = channelsByGroupId[String(group.id)];
      if (chs && chs.length > 0) groupEntries.push({ key: String(group.id), channels: chs });
    }
    const ungrouped = channelsByGroupId['ungrouped'];
    if (ungrouped && ungrouped.length > 0) groupEntries.push({ key: 'ungrouped', channels: ungrouped });

    if (groupEntries.length === 0) return;

    // Every group's run is checked BEFORE any of them is staged, so a run that
    // cannot exist refuses the whole action rather than renumbering the groups
    // ahead of it and stopping (bead enhancedchannelmanager-ic884.5). The walk
    // mirrors the staging loop below exactly, overrides included, so the two
    // cannot disagree about where a group starts.
    let checkNum = startNum;
    for (const entry of groupEntries) {
      const overrideNum = renumberStartValue(renumberAllGroupOverrides[entry.key] ?? '');
      if (overrideNum !== null) checkNum = overrideNum;
      if (refuseUnnumberableRange(checkNum, entry.channels.length, 'Renumber All Groups')) return;
      checkNum += entry.channels.length;
    }

    // Start batch for single undo
    if (onStartBatch) {
      onStartBatch(`Renumber all groups: channels across ${groupEntries.length} groups`);
    }

    let currentNum = startNum;
    for (const entry of groupEntries) {
      // Check for per-group override. Read through the same rule the preview
      // and the button use, so what runs is what was previewed.
      const overrideNum = renumberStartValue(renumberAllGroupOverrides[entry.key] ?? '');
      if (overrideNum !== null) {
        currentNum = overrideNum;
      }

      for (const channel of entry.channels) {
        const newNumber = currentNum;
        currentNum++;
        if (channel.channel_number === newNumber) continue;

        const updates: Partial<Channel> = { channel_number: newNumber };

        if (renumberAllUpdateNames && channel.channel_number !== null) {
          const newName = computeAutoRename(channel.name, channel.channel_number, newNumber);
          if (newName && newName !== channel.name) {
            updates.name = newName;
          }
        }

        const description = updates.name
          ? `Renumber "${channel.name}" → "${updates.name}" to ch.${newNumber}`
          : `Renumber ch.${channel.channel_number ?? '?'} → ${newNumber}`;
        onStageUpdateChannel(channel.id, updates, description);
      }
    }

    if (onEndBatch) {
      onEndBatch();
    }

    renumberAllGroupsModal.close();
    setRenumberAllStartingNumber('1');
    setRenumberAllUpdateNames(true);
    setRenumberAllGroupOverrides({});
  };

  const handleMassRenumberConfirm = (shiftConflicts: boolean) => {
    if (!onStageUpdateChannel || massRenumberChannels.length === 0) return;

    const startNum = massRenumberStartNumber;
    if (startNum === null) return;

    const { conflicts } = getMassRenumberConflicts;
    const endNum = startNum + massRenumberChannels.length - 1;

    // Where each displaced channel goes, decided before anything is staged.
    // Only numbers no other channel holds (bead enhancedchannelmanager-v3wr1):
    // `endNum + 1` and upward used to be taken blind, so a routine renumber
    // could put a displaced channel on top of one nobody selected, and the
    // operator met that duplicate at Apply as a refused commit. A number the
    // selection or another displaced channel is vacating is free.
    const shiftTargets = shiftConflicts && conflicts.length > 0
      ? freeChannelNumbersFrom(
          localChannels,
          endNum + 1,
          conflicts.length,
          [...massRenumberChannels, ...conflicts].map(ch => ch.id),
        )
      : [];
    if (shiftTargets === null) {
      notifications.error(CHANNEL_NUMBER_RANGE_RULE_MESSAGE, 'Cannot Renumber');
      return;
    }

    // The run is the selection plus, when conflicts are shifted, the numbers
    // they land on past its far end — so the last number this operation can
    // reach is the highest shift target, or the range's own end.
    const lastNum = shiftTargets.length > 0 ? shiftTargets[shiftTargets.length - 1] : endNum;
    if (refuseUnnumberableRange(startNum, lastNum - startNum + 1, 'Renumber')) {
      return;
    }

    // Start batch
    if ((massRenumberChannels.length + (shiftConflicts ? conflicts.length : 0)) > 1 && onStartBatch) {
      onStartBatch(`Renumber ${massRenumberChannels.length} channel${massRenumberChannels.length !== 1 ? 's' : ''} starting at ${startNum}`);
    }

    // If shifting conflicts, do that first (shift UP)
    if (shiftConflicts && conflicts.length > 0) {
      // `conflicts` is ascending and so is `shiftTargets`, so pairing them by
      // position keeps the displaced channels in their existing order. Staged
      // from highest to lowest number to avoid intermediate collisions.
      const pairs = conflicts.map((channel, index) => ({ channel, newNumber: shiftTargets[index] }));

      [...pairs].reverse().forEach(({ channel, newNumber }) => {
        const updates: Partial<Channel> = { channel_number: newNumber };

        // Apply auto-rename if enabled in the dialog
        if (massRenumberUpdateNames && channel.channel_number !== null) {
          const newName = computeAutoRename(channel.name, channel.channel_number, newNumber);
          if (newName && newName !== channel.name) {
            updates.name = newName;
          }
        }

        const description = updates.name
          ? `Shift "${channel.name}" → "${updates.name}" to ch.${newNumber}`
          : `Shift ch.${channel.channel_number} → ${newNumber}`;
        onStageUpdateChannel(channel.id, updates, description);
      });
    }

    // Now renumber the selected channels
    massRenumberChannels.forEach((channel, index) => {
      const newNumber = startNum + index;
      if (channel.channel_number !== newNumber) {
        const updates: Partial<Channel> = { channel_number: newNumber };

        // Apply auto-rename if enabled in the dialog
        if (massRenumberUpdateNames && channel.channel_number !== null) {
          const newName = computeAutoRename(channel.name, channel.channel_number, newNumber);
          if (newName && newName !== channel.name) {
            updates.name = newName;
          }
        }

        const description = updates.name
          ? `Renumber "${channel.name}" → "${updates.name}" to ch.${newNumber}`
          : `Renumber ch.${channel.channel_number ?? '?'} → ${newNumber}`;
        onStageUpdateChannel(channel.id, updates, description);
      }
    });

    // End batch
    if ((massRenumberChannels.length + (shiftConflicts ? conflicts.length : 0)) > 1 && onEndBatch) {
      onEndBatch();
    }

    // Close modal and clear selection
    massRenumberModal.close();
    setMassRenumberChannels([]);
    setMassRenumberStartingNumber('');
    if (onClearChannelSelection) {
      onClearChannelSelection();
    }
  };

  const handleMassRenumberCancel = () => {
    massRenumberModal.close();
    setMassRenumberChannels([]);
    setMassRenumberStartingNumber('');
    setMassRenumberUpdateNames(true); // Reset to default
  };

  const renderGroup = (groupId: number | 'ungrouped', groupName: string, groupChannels: Channel[], isEmpty: boolean = false) => {
    // Only show empty groups if explicitly marked (selected in filter or newly created)
    if (groupChannels.length === 0 && !isEmpty) return null;
    // Only show groups that are in selectedGroups (or ungrouped which is always shown if it has channels)
    if (groupId !== 'ungrouped' && !selectedGroups.includes(groupId as number)) return null;

    const numericGroupId = groupId === 'ungrouped' ? -1 : groupId;
    const isExpanded = expandedGroups[numericGroupId] === true;
    const isAutoSync = groupId !== 'ungrouped' && autoSyncRelatedGroups.has(groupId);

    // Determine if this is a manual group (not linked to any M3U provider and not auto-sync related)
    const groupIdStr = String(groupId);
    const isProviderGroup = groupId !== 'ungrouped' && groupIdStr in (providerSettingsMap ?? {});
    const isManualGroup = groupId !== 'ungrouped' && !isProviderGroup && !isAutoSync;

    // Find the group object for deletion
    const group = groupId !== 'ungrouped' ? channelGroups.find(g => g.id === groupId) : null;

    // Calculate how many channels in this group are selected
    const selectedCountInGroup = groupChannels.filter(ch => selectedChannelIds.has(ch.id)).length;
    const allGroupChannelIds = groupChannels.map(ch => ch.id);

    // Calculate channel number range for this group
    const channelNumbers = groupChannels
      .map(ch => ch.channel_number)
      .filter((num): num is number => num !== null && num !== undefined);
    const channelRange = channelNumbers.length > 0
      ? { min: Math.min(...channelNumbers), max: Math.max(...channelNumbers) }
      : null;

    // Incremental rendering (bd-bed9r): cap the rows in the DOM; the
    // ShowMoreRows sentinel below the list renders the next chunk on
    // scroll/click. Selection, select-all, and drop handlers keep operating
    // on the FULL groupChannels list — only rendering is windowed.
    const renderLimit = groupRenderLimits[numericGroupId] ?? GROUP_RENDER_CHUNK_SIZE;
    const isTruncated = groupChannels.length > renderLimit;
    const visibleChannels = isTruncated ? groupChannels.slice(0, renderLimit) : groupChannels;
    const handleShowMoreChannels = () => {
      setGroupRenderLimits((prev) => ({
        ...prev,
        [numericGroupId]: (prev[numericGroupId] ?? GROUP_RENDER_CHUNK_SIZE) + GROUP_RENDER_CHUNK_SIZE,
      }));
    };

    // Handler to select/deselect all channels in this group
    const handleSelectAllInGroup = () => {
      if (!onSelectGroupChannels) return;
      const allSelected = selectedCountInGroup === groupChannels.length;
      // If all are selected, deselect all; otherwise select all
      onSelectGroupChannels(allGroupChannelIds, !allSelected);
    };

    // Count channels in this group that have failed streams
    const groupFailedChannelCount = groupChannels.filter(channel =>
      channel.streams.some(streamId => {
        const stats = streamStatsMap.get(streamId);
        return stats && (stats.probe_status === 'failed' || stats.probe_status === 'timeout');
      })
    ).length;

    // Count channels with at least one successfully probed stream
    const groupSuccessChannelCount = groupChannels.filter(channel =>
      channel.streams.some(streamId => {
        const stats = streamStatsMap.get(streamId);
        return stats && stats.probe_status === 'success';
      })
    ).length;

    return (
      <div key={groupId} className={`channel-group ${isEmpty ? 'empty-group' : ''}`}>
        <SortableGroupHeader
          groupId={groupId}
          groupName={groupName}
          channelCount={groupChannels.length}
          channelRange={channelRange}
          isEmpty={isEmpty}
          isExpanded={isExpanded}
          isEditMode={isEditMode}
          isAutoSync={isAutoSync}
          isManualGroup={isManualGroup}
          selectedCount={selectedCountInGroup}
          onToggle={() => toggleGroup(numericGroupId)}
          onSortAndRenumber={() => handleOpenSortRenumber(groupId, groupName, groupChannels)}
          onDeleteGroup={group && canChangeGroupsAndProfiles ? () => handleDeleteGroupClick(group) : undefined}
          onRenameGroup={group && canChangeGroupsAndProfiles ? () => handleRenameGroupClick(group) : undefined}
          onSelectAll={handleSelectAllInGroup}
          onStreamDropOnGroup={handleStreamDropOnGroup}
          onProbeGroup={() => handleProbeGroup(groupId, groupName)}
          probeDisabled={!isAdmin}
          isProbing={probingGroups.has(groupId)}
          onSortStreamsByQuality={() => handleSortGroupStreamsByQuality(groupId)}
          onSortStreamsByMode={(mode) => handleSortGroupStreamsByMode(groupId, mode)}
          isSortingByQuality={bulkSortingByQuality}
          enabledCriteria={channelDefaults?.streamSortEnabled}
          failedChannelCount={groupFailedChannelCount}
          successChannelCount={groupSuccessChannelCount}
          isCustom={group?.is_custom === true}
          customAction={group && canChangeGroupsAndProfiles
            ? customGroupAction(group, allChannelsByGroupId.get(group.id) ?? [], groupCapabilities?.custom_groups ?? null)
            : undefined}
          onCustomAction={group && canChangeGroupsAndProfiles
            ? () => { void handleCustomGroupAction(group, group.is_custom === true ? 'release' : 'claim'); }
            : undefined}
          orderActions={group && canChangeGroupsAndProfiles && shownGroupIds.includes(group.id)
            ? {
              canMoveUp: shownGroupIds.indexOf(group.id) > 0,
              canMoveDown: shownGroupIds.indexOf(group.id) < shownGroupIds.length - 1,
              disabledReason: groupOrderBlockedReason,
              onMove: (delta) => {
                const next = moveGroupInOrder(shownGroupIds, group.id, delta);
                if (next !== shownGroupIds) void saveGroupOrder(next, groupOrder);
              },
              onReset: () => { void handleResetGroupOrder(); },
            }
            : undefined}
        />
        {isExpanded && isEmpty && (
          <div className="group-channels empty-group-placeholder">
            <div className="empty-group-message empty-inline">
              No channels in this group. Drag a channel here or create a new one.
            </div>
          </div>
        )}
        {isExpanded && !isEmpty && (
          <>
            <SortableContext
              items={visibleChannels.map((c) => c.id)}
              strategy={verticalListSortingStrategy}
            >
              <div className="group-channels">
                {visibleChannels.map((channel) => {
                  // Check if drop indicator should show before this channel
                  const showIndicatorBefore = dropIndicator &&
                    dropIndicator.channelId === channel.id &&
                    dropIndicator.position === 'before' &&
                    dropIndicator.groupId === groupId;
                  // Check if drop indicator should show after this channel
                  const showIndicatorAfter = dropIndicator &&
                    dropIndicator.channelId === channel.id &&
                    dropIndicator.position === 'after' &&
                    dropIndicator.groupId === groupId;
                  // Check if stream insert indicator should show before this channel
                  const showStreamInsertBefore = streamInsertIndicator &&
                    streamInsertIndicator.channelId === channel.id &&
                    streamInsertIndicator.position === 'before' &&
                    streamInsertIndicator.groupId === groupId;
                  // Applied EPG record for the TVG subtitle. The channel's own
                  // tvg_id takes precedence over the linked EPG's (same rule as
                  // EditChannelModal's lookupTvgId).
                  const appliedEpg = channel.epg_data_id != null
                    ? epgDataById.get(channel.epg_data_id)
                    : undefined;

                  return (
                  <div key={channel.id} className="channel-wrapper">
                    {/* Stream insert drop zone - visible when dragging streams in edit mode */}
                    {isEditMode && (
                      <div
                        className={`stream-insert-zone ${showStreamInsertBefore ? 'active' : ''}`}
                        onDragOver={(e) => {
                          const types = e.dataTransfer.types.map(t => t.toLowerCase());
                          if (types.includes('streamid') || types.includes('streamids')) {
                            e.preventDefault();
                            e.stopPropagation();
                            // Set indicator for this position
                            if (channel.channel_number !== null) {
                              setStreamInsertIndicator({
                                channelId: channel.id,
                                position: 'before',
                                groupId,
                                channelNumber: channel.channel_number,
                              });
                            }
                          }
                        }}
                        onDragLeave={(e) => {
                          e.stopPropagation();
                          // Only clear if not entering another insert zone
                          const relatedTarget = e.relatedTarget as HTMLElement;
                          if (!relatedTarget?.classList?.contains('stream-insert-zone')) {
                            setStreamInsertIndicator(null);
                          }
                        }}
                        onDrop={(e) => {
                          e.preventDefault();
                          e.stopPropagation();
                          setStreamInsertIndicator(null);

                          // Get stream IDs from dataTransfer
                          const streamIdsJson = e.dataTransfer.getData('streamIds');
                          const streamId = e.dataTransfer.getData('streamId');
                          let streamIds: number[] = [];

                          if (streamIdsJson) {
                            try {
                              streamIds = JSON.parse(streamIdsJson) as number[];
                            } catch {
                              // Fall through to single stream
                            }
                          }
                          if (streamIds.length === 0 && streamId) {
                            streamIds = [parseInt(streamId, 10)];
                          }

                          // Fallback: use drag store (for browsers that clear dataTransfer)
                          if (streamIds.length === 0) {
                            const dragData = getStreamDragData();
                            if (dragData && dragData.type === 'stream' && dragData.streamIds.length > 0) {
                              streamIds = dragData.streamIds;
                            }
                          }
                          clearStreamDragData();

                          if (streamIds.length > 0 && channel.channel_number !== null) {
                            handleStreamDropAtPosition(groupId, streamIds, channel.channel_number);
                          }
                        }}
                      >
                        {showStreamInsertBefore && (
                          <div className="stream-insert-indicator">
                            <div className="stream-insert-line" />
                            <span className="stream-insert-label">Insert at {channel.channel_number}</span>
                          </div>
                        )}
                      </div>
                    )}
                    {showIndicatorBefore && (
                      <div className="channel-drop-indicator">
                        <div className="drop-indicator-line" />
                      </div>
                    )}
                    <ChannelListItem
                      channel={channel}
                      isSelected={selectedChannelId === channel.id}
                      isMultiSelected={selectedChannelIds.has(channel.id)}
                      isExpanded={selectedChannelId === channel.id}
                      isDragOver={dragOverChannelId === channel.id}
                      isEditingNumber={editingChannelId === channel.id}
                      isEditingName={editingNameChannelId === channel.id}
                      isModified={modifiedChannelIds?.has(channel.id) ?? false}
                      isEditMode={isEditMode}
                      editingNumber={editingChannelNumber}
                      editingName={editingChannelName}
                      logoUrl={getChannelLogoUrl(channel)}
                      multiSelectCount={selectedChannelIds.size}
                      onEditingNumberChange={setEditingChannelNumber}
                      onEditingNameChange={setEditingChannelName}
                      onStartEditNumber={(e) => handleStartEditNumber(e, channel)}
                      onStartEditName={(e) => handleStartEditName(e, channel)}
                      onSaveNumber={() => handleSaveChannelNumber(channel.id)}
                      onSaveName={() => handleSaveChannelName(channel.id)}
                      onCancelEditNumber={handleCancelEditNumber}
                      onCancelEditName={handleCancelEditName}
                      onClick={(e) => handleChannelClick(channel, e, groupChannels.map((c) => c.id))}
                      onToggleExpand={() => handleToggleExpand(channel)}
                      onToggleSelect={(e) => handleToggleSelect(channel, e, groupChannels.map((c) => c.id))}
                      onStreamDragOver={(e) => handleStreamDragOver(e, channel.id)}
                      onStreamDragLeave={handleStreamDragLeave}
                      onStreamDrop={(e) => handleStreamDrop(e, channel.id)}
                      onDelete={() => handleDeleteChannelClick(channel)}
                      onEditChannel={() => handleEditChannel(channel)}
                      onCopyChannelUrl={dispatcharrUrl && channel.uuid ? () => handleCopyChannelUrl(`${dispatcharrUrl}/proxy/ts/stream/${channel.uuid}`, channel.name) : undefined}
                      channelUrl={dispatcharrUrl && channel.uuid ? `${dispatcharrUrl}/proxy/ts/stream/${channel.uuid}` : undefined}
                      showStreamUrls={showStreamUrls}
                      tvgId={channel.tvg_id || appliedEpg?.tvg_id || null}
                      tvgName={appliedEpg?.name || null}
                      epgSourceName={appliedEpg ? epgSourceById.get(appliedEpg.epg_source)?.name || null : null}
                      capabilities={channelCapabilityTiers(channel.streams, streamStatsMap)}
                      onProbeChannel={() => handleProbeChannel(channel)}
                      probeDisabled={!isAdmin}
                      isProbing={probingChannels.has(channel.id)}
                      hasFailedStreams={channel.streams.some(streamId => {
                        const stats = streamStatsMap.get(streamId);
                        return stats && (stats.probe_status === 'failed' || stats.probe_status === 'timeout');
                      })}
                      hasBlackScreenStreams={channel.streams.some(streamId => {
                        const stats = streamStatsMap.get(streamId);
                        return stats && stats.probe_status === 'success' && stats.is_black_screen;
                      })}
                      hasLowFpsStreams={channel.streams.some(streamId => {
                        const stats = streamStatsMap.get(streamId);
                        return stats && stats.probe_status === 'success' && stats.is_low_fps;
                      })}
                      hasStaleStreams={channel.streams.some(streamId => staleStreamIds.has(streamId))}
                      hasLowBitrateStreams={channel.streams.some(streamId => {
                        const stats = streamStatsMap.get(streamId);
                        return stats?.probe_status === 'success' && stats.is_low_bitrate;
                      })}
                      staleStreamCount={channel.streams.filter(streamId => staleStreamIds.has(streamId)).length}
                      streamWarningExcluded={channel.channel_group_id !== null && streamWarningExcludedIds.has(channel.channel_group_id)}
                      onPreviewChannel={() => handlePreviewChannel(channel)}
                      proposedNormalizedName={(() => {
                        const preview = normalizePreviews.get(channel.id);
                        return preview?.would_change ? preview.proposed_name : undefined;
                      })()}
                      onShowNormalizePreview={() => {
                        setNormalizePreviewChannelId(channel.id);
                        normalizeModal.open();
                      }}
                    />
                    {selectedChannelId === channel.id && (
                      <div
                        className={`inline-streams ${dragOverChannelId === channel.id ? 'drag-over' : ''}`}
                        onDragOver={(e) => handleStreamDragOver(e, channel.id)}
                        onDragLeave={handleStreamDragLeave}
                        onDrop={(e) => handleStreamDrop(e, channel.id)}
                      >
                        {streamsLoading ? (
                          <div className="inline-streams-loading empty-inline">Loading streams...</div>
                        ) : channelStreams.length === 0 ? (
                          <div className="inline-streams-empty empty-inline">
                            No streams assigned. Drag streams here to add.
                          </div>
                        ) : (
                          <>
                            {/* Stream toolbar - only in edit mode with multiple streams */}
                            {isEditMode && onStageReorderStreams && channelStreams.length > 1 && (
                              <div className="inline-streams-toolbar">
                                <SortDropdownButton
                                  onSortByMode={handleSortStreamsByMode}
                                  className="sort-quality-btn-wrapper"
                                  enabledCriteria={channelDefaults?.streamSortEnabled}
                                />
                              </div>
                            )}
                            {/* Gate DndContext mount on edit mode — every mounted
                                @dnd-kit DndContext attaches MutationObservers to
                                document.body via useRect(), which leaks under busy
                                notification streams (gh #207). */}
                            {isEditMode ? (
                              <DndContext
                                sensors={streamSensors}
                                collisionDetection={closestCenter}
                                onDragEnd={handleStreamDragEnd}
                              >
                                <SortableContext
                                  items={channelStreams.map((s) => s.id)}
                                  strategy={verticalListSortingStrategy}
                                >
                                  <div className="inline-streams-list">
                                    {channelStreams.map((stream, index) => (
                                      <div key={stream.id} className="inline-stream-row">
                                        <span className="stream-priority">{index + 1}</span>
                                        <StreamListItem
                                          stream={stream}
                                          providerName={providers.find((p) => p.id === stream.m3u_account)?.name ?? null}
                                          isEditMode={isEditMode}
                                          onRemove={handleRemoveStream}
                                          onCopyUrl={stream.url ? () => handleCopyStreamUrl(stream.url!, stream.name) : undefined}
                                          onClearStats={handleClearStreamStats}
                                          clearStatsDisabled={!isAdmin}
                                          onPreview={stream.url ? (s) => handlePreviewStream(s, channel.name) : undefined}
                                          showStreamUrls={showStreamUrls}
                                          streamStats={streamStatsMap.get(stream.id) ?? null}
                                          strikeThreshold={strikeThreshold}
                                          isStale={staleStreamIds.has(stream.id)}
                                          onToggleRadio={handleToggleStreamRadio}
                                          radioDisabledReason={streamRadioDisabledReason(stream, { isAdmin, isEditMode })}
                                        />
                                      </div>
                                    ))}
                                  </div>
                                </SortableContext>
                              </DndContext>
                            ) : (
                              <div className="inline-streams-list">
                                {channelStreams.map((stream, index) => (
                                  <div key={stream.id} className="inline-stream-row">
                                    <span className="stream-priority">{index + 1}</span>
                                    <StreamListItem
                                      stream={stream}
                                      providerName={providers.find((p) => p.id === stream.m3u_account)?.name ?? null}
                                      isEditMode={isEditMode}
                                      onRemove={handleRemoveStream}
                                      onCopyUrl={stream.url ? () => handleCopyStreamUrl(stream.url!, stream.name) : undefined}
                                      onClearStats={handleClearStreamStats}
                                      clearStatsDisabled={!isAdmin}
                                      onPreview={stream.url ? (s) => handlePreviewStream(s, channel.name) : undefined}
                                      showStreamUrls={showStreamUrls}
                                      streamStats={streamStatsMap.get(stream.id) ?? null}
                                      strikeThreshold={strikeThreshold}
                                      isStale={staleStreamIds.has(stream.id)}
                                      onToggleRadio={handleToggleStreamRadio}
                                      radioDisabledReason={streamRadioDisabledReason(stream, { isAdmin, isEditMode })}
                                    />
                                  </div>
                                ))}
                              </div>
                            )}
                          </>
                        )}
                      </div>
                    )}
                    {showIndicatorAfter && !dropIndicator?.atGroupEnd && (
                      <div className="channel-drop-indicator">
                        <div className="drop-indicator-line" />
                      </div>
                    )}
                  </div>
                  );
                })}
              </div>
            </SortableContext>
            {/* Incremental rendering sentinel (bd-bed9r) */}
            {isTruncated && (
              <ShowMoreRows
                remaining={groupChannels.length - visibleChannels.length}
                noun="channels"
                onShowMore={handleShowMoreChannels}
              />
            )}
            {/* Drop zone at the end of the group - outside SortableContext for better detection */}
            <DroppableGroupEnd
              groupId={groupId}
              isEditMode={isEditMode}
              showDropIndicator={
                dropIndicator?.atGroupEnd === true &&
                dropIndicator?.groupId === groupId
              }
            />
          </>
        )}
      </div>
    );
  };

  return (
    <div className="channels-pane" aria-labelledby="channels-pane-heading">
      {/* Copy feedback notifications */}
      {copySuccess && (
        <div className="copy-feedback copy-success">
          <span className="material-icons">check_circle</span>
          {copySuccess}
        </div>
      )}
      {copyError && (
        <div className="copy-feedback copy-error">
          <span className="material-icons">error</span>
          {copyError}
        </div>
      )}

      <div className={`pane-header ${isEditMode ? 'edit-mode' : ''}`}>
        <div className="pane-header-title">
          <h2 id="channels-pane-heading">
            Channels
            {/* The Streams pane has always had this; the Channels pane had no
                equivalent, so a restore that left this pane showing "CHANNELS
                0" could only be fixed by a full page reload — which signs the
                operator out (bead enhancedchannelmanager-eelgi). Hidden during
                Edit Mode: a refetch mid-session fights the working copy. */}
            {onChannelsChange && !isEditMode && (
              <button
                className="refresh-channels-btn"
                onClick={() => onChannelsChange()}
                title="Refresh channels from Dispatcharr"
                disabled={loading}
                aria-label="Refresh channels from Dispatcharr"
              >
                <span className={`material-icons${loading ? ' spinning' : ''}`} aria-hidden="true">sync</span>
              </button>
            )}
          </h2>
          <span className="pane-item-count" aria-label={`${channels.length} channels`}>
            {channels.length}
          </span>
          {(() => {
            // bead r8wd3: channels in an excluded group are meant to sit
            // without streams, so they neither count nor expand here.
            // Ungrouped channels (no group) always count.
            const {
              count: missingStreamsCount,
              groupIds: groupsWithMissingStreams,
              hasUngrouped,
            } = computeMissingStreamsWarning(channels, streamWarningExcludedIds);
            if (missingStreamsCount === 0) return null;
            const excludedCount = streamWarningExcludedIds.size;
            const excludedHint = excludedCount > 0
              ? ` (${excludedCount} group${excludedCount !== 1 ? 's' : ''} excluded)`
              : '';

            const handleExpandMissingGroups = () => {
              setExpandedGroups(prev => {
                const newState = { ...prev };
                groupsWithMissingStreams.forEach(groupId => {
                  newState[groupId] = true;
                });
                if (hasUngrouped) {
                  newState[0] = true; // 0 represents ungrouped
                }
                return newState;
              });
            };

            return (
              <button
                className="missing-streams-alert"
                title={`${missingStreamsCount} channel${missingStreamsCount !== 1 ? 's' : ''} without streams${excludedHint} - click to expand affected groups`}
                onClick={handleExpandMissingGroups}
              >
                <span className="material-icons">warning</span>
                {missingStreamsCount}
                {excludedCount > 0 && (
                  <span className="missing-streams-excluded-hint">
                    {excludedCount} group{excludedCount !== 1 ? 's' : ''} excluded
                  </span>
                )}
              </button>
            );
          })()}
          {!isEditMode && (() => {
            // Count channels with failed streams
            const channelsWithFailedStreams = channels.filter(ch =>
              ch.streams.some(streamId => {
                const stats = streamStatsMap.get(streamId);
                return stats && (stats.probe_status === 'failed' || stats.probe_status === 'timeout');
              })
            );
            const failedStreamsCount = channelsWithFailedStreams.length;
            if (failedStreamsCount === 0) return null;

            // Get unique group IDs that have channels with failed streams
            const groupsWithFailedStreams = new Set(
              channelsWithFailedStreams.map(ch => ch.channel_group_id).filter((id): id is number => id !== null)
            );
            // Include ungrouped (null group) as group ID 0 for expansion
            const hasUngrouped = channelsWithFailedStreams.some(ch => ch.channel_group_id === null);

            const handleExpandFailedGroups = () => {
              setExpandedGroups(prev => {
                const newState = { ...prev };
                groupsWithFailedStreams.forEach(groupId => {
                  newState[groupId] = true;
                });
                if (hasUngrouped) {
                  newState[0] = true; // 0 represents ungrouped
                }
                return newState;
              });
            };

            return (
              <button
                className="failed-streams-alert"
                title={`${failedStreamsCount} channel${failedStreamsCount !== 1 ? 's' : ''} with failed streams - click to expand affected groups`}
                onClick={handleExpandFailedGroups}
              >
                <span className="material-icons">error</span>
                {failedStreamsCount}
              </button>
            );
          })()}
          {/* The floating SelectionActionBar (bottom of viewport) shows the
              selection count and carries delete/clear — the old mini
              "N selected" header strip was absorbed by it (bead 09x38.17). */}
        </div>
        <div className="pane-header-actions">
          {isEditMode && onUndo && onRedo && onCreateSavePoint && onRevertToSavePoint && onDeleteSavePoint && (
            <HistoryToolbar
              canUndo={canUndo}
              canRedo={canRedo}
              undoCount={undoCount}
              redoCount={redoCount}
              savePoints={savePoints}
              hasUnsavedChanges={hasUnsavedChanges}
              isOperationPending={isCommitting}
              onUndo={onUndo}
              onRedo={onRedo}
              onCreateSavePoint={onCreateSavePoint}
              onRevertToSavePoint={onRevertToSavePoint}
              onDeleteSavePoint={onDeleteSavePoint}
            />
          )}
          {isEditMode && (
            <>
              <button
                className="create-channel-btn"
                onClick={() => onOpenCreateChannelModal?.()}
                title="Create new channel"
                aria-label="Create new channel"
              >
                <span className="material-icons create-channel-icon" aria-hidden="true">add</span>
              </button>
              <button
                className="create-group-btn"
                onClick={() => createGroupModal.open()}
                disabled={!canChangeGroupsAndProfiles}
                title={canChangeGroupsAndProfiles
                  ? 'Create new channel group'
                  : 'Only an administrator can create channel groups'}
                aria-label="Create new channel group"
              >
                <span className="material-icons create-channel-icon" aria-hidden="true">create_new_folder</span>
              </button>
            </>
          )}
          <PaneToolbarMenu
            isEditMode={isEditMode}
            onExportCSV={handleExportCSV}
            onDownloadTemplate={handleDownloadTemplate}
            onOpenProfiles={() => profilesModal.open()}
            onShowHiddenGroups={handleShowHiddenGroups}
            onImportCSV={() => csvImportModal.open()}
            onSortAllByMode={handleSortAllStreamsByMode}
            bulkSortingByQuality={bulkSortingByQuality}
            sortEnabledCriteria={channelDefaults?.streamSortEnabled}
            onRenumberAllGroups={() => {
              setRenumberAllStartingNumber('1');
              setRenumberAllUpdateNames(true);
              setRenumberAllGroupOverrides({});
              renumberAllGroupsModal.open();
            }}
          />
        </div>
      </div>

      {!isAdmin && (
        <p className="admin-only-notice" role="note" data-testid="channels-probe-admin-only-notice">
          Only an administrator can probe streams or reset probe status. Controls you can&apos;t use are disabled.
        </p>
      )}

      {/* Floating selection action bar — fixed to the viewport bottom under
          both panes while channels are selected (bead 09x38.17). */}
      {isEditMode && selectedChannelIds.size > 0 && (
        <SelectionActionBar
          selectedCount={selectedChannelIds.size}
          onDelete={handleBulkDeleteClick}
          onProbe={handleBulkProbe}
          probeDisabled={!isAdmin}
          probing={probingChannels.size > 0}
          onFindDuplicates={() => findDuplicatesModal.open()}
          onRenumber={handleMassRenumberClick}
          onAssignEPG={() => {
            setBulkEPGLoading(true);
            setTimeout(() => bulkEPGModal.open(), 50);
          }}
          assigningEPG={bulkEPGLoading}
          onMerge={() => {
            setMergeChannelIds(Array.from(selectedChannelIds));
            mergeModal.open();
          }}
          onClear={() => onClearChannelSelection?.()}
          groups={sortedMoveTargetGroups}
          onMoveToGroup={handleMoveToGroup}
          onNewGroup={canChangeGroupsAndProfiles ? handleCreateGroupAndMove : undefined}
          onNormalize={() => normalizeModal.open()}
          onSetLogoFromM3U={handleBulkSetLogoFromM3U}
          onSetLogoFromEPG={handleBulkSetLogoFromEPG}
          settingLogo={bulkLogoLoading}
          sortEnabledCriteria={channelDefaults?.streamSortEnabled}
          onSortStreams={handleSortSelectedStreamsByMode}
          sortingStreams={bulkSortingByQuality}
          onFetchGracenote={() => {
            setBulkLCNLoading(true);
            setTimeout(() => bulkLCNModal.open(), 50);
          }}
          fetchingGracenote={bulkLCNLoading}
          profiles={canChangeGroupsAndProfiles ? channelProfiles : []}
          onSetProfileVisibility={(profileId, enable) =>
            handleBulkAssignProfile(profileId, Array.from(selectedChannelIds), enable)
          }
        />
      )}

      {/* Create Channel Group Modal */}
      {createGroupModal.isOpen && (
        <div className="modal-overlay">
          <div className="modal-content" onClick={(e) => e.stopPropagation()}>
            <h3>Create New Channel Group</h3>
            <div className="modal-form">
              <label>
                Group Name *
                <input
                  type="text"
                  value={newGroupName}
                  onChange={(e) => setNewGroupName(e.target.value)}
                  placeholder="e.g., Sports, Movies, News"
                  autoFocus
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && newGroupName.trim()) {
                      handleCreateGroup();
                    }
                  }}
                />
              </label>
            </div>
            <div className="modal-actions">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={handleCloseCreateGroupModal}
                disabled={creatingGroup}
              >
                Cancel
              </button>
              <button
                className="modal-btn modal-btn-primary"
                onClick={handleCreateGroup}
                disabled={creatingGroup || !newGroupName.trim()}
              >
                {creatingGroup ? 'Creating...' : 'Create Group'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Hidden Groups Modal */}
      {hiddenGroupsModal.isOpen && (
        <div className="modal-overlay">
          <div className="modal-content" onClick={(e) => e.stopPropagation()}>
            <h3>Hidden Channel Groups</h3>
            <div className="modal-form">
              {hiddenGroups.length === 0 ? (
                <p style={{ padding: '20px', textAlign: 'center', color: '#888' }}>
                  No hidden groups
                </p>
              ) : (
                <div style={{ maxHeight: '400px', overflowY: 'auto' }}>
                  {hiddenGroups.map((group) => (
                    <div
                      key={group.id}
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        padding: '12px',
                        borderBottom: '1px solid var(--border-primary)',
                      }}
                    >
                      <div>
                        <div style={{ fontWeight: 'bold' }}>{group.name}</div>
                        <div style={{ fontSize: '0.9em', color: '#888' }}>
                          Hidden {new Date(group.hidden_at).toLocaleDateString(getDateLocale())}
                        </div>
                      </div>
                      <button
                        className="modal-btn modal-btn-primary"
                        onClick={() => handleRestoreGroup(group.id)}
                        disabled={!canChangeGroupsAndProfiles}
                        title={canChangeGroupsAndProfiles
                          ? undefined
                          : 'Only an administrator can restore channel groups'}
                        style={{ marginLeft: '12px' }}
                      >
                        Restore
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </div>
            <div className="modal-actions">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={() => hiddenGroupsModal.close()}
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Channel-number confirmation (beads …-vdxbx, …-ic884.5).
          A WARNING, never a block. `ic884.1` deliberately declined to enforce
          uniqueness because Dispatcharr permits duplicates and real lineups
          have them, so refusing outright would contradict a shipped decision.
          What this prevents is the ACCIDENTAL duplicate: the operator has to
          say so, and what they say is recorded on the staged operation so the
          final-state preflight does not ask them again at Apply. */}
      {pendingNumberChange && (
        <div className="modal-overlay">
          <div
            className="modal-content delete-dialog"
            data-testid="channel-number-confirm"
            onClick={(e) => e.stopPropagation()}
          >
            <h3>{pendingNumberChange.conflicts.length > 0 ? 'Channel Number Already Used' : 'Clear Channel Number'}</h3>
            <div className="delete-message">
              {pendingNumberChange.conflicts.length > 0 && (
                <>
                  <p>
                    Channel number <strong>{pendingNumberChange.newNumber}</strong> is already used by{' '}
                    <strong>
                      {pendingNumberChange.conflicts.map((c) => c.name).join(', ')}
                    </strong>
                    .
                  </p>
                  <p className="delete-info">
                    Dispatcharr allows duplicate channel numbers, so this is not an error — but it is
                    rarely what you meant. Choose a different number, or use this one deliberately.
                  </p>
                </>
              )}
              {pendingNumberChange.strandsNumberInName && (
                <>
                  <p>
                    Clearing the number leaves it in the channel&apos;s name:{' '}
                    <strong>{pendingNumberChange.channelName}</strong>.
                  </p>
                  <p className="delete-info">
                    Automatic renaming only rewrites a name when there is a new number to write, so
                    the name will keep the old one until you edit it.
                  </p>
                </>
              )}
            </div>
            <div className="modal-actions">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={handleCancelPendingNumberChange}
              >
                Go Back
              </button>
              <button
                className="modal-btn modal-btn-primary"
                onClick={handleConfirmPendingNumberChange}
              >
                {pendingNumberChange.conflicts.length > 0 ? 'Use It Anyway' : 'Clear It Anyway'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Delete Channel Confirmation Dialog */}
      {deleteConfirmModal.isOpen && channelToDelete && (
        <div className="modal-overlay">
          <div className="modal-content delete-dialog" onClick={(e) => e.stopPropagation()}>
            <h3>Delete Channel</h3>
            <div className="delete-message">
              <p>
                Are you sure you want to delete channel{' '}
                <strong>{channelToDelete.channel_number} - {channelToDelete.name}</strong>?
              </p>
              <p className={isEditMode ? "delete-info" : "delete-warning"}>
                {isEditMode
                  ? EDIT_MODE_DELETE_STAGED_NOTE
                  : 'This action cannot be undone. The channel and all its stream assignments will be permanently removed.'}
              </p>
            </div>
            {subsequentChannels.length > 0 && (
              <div className="delete-renumber-option">
                <label className="renumber-checkbox">
                  <input
                    type="checkbox"
                    checked={renumberAfterDelete}
                    onChange={(e) => setRenumberAfterDelete(e.target.checked)}
                  />
                  <span>
                    Renumber {subsequentChannels.length} subsequent channel{subsequentChannels.length !== 1 ? 's' : ''} (move up)
                  </span>
                </label>
                {renumberAfterDelete && (
                  <div className="renumber-preview">
                    {subsequentChannels.slice(0, 3).map((ch) => {
                      const newNumber = ch.channel_number! - 1;
                      const newName = autoRenameChannelNumber ? computeAutoRename(ch.name, ch.channel_number, newNumber) : undefined;
                      return (
                        <div key={ch.id} className="renumber-preview-item">
                          <span className="renumber-old">{ch.channel_number}</span>
                          <span className="renumber-arrow">→</span>
                          <span className="renumber-new">{newNumber}</span>
                          {newName && (
                            <>
                              <span className="renumber-name-old">{ch.name}</span>
                              <span className="renumber-arrow">→</span>
                              <span className="renumber-name-new">{newName}</span>
                            </>
                          )}
                        </div>
                      );
                    })}
                    {subsequentChannels.length > 3 && (
                      <div className="renumber-preview-more">
                        ...and {subsequentChannels.length - 3} more
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}
            <div className="modal-actions">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={handleCancelDelete}
                disabled={deleting}
              >
                Cancel
              </button>
              <button
                className="modal-btn modal-btn-danger"
                onClick={handleConfirmDelete}
                disabled={deleting}
              >
                {deleting ? 'Deleting...' : 'Delete'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Delete Group Confirmation Dialog */}
      {deleteGroupConfirmModal.isOpen && groupToDelete && (
          <div className="modal-overlay">
            <div className="modal-content delete-dialog" onClick={(e) => e.stopPropagation()}>
              <h3>Delete Group</h3>
              <div className="delete-message">
                <p>
                  Are you sure you want to delete the group{' '}
                  <strong>{groupToDelete.name}</strong>?
                </p>
                {groupToDelete.channel_count > 0 && (
                  <>
                    <p className="delete-warning">
                      This group contains {groupToDelete.channel_count} channel{groupToDelete.channel_count !== 1 ? 's' : ''}.
                      {/*
                        Name the REAL destination. This used to promise
                        "Ungrouped", which ECM cannot write: a Dispatcharr channel
                        row requires a group, so the move targets Dispatcharr's
                        own baseline group (bead enhancedchannelmanager-ayfn9).
                        When that group is missing there is nowhere to move them
                        and the delete will fail, so the dialog says that up front
                        instead of promising it and failing at Apply All.
                      */}
                      {!deleteGroupChannels && (
                        ungroupedTargetGroup
                          ? ` The channels will be moved to "${ungroupedTargetGroup.name}".`
                          : ` ECM cannot move them: there is no "${UNGROUPED_TARGET_GROUP_NAME}" to move them to, and a channel cannot be left without a group. Tick the box below, or move the channels yourself first.`
                      )}
                    </p>
                    <div className="delete-group-option">
                      <label className="delete-channels-checkbox">
                        <input
                          type="checkbox"
                          checked={deleteGroupChannels}
                          onChange={(e) => setDeleteGroupChannels(e.target.checked)}
                          disabled={deletingGroup}
                        />
                        <span>Also delete the {groupToDelete.channel_count} channel{groupToDelete.channel_count !== 1 ? 's' : ''}</span>
                      </label>
                    </div>
                  </>
                )}
                <p className="delete-info">
                  {isEditMode
                    ? EDIT_MODE_DELETE_STAGED_NOTE
                    : 'This action cannot be undone.'}
                </p>
              </div>
              <div className="modal-actions">
                <button
                  className="modal-btn modal-btn-secondary"
                  onClick={handleCancelDeleteGroup}
                  disabled={deletingGroup}
                >
                  Cancel
                </button>
                <button
                  className="modal-btn modal-btn-danger"
                  onClick={handleConfirmDeleteGroup}
                  disabled={deletingGroup}
                >
                  {deletingGroup ? 'Deleting...' : 'Delete'}
                </button>
              </div>
            </div>
          </div>
      )}

      {/* Rename Group Dialog */}
      {renameGroupModal.isOpen && groupToRename && (
        <div className="modal-overlay">
          <div className="modal-content rename-dialog" onClick={(e) => e.stopPropagation()}>
            <h3>Rename Group</h3>
            <div className="rename-form">
              <label htmlFor="rename-group-input">Group Name</label>
              <input
                id="rename-group-input"
                type="text"
                className="rename-input"
                value={renameGroupName}
                onChange={(e) => setRenameGroupName(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && renameGroupName.trim()) {
                    handleConfirmRenameGroup();
                  } else if (e.key === 'Escape') {
                    handleCancelRenameGroup();
                  }
                }}
                autoFocus
                disabled={renamingGroup}
              />
            </div>
            <div className="modal-actions">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={handleCancelRenameGroup}
                disabled={renamingGroup}
              >
                Cancel
              </button>
              <button
                className="modal-btn modal-btn-primary"
                onClick={handleConfirmRenameGroup}
                disabled={renamingGroup || !renameGroupName.trim()}
              >
                {renamingGroup ? 'Renaming...' : 'Rename'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Bulk Delete Channels Confirmation Dialog */}
      {bulkDeleteConfirmModal.isOpen && selectedChannelIds.size > 0 && (() => {
        // Compute which groups would be emptied by this bulk delete
        // Use the channels prop (which is displayChannels from edit mode hook, containing all channels)
        // NOT localChannels which may have stale data
        const groupsToEmpty: ChannelGroup[] = [];
        // Only offer to delete empty groups if:
        // 1. In edit mode with the staging function available
        // 2. No search filter is active (when search is active, user can only select visible channels,
        //    so they can't actually select ALL channels in a group)
        if (isEditMode && onStageDeleteChannelGroup && !searchTerm) {
          // For each group, check if ALL its channels are selected for deletion
          for (const group of channelGroups) {
            const channelsInGroup = channels.filter(ch => ch.channel_group_id === group.id);
            if (channelsInGroup.length > 0) {
              const allSelected = channelsInGroup.every(ch => selectedChannelIds.has(ch.id));
              if (allSelected) {
                groupsToEmpty.push(group);
              }
            }
          }
        }

        return (
          <div className="modal-overlay">
            <div className="modal-content delete-dialog" onClick={(e) => e.stopPropagation()}>
              <h3>Delete {selectedChannelIds.size} Channel{selectedChannelIds.size !== 1 ? 's' : ''}</h3>
              <div className="delete-message">
                <p>
                  Are you sure you want to delete{' '}
                  <strong>{selectedChannelIds.size} selected channel{selectedChannelIds.size !== 1 ? 's' : ''}</strong>?
                </p>
                <p className={isEditMode ? "delete-info" : "delete-warning"}>
                  {isEditMode
                    ? EDIT_MODE_DELETE_STAGED_NOTE
                    : 'This action cannot be undone. All selected channels and their stream assignments will be permanently removed.'}
                </p>
                {/* Show checkbox to also delete groups that would be emptied */}
                {groupsToEmpty.length > 0 && (
                  <label className="delete-checkbox-label">
                    <input
                      type="checkbox"
                      checked={deleteEmptyGroups}
                      onChange={(e) => setDeleteEmptyGroups(e.target.checked)}
                      disabled={bulkDeleting}
                    />
                    <span>
                      Also delete {groupsToEmpty.length} empty group{groupsToEmpty.length !== 1 ? 's' : ''}:{' '}
                      <strong>{groupsToEmpty.map(g => g.name).join(', ')}</strong>
                    </span>
                  </label>
                )}
              </div>
              <div className="modal-actions">
                <button
                  className="modal-btn modal-btn-secondary"
                  onClick={handleCancelBulkDelete}
                  disabled={bulkDeleting}
                >
                  Cancel
                </button>
                <button
                  className="modal-btn modal-btn-danger"
                  onClick={handleConfirmBulkDelete}
                  disabled={bulkDeleting}
                >
                  {bulkDeleting ? 'Deleting...' : `Delete ${selectedChannelIds.size} Channel${selectedChannelIds.size !== 1 ? 's' : ''}`}
                </button>
              </div>
            </div>
          </div>
        );
      })()}

      {/* Bulk EPG Assignment Modal */}
      <BulkEPGAssignModal
        isOpen={bulkEPGModal.isOpen && selectedChannelIds.size > 0}
        selectedChannels={channels.filter(c => selectedChannelIds.has(c.id))}
        epgData={epgData || []}
        epgSources={epgSources || []}
        onClose={() => bulkEPGModal.close()}
        onAssign={handleBulkEPGAssign}
        epgAutoMatchThreshold={epgAutoMatchThreshold}
      />

      {/* Bulk LCN Fetch Modal */}
      <BulkLCNFetchModal
        isOpen={bulkLCNModal.isOpen && selectedChannelIds.size > 0}
        selectedChannels={channels.filter(c => selectedChannelIds.has(c.id))}
        epgData={epgData || []}
        onClose={() => bulkLCNModal.close()}
        onAssign={handleBulkLCNAssign}
      />

      {/* Gracenote Conflict Resolution Modal */}
      <GracenoteConflictModal
        isOpen={gracenoteConflictModal.isOpen}
        conflicts={gracenoteConflicts}
        onResolve={handleGracenoteConflictResolve}
        onCancel={handleGracenoteConflictCancel}
      />

      {/* Normalize Names Modal */}
      {normalizeModal.isOpen && (normalizePreviewChannelId !== null || selectedChannelIds.size > 0) && (
        <NormalizeNamesModal
          channels={
            // bd-eio04.13 — deep-link focus takes priority: if a row's
            // would-normalize indicator was clicked, scope the modal to
            // just that channel. Otherwise fall back to the current
            // selection (original bulk-normalize flow).
            normalizePreviewChannelId !== null
              ? channels.filter(c => c.id === normalizePreviewChannelId)
              : channels.filter(c => selectedChannelIds.has(c.id))
          }
          onConfirm={(updates) => {
            handleNormalizeNames(updates);
            setNormalizePreviewChannelId(null);
          }}
          onCancel={() => {
            normalizeModal.close();
            setNormalizePreviewChannelId(null);
          }}
        />
      )}

      {/* Find Duplicates Modal */}
      {findDuplicatesModal.isOpen && (
        <FindDuplicatesModal
          isEditMode={isEditMode}
          channelIds={Array.from(selectedChannelIds)}
          onClose={() => findDuplicatesModal.close()}
          onMerged={() => {
            findDuplicatesModal.close();
            onChannelsChange?.();
          }}
        />
      )}

      {/* Edit Channel Modal */}
      {editChannelModal.isOpen && channelToEdit && (
        <EditChannelModal
          channel={channelToEdit}
          // Edit Mode's working copy, so the duplicate check sees numbers
          // staged earlier in this session and channels created in it, not
          // only the last server-loaded list (bd-vdxbx, criterion 4).
          channelsForNumberCheck={channels}
          logos={logos}
          epgData={epgData}
          epgSources={epgSources}
          streamProfiles={streamProfiles}
          epgDataLoading={epgDataLoading}
          onClose={() => {
            editChannelModal.close();
            setChannelToEdit(null);
          }}
          onSave={async (changes: ChannelMetadataChanges, saveOptions?: ChannelMetadataSaveOptions) => {
            if (Object.keys(changes).length === 0) {
              editChannelModal.close();
              setChannelToEdit(null);
              return;
            }

            // Build description of changes
            const changeDescriptions: string[] = [];
            if (changes.channel_number !== undefined) {
              changeDescriptions.push(`number to ${changes.channel_number}`);
            }
            if (changes.name !== undefined) {
              changeDescriptions.push(`name to "${changes.name}"`);
            }
            if (changes.logo_id !== undefined) {
              const logoName = changes.logo_id ? logoMap.get(changes.logo_id)?.name : null;
              changeDescriptions.push(logoName ? `logo to "${logoName}"` : 'removed logo');
            }
            if (changes.tvg_id !== undefined) {
              changeDescriptions.push(changes.tvg_id ? `TVG-ID to "${changes.tvg_id}"` : 'cleared TVG-ID');
            }
            if (changes.tvc_guide_stationid !== undefined) {
              changeDescriptions.push(changes.tvc_guide_stationid ? `Station ID to "${changes.tvc_guide_stationid}"` : 'cleared Station ID');
            }
            if (changes.epg_data_id !== undefined) {
              const epgName = changes.epg_data_id ? epgData.find((e) => e.id === changes.epg_data_id)?.name : null;
              changeDescriptions.push(epgName ? `EPG to "${epgName}"` : 'removed EPG');
            }
            if (changes.is_radio !== undefined) {
              changeDescriptions.push(changes.is_radio ? 'marked as radio' : 'marked as not radio');
            }
            if (changes.stream_profile_id !== undefined) {
              const profileName = changes.stream_profile_id ? streamProfiles.find((p) => p.id === changes.stream_profile_id)?.name : null;
              changeDescriptions.push(profileName ? `profile to "${profileName}"` : 'cleared profile');
            }

            const description = `Updated ${channelToEdit.name}: ${changeDescriptions.join(', ')}`;

            if (isEditMode && onStageUpdateChannel) {
              // The acknowledgement travels onto the staged operation, or the
              // final-state preflight refuses at Apply the very duplicate the
              // operator just approved in the modal (bd-vdxbx).
              if (saveOptions?.acknowledgedDuplicate === undefined) {
                onStageUpdateChannel(channelToEdit.id, changes, description);
              } else {
                onStageUpdateChannel(channelToEdit.id, changes, description, {
                  acknowledgedDuplicate: saveOptions.acknowledgedDuplicate,
                });
              }
            }
            // The modal only opens in Edit Mode and is closed when it ends,
            // so there is no immediate write here.
            editChannelModal.close();
            setChannelToEdit(null);
          }}
          onLogoCreate={async (url: string) => {
            // First check if logo already exists in our loaded logos array (instant!)
            const existingLogo = logos.find(l => l.url === url);
            if (existingLogo) {
              return existingLogo;
            }
            // Otherwise create new logo via API
            try {
              const name = url.split('/').pop()?.split('?')[0] || 'Logo';
              const newLogo = await api.createLogo({ name, url });
              if (onLogosChange) {
                await onLogosChange(); // Wait for logos to refresh so the new logo is available
              }
              return newLogo;
            } catch (err) {
              logger.error('Failed to create logo:', err);
              throw err;
            }
          }}
          onLogoUpload={async (file: File) => {
            try {
              const newLogo = await uploadLogoConfirmingReplace(file);
              if (onLogosChange) {
                onLogosChange();
              }
              return newLogo;
            } catch (err) {
              logger.error('Failed to upload logo:', err);
              throw err;
            }
          }}
        />
      )}

      {/* Cross-Group Move Modal */}
      {crossGroupMoveModal.isOpen && crossGroupMoveData && (
        <div className="modal-overlay">
          <div className="modal-content cross-group-move-dialog" onClick={(e) => e.stopPropagation()}>
            <h3>Move {crossGroupMoveData.channels.length > 1 ? `${crossGroupMoveData.channels.length} Channels` : 'Channel'} to Group</h3>

            <div className="cross-group-move-info">
              {crossGroupMoveData.channels.length === 1 ? (
                <p>
                  Moving <strong>{crossGroupMoveData.channels[0].name}</strong> from{' '}
                  <span className="group-tag">{crossGroupMoveData.sourceGroupName}</span> to{' '}
                  <span className="group-tag">{crossGroupMoveData.targetGroupName}</span>
                </p>
              ) : (
                <>
                  <p>
                    Moving <strong>{crossGroupMoveData.channels.length} channels</strong> from{' '}
                    <span className="group-tag">{crossGroupMoveData.sourceGroupName}</span> to{' '}
                    <span className="group-tag">{crossGroupMoveData.targetGroupName}</span>
                  </p>
                  <ul className="cross-group-move-channel-list">
                    {crossGroupMoveData.channels.slice(0, 5).map((ch) => (
                      <li key={ch.id}>
                        <span className="channel-number-badge">{ch.channel_number ?? '-'}</span>
                        {ch.name}
                      </li>
                    ))}
                    {crossGroupMoveData.channels.length > 5 && (
                      <li className="more-channels">...and {crossGroupMoveData.channels.length - 5} more</li>
                    )}
                  </ul>
                </>
              )}
            </div>

            {crossGroupMoveData.isTargetAutoSync && (
              <div className="cross-group-move-warning">
                <span className="material-icons warning-icon">warning</span>
                <div className="warning-text">
                  <strong>Auto-populated group</strong>
                  <p>
                    The target group "{crossGroupMoveData.targetGroupName}" is managed by auto channel sync.
                    Manually added channels may be affected when the provider syncs.
                  </p>
                </div>
              </div>
            )}

            <div className="cross-group-move-options">
              <div className="channel-number-section">
                <label>Channel Numbers</label>
                {crossGroupMoveData.minChannelInGroup !== null && crossGroupMoveData.maxChannelInGroup !== null && (
                  <p className="group-range-info">
                    Target group range: {crossGroupMoveData.minChannelInGroup} – {crossGroupMoveData.maxChannelInGroup}
                  </p>
                )}
              </div>

              <div className="move-option-radio-group">
                {/* Keep current numbers option */}
                <label className={`move-option-radio ${selectedNumberingOption === 'keep' ? 'selected' : ''}`}>
                  <input
                    type="radio"
                    name="numberingOption"
                    checked={selectedNumberingOption === 'keep'}
                    onChange={() => setSelectedNumberingOption('keep')}
                  />
                  <span className="material-icons">numbers</span>
                  <div className="move-option-text">
                    <strong>Keep current numbers</strong>
                    {crossGroupMoveData.channels.length === 1 ? (
                      <span>Stay at channel {crossGroupMoveData.channels[0].channel_number ?? '(none)'}</span>
                    ) : (
                      <span>Keep existing channel numbers</span>
                    )}
                  </div>
                </label>

                {/* Suggested number option */}
                {crossGroupMoveData.suggestedChannelNumber !== null && (
                  <label className={`move-option-radio ${selectedNumberingOption === 'suggested' ? 'selected' : ''}`}>
                    <input
                      type="radio"
                      name="numberingOption"
                      checked={selectedNumberingOption === 'suggested'}
                      onChange={() => setSelectedNumberingOption('suggested')}
                    />
                    <span className="material-icons">{crossGroupMoveData.insertAtPosition ? 'playlist_add' : 'add_circle'}</span>
                    <div className="move-option-text">
                      <strong>{crossGroupMoveData.insertAtPosition ? 'Insert at position' : 'Assign sequential numbers'}</strong>
                      {crossGroupMoveData.channels.length === 1 ? (
                        <span>{crossGroupMoveData.insertAtPosition ? 'Insert at' : 'Use'} channel {crossGroupMoveData.suggestedChannelNumber}</span>
                      ) : (
                        <span>Starting at {crossGroupMoveData.suggestedChannelNumber} ({crossGroupMoveData.suggestedChannelNumber}–{crossGroupMoveData.suggestedChannelNumber + crossGroupMoveData.channels.length - 1})</span>
                      )}
                    </div>
                  </label>
                )}

                {/* Custom number option */}
                <label className={`move-option-radio ${selectedNumberingOption === 'custom' ? 'selected' : ''}`}>
                  <input
                    type="radio"
                    name="numberingOption"
                    checked={selectedNumberingOption === 'custom'}
                    onChange={() => setSelectedNumberingOption('custom')}
                  />
                  <span className="material-icons">edit</span>
                  <div className="move-option-text">
                    <strong>Custom starting number</strong>
                    {selectedNumberingOption === 'custom' ? (
                      <div className="custom-number-inline">
                        <input
                          type="number"
                          className="custom-number-input-inline"
                          placeholder="Enter channel number"
                          value={customStartingNumber}
                          onChange={(e) => setCustomStartingNumber(e.target.value)}
                          onClick={(e) => e.stopPropagation()}
                          min="1"
                          autoFocus
                        />
                        {moveNumbering?.ok && moveNumbering.keepCurrentNumbers === false && crossGroupMoveData.channels.length > 1 && (
                          <span className="custom-number-range-inline">
                            → {moveNumbering.startingNumber}–{moveNumbering.startingNumber + crossGroupMoveData.channels.length - 1}
                          </span>
                        )}
                      </div>
                    ) : (
                      <span>Enter a specific channel number</span>
                    )}
                  </div>
                </label>
              </div>

              {/* Why the Move button is disabled — never leave the operator
                  guessing at a dead control (bd-gddai). */}
              {moveNumbering && !moveNumbering.ok && (
                <p className="move-numbering-blocked" role="status">
                  {moveNumbering.reason}
                </p>
              )}
            </div>

            {/* Channel Number Conflict Warning */}
            {getMoveConflicts.hasConflicts && (
              <div className="cross-group-move-conflict-warning">
                <span className="material-icons conflict-icon">swap_vert</span>
                <div className="conflict-warning-text">
                  <strong>Channel numbers will shift</strong>
                  {selectedNumberingOption === 'keep' ? (
                    <p>
                      {getMoveConflicts.conflicts.length === 1 ? (
                        <>Channel <strong>{getMoveConflicts.conflicts[0].channel_number}</strong> ({getMoveConflicts.conflicts[0].name}) already exists in this group and will have duplicate number.</>
                      ) : (
                        <>Channels {getMoveConflicts.conflicts.slice(0, 3).map(ch => ch.channel_number).join(', ')}{getMoveConflicts.conflicts.length > 3 ? ` and ${getMoveConflicts.conflicts.length - 3} more` : ''} already exist in this group and will have duplicate numbers.</>
                      )}
                    </p>
                  ) : (
                    <p>
                      {getMoveConflicts.conflicts.length === 1 ? (
                        <>Channel <strong>{getMoveConflicts.conflicts[0].channel_number}</strong> ({getMoveConflicts.conflicts[0].name}) will be shifted to {(getMoveConflicts.conflicts[0].channel_number ?? 0) + crossGroupMoveData.channels.length}.</>
                      ) : (
                        <>Existing channels ({getMoveConflicts.conflicts.slice(0, 3).map(ch => ch.channel_number).join(', ')}{getMoveConflicts.conflicts.length > 3 ? `, +${getMoveConflicts.conflicts.length - 3} more` : ''}) will be shifted up by {crossGroupMoveData.channels.length} to make room.</>
                      )}
                    </p>
                  )}
                </div>
              </div>
            )}

            {/* Source Group Renumbering Option */}
            {crossGroupMoveData.sourceGroupHasGaps && (
              <div className="cross-group-move-source-renumber">
                <label className="source-renumber-option">
                  <input
                    type="checkbox"
                    checked={renumberSourceGroup}
                    onChange={(e) => setRenumberSourceGroup(e.target.checked)}
                  />
                  <div className="source-renumber-text">
                    <strong>Close gaps in source group</strong>
                    <span>
                      Renumber remaining channels in "{crossGroupMoveData.sourceGroupName}" to remove gaps
                    </span>
                  </div>
                </label>
              </div>
            )}

            <div className="modal-actions">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={handleCrossGroupMoveCancel}
              >
                Cancel
              </button>
              <button
                className="modal-btn modal-btn-primary"
                onClick={handleMoveButtonClick}
                disabled={!isMoveButtonEnabled()}
              >
                Move {crossGroupMoveData.channels.length > 1 ? `${crossGroupMoveData.channels.length} Channels` : 'Channel'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Group Reorder Modal */}
      {groupReorderModal.isOpen && groupReorderData && (
        <div className="modal-overlay">
          <div className="modal-content cross-group-move-dialog" onClick={(e) => e.stopPropagation()}>
            <h3>Reorder Group</h3>

            <div className="cross-group-move-info">
              <p>
                Moving <strong>{groupReorderData.groupName}</strong> with{' '}
                <strong>{groupReorderData.channels.length} channel{groupReorderData.channels.length !== 1 ? 's' : ''}</strong>
                {groupReorderData.precedingGroupName && (
                  <> to after <span className="group-tag">{groupReorderData.precedingGroupName}</span></>
                )}
                {!groupReorderData.precedingGroupName && groupReorderData.newPosition === 0 && (
                  <> to the <strong>first position</strong></>
                )}
              </p>
              {groupReorderData.precedingGroupMaxChannel !== null && (
                <p className="group-range-info">
                  Preceding group ends at channel {groupReorderData.precedingGroupMaxChannel}
                </p>
              )}
              {/* bead cajrr: say whether the move itself was saved. */}
              {groupReorderData.orderSaved ? (
                <ImmediateActionNote what="Moving a group" detail={GROUP_ORDER_SAVED_NOTE} testId="group-reorder-saved-note" />
              ) : (
                <p className="group-range-info" data-testid="group-reorder-unsaved-reason">
                  {groupOrderBlockedReason}
                </p>
              )}
            </div>

            <div className="cross-group-move-options">
              <div className="channel-number-section">
                <label>Channel Numbers</label>
              </div>

              <div className="move-option-radio-group">
                {/* Keep current numbers option */}
                <label className={`move-option-radio ${groupReorderNumberingOption === 'keep' ? 'selected' : ''}`}>
                  <input
                    type="radio"
                    name="groupReorderNumberingOption"
                    checked={groupReorderNumberingOption === 'keep'}
                    onChange={() => setGroupReorderNumberingOption('keep')}
                  />
                  <span className="material-icons">numbers</span>
                  <div className="move-option-text">
                    <strong>Keep current numbers</strong>
                    {/* bead enhancedchannelmanager-zll44, superseded for a
                        Dispatcharr that saves the order by bead cajrr (PO
                        decision 2026-12-30) — see both sub-label constants. */}
                    <span>
                      {groupReorderData.orderSaved
                        ? KEEP_CURRENT_NUMBERS_SAVED_SUBLABEL
                        : KEEP_CURRENT_NUMBERS_SUBLABEL}
                    </span>
                  </div>
                </label>

                {/* Suggested number option */}
                {groupReorderData.suggestedStartingNumber !== null && (
                  <label className={`move-option-radio ${groupReorderNumberingOption === 'suggested' ? 'selected' : ''}`}>
                    <input
                      type="radio"
                      name="groupReorderNumberingOption"
                      checked={groupReorderNumberingOption === 'suggested'}
                      onChange={() => setGroupReorderNumberingOption('suggested')}
                    />
                    <span className="material-icons">auto_fix_high</span>
                    <div className="move-option-text">
                      <strong>Renumber sequentially</strong>
                      <span>
                        Starting at {groupReorderData.suggestedStartingNumber}
                        {groupReorderData.channels.length > 1 && (
                          <> ({groupReorderData.suggestedStartingNumber}–{groupReorderData.suggestedStartingNumber + groupReorderData.channels.length - 1})</>
                        )}
                      </span>
                    </div>
                  </label>
                )}

                {/* Custom number option */}
                <label className={`move-option-radio ${groupReorderNumberingOption === 'custom' ? 'selected' : ''}`}>
                  <input
                    type="radio"
                    name="groupReorderNumberingOption"
                    checked={groupReorderNumberingOption === 'custom'}
                    onChange={() => setGroupReorderNumberingOption('custom')}
                  />
                  <span className="material-icons">edit</span>
                  <div className="move-option-text">
                    <strong>Custom starting number</strong>
                    {groupReorderNumberingOption === 'custom' ? (
                      <div className="custom-number-inline">
                        <input
                          type="number"
                          className="custom-number-input-inline"
                          placeholder="Enter starting number"
                          value={groupReorderCustomNumber}
                          onChange={(e) => setGroupReorderCustomNumber(e.target.value)}
                          onClick={(e) => e.stopPropagation()}
                          min="1"
                          autoFocus
                        />
                        {groupReorderCustomStartNumber !== null && groupReorderData.channels.length > 1 && (
                          <span className="custom-number-range-inline">
                            → {groupReorderCustomStartNumber}–{groupReorderCustomStartNumber + groupReorderData.channels.length - 1}
                          </span>
                        )}
                        {groupReorderCustomStartError && (
                          <span className="field-error" role="alert">{groupReorderCustomStartError}</span>
                        )}
                      </div>
                    ) : (
                      <span>Enter a specific starting number</span>
                    )}
                  </div>
                </label>
              </div>
            </div>

            <div className="modal-actions">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={handleGroupReorderCancel}
              >
                {groupReorderData.orderSaved ? 'Skip Renumbering' : 'Cancel'}
              </button>
              <button
                className="modal-btn modal-btn-primary"
                onClick={handleGroupReorderConfirm}
                disabled={
                  groupReorderNumberingOption === 'custom' && groupReorderCustomStartNumber === null
                }
              >
                Confirm
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Sort & Renumber Modal */}
      {sortRenumberModal.isOpen && sortRenumberData && (
        <div className="modal-overlay">
          <div className="modal-content sort-renumber-dialog" onClick={(e) => e.stopPropagation()}>
            <h3>Sort & Renumber Channels</h3>

            <div className="sort-renumber-info">
              <p>
                Sort <strong>{sortRenumberData.channels.length} channels</strong> in{' '}
                <span className="group-tag">{sortRenumberData.groupName}</span> alphabetically and assign sequential numbers.
              </p>
            </div>

            <div className="sort-renumber-options">
              <div className="sort-renumber-field">
                <label htmlFor="starting-number">Starting Channel Number</label>
                <input
                  id="starting-number"
                  type="number"
                  min="1"
                  value={sortRenumberStartingNumber}
                  onChange={(e) => setSortRenumberStartingNumber(e.target.value)}
                  className="sort-renumber-input"
                  autoFocus
                />
                {sortRenumberStartError && (
                  <span className="field-error" role="alert">{sortRenumberStartError}</span>
                )}
                {sortRenumberStartNumber !== null && (
                  <span className="sort-renumber-range">
                    Channels will be numbered {sortRenumberStartNumber} – {sortRenumberStartNumber + sortRenumberData.channels.length - 1}
                  </span>
                )}
              </div>
              <div className="sort-renumber-field sort-renumber-order-field">
                <label id="sort-renumber-order-label">Sort Order</label>
                <div
                  className="sort-renumber-order"
                  role="radiogroup"
                  aria-labelledby="sort-renumber-order-label"
                >
                  <label className="sort-renumber-checkbox">
                    <input
                      type="radio"
                      name="sort-renumber-order"
                      checked={sortRenumberOrder === 'asc'}
                      onChange={() => setSortRenumberOrder('asc')}
                    />
                    <span>Ascending (A → Z)</span>
                  </label>
                  <label className="sort-renumber-checkbox">
                    <input
                      type="radio"
                      name="sort-renumber-order"
                      checked={sortRenumberOrder === 'desc'}
                      onChange={() => setSortRenumberOrder('desc')}
                    />
                    <span>Descending (Z → A)</span>
                  </label>
                </div>
              </div>
              <label className="sort-renumber-checkbox">
                <input
                  type="checkbox"
                  checked={sortStripNumbers}
                  onChange={(e) => setSortStripNumbers(e.target.checked)}
                />
                <span>Ignore channel numbers in names when sorting</span>
              </label>
              <label className="sort-renumber-checkbox">
                <input
                  type="checkbox"
                  checked={sortIgnoreCountry}
                  onChange={(e) => setSortIgnoreCountry(e.target.checked)}
                />
                <span>Ignore country prefix when sorting (e.g., "US | ", "UK: ")</span>
              </label>
              <label className="sort-renumber-checkbox">
                <input
                  type="checkbox"
                  checked={sortRenumberUpdateNames}
                  onChange={(e) => setSortRenumberUpdateNames(e.target.checked)}
                />
                <span>Update channel numbers in names (e.g., "209 | A&E" → "200 | A&E")</span>
              </label>
            </div>

            {/* Preview of sorted order */}
            <div className="sort-renumber-preview">
              <label>Preview (sorted {sortRenumberOrder === 'desc' ? 'Z–A' : 'A–Z'})</label>
              <ul className="sort-renumber-preview-list">
                {[...sortRenumberData.channels]
                  .sort((a, b) =>
                    compareChannelNames(a.name, b.name, {
                      stripNumbers: sortStripNumbers,
                      ignoreCountry: sortIgnoreCountry,
                      order: sortRenumberOrder,
                    })
                  )
                  .slice(0, 5)
                  .map((ch, index) => {
                    // No fabricated start. This used to read
                    // `parseInt(...) || 1`, so a refused entry previewed a run
                    // beginning at 1 that nothing would ever produce
                    // (bead enhancedchannelmanager-j3pyx). The sorted ORDER is
                    // still worth showing while the field is unusable, because
                    // it does not depend on the number.
                    const newNumber = sortRenumberStartNumber === null
                      ? null
                      : sortRenumberStartNumber + index;
                    const newName = sortRenumberUpdateNames && ch.channel_number !== null && newNumber !== null
                      ? computeAutoRename(ch.name, ch.channel_number, newNumber)
                      : undefined;
                    return (
                      <li key={ch.id}>
                        <span className="preview-old-number">{ch.channel_number ?? '-'}</span>
                        {newNumber !== null && (
                          <>
                            <span className="preview-arrow">→</span>
                            <span className="preview-new-number">{newNumber}</span>
                          </>
                        )}
                        {newName ? (
                          <>
                            <span className="preview-name preview-name-old">{ch.name}</span>
                            <span className="preview-arrow">→</span>
                            <span className="preview-name preview-name-new">{newName}</span>
                          </>
                        ) : (
                          <span className="preview-name">{ch.name}</span>
                        )}
                      </li>
                    );
                  })}
                {sortRenumberData.channels.length > 5 && (
                  <li className="more-channels">...and {sortRenumberData.channels.length - 5} more</li>
                )}
              </ul>
            </div>

            <div className="modal-actions">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={handleSortRenumberCancel}
              >
                Cancel
              </button>
              <button
                className="modal-btn modal-btn-primary"
                onClick={handleSortRenumberConfirm}
                disabled={sortRenumberStartNumber === null}
              >
                Sort & Renumber
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Mass Renumber Modal */}
      {massRenumberModal.isOpen && massRenumberChannels.length > 0 && (
        <div className="modal-overlay">
          <div className="modal-content mass-renumber-dialog" onClick={(e) => e.stopPropagation()}>
            <h3>Renumber Channels</h3>

            <div className="mass-renumber-info">
              <p>
                Assign new sequential numbers to <strong>{massRenumberChannels.length} selected channel{massRenumberChannels.length !== 1 ? 's' : ''}</strong>.
              </p>
            </div>

            <div className="mass-renumber-options">
              <div className="mass-renumber-field">
                <label htmlFor="mass-renumber-start">Starting Channel Number</label>
                <input
                  id="mass-renumber-start"
                  type="number"
                  min="1"
                  value={massRenumberStartingNumber}
                  onChange={(e) => setMassRenumberStartingNumber(e.target.value)}
                  className="mass-renumber-input"
                  autoFocus
                />
                {massRenumberStartError && (
                  <span className="field-error" role="alert">{massRenumberStartError}</span>
                )}
                {massRenumberStartNumber !== null && (
                  <span className="mass-renumber-range">
                    Channels will be numbered {massRenumberStartNumber} – {massRenumberStartNumber + massRenumberChannels.length - 1}
                  </span>
                )}
              </div>
              <label className="modal-checkbox-label">
                <input
                  type="checkbox"
                  checked={massRenumberUpdateNames}
                  onChange={(e) => setMassRenumberUpdateNames(e.target.checked)}
                />
                Update channel numbers in names (e.g., "209 | A&E" → "200 | A&E")
              </label>
            </div>

            {/* Conflict Warning. `hasConflicts` is only ever true for a start
                number the whole-number rule accepted, so the range below is
                the one the operation will actually claim. */}
            {getMassRenumberConflicts.hasConflicts && massRenumberStartNumber !== null && (
              <div className="mass-renumber-conflict-warning">
                <span className="material-icons conflict-icon">warning</span>
                <div className="conflict-warning-content">
                  <strong>{getMassRenumberConflicts.conflicts.length} channel{getMassRenumberConflicts.conflicts.length !== 1 ? 's' : ''} will be displaced</strong>
                  <p>
                    The following channels are in the target range ({massRenumberStartNumber} – {massRenumberStartNumber + massRenumberChannels.length - 1}):
                  </p>
                  <ul className="conflict-channel-list">
                    {getMassRenumberConflicts.conflicts.slice(0, 5).map(ch => (
                      <li key={ch.id}>
                        <span className="conflict-channel-number">{ch.channel_number}</span>
                        <span className="conflict-channel-name">{ch.name}</span>
                      </li>
                    ))}
                    {getMassRenumberConflicts.conflicts.length > 5 && (
                      <li className="more-conflicts">...and {getMassRenumberConflicts.conflicts.length - 5} more</li>
                    )}
                  </ul>
                </div>
              </div>
            )}

            {/* Preview */}
            <div className="mass-renumber-preview">
              <label>Preview</label>
              <ul className="mass-renumber-preview-list">
                {massRenumberChannels.slice(0, 5).map((ch, index) => {
                  // See the Sort & Renumber preview: no fabricated start, so a
                  // refused entry previews no new numbers at all rather than a
                  // run beginning at 1 (bead enhancedchannelmanager-j3pyx).
                  const newNumber = massRenumberStartNumber === null
                    ? null
                    : massRenumberStartNumber + index;
                  const hasChange = newNumber !== null && ch.channel_number !== newNumber;
                  const newName = massRenumberUpdateNames && ch.channel_number !== null && newNumber !== null
                    ? computeAutoRename(ch.name, ch.channel_number, newNumber)
                    : undefined;
                  return (
                    <li key={ch.id} className={hasChange ? 'has-change' : ''}>
                      <span className="preview-old-number">{ch.channel_number ?? '-'}</span>
                      {newNumber !== null && (
                        <>
                          <span className="preview-arrow">→</span>
                          <span className="preview-new-number">{newNumber}</span>
                        </>
                      )}
                      {newName ? (
                        <>
                          <span className="preview-name preview-name-old">{ch.name}</span>
                          <span className="preview-arrow">→</span>
                          <span className="preview-name preview-name-new">{newName}</span>
                        </>
                      ) : (
                        <span className="preview-name">{ch.name}</span>
                      )}
                    </li>
                  );
                })}
                {massRenumberChannels.length > 5 && (
                  <li className="more-channels">...and {massRenumberChannels.length - 5} more</li>
                )}
              </ul>
            </div>

            <div className="modal-actions">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={handleMassRenumberCancel}
              >
                Cancel
              </button>
              {getMassRenumberConflicts.hasConflicts ? (
                <button
                  className="modal-btn modal-btn-primary"
                  onClick={() => handleMassRenumberConfirm(true)}
                  disabled={massRenumberStartNumber === null}
                  title={massRenumberStartNumber === null
                    ? undefined
                    : `Shift ${getMassRenumberConflicts.conflicts.length} conflicting channel(s) to numbers ${massRenumberStartNumber + massRenumberChannels.length} and up`}
                >
                  <span className="material-icons">swap_vert</span>
                  Shift & Renumber
                </button>
              ) : (
                <button
                  className="modal-btn modal-btn-primary"
                  onClick={() => handleMassRenumberConfirm(false)}
                  disabled={massRenumberStartNumber === null}
                >
                  Renumber
                </button>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Renumber All Groups Modal */}
      {renumberAllGroupsModal.isOpen && (
        <div className="modal-overlay" onClick={() => {
          renumberAllGroupsModal.close();
          setRenumberAllStartingNumber('1');
          setRenumberAllUpdateNames(true);
          setRenumberAllGroupOverrides({});
        }}>
          <div className="modal-container modal-md" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h2>
                <span className="material-icons">format_list_numbered</span>
                Renumber All Groups
              </h2>
              <button className="modal-close-btn" onClick={() => {
                renumberAllGroupsModal.close();
                setRenumberAllStartingNumber('1');
                setRenumberAllUpdateNames(true);
                setRenumberAllGroupOverrides({});
              }} aria-label="Close" title="Close">
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>

            <div className="modal-body">
              <p className="modal-description">
                Assign sequential numbers across <strong>{renumberAllGroupsPreview.groups.length} group{renumberAllGroupsPreview.groups.length !== 1 ? 's' : ''}</strong> ({renumberAllGroupsPreview.totalChannels} channel{renumberAllGroupsPreview.totalChannels !== 1 ? 's' : ''}).
                {autoSyncRelatedGroups.size > 0 && ' Auto-sync groups excluded.'}
              </p>

              <div className="modal-form-group">
                <label htmlFor="renumber-all-start">Starting Channel Number</label>
                <input
                  id="renumber-all-start"
                  type="number"
                  min="1"
                  value={renumberAllStartingNumber}
                  onChange={(e) => setRenumberAllStartingNumber(e.target.value)}
                  autoFocus
                />
                {renumberAllStartError && (
                  <span className="field-error" role="alert">{renumberAllStartError}</span>
                )}
              </div>

              <label className="modal-checkbox-label">
                <input
                  type="checkbox"
                  checked={renumberAllUpdateNames}
                  onChange={(e) => setRenumberAllUpdateNames(e.target.checked)}
                />
                Update channel numbers in names
              </label>

              {renumberAllGroupsPreview.groups.length > 0 && (
                <div className="renumber-all-preview">
                  <label>Preview</label>
                  <ul className="renumber-all-preview-list">
                    {renumberAllGroupsPreview.groups.map((g) => (
                      <li key={g.key}>
                        <span className="renumber-all-group-name">{g.name}</span>
                        <span className="renumber-all-group-count">{g.count} ch</span>
                        <input
                          type="number"
                          min="1"
                          className="renumber-all-group-start"
                          value={renumberAllGroupOverrides[g.key] ?? ''}
                          placeholder={String(g.from)}
                          onChange={(e) => {
                            setRenumberAllGroupOverrides(prev => {
                              const next = { ...prev };
                              if (e.target.value === '') {
                                delete next[g.key];
                              } else {
                                next[g.key] = e.target.value;
                              }
                              return next;
                            });
                          }}
                          title="Custom starting number for this group"
                        />
                        {renumberAllOverrideErrors.has(g.key) ? (
                          <span className="field-error" role="alert">
                            {renumberAllOverrideErrors.get(g.key)}
                          </span>
                        ) : (
                          <span className="renumber-all-group-range">{g.from}–{g.to}</span>
                        )}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>

            <div className="modal-footer">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={() => {
                  renumberAllGroupsModal.close();
                  setRenumberAllStartingNumber('1');
                  setRenumberAllUpdateNames(true);
                  setRenumberAllGroupOverrides({});
                }}
              >
                Cancel
              </button>
              <button
                className="modal-btn modal-btn-primary"
                onClick={handleRenumberAllGroupsConfirm}
                disabled={
                  renumberAllStartNumber === null ||
                  renumberAllOverrideErrors.size > 0 ||
                  renumberAllGroupsPreview.totalChannels === 0
                }
              >
                <span className="material-icons">format_list_numbered</span>
                Renumber All
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Channel Profiles Modal */}
      <ChannelProfilesListModal
        isOpen={profilesModal.isOpen}
        onClose={() => profilesModal.close()}
        onSaved={() => {
          if (onChannelProfilesChange) {
            onChannelProfilesChange();
          }
        }}
        channels={channels}
        channelGroups={channelGroups}
        isEditMode={isEditMode}
        stagedSideEffects={stagedSideEffects}
        onStageSetProfileMembership={onStageSetProfileMembership}
        onStartBatch={onStartBatch}
        onEndBatch={onEndBatch}
        readOnly={!canChangeGroupsAndProfiles}
      />

      <div className="pane-filters">
        <div className="search-row">
          <div className="search-input-wrapper">
            <input
              type="text"
              placeholder="Search channels..."
              aria-label="Search channels"
              value={searchTerm}
              onChange={(e) => onSearchChange(e.target.value)}
              className="search-input"
            />
            {searchTerm && (
              <button
                type="button"
                className="search-clear-btn"
                onClick={() => onSearchChange('')}
                title="Clear search"
                aria-label="Clear search"
              >
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            )}
          </div>
          {/* Expand/Collapse All Buttons */}
          <div className="expand-collapse-buttons">
            <button
              className="expand-collapse-btn"
              onClick={() => {
                // Get all visible group IDs
                const visibleGroupIds: number[] = [];
                filteredChannelGroups.forEach((g) => visibleGroupIds.push(g.id));
                selectedGroups.forEach((groupId) => {
                  const isEmpty = !channelsByGroup[groupId] || channelsByGroup[groupId].length === 0;
                  if (isEmpty && shouldShowGroup(groupId) && !visibleGroupIds.includes(groupId)) {
                    visibleGroupIds.push(groupId);
                  }
                });
                newlyCreatedGroupIds.forEach((groupId) => {
                  const isEmpty = !channelsByGroup[groupId] || channelsByGroup[groupId].length === 0;
                  const notAlreadyRendered = !filteredChannelGroups.some((g) => g.id === groupId) && !selectedGroups.includes(groupId);
                  if (isEmpty && notAlreadyRendered && shouldShowGroup(groupId) && !visibleGroupIds.includes(groupId)) {
                    visibleGroupIds.push(groupId);
                  }
                });
                // Include ungrouped (as 0) if it has channels
                if (channelsByGroup.ungrouped?.length > 0) {
                  visibleGroupIds.push(0); // 0 represents 'ungrouped'
                }
                // Expand all
                setExpandedGroups((prev) => {
                  const newState = { ...prev };
                  visibleGroupIds.forEach((id) => {
                    newState[id] = true;
                  });
                  return newState;
                });
              }}
              title="Expand all groups"
              aria-label="Expand all groups"
            >
              <span className="material-icons" aria-hidden="true">unfold_more</span>
            </button>
            <button
              className="expand-collapse-btn"
              onClick={() => {
                // Collapse all
                setExpandedGroups({});
              }}
              title="Collapse all groups"
              aria-label="Collapse all groups"
            >
              <span className="material-icons" aria-hidden="true">unfold_less</span>
            </button>
          </div>
        </div>
        <div className="pane-filters-row">
        <div className="group-filter-dropdown" ref={dropdownRef}>
          <button
            className="group-filter-button"
            onClick={() => setGroupDropdownOpen(!groupDropdownOpen)}
          >
            <span>
              {selectedGroups.length === 0
                ? 'No groups selected'
                : `${selectedGroups.length} group${selectedGroups.length > 1 ? 's' : ''} selected`}
            </span>
            <span className="dropdown-arrow">{groupDropdownOpen ? '▲' : '▼'}</span>
          </button>
          {groupDropdownOpen && (
            <div className="group-filter-menu">
              <div className="group-filter-search">
                <input
                  ref={groupFilterSearchRef}
                  type="text"
                  placeholder="Search groups..."
                  value={groupFilterSearch}
                  onChange={(e) => setGroupFilterSearch(e.target.value)}
                  className="group-filter-search-input"
                  autoFocus
                />
                {groupFilterSearch && (
                  <button
                    className="group-filter-search-clear"
                    onClick={() => setGroupFilterSearch('')}
                    title="Clear search"
                    aria-label="Clear search"
                  >
                    <span className="material-icons" aria-hidden="true">close</span>
                  </button>
                )}
              </div>
              <div className="group-filter-actions">
                <button
                  className="group-filter-action"
                  onClick={() => {
                    // Select all visible groups
                    const visibleGroups = allGroupsSorted.filter((g) =>
                      g.name.toLowerCase().includes(groupFilterSearch.toLowerCase())
                    );
                    onSelectedGroupsChange(visibleGroups.map((g) => g.id));
                  }}
                >
                  Select All
                </button>
                <button
                  className="group-filter-action"
                  onClick={() => onSelectedGroupsChange([])}
                >
                  Clear All
                </button>
              </div>
              <div className="group-filter-options">
                {allGroupsSorted
                  .filter((g) => g.name.toLowerCase().includes(groupFilterSearch.toLowerCase()))
                  .sort((a, b) => {
                    const aSelected = selectedGroups.includes(a.id);
                    const bSelected = selectedGroups.includes(b.id);
                    if (aSelected && !bSelected) return -1;
                    if (!aSelected && bSelected) return 1;
                    return naturalCompare(a.name, b.name);
                  })
                  .map((group) => (
                    <label key={group.id} className="group-filter-option">
                      <input
                        type="checkbox"
                        checked={selectedGroups.includes(group.id)}
                        onChange={(e) => {
                          if (e.target.checked) {
                            onSelectedGroupsChange([...selectedGroups, group.id]);
                          } else {
                            onSelectedGroupsChange(selectedGroups.filter((id) => id !== group.id));
                          }
                        }}
                      />
                      <span className="group-option-name">{group.name}</span>
                      <span className="group-option-count">({channelsByGroup[group.id]?.length || 0})</span>
                    </label>
                  ))}
                {allGroupsSorted.filter((g) => g.name.toLowerCase().includes(groupFilterSearch.toLowerCase())).length === 0 && (
                  <div className="group-filter-empty empty-inline">No groups match "{groupFilterSearch}"</div>
                )}
              </div>
            </div>
          )}
        </div>

        {/* Channel List Filter Settings */}
        <div className="filter-settings-dropdown" ref={filterSettingsRef}>
          <button
            className={`filter-settings-button${channelListFilters?.filterMissingLogo || channelListFilters?.filterMissingTvgId || channelListFilters?.filterMissingEpgData || channelListFilters?.filterMissingGracenote || !channelListFilters?.filterFailedStreams || !channelListFilters?.filterWorkingStreams || !channelListFilters?.filterUnprobedStreams ? ' filter-active' : ''}`}
            onClick={() => setFilterSettingsOpen(!filterSettingsOpen)}
            title="Channel List Filters"
            aria-label="Channel List Filters"
          >
            <span className="material-icons" style={{ fontSize: '18px' }} aria-hidden="true">tune</span>
          </button>
          {filterSettingsOpen && channelListFilters && (
            <div className="filter-settings-menu">
              <div className="filter-settings-header">Channel List Filters</div>
              <div className="filter-settings-options">
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.showEmptyGroups}
                    onChange={(e) => onChannelListFiltersChange?.({ showEmptyGroups: e.target.checked })}
                  />
                  <span>Show Empty Groups</span>
                </label>
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.showNewlyCreatedGroups}
                    onChange={(e) => onChannelListFiltersChange?.({ showNewlyCreatedGroups: e.target.checked })}
                  />
                  <span>Show Newly Created Groups</span>
                </label>
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.showProviderGroups}
                    onChange={(e) => onChannelListFiltersChange?.({ showProviderGroups: e.target.checked })}
                  />
                  <span>Show Provider Groups</span>
                </label>
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.showManualGroups}
                    onChange={(e) => onChannelListFiltersChange?.({ showManualGroups: e.target.checked })}
                  />
                  <span>Show Manual Groups</span>
                </label>
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.showAutoChannelGroups}
                    onChange={(e) => onChannelListFiltersChange?.({ showAutoChannelGroups: e.target.checked })}
                  />
                  <span>Show Auto Channel Groups</span>
                </label>
                <div className="filter-settings-separator" />
                <div className="filter-settings-subheader">Missing Data</div>
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.filterMissingLogo ?? false}
                    onChange={(e) => onChannelListFiltersChange?.({ filterMissingLogo: e.target.checked })}
                  />
                  <span>Missing Logo</span>
                </label>
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.filterMissingTvgId ?? false}
                    onChange={(e) => onChannelListFiltersChange?.({ filterMissingTvgId: e.target.checked })}
                  />
                  <span>Missing TVG-ID</span>
                </label>
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.filterMissingEpgData ?? false}
                    onChange={(e) => onChannelListFiltersChange?.({ filterMissingEpgData: e.target.checked })}
                  />
                  <span>Missing EPG Data</span>
                </label>
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.filterMissingGracenote ?? false}
                    onChange={(e) => onChannelListFiltersChange?.({ filterMissingGracenote: e.target.checked })}
                  />
                  <span>Missing Gracenote</span>
                </label>
                <div className="filter-settings-separator" />
                <div className="filter-settings-subheader">Stream Status</div>
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.filterFailedStreams ?? false}
                    onChange={(e) => onChannelListFiltersChange?.({ filterFailedStreams: e.target.checked })}
                  />
                  <span>Failed Streams</span>
                </label>
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.filterWorkingStreams ?? false}
                    onChange={(e) => onChannelListFiltersChange?.({ filterWorkingStreams: e.target.checked })}
                  />
                  <span>Working Streams</span>
                </label>
                <label className="filter-settings-option">
                  <input
                    type="checkbox"
                    checked={channelListFilters.filterUnprobedStreams ?? false}
                    onChange={(e) => onChannelListFiltersChange?.({ filterUnprobedStreams: e.target.checked })}
                  />
                  <span>Unprobed Streams</span>
                </label>
                <div className="filter-settings-separator" />
                <button
                  type="button"
                  className="filter-settings-link"
                  onClick={() => {
                    setFilterSettingsOpen(false);
                    window.dispatchEvent(new CustomEvent(NAVIGATE_TO_ORPHANED_GROUPS_EVENT));
                  }}
                >
                  <span className="material-icons" aria-hidden="true" style={{ fontSize: '16px' }}>cleaning_services</span>
                  Clean up empty groups&hellip;
                </button>
              </div>
            </div>
          )}
        </div>
        </div>
      </div>

      <div
        className={`pane-content ${streamGroupDragOver ? 'stream-group-drop-target' : ''}`}
        onDragOver={handlePaneDragOver}
        onDragLeave={handlePaneDragLeave}
        onDrop={handlePaneDrop}
      >
        <div className={`channel-column-headers ${isEditMode ? 'edit-mode' : ''}`} aria-hidden="true">
          <span className="channel-column-number">Number</span>
          <span className="channel-column-identity">Channel / Guide</span>
          <span className="channel-column-streams">Streams</span>
        </div>
        {loading ? (
          <div className="loading">Loading channels...</div>
        ) : (
          // Gate DndContext mount on edit mode — every mounted @dnd-kit
          // DndContext attaches MutationObservers to document.body via
          // useRect(), which leaks under busy notification streams (gh #207).
          // When not in edit mode, drag handles are no-ops anyway (useSortable
          // is disabled and drop zones are gated on isEditMode), so skipping
          // the wrapper is purely a memory optimization.
          isEditMode ? (
          <DndContext
            sensors={sensors}
            collisionDetection={closestCenter}
            onDragStart={handleDragStart}
            onDragOver={handleDragOver}
            onDragEnd={handleDragEnd}
          >
            {/* Drop zone before first group */}
            {streamGroupDragOver && isEditMode && (
              <div
                className={`stream-group-drop-zone ${streamGroupDropTarget?.afterGroupId === null ? 'active' : ''}`}
                onDragOver={(e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  setStreamGroupDropTarget({ afterGroupId: null });
                }}
                onDragLeave={(e) => {
                  if (!e.currentTarget.contains(e.relatedTarget as Node)) {
                    setStreamGroupDropTarget(null);
                  }
                }}
              >
                <div className="drop-zone-indicator">
                  <span className="material-icons">add</span>
                  <span>Drop here to insert at beginning</span>
                </div>
              </div>
            )}
            {/* Always render Uncategorized at the top (even when empty) */}
            {renderGroup(
              'ungrouped',
              'Uncategorized',
              channelsByGroup.ungrouped || [],
              (channelsByGroup.ungrouped?.length ?? 0) === 0
            )}
            {/* Drop zone after Uncategorized */}
            {streamGroupDragOver && isEditMode && (
              <div
                className={`stream-group-drop-zone ${streamGroupDropTarget?.afterGroupId === 'ungrouped' ? 'active' : ''}`}
                onDragOver={(e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  setStreamGroupDropTarget({ afterGroupId: 'ungrouped' });
                }}
                onDragLeave={(e) => {
                  if (!e.currentTarget.contains(e.relatedTarget as Node)) {
                    setStreamGroupDropTarget(null);
                  }
                }}
              >
                <div className="drop-zone-indicator">
                  <span className="material-icons">add</span>
                  <span>Drop here to insert after Uncategorized</span>
                </div>
              </div>
            )}
            {/* Wrap groups in SortableContext for drag-and-drop reordering */}
            <SortableContext
              items={filteredChannelGroups.map((g) => `group-${g.id}`)}
              strategy={verticalListSortingStrategy}
            >
              {/* Render filtered groups with channels, with drop zones between them */}
              {filteredChannelGroups.map((group) => (
                <React.Fragment key={group.id}>
                  {renderGroup(group.id, renamedGroupNames.get(group.id) || group.name, channelsByGroup[group.id] || [])}
                  {/* Drop zone after each group */}
                  {streamGroupDragOver && isEditMode && (
                    <div
                      className={`stream-group-drop-zone ${streamGroupDropTarget?.afterGroupId === group.id ? 'active' : ''}`}
                      onDragOver={(e) => {
                        e.preventDefault();
                        e.stopPropagation();
                        setStreamGroupDropTarget({ afterGroupId: group.id });
                      }}
                      onDragLeave={(e) => {
                        if (!e.currentTarget.contains(e.relatedTarget as Node)) {
                          setStreamGroupDropTarget(null);
                        }
                      }}
                    >
                      <div className="drop-zone-indicator">
                        <span className="material-icons">add</span>
                        <span>Drop here to insert after {group.name}</span>
                      </div>
                    </div>
                  )}
                </React.Fragment>
              ))}
            </SortableContext>
            {/* Render selected empty groups that pass the filter */}
            {selectedGroups
              .filter((groupId) => {
                const isEmpty = !channelsByGroup[groupId] || channelsByGroup[groupId].length === 0;
                return isEmpty && shouldShowGroup(groupId);
              })
              .map((groupId) => {
                const group = channelGroups.find((g) => g.id === groupId);
                return group ? renderGroup(group.id, renamedGroupNames.get(group.id) || group.name, [], true) : null;
              })
            }
            {/* Render newly created empty groups that pass the filter */}
            {Array.from(newlyCreatedGroupIds)
              .filter((groupId) => {
                const isEmpty = !channelsByGroup[groupId] || channelsByGroup[groupId].length === 0;
                const notAlreadyRendered = !filteredChannelGroups.some((g) => g.id === groupId) && !selectedGroups.includes(groupId);
                return isEmpty && notAlreadyRendered && shouldShowGroup(groupId);
              })
              .map((groupId) => {
                const group = channelGroups.find((g) => g.id === groupId);
                return group ? renderGroup(group.id, renamedGroupNames.get(group.id) || group.name, [], true) : null;
              })
            }

            {/* Drag overlay - shows what's being dragged */}
            <DragOverlay dropAnimation={null}>
              {activeDragId !== null && (() => {
                const draggedChannel = localChannels.find((c) => c.id === activeDragId);
                if (!draggedChannel) return null;

                // Check if dragging multiple selected channels
                const isDraggedPartOfSelection = selectedChannelIds.has(activeDragId);
                const dragCount = isDraggedPartOfSelection ? selectedChannelIds.size : 1;

                return (
                  <div className="drag-overlay-item">
                    <span className="material-icons drag-overlay-icon">drag_indicator</span>
                    <span className="drag-overlay-number">{draggedChannel.channel_number ?? '-'}</span>
                    <span className="drag-overlay-name">{draggedChannel.name}</span>
                    {dragCount > 1 && (
                      <span className="drag-overlay-count">+{dragCount - 1} more</span>
                    )}
                  </div>
                );
              })()}
            </DragOverlay>
          </DndContext>
          ) : (
            <>
              {/* Read-only render path: no DndContext, no MutationObservers.
                  Drop zones and DragOverlay are gated on isEditMode upstream
                  so they would no-op anyway. */}
              {renderGroup(
                'ungrouped',
                'Uncategorized',
                channelsByGroup.ungrouped || [],
                (channelsByGroup.ungrouped?.length ?? 0) === 0
              )}
              {filteredChannelGroups.map((group) => (
                <React.Fragment key={group.id}>
                  {renderGroup(group.id, renamedGroupNames.get(group.id) || group.name, channelsByGroup[group.id] || [])}
                </React.Fragment>
              ))}
              {selectedGroups
                .filter((groupId) => {
                  const isEmpty = !channelsByGroup[groupId] || channelsByGroup[groupId].length === 0;
                  return isEmpty && shouldShowGroup(groupId);
                })
                .map((groupId) => {
                  const group = channelGroups.find((g) => g.id === groupId);
                  return group ? renderGroup(group.id, renamedGroupNames.get(group.id) || group.name, [], true) : null;
                })
              }
              {Array.from(newlyCreatedGroupIds)
                .filter((groupId) => {
                  const isEmpty = !channelsByGroup[groupId] || channelsByGroup[groupId].length === 0;
                  const notAlreadyRendered = !filteredChannelGroups.some((g) => g.id === groupId) && !selectedGroups.includes(groupId);
                  return isEmpty && notAlreadyRendered && shouldShowGroup(groupId);
                })
                .map((groupId) => {
                  const group = channelGroups.find((g) => g.id === groupId);
                  return group ? renderGroup(group.id, renamedGroupNames.get(group.id) || group.name, [], true) : null;
                })
              }
            </>
          )
        )}

        {/* Stream Preview Modal */}
        <PreviewStreamModal
          isOpen={previewStream !== null || previewChannel !== null}
          onClose={handleClosePreview}
          stream={previewStream}
          channel={previewChannel}
          channelName={previewChannelName}
          providerName={previewStream?.m3u_account ? providers.find((p) => p.id === previewStream.m3u_account)?.name : undefined}
        />

        {/* CSV Import Modal */}
        <CSVImportModal
          isOpen={csvImportModal.isOpen}
          onClose={() => csvImportModal.close()}
          onSuccess={() => {
            // Trigger a refresh of channels and groups data, adding new groups to filter
            logger.info('[ChannelsPane] CSV import onSuccess triggered, refreshing data...');
            if (onCSVImportComplete) {
              onCSVImportComplete();
            } else {
              // Fallback if new callback not provided
              onChannelGroupsChange?.();
              onChannelsChange?.();
            }
          }}
        />

        {/* Merge Channels Modal */}
        {mergeModal.isOpen && mergeChannelIds.length >= 2 && (
          <MergeChannelsModal
            isEditMode={isEditMode}
            channels={channels.filter((c) => mergeChannelIds.includes(c.id))}
            logos={logos}
            epgData={epgData.map((e) => ({
              id: e.id,
              tvg_id: e.tvg_id,
              name: e.name,
              icon_url: e.icon_url,
              epg_source: e.epg_source,
            }))}
            epgSources={epgSources.map((s) => ({
              id: s.id,
              name: s.name,
              source_type: s.source_type,
              priority: s.priority,
            }))}
            channelGroups={channelGroups}
            streamProfiles={streamProfiles}
            streams={allStreams.map((s) => ({
              id: s.id,
              name: s.name,
              m3u_account: s.m3u_account,
            }))}
            onClose={() => {
              mergeModal.close();
              setMergeChannelIds([]);
            }}
            onMerged={() => {
              mergeModal.close();
              setMergeChannelIds([]);
              onClearChannelSelection?.();
              onChannelsChange?.();
              onChannelGroupsChange?.();
            }}
          />
        )}
      </div>
    </div>
  );
}

/**
 * Types for Edit Mode functionality
 *
 * Edit Mode allows staging changes locally before committing to the server.
 * Changes are queued as operations and can be reviewed before applying.
 */

import type { Channel, ChannelSnapshot, ChannelGroup } from './index';
import type { PersistedStagedLedger, RestoreStagedLedgerInput } from '../utils/stagedLedgerStorage';
import type { AutomaticRename } from '../utils/channelNumberPlan';
import type {
  NumberingConflict,
  ReconcileDecision,
  ReconcileResult,
} from '../utils/channelNumberConcurrency';

export type { AutomaticRename, NumberingConflict, ReconcileDecision, ReconcileResult };

/**
 * The operator's recorded consent to ONE specific channel-number collision
 * (bead enhancedchannelmanager-vdxbx).
 *
 * ONE RECORD, NOT TWO FIELDS, because the number alone does not describe what
 * was consented to. An operator shown "102 is used by Bravo — use it anyway?"
 * agreed to share 102 WITH BRAVO. If Bravo later moves off 102 and Delta moves
 * on, the collision the Apply would create is one the operator was never shown,
 * and an acknowledgement carrying only the number would authorise it anyway.
 * Keeping the number and the occupants in one object makes a half-recorded
 * acknowledgement — a number with nobody attached — unrepresentable rather
 * than merely discouraged.
 *
 * Both halves are plain JSON, so the record survives the sessionStorage ledger
 * and the wire with no extra plumbing.
 */
export interface DuplicateNumberAcknowledgement {
  /** The channel number the operator was warned about and chose anyway. */
  number: number;
  /**
   * The ids of the channels the warning named as already holding `number`,
   * exactly as the operator saw them. Excludes the channel being staged: a
   * channel never collides with itself.
   */
  occupantChannelIds: number[];
}

/**
 * The operator's recorded answer to "somebody else changed this channel's
 * number since you started — write over it anyway?" (bead
 * `enhancedchannelmanager-ic884.4`).
 *
 * The same shape of consent as {@link DuplicateNumberAcknowledgement} and for
 * the same reason: it names the SPECIFIC change it agreed to overwrite, so it
 * cannot outlive it. If the server value moves again between the decision and
 * Apply, the acknowledgement stops matching and the operator is asked about
 * the change that is really there rather than silently overwriting it on the
 * strength of an answer to a different question.
 *
 * Rides on the staged operation, never in a registry beside it, so undoing the
 * operation withdraws the decision, the sessionStorage ledger carries it with
 * no extra plumbing, and deleting an unrelated earlier action cannot empty it.
 */
export interface ConcurrentNumberAcknowledgement {
  channelId: number;
  /** The number the edit session was staged against. */
  baselineNumber: number | null;
  /** The number the server held when the operator was shown the conflict. */
  serverNumber: number | null;
}

/**
 * Bookkeeping a caller can attach to a staged channel update that is not part
 * of the Dispatcharr payload.
 */
export interface StageUpdateChannelOptions {
  /**
   * The collision the operator was warned about and chose to accept (bead
   * enhancedchannelmanager-vdxbx). Recorded so the final-state preflight can
   * tell a deliberate duplicate from an accidental one and does not
   * re-litigate a decision the operator already made.
   */
  acknowledgedDuplicate?: DuplicateNumberAcknowledgement;
}

/**
 * API operation specifications - discriminated union of all API calls
 * that can be staged during edit mode
 */
export type ApiCallSpec =
  /**
   * `acknowledgedDuplicate` is the operator's recorded answer to "that number
   * is already used by another channel — use it anyway?" (bead
   * enhancedchannelmanager-vdxbx). It rides on the OPERATION rather than in a
   * registry beside it for three reasons: it survives the sessionStorage
   * ledger with no extra plumbing, undoing the operation withdraws the
   * acknowledgement automatically, and deleting an unrelated earlier action
   * cannot silently empty it. It is not part of `data`, because `data` is the
   * body sent to Dispatcharr and this is ECM's own bookkeeping.
   *
   * It carries the NUMBER, not a boolean — an operator who accepted a
   * duplicate on 5 has said nothing about 6 — and the OCCUPANTS alongside it,
   * so it cannot outlive the collision it consented to. See
   * {@link DuplicateNumberAcknowledgement}.
   */
  | { type: 'updateChannel'; channelId: number; data: Partial<Channel>; acknowledgedDuplicate?: DuplicateNumberAcknowledgement; acknowledgedConcurrentChanges?: ConcurrentNumberAcknowledgement[] }
  | { type: 'addStreamToChannel'; channelId: number; streamId: number }
  | { type: 'removeStreamFromChannel'; channelId: number; streamId: number }
  | { type: 'reorderChannelStreams'; channelId: number; streamIds: number[] }
  /**
   * `acknowledgedConcurrentChanges` is a LIST because one range assignment
   * places many channels, and consent is per channel — agreeing to overwrite
   * somebody else's change to channel 12 says nothing about channel 13. See
   * {@link ConcurrentNumberAcknowledgement}.
   */
  | { type: 'bulkAssignChannelNumbers'; channelIds: number[]; startingNumber?: number; acknowledgedConcurrentChanges?: ConcurrentNumberAcknowledgement[] }
  /**
   * `profileIntent` rides on the create so that Undo, Redo, Discard and a
   * persisted-ledger restore carry it exactly as they carry the create. It is
   * ECM bookkeeping and never part of the bulk-commit body.
   */
  | { type: 'createChannel'; name: string; channelNumber?: number; groupId?: number; newGroupName?: string; stagedGroupId?: number; logoId?: number; logoUrl?: string; tvgId?: string; tvcGuideStationId?: string; acknowledgedDuplicate?: DuplicateNumberAcknowledgement; expectedStreamIds?: number[]; profileIntent?: StagedProfileIntent }
  /**
   * `withGroupId`: the channel group whose deletion is the only reason to
   * delete this channel ("Also delete the N channels", bead
   * enhancedchannelmanager-hjtln.14). ECM only hides a group an M3U account is
   * associated with, and then this delete must not happen, so Apply All and
   * the server both refuse it.
   */
  | { type: 'deleteChannel'; channelId: number; withGroupId?: number }
  | { type: 'createGroup'; name: string; tempGroupId: number }
  | { type: 'deleteChannelGroup'; groupId: number }
  | { type: 'renameChannelGroup'; groupId: number; newName: string }
  /**
   * The three actions Edit Mode used to write straight through its own staging
   * area (bead enhancedchannelmanager-kz089). Each sat in an Edit Mode toolbar
   * next to actions that stage, was not counted in the change count, and was
   * not reverted by Cancel, Discard or Undo.
   */
  | { type: 'setProfileMembership'; profileId: number; channelId: number; enabled: boolean }
  | { type: 'restoreChannelGroup'; groupId: number }
  | { type: 'clearStreamStats'; streamIds: number[] };

/**
 * Profile membership to apply to a staged create once it has a real id.
 *
 * `profileIds: []` is an explicit "no profiles" (disable in every profile),
 * not an absence. The scope is the operator and Dispatcharr destination the
 * selection was made against; Apply refuses a scope that is not the current
 * one, and a restore withdraws it rather than carrying it into another scope.
 * An undefined `destination` means the scope was already unknown at staging.
 */
export interface StagedProfileIntent {
  profileIds: number[];
  operator: string;
  destination?: string;
}

/**
 * Working-copy representation of the staged operations whose effect does NOT
 * live on a Channel record (bead enhancedchannelmanager-kz089, fix round 2).
 *
 * `applyOperationToWorkingCopy` returns `Channel[]`, so profile membership,
 * hidden-group state and probe stats had nowhere to go: the three operations
 * were counted and summarised while the UI carried on showing the old value.
 * That is worse than the immediate write it replaced — the operator is told
 * something is pending and shown no evidence of it. The two that DID show
 * evidence did it by mutating component-local state, which `discard` and
 * `localUndo` cannot reach, so Discard dropped the count while the stats
 * stayed gone.
 *
 * Both halves are fixed by deriving this from `stagedOperations`, the one
 * collection stage / undo / redo / discard already maintain correctly. There is
 * no second source of truth to drift.
 */
export interface StagedSideEffects {
  /** `${profileId}:${channelId}` -> staged enabled state. */
  profileMembership: Map<string, boolean>;
  /** Hidden channel groups staged for restore. */
  restoredGroupIds: Set<number>;
  /** Streams whose probe stats are staged to be cleared. */
  clearedStreamIds: Set<number>;
}

/** Key for {@link StagedSideEffects.profileMembership}. */
export function profileMembershipKey(profileId: number, channelId: number): string {
  return `${profileId}:${channelId}`;
}

/** A {@link StagedSideEffects} with nothing staged. */
export const EMPTY_STAGED_SIDE_EFFECTS: StagedSideEffects = {
  profileMembership: new Map(),
  restoredGroupIds: new Set(),
  clearedStreamIds: new Set(),
};

/**
 * A staged operation in the edit mode queue
 */
export interface StagedOperation {
  id: string;
  timestamp: number;
  description: string;
  apiCall: ApiCallSpec;
  // Snapshot of affected channel(s) before this operation
  beforeSnapshot: ChannelSnapshot[];
  // Snapshot of affected channel(s) after this operation (computed locally)
  afterSnapshot: ChannelSnapshot[];
}

/**
 * An undo entry that groups one or more operations together
 * This allows batch operations (like renumbering multiple channels) to be undone as a unit
 */
export interface UndoEntry {
  id: string;
  timestamp: number;
  description: string; // Summary description for the batch
  operations: StagedOperation[];
}

/**
 * Individual operation detail for the exit dialog
 */
export interface OperationDetail {
  id: string;
  type: string;
  description: string;
}

/**
 * Summary of changes for the exit dialog
 */
export interface EditModeSummary {
  /**
   * Number of staged operations. NOT the number the exit dialog quotes — a
   * staged `createChannel` carrying a `newGroupName` also produces a group,
   * and a single `updateChannel` can carry several field changes, so the
   * enumerated lines legitimately outnumber the operations. Use
   * {@link EditModeSummary.totalChanges} for anything shown to an operator.
   */
  totalOperations: number;
  /**
   * Sum of every enumerated bucket below. This is the number the exit dialog
   * shows, so the headline and the bulleted list can never disagree — drill
   * run 2026-08-09-run18 caught "24 pending changes" over lines summing to 26
   * (bead enhancedchannelmanager-75k49).
   */
  totalChanges: number;
  channelsModified: number;
  streamsAdded: number;
  streamsRemoved: number;
  streamsReordered: number;
  channelNumberChanges: number;
  channelNameChanges: number;
  epgChanges: number;
  gracenoteIdChanges: number;
  /** `logo_id` set or cleared via Edit Channel. */
  logoChanges: number;
  /** `stream_profile_id` set or cleared via Edit Channel. */
  streamProfileChanges: number;
  /** `channel_group_id` changed — a cross-group channel move. */
  groupMoves: number;
  /**
   * Catch-all so every staged `updateChannel` contributes at least one line.
   * A field added to the Edit Channel modal without a bucket here shows up as
   * "N other channel change" instead of vanishing from the summary.
   */
  otherChannelChanges: number;
  newChannels: number;
  deletedChannels: number;
  newGroups: number;
  deletedGroups: number;
  renamedGroups: number;
  /** Channels enabled/disabled in a channel profile (bead …-kz089). */
  profileVisibilityChanges: number;
  /** Hidden channel groups staged for restore (bead …-kz089). */
  restoredGroups: number;
  /** Streams whose probe stats are staged to be cleared (bead …-kz089). */
  clearedStreamStats: number;
  /**
   * Channel names a numbering change rewrote with nobody typing them (bead
   * enhancedchannelmanager-ic884.5).
   *
   * Not a count, because a count is not actionable: an operator asked to
   * approve a rename they did not ask for needs the before and after. These
   * renames are ALSO counted in {@link EditModeSummary.channelNameChanges} and
   * are not added to `totalChanges` again — they are the same staged change
   * described in more detail, not an extra one.
   */
  automaticRenames: AutomaticRename[];
  // Detailed list of all operations with descriptions
  operationDetails: OperationDetail[];
}

/**
 * Core edit mode state
 */
/**
 * A checkpoint of the Edit Mode working copy (bead
 * enhancedchannelmanager-62ja6).
 *
 * It captures what the operator was looking at in the staged working copy,
 * and reverting to it stages the difference, so nothing reaches the server
 * until Apply.
 */
export interface LocalSavePoint {
  id: string;
  name: string;
  timestamp: number;
  /** The captured fields (number, name, group, streams) of every channel shown. */
  channelSnapshot: ChannelSnapshot[];
  /**
   * The staged operations at capture. Comparing them with the operations
   * staged now tells which channels and fields THIS session changed since the
   * checkpoint, which is all a revert may put back.
   */
  stagedOperations: StagedOperation[];
}

/** What a revert to a {@link LocalSavePoint} staged. */
export interface LocalSavePointRevert {
  /** How many captured channels had fields put back. */
  channelsReverted: number;
  /**
   * Captured channels changed since the checkpoint that are no longer in the
   * working copy (staged for deletion, or gone from the server), which a
   * revert cannot bring back.
   */
  missingChannelIds: number[];
  /**
   * Captured channels that a create staged before the checkpoint made, gone
   * because that create was undone since. Redo brings them back.
   */
  undoneCreateChannelIds: number[];
  /**
   * Channels staged for deletion at the checkpoint whose deletion was undone
   * since. They are back in the working copy and a revert does not delete them
   * again; Redo does.
   */
  undoneDeleteChannelIds: number[];
  /**
   * Captured channels whose checkpoint group no longer exists in the staged
   * plan (a staged group since undone, or a group staged for deletion), so
   * their group was left as it is.
   */
  skippedGroupChannelIds: number[];
}

export interface EditModeState {
  // Whether edit mode is active
  isActive: boolean;

  // Timestamp when edit mode was entered
  enteredAt: number | null;

  /**
   * When this session's staged work came back from a persisted ledger, the
   * epoch-ms the ledger was last written; null for work staged here and now.
   *
   * Session provenance, not derivable from anything else: an operator landing
   * back in Edit Mode after re-authenticating has to be able to tell restored
   * staged changes from changes they just made, and the operation list looks
   * identical either way.
   */
  restoredFrom: number | null;

  // Snapshot of all channels when edit mode was entered (baseline)
  baselineSnapshot: ChannelSnapshot[];

  // Working copy of channels (modified locally)
  workingCopy: Channel[];

  // Queue of operations to commit
  stagedOperations: StagedOperation[];

  // Undo stack for local operations (within edit session)
  // Each entry may contain multiple operations that are undone together
  localUndoStack: UndoEntry[];

  // Redo stack for local operations (within edit session)
  localRedoStack: UndoEntry[];

  // IDs of channels that have been modified
  modifiedChannelIds: Set<number>;

  // Temporary IDs for new channels (negative numbers)
  nextTempId: number;

  // Map of temp IDs to real IDs after commit
  tempIdMap: Map<number, number>;

  // Current batch being built (null when not batching)
  currentBatch: {
    description: string;
    operations: StagedOperation[];
  } | null;

  /**
   * Checkpoints of the staged working copy taken in this session (bead
   * enhancedchannelmanager-62ja6). Session-scoped like the undo stacks:
   * entering, leaving, discarding and restoring a ledger all start with none.
   */
  savePoints: LocalSavePoint[];

  /**
   * Checkpoints dropped because the session was re-based on the server (a
   * numbering reconcile, or an Apply that landed in part), not yet reported to
   * the operator. Reported once nothing is committing, so a complete Apply,
   * which ends the session, never reports it.
   */
  droppedSavePointCount: number;

  // NOTE: the groups this session will create are NOT held here. They are
  // derived from `stagedOperations` by `deriveStagedGroups`, alongside
  // `deriveStagedSideEffects`, `deletedGroupIds` and `renamedGroupNames`
  // (bead enhancedchannelmanager-kz089, fix round 3). They used to be an
  // accumulated `Map` maintained beside the operation list, which `localUndo`
  // never recomputed: undoing "Create group Sports" dropped the operation and
  // the change count and left "Sports" in the group filters and the
  // group-selection views, because `App.tsx` renders the map straight into
  // `displayChannelGroups`. A field that cannot be reached by undo is a field
  // that will disagree with the operations sooner or later, so the field is
  // gone rather than patched.
}

/**
 * Every `type` the bulk-commit endpoint puts in `validationIssues`.
 *
 * `duplicate_channel_number` and `invalid_channel_number` are raised by the
 * final-state preflight (`channelNumberPlan.ts` in the browser,
 * `backend/channel_number_plan.py` on the server) rather than by the
 * per-operation checks, so they describe the COMBINED result of the staged
 * plan rather than any one operation. `numbering_preflight_unavailable` means
 * the server could not read the lineup, so that preflight did not run.
 * `unverifiable_channel_number` is a WARNING: a range assignment sent with no
 * starting number lets Dispatcharr choose, so its numbers could not be checked
 * (bead `enhancedchannelmanager-oypsc`). The UI always sends a start, so only
 * API callers see it.
 */
export type ValidationIssueType =
  | 'missing_channel'
  | 'missing_stream'
  | 'invalid_operation'
  | 'duplicate_channel_number'
  | 'invalid_channel_number'
  | 'numbering_preflight_unavailable'
  | 'unverifiable_channel_number'
  | 'group_delete_would_hide';

/**
 * Validation issue found during pre-commit validation
 */
export interface ValidationIssue {
  type: ValidationIssueType;
  severity: 'error' | 'warning';
  message: string;
  operationIndex?: number;
  channelId?: number;
  channelName?: string;
  streamId?: number;
  streamName?: string;
}

/**
 * Result of a validation operation
 */
export interface ValidationResult {
  passed: boolean;
  issues: ValidationIssue[];
}

/**
 * Detailed error from a failed operation
 */
export interface CommitError {
  operationId: string;
  operationType?: string;
  error: string;
  channelId?: number;
  channelName?: string;
  streamId?: number;
  streamName?: string;
  entityName?: string;
}

/**
 * Options for commit operation
 */
export interface CommitOptions {
  /** If true, continue processing even when individual operations fail */
  continueOnError?: boolean;
  /** Skip validation step (use when user already confirmed to proceed) */
  skipValidation?: boolean;
  /**
   * Synchronous handoff of confirmed creates, before any post-commit reads,
   * with the staged profile intent of each create that carried one.
   */
  onCreatesCommitted?: (
    tempIds: ReadonlyMap<number, number>,
    binding: string | undefined,
    profileAssignments: Array<{ channelId: number; channelName?: string; profileIds: number[] }>,
  ) => void;
  currentProfileDestination?: string;
  /**
   * Bead ppx8o. Apply All touching 50 or more channels first takes a
   * Dispatcharr backup. After that backup failed, true goes ahead without
   * one (journaled server-side). Never set by default.
   */
  proceedWithoutDispatcharrBackup?: boolean;
}

/**
 * Result of a commit operation
 */
export interface CommitResult {
  success: boolean;
  keepEditing?: boolean;
  /**
   * Apply ended on a thrown error after work had landed, so the outcome of the
   * last request is unknown: some operations still staged may already have
   * been applied (bead hjtln.3, review S4).
   */
  outcomeUnknown?: boolean;
  operationsApplied: number;
  operationsFailed: number;
  errors: CommitError[];
  // Validation issues found during pre-validation
  validationIssues?: ValidationIssue[];
  // Whether validation passed (no errors, may have warnings)
  validationPassed?: boolean;
  // Updated channels after commit
  updatedChannels: Channel[];
  /**
   * Channels whose number somebody else changed after this session's baseline
   * was captured (bead `enhancedchannelmanager-ic884.4`). Non-empty means
   * NOTHING was applied: the operator has to answer keep-mine / take-theirs per
   * channel, through {@link UseEditModeReturn.reconcileNumberingConflicts},
   * before Apply will write anything.
   */
  numberingConflicts?: NumberingConflict[];
  /**
   * Bead ppx8o: nothing was applied because the Dispatcharr backup taken
   * before a bulk edit of 50 or more channels failed. The operator may Apply
   * again without a backup.
   */
  dispatcharrBackupFailure?: { message: string; reason: string };
  /**
   * The server lineup the conflicts above were read from. Carried so the
   * operator's decisions are applied against the very list they describe,
   * rather than against a second read that may already have moved again.
   */
  serverChannels?: Channel[];
}

/** Options for {@link UseEditModeReturn.stageDeleteChannel}. */
export interface StageDeleteChannelOptions {
  /** The group delete this channel delete rides on (bead hjtln.14). */
  withGroupId?: number;
}

/**
 * Props for edit mode context/hook return
 */
export interface UseEditModeReturn {
  // State
  isEditMode: boolean;
  isCommitting: boolean;
  stagedOperationCount: number;
  modifiedChannelIds: Set<number>;
  displayChannels: Channel[]; // working copy if in edit mode, else real channels
  stagedGroups: ChannelGroup[]; // new groups being staged (empty array if not in edit mode)
  renamedGroupNames: Map<number, string>; // groupId -> newName for staged renames
  deletedGroupIds: Set<number>; // group IDs staged for deletion
  /**
   * Working-copy view of the staged operations that do not touch a Channel
   * record. Derived from the operation queue, so Discard, Undo and Redo cover
   * it without a second reducer (bead …-kz089, fix round 2).
   */
  stagedSideEffects: StagedSideEffects;
  canLocalUndo: boolean;
  canLocalRedo: boolean;
  editModeEnteredAt: number | null; // timestamp when edit mode was entered

  /**
   * A staged ledger this operator left behind in a previous session of this
   * tab, waiting to be offered. Null when there is none, when it belonged to a
   * different operator, when it is past its age bound, or once the offer has
   * been taken or dismissed.
   *
   * The offer is deliberately NOT taken automatically: the operations may
   * reference channels, groups or streams that moved while the session was
   * dead, and an operator is entitled to read the account of what can and
   * cannot be restored before any of it becomes live staged work.
   */
  pendingRestore: PersistedStagedLedger | null;
  /** @see EditModeState.restoredFrom */
  restoredFrom: number | null;
  /**
   * Enter Edit Mode rebuilt from a persisted ledger. `operations` is the
   * survivor list the caller's staleness plan produced, never the raw
   * persisted list.
   */
  restoreStagedLedger: (input: RestoreStagedLedgerInput) => void;
  /** Refuse the pending offer and destroy the persisted ledger. */
  dismissPendingRestore: () => void;

  // Actions
  enterEditMode: () => void;
  exitEditMode: () => void;

  // Staging operations (local-only changes)
  stageUpdateChannel: (
    channelId: number,
    data: Partial<Channel>,
    description: string,
    options?: StageUpdateChannelOptions,
  ) => void;
  stageAddStream: (channelId: number, streamId: number, description: string) => void;
  stageRemoveStream: (channelId: number, streamId: number, description: string) => void;
  stageReorderStreams: (channelId: number, streamIds: number[], description: string) => void;
  stageBulkAssignNumbers: (channelIds: number[], startingNumber: number, description: string) => void;
  stageCreateChannel: (name: string, channelNumber?: number, groupId?: number, newGroupName?: string, logoId?: number, logoUrl?: string, tvgId?: string, tvcGuideStationId?: string, profileIntent?: StagedProfileIntent) => number; // returns temp ID
  stageCreateChannelWithStreams: (input: {
    name: string;
    streamIds: number[];
    channelNumber?: number;
    groupId?: number;
    newGroupName?: string;
    logoId?: number;
    logoUrl?: string;
    tvgId?: string;
    tvcGuideStationId?: string;
    profileIntent?: StagedProfileIntent;
  }) => number;
  stageDeleteChannel: (channelId: number, description: string, options?: StageDeleteChannelOptions) => void;
  /**
   * Stage a new channel group. Returns the negative temp id the group is known
   * by until commit, so the caller can select it in the group filter or move
   * channels into it without waiting for a round trip.
   */
  stageCreateGroup: (name: string) => number;
  stageDeleteChannelGroup: (groupId: number, description: string) => void;
  stageRenameChannelGroup: (groupId: number, newName: string, description: string) => void;
  /** Stage enabling/disabling channels in a channel profile (bead …-kz089). */
  stageSetProfileMembership: (profileId: number, channelIds: number[], enabled: boolean, description: string) => void;
  /** Stage un-hiding a channel group (bead …-kz089). */
  stageRestoreChannelGroup: (groupId: number, description: string) => void;
  /** Stage clearing probe stats for streams (bead …-kz089). */
  stageClearStreamStats: (streamIds: number[], description: string) => void;
  addChannelToWorkingCopy: (channel: Channel) => void; // Add a newly created channel to working copy

  // Local undo/redo (within edit session)
  localUndo: () => void;
  localRedo: () => void;

  // Local checkpoints (within edit session, bead enhancedchannelmanager-62ja6)
  localSavePoints: LocalSavePoint[];
  /** Whether anything was staged or undone since the latest local checkpoint. */
  localHasChangesSinceSavePoint: boolean;
  localCreateSavePoint: (name?: string) => void;
  /**
   * Stage, as ONE undo step, whatever puts back to the checkpoint the fields
   * this session changed since it. Writes nothing to the server. Null when
   * this session holds no checkpoint with that id.
   */
  localRevertToSavePoint: (savePointId: string) => LocalSavePointRevert | null;
  localDeleteSavePoint: (savePointId: string) => void;

  // Batch operations - groups multiple operations into a single undo entry
  startBatch: (description: string) => void;
  endBatch: () => void;

  // Commit/Discard
  summary: EditModeSummary; // Memoized summary - use this instead of getSummary() for better performance
  getSummary: () => EditModeSummary; // Deprecated: use summary property instead
  /** Validate operations without executing - returns validation issues */
  validate: () => Promise<ValidationResult>;
  /** Commit with optional progress callback and options (continueOnError, skipValidation) */
  commit: (onProgress?: (progress: CommitProgress) => void, options?: CommitOptions) => Promise<CommitResult>;
  discard: () => void;

  /**
   * Record the operator's keep-mine / take-theirs answer to every concurrent
   * numbering change {@link commit} reported, and re-baseline the session on
   * the lineup those answers were given against (bead
   * `enhancedchannelmanager-ic884.4`).
   *
   * `serverChannels` is the list {@link CommitResult.serverChannels} carried
   * back with the conflicts — the same read the operator's decisions describe,
   * so nothing is re-fetched in between and no decision is applied against a
   * lineup it was not made about.
   *
   * Returns what changed, including any operation that had to be dropped
   * whole, so the caller can tell the operator rather than leaving them to
   * notice.
   */
  reconcileNumberingConflicts: (
    decisions: ReconcileDecision[],
    serverChannels: Channel[],
  ) => ReconcileResult;
}

/**
 * Props for EditModeToggle component
 */
export interface EditModeToggleProps {
  isEditMode: boolean;
  stagedCount: number;
  onEnter: () => void;
  onExit: () => void;
  disabled?: boolean;
}

/**
 * Props for EditModeBanner component
 */
export interface EditModeBannerProps {
  stagedCount: number;
  duration: number | null;
  onCancel: () => void;
}

/**
 * Progress info for commit operation
 */
export interface CommitProgress {
  current: number;
  total: number;
  currentOperation: string;
}

/**
 * Props for EditModeExitDialog component
 */
export interface EditModeExitDialogProps {
  isOpen: boolean;
  summary: EditModeSummary;
  onApply: () => void;
  onDiscard: () => void;
  onKeepEditing: () => void;
  isCommitting?: boolean;
  commitProgress?: CommitProgress | null;
  /**
   * Outcome of the commit the operator just ran, when it did NOT fully
   * succeed. The dialog stays open on this until it is acknowledged.
   *
   * Drill run 2026-08-09-run18 committed a batch the backend reported as
   * `success=False, applied=11, failed=1`, and the operator was shown nothing
   * at all — no toast, no banner, no notification — while Edit Mode exited as
   * if the batch had applied (bead enhancedchannelmanager-udq1j).
   */
  commitFailure?: CommitFailure | null;
  /** Dismiss {@link EditModeExitDialogProps.commitFailure} and close. */
  onAcknowledgeFailure?: () => void;
  /**
   * Bead ppx8o: Apply again without a Dispatcharr backup, offered only when
   * {@link CommitFailure.dispatcharrBackupFailure} is set.
   */
  onApplyWithoutDispatcharrBackup?: () => void;
}

/**
 * A commit that applied some (or none) of its operations, reduced to what the
 * operator needs to read.
 */
export interface CommitFailure {
  keepEditing?: boolean;
  /** See {@link CommitResult.outcomeUnknown}. */
  outcomeUnknown?: boolean;
  applied: number;
  failed: number;
  /** Deduplicated error lines, most useful first. */
  messages: string[];
  /** See {@link CommitResult.dispatcharrBackupFailure}. */
  dispatcharrBackupFailure?: { message: string; reason: string };
}

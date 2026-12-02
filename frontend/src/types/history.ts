/**
 * Types for change tracking and undo/redo functionality
 */

// Types of changes that can be tracked
export type ChangeType =
  | 'channel_number_update'
  | 'channel_name_update'
  | 'channel_logo_update'
  | 'channel_metadata_update'
  | 'stream_add'
  | 'stream_remove'
  | 'stream_reorder'
  | 'channel_reorder';

// Snapshot of a single channel's state (for before/after comparison)
export interface ChannelSnapshot {
  id: number;
  channel_number: number | null;
  name: string;
  channel_group_id: number | null;
  streams: number[]; // ordered array of stream IDs
  // The Edit Channel modal's other fields. The history records them so undo
  // and redo of a `channel_metadata_update` can write them back; Edit Mode's
  // snapshots leave them out.
  logo_id?: number | null;
  tvg_id?: string | null;
  tvc_guide_stationid?: string | null;
  epg_data_id?: number | null;
  stream_profile_id?: number | null;
}

// A channel field an operator can submit in an immediate (non-Edit-Mode) edit.
export type ChangedField =
  | 'channel_number'
  | 'name'
  | 'logo_id'
  | 'tvg_id'
  | 'tvc_guide_stationid'
  | 'epg_data_id'
  | 'stream_profile_id';

/**
 * The change types recorded from a PATCH the operator submitted. Their `after`
 * is the server's response, which also holds whatever changed upstream since
 * the list loaded, so they must say which fields were the operator's.
 */
export type FieldChangeType =
  | 'channel_number_update'
  | 'channel_name_update'
  | 'channel_metadata_update';

/**
 * Which fields the operator submitted: required for a {@link FieldChangeType},
 * so the compiler refuses a recording site that leaves it out. Undo and redo
 * write only these. History is in memory only, so no stored record lacks it.
 */
export type ChangeFields =
  | { type: FieldChangeType; changedFields: ChangedField[] }
  | { type: Exclude<ChangeType, FieldChangeType>; changedFields?: undefined };

// A single change record in the history
export type ChangeRecord = ChangeFields & {
  id: string; // Unique ID
  timestamp: number; // Date.now()
  description: string; // Human-readable description
  channelIds: number[]; // Channel(s) affected
  before: ChannelSnapshot[]; // State before the change
  after: ChannelSnapshot[]; // State after the change
};

/** What `recordChange` takes: a record before it is given an id and time. */
export type NewChangeRecord = ChangeRecord extends infer R
  ? R extends ChangeRecord ? Omit<R, 'id' | 'timestamp'> : never
  : never;

// A user-created save point (checkpoint)
export interface SavePoint {
  id: string;
  name: string; // User-provided or auto-generated
  timestamp: number;
  historyIndex: number; // Index in past array at time of creation
  channelSnapshot: ChannelSnapshot[]; // Full snapshot of all channels
}

/**
 * What the History toolbar lists of a checkpoint. Outside Edit Mode that is a
 * {@link SavePoint}; in Edit Mode it is the staged working copy's
 * `LocalSavePoint` (bead enhancedchannelmanager-62ja6).
 */
export type SavePointSummary = Pick<SavePoint, 'id' | 'name' | 'timestamp'>;

// The complete history state
export interface HistoryState {
  // Session baseline - initial state when page loaded
  baseline: ChannelSnapshot[];

  // Undo stack - changes that have been applied (most recent at end)
  past: ChangeRecord[];

  // Redo stack - changes that were undone (most recent at end)
  future: ChangeRecord[];

  // User-created save points
  savePoints: SavePoint[];

  // Flag to track if there are unsaved changes since last save point
  hasUnsavedChanges: boolean;
}

// Optional change info passed when updating channels. `changedFields` is the
// keys of the PATCH body the operator submitted; see `ChangeFields`.
export type ChangeInfo = ChangeFields & {
  description: string;
};

/**
 * Types shared by Edit Mode's staged history.
 */

// Snapshot of a single channel's state (for before/after comparison)
export interface ChannelSnapshot {
  id: number;
  channel_number: number | null;
  name: string;
  channel_group_id: number | null;
  streams: number[]; // ordered array of stream IDs
}

/**
 * What the History toolbar lists of a checkpoint: Edit Mode's
 * `LocalSavePoint` (bead enhancedchannelmanager-62ja6).
 */
export interface SavePointSummary {
  id: string;
  name: string;
  timestamp: number;
}

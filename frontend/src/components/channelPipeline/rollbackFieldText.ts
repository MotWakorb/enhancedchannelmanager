/**
 * How a rollback names channel fields and their values (beads hjtln.30 and
 * 96wbv), shared by the rollback confirmation, the rollback results dialog
 * and the rollback notice.
 */
import type {
  NumberCollision,
  OverwrittenFieldChange,
  RollbackStream,
  SkippedFieldRestore,
  StreamListChange,
} from '../../types/channelPipeline';

const FIELD_LABELS: Record<string, string> = {
  channel_number: 'channel number',
  logo_id: 'logo',
  tvg_id: 'TVG-ID',
  epg_data_id: 'EPG',
  stream_profile_id: 'stream profile',
};

/** Fields whose values are Dispatcharr ids, shown as "<label> #<id>". */
const ID_FIELDS = new Set(['logo_id', 'epg_data_id', 'stream_profile_id']);

/** The longest value shown in full; longer ones are cut, full text on hover. */
export const ROLLBACK_VALUE_MAX = 60;

/** How a channel field a rollback restores is named to the operator. */
export const rollbackFieldLabel = (field: string): string => FIELD_LABELS[field] ?? field;

/**
 * A field value as a person reads it: an id as "EPG #17", a string quoted,
 * an empty value as "none".
 */
export const rollbackValueText = (field: string, value: unknown): string => {
  if (field === 'channel_number' && (value === null || value === undefined)) return 'no number';
  if (value === null || value === undefined || value === '') return 'none';
  if (ID_FIELDS.has(field) && (typeof value === 'number' || typeof value === 'string')) {
    return `${rollbackFieldLabel(field)} #${value}`;
  }
  if (typeof value === 'string') return JSON.stringify(value);
  return String(value);
};

/** ``text`` cut to {@link ROLLBACK_VALUE_MAX} characters, with an ellipsis. */
export const truncateRollbackValue = (text: string): string =>
  text.length > ROLLBACK_VALUE_MAX ? `${text.slice(0, ROLLBACK_VALUE_MAX - 1)}…` : text;

/** Why a field was not (or cannot be) restored, in operator wording. */
export const skippedFieldReason = (item: SkippedFieldRestore): string => {
  switch (item.reason) {
    case 'channel_deleted':
      return 'The channel no longer exists in Dispatcharr.';
    case 'no_previous_value':
      return 'Its value before the run was not recorded.';
    case 'rejected':
      return 'Dispatcharr would not accept this value (it may no longer exist).';
    default:
      return 'The change could not be saved. Run Rollback again to retry.';
  }
};

/** A short note for an overwrite the rollback could not fully check. */
export const overwriteNote = (item: OverwrittenFieldChange): string | null => {
  if (item.reason === 'unread') return 'The channel could not be read, so its current value was not checked.';
  if (item.reason === 'no_baseline') {
    return 'This run did not record what it set, so this may be the run’s own value.';
  }
  return null;
};

const plural = (count: number, one: string, many: string) => `${count} ${count === 1 ? one : many}`;

/**
 * How many restored channels the collision list names. The list has one row
 * per OTHER channel, so this, not its length, is what headings and summaries
 * count (review round 1, UX3).
 */
export const collidingChannels = (collisions: NumberCollision[]): number =>
  new Set(collisions.map((item) => item.channelId)).size;

/** "Number already in use (2 channels)": the collision heading. */
export const collisionHeading = (collisions: NumberCollision[]): string =>
  `Number already in use (${plural(collidingChannels(collisions), 'channel', 'channels')})`;

/** The other channel a restored number collides with: its name (UX6). */
export const collisionText = (item: NumberCollision): string =>
  item.otherChannelName || `Channel ${item.otherChannelId}`;

/** Streams as a person reads them: the name when known, else "stream #id". */
export const rollbackStreamsText = (streams: RollbackStream[] | undefined): string =>
  (streams ?? []).map((item) => item.name || `stream #${item.id}`).join(', ') || 'none';

/** How many stream names a table cell shows before "and N more". */
export const ROLLBACK_STREAMS_SHOWN = 5;

/**
 * The visible text of a long stream list: the first
 * {@link ROLLBACK_STREAMS_SHOWN} names and "and N more" (confirmation round,
 * UX1). The full list is kept for screen readers and on hover.
 */
export const rollbackStreamsShort = (streams: RollbackStream[] | undefined): string => {
  const items = streams ?? [];
  if (items.length <= ROLLBACK_STREAMS_SHOWN) return rollbackStreamsText(items);
  return `${rollbackStreamsText(items.slice(0, ROLLBACK_STREAMS_SHOWN))} and ${items.length - ROLLBACK_STREAMS_SHOWN} more`;
};

/** The one-line summary of a rollback preview, for the live status region. */
export const previewSummary = (
  overwritten: OverwrittenFieldChange[],
  skipped: SkippedFieldRestore[],
  collisions: NumberCollision[] = [],
  streamLists: StreamListChange[] = [],
): string => {
  if (
    overwritten.length === 0 && skipped.length === 0 && collisions.length === 0
    && streamLists.length === 0
  ) {
    return 'No later changes will be overwritten.';
  }
  const parts: string[] = [];
  if (overwritten.length > 0) {
    parts.push(
      `${plural(overwritten.length, 'later change', 'later changes')} will be overwritten`,
    );
  }
  if (skipped.length > 0) {
    parts.push(`${plural(skipped.length, 'field', 'fields')} cannot be restored`);
  }
  if (streamLists.length > 0) {
    parts.push(`${plural(streamLists.length, 'stream list', 'stream lists')} will be replaced`);
  }
  if (collisions.length > 0) {
    const count = collidingChannels(collisions);
    parts.push(
      `${plural(count, 'restored number is', 'restored numbers are')} already in use`,
    );
  }
  return `${parts.join('; ')}.`;
};

/** The one-line summary of a finished rollback's field lists, for the toast. */
export const resultSummary = (
  overwritten: OverwrittenFieldChange[],
  skipped: SkippedFieldRestore[],
  collisions: NumberCollision[] = [],
  streamLists: StreamListChange[] = [],
  collisionsUnchecked = false,
): string | null => {
  const parts: string[] = [];
  if (overwritten.length > 0) {
    parts.push(`${plural(overwritten.length, 'field', 'fields')} restored over later changes`);
  }
  if (skipped.length > 0) parts.push(`${skipped.length} not restored`);
  if (streamLists.length > 0) {
    parts.push(`${plural(streamLists.length, 'stream list', 'stream lists')} replaced`);
  }
  if (collisions.length > 0) {
    parts.push(`${plural(collidingChannels(collisions), 'restored number', 'restored numbers')} already in use`);
  }
  // Review round 1 (UX1): said even when nothing else is listed.
  if (collisionsUnchecked) parts.push('restored numbers not checked for duplicates');
  return parts.length > 0 ? parts.join(', ') : null;
};

/** The explanation shown above a collision table in the preview (bead 96wbv). */
export const COLLISION_EXPLANATION =
  'Dispatcharr allows two channels to share a number, so Rollback restores these numbers anyway. Renumber one of the channels afterwards if that is not what you want.';

/** The same explanation after the rollback, in the past tense (UX2). */
export const COLLISION_EXPLANATION_DONE =
  'Dispatcharr allows two channels to share a number, so Rollback restored these numbers anyway. Renumber one of the channels if that is not what you want.';

/** Said when the channel list could not be read to check for collisions. */
export const COLLISIONS_UNCHECKED =
  'Could not check whether the restored channel numbers are already used by other channels.';

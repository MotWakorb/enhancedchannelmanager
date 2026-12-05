/**
 * How a rollback names channel fields and their values (bead hjtln.30),
 * shared by the rollback confirmation and the rollback result notice.
 */
import type { OverwrittenFieldChange, SkippedFieldRestore } from '../../types/channelPipeline';

const FIELD_LABELS: Record<string, string> = {
  logo_id: 'logo',
  logo_url: 'logo URL',
  tvg_id: 'tvg_id',
  epg_data_id: 'EPG',
  stream_profile_id: 'stream profile',
};

/** How a channel field a rollback restores is named to the operator. */
export const rollbackFieldLabel = (field: string): string => FIELD_LABELS[field] ?? field;

/** A field value as a person reads it: strings quoted, empty as "none". */
export const rollbackValueText = (value: unknown): string => {
  if (value === null || value === undefined) return 'none';
  if (typeof value === 'string') return JSON.stringify(value);
  return String(value);
};

export const channelLabel = (item: { channelId: number; channelName?: string | null }) =>
  item.channelName || `Channel ${item.channelId}`;

/** One later change the rollback would overwrite, as the dialog lists it. */
export const describePreviewOverwrite = (item: OverwrittenFieldChange): string => {
  const field = rollbackFieldLabel(item.field);
  const restored = rollbackValueText(item.restoredValue);
  if (item.reason === 'unread') {
    return (
      `${channelLabel(item)}: ${field} could not be checked (the channel could not be ` +
      `read) and will be restored to ${restored}.`
    );
  }
  const line =
    `${channelLabel(item)}: ${field} is now ${rollbackValueText(item.replacedValue)} ` +
    `and will be restored to ${restored}`;
  return item.reason === 'no_baseline'
    ? `${line} (the run did not record what it set, so this may be the run's own value).`
    : `${line}.`;
};

/** One field the rollback cannot restore, and why. */
export const describeSkippedFieldRestore = (item: SkippedFieldRestore): string => {
  const field = rollbackFieldLabel(item.field);
  const name = channelLabel(item);
  if (item.reason === 'no_previous_value') {
    return `${name}: ${field} was not restored: its value before the run was not recorded.`;
  }
  const head = `${name}: ${field} was not restored to ${rollbackValueText(item.previousValue)}`;
  if (item.reason === 'channel_deleted') return `${head}: the channel no longer exists in Dispatcharr.`;
  if (item.reason === 'rejected') {
    return `${head}: Dispatcharr refused the write (HTTP ${item.statusCode}).`;
  }
  return `${head}: the write failed.`;
};

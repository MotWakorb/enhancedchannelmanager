/**
 * The lists a rollback shows (bead hjtln.30): later changes it restores
 * over, and fields it cannot (or could not) restore; since bead 96wbv also
 * restored channel numbers another channel uses. Shared by the rollback
 * confirmation (a preview) and the rollback results dialog. Rows are grouped
 * by channel; a long value is cut to ~60 characters with the full value on
 * hover and for screen readers.
 */
import type {
  NumberCollision,
  OverwrittenFieldChange,
  SkippedFieldRestore,
  StreamListChange,
} from '../../types/channelPipeline';
import {
  collisionText,
  rollbackStreamsShort,
  rollbackStreamsText,
  overwriteNote,
  rollbackFieldLabel,
  rollbackValueText,
  skippedFieldReason,
  truncateRollbackValue,
} from './rollbackFieldText';

interface ChannelRow {
  channelId: number;
  channelName?: string | null;
}

/** Rows grouped by channel, channels in first-seen order. */
function byChannel<T extends ChannelRow>(items: T[]): Array<{ name: string; key: number; rows: T[] }> {
  const groups = new Map<number, { name: string; key: number; rows: T[] }>();
  for (const item of items) {
    const group = groups.get(item.channelId);
    if (group) {
      group.rows.push(item);
    } else {
      groups.set(item.channelId, {
        key: item.channelId,
        name: item.channelName || `Channel ${item.channelId}`,
        rows: [item],
      });
    }
  }
  return [...groups.values()];
}

/** A value cell's text: cut when long, with the full value kept available. */
function FieldValue({ field, value }: { field: string; value: unknown }) {
  const full = rollbackValueText(field, value);
  const shown = truncateRollbackValue(full);
  if (shown === full) return <span>{full}</span>;
  return (
    <span title={full}>
      <span aria-hidden="true">{shown}</span>
      <span className="sr-only">{full}</span>
    </span>
  );
}

interface OverwriteTableProps {
  items: OverwrittenFieldChange[];
  labelledBy: string;
  /** A preview says what the field "is now"; a result what it "was". */
  mode: 'preview' | 'result';
}

export function RollbackOverwriteTable({ items, labelledBy, mode }: OverwriteTableProps) {
  return (
    <table className="rollback-field-table" aria-labelledby={labelledBy}>
      <thead>
        <tr>
          <th scope="col">Channel</th>
          <th scope="col">Field</th>
          <th scope="col">{mode === 'preview' ? 'Now' : 'Was'}</th>
          <th scope="col">Restored to</th>
        </tr>
      </thead>
      {byChannel(items).map((group) => (
        <tbody key={group.key}>
          {group.rows.map((item, index) => {
            const note = overwriteNote(item);
            return (
              <tr key={item.field}>
                {index === 0 && (
                  <th scope="rowgroup" rowSpan={group.rows.length}>{group.name}</th>
                )}
                <td>{rollbackFieldLabel(item.field)}</td>
                <td>
                  {item.reason === 'unread' ? 'not checked' : <FieldValue field={item.field} value={item.replacedValue} />}
                </td>
                <td>
                  <FieldValue field={item.field} value={item.restoredValue} />
                  {note && <span className="rollback-field-note">{note}</span>}
                </td>
              </tr>
            );
          })}
        </tbody>
      ))}
    </table>
  );
}

interface SkippedTableProps {
  items: SkippedFieldRestore[];
  labelledBy: string;
}

export function RollbackSkippedTable({ items, labelledBy }: SkippedTableProps) {
  return (
    <table className="rollback-field-table" aria-labelledby={labelledBy}>
      <thead>
        <tr>
          <th scope="col">Channel</th>
          <th scope="col">Field</th>
          <th scope="col">Value before the run</th>
          <th scope="col">Why</th>
        </tr>
      </thead>
      {byChannel(items).map((group) => (
        <tbody key={group.key}>
          {group.rows.map((item, index) => (
            <tr key={item.field}>
              {index === 0 && (
                <th scope="rowgroup" rowSpan={group.rows.length}>{group.name}</th>
              )}
              <td>{rollbackFieldLabel(item.field)}</td>
              <td>
                {'previousValue' in item
                  ? <FieldValue field={item.field} value={item.previousValue} />
                  : 'not recorded'}
              </td>
              <td>{skippedFieldReason(item)}</td>
            </tr>
          ))}
        </tbody>
      ))}
    </table>
  );
}

interface CollisionTableProps {
  items: NumberCollision[];
  labelledBy: string;
}

/**
 * Restored channel numbers another channel uses (bead 96wbv): one row per
 * other channel, grouped by the restored channel.
 */
export function RollbackCollisionTable({ items, labelledBy }: CollisionTableProps) {
  return (
    <table className="rollback-field-table" aria-labelledby={labelledBy}>
      <thead>
        <tr>
          <th scope="col">Channel</th>
          <th scope="col">Restored to</th>
          <th scope="col">Already used by</th>
        </tr>
      </thead>
      {byChannel(items).map((group) => (
        <tbody key={group.key}>
          {group.rows.map((item, index) => (
            <tr key={item.otherChannelId}>
              {index === 0 && (
                <th scope="rowgroup" rowSpan={group.rows.length}>{group.name}</th>
              )}
              {index === 0 && (
                <td rowSpan={group.rows.length}>{rollbackValueText('channel_number', item.number)}</td>
              )}
              <td>{collisionText(item)}</td>
            </tr>
          ))}
        </tbody>
      ))}
    </table>
  );
}

/** A stream list's cell: at most five names shown, the full list kept. */
function StreamNames({ streams }: { streams: StreamListChange['removedStreams'] }) {
  const full = rollbackStreamsText(streams);
  const shown = rollbackStreamsShort(streams);
  if (shown === full) return <span>{full}</span>;
  return (
    <span title={full}>
      <span aria-hidden="true">{shown}</span>
      <span className="sr-only">{full}</span>
    </span>
  );
}

interface StreamListTableProps {
  items: StreamListChange[];
  labelledBy: string;
  /** A preview says what "will" happen; a result what happened. */
  mode: 'preview' | 'result';
}

/**
 * Stream lists a rollback of a run that merged nothing writes back over a
 * list that had changed (review M1, round 1): one row per channel, the
 * streams taken off and put back.
 */
export function RollbackStreamListTable({ items, labelledBy, mode }: StreamListTableProps) {
  const preview = mode === 'preview';
  const unread = preview
    ? 'Could not be read, so the list will be replaced without checking.'
    : 'Could not be read, so the list was replaced without checking.';
  // The same words as the MCP tools (confirmation round, UX4).
  const orderOnly = preview
    ? 'Only the order changes; Rollback will restore the order from before the run.'
    : 'Only the order changed; Rollback restored the order from before the run.';
  return (
    <table className="rollback-field-table" aria-labelledby={labelledBy}>
      <thead>
        <tr>
          <th scope="col">Channel</th>
          <th scope="col">{preview ? 'To take off' : 'Taken off'} (added since the run)</th>
          <th scope="col">{preview ? 'To put back' : 'Put back'} (removed since the run)</th>
        </tr>
      </thead>
      <tbody>
        {items.map((item) => (
          <tr key={item.channelId}>
            <th scope="row">{item.channelName || `Channel ${item.channelId}`}</th>
            {item.unread && <td colSpan={2}>{unread}</td>}
            {!item.unread && item.orderOnly && (
              <td colSpan={2}>{orderOnly}</td>
            )}
            {!item.unread && !item.orderOnly && (
              <>
                <td><StreamNames streams={item.removedStreams} /></td>
                <td><StreamNames streams={item.restoredStreams} /></td>
              </>
            )}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

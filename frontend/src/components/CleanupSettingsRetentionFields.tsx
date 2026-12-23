import { useEffect, useState } from 'react';
import { validateRetentionInteger } from '../utils/retentionInput';

/**
 * Database Cleanup age windows that live in the global settings rather than
 * in the task's own config (bead zbnw7). Bounds mirror
 * backend/config.py CLEANUP_RETENTION_MIN_DAYS / CLEANUP_RETENTION_MAX_DAYS.
 */
export interface CleanupSettingsRetention {
  m3u_snapshot_days: number;
  m3u_change_log_days: number;
  unique_client_connection_days: number;
}

const MAX_DAYS = 3650;

type FieldKey = keyof CleanupSettingsRetention;

const FIELDS: { key: FieldKey; id: string; label: string; hint: string }[] = [
  {
    key: 'm3u_snapshot_days',
    id: 'cleanup-m3u-snapshot-days',
    label: 'M3U snapshot retention (days)',
    hint:
      "Each time ECM sees a provider's playlist change, it stores a copy of that provider's " +
      'group and stream list to work out what changed. On a large provider each copy can be ' +
      'about 650 KB, so this is often the biggest table. Copies older than this are deleted at ' +
      "the next cleanup, except each provider's newest copy, which ECM keeps to compare the " +
      'next change against. Default 30.',
  },
  {
    key: 'm3u_change_log_days',
    id: 'cleanup-m3u-change-log-days',
    label: 'M3U change log retention (days)',
    hint:
      'The record of groups and streams that providers added or removed, shown under M3U ' +
      'Changes and used by the change digest. Each entry is small. Entries older than this are ' +
      'deleted at the next cleanup. Default 90.',
  },
  {
    key: 'unique_client_connection_days',
    id: 'cleanup-unique-client-connection-days',
    label: 'Client connection history retention (days)',
    hint:
      'One entry each time a client starts watching a channel, used for unique viewer ' +
      'statistics. Entries older than this are deleted at the next cleanup. Default 90.',
  },
];

interface CleanupSettingsRetentionFieldsProps {
  /** The stored values, as loaded from the settings. */
  initial: CleanupSettingsRetention;
  /** Called with all three values whenever every input holds a valid value. */
  onChange: (values: CleanupSettingsRetention) => void;
  /** Reports whether any input is invalid, so the parent can block Save. */
  onInvalidChange: (invalid: boolean) => void;
}

export function CleanupSettingsRetentionFields({
  initial,
  onChange,
  onInvalidChange,
}: CleanupSettingsRetentionFieldsProps) {
  const [drafts, setDrafts] = useState<Record<FieldKey, string>>(() => ({
    m3u_snapshot_days: String(initial.m3u_snapshot_days),
    m3u_change_log_days: String(initial.m3u_change_log_days),
    unique_client_connection_days: String(initial.unique_client_connection_days),
  }));

  const errors = Object.fromEntries(
    FIELDS.map(({ key }) => [key, validateRetentionInteger(drafts[key], MAX_DAYS)]),
  ) as Record<FieldKey, string | null>;
  const invalid = FIELDS.some(({ key }) => errors[key] !== null);

  useEffect(() => {
    onInvalidChange(invalid);
  }, [invalid, onInvalidChange]);

  // Leaving the editor must never leave the parent stuck in an invalid state.
  useEffect(() => () => onInvalidChange(false), [onInvalidChange]);

  const update = (key: FieldKey, raw: string) => {
    const next = { ...drafts, [key]: raw };
    setDrafts(next);
    if (FIELDS.every(({ key: k }) => validateRetentionInteger(next[k], MAX_DAYS) === null)) {
      onChange({
        m3u_snapshot_days: Number.parseInt(next.m3u_snapshot_days.trim(), 10),
        m3u_change_log_days: Number.parseInt(next.m3u_change_log_days.trim(), 10),
        unique_client_connection_days: Number.parseInt(next.unique_client_connection_days.trim(), 10),
      });
    }
  };

  return (
    <>
      {FIELDS.map(({ key, id, label, hint }) => {
        const error = errors[key];
        const hintId = `${id}-hint`;
        const errorId = `${id}-error`;
        return (
          <div className="retention-item" key={key}>
            <label htmlFor={id}>{label}</label>
            <input
              id={id}
              type="number"
              inputMode="numeric"
              min={1}
              max={MAX_DAYS}
              step={1}
              value={drafts[key]}
              aria-invalid={error ? 'true' : undefined}
              aria-describedby={error ? `${hintId} ${errorId}` : hintId}
              onChange={(e) => update(key, e.target.value)}
            />
            {error && (
              <small id={errorId} role="alert" className="form-hint form-hint-error">
                {error}
              </small>
            )}
            <small id={hintId} className="form-hint">{hint}</small>
          </div>
        );
      })}
    </>
  );
}

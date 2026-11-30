import { useEffect, useState } from 'react';

/** Mirrors backend/dbas/retention.py DEFAULT_LAST_N / DEFAULT_MAX_AGE_DAYS. */
export const DEFAULT_RETENTION_LAST_N = 7;
export const DEFAULT_RETENTION_MAX_AGE_DAYS = 30;

/** Upper bound is a UI sanity limit (10 years), not a backend rule. */
const MAX_DAYS = 3650;
const MAX_KEEP = 9999;

/** Returns an operator-facing message, or null when the value is a valid whole number >= 1. */
function validateRetentionInteger(raw: string, max: number): string | null {
  const text = raw.trim();
  if (!/^-?\d+$/.test(text)) return 'Enter a whole number.';
  const n = Number.parseInt(text, 10);
  if (n < 1) return 'Enter a number that is at least 1.';
  if (n > max) return `Enter a number no larger than ${max}.`;
  return null;
}

interface BackupRetentionFieldsProps {
  config: Record<string, unknown>;
  onChange: (config: Record<string, unknown>) => void;
  /** Reports whether the current (enabled) input is invalid, so the parent can block Save. */
  onInvalidChange: (invalid: boolean) => void;
}

function asDraft(value: unknown, fallback: number): string {
  return typeof value === 'number' && Number.isFinite(value) ? String(value) : String(fallback);
}

export function BackupRetentionFields({ config, onChange, onInvalidChange }: BackupRetentionFieldsProps) {
  const enabled = config.retention_enabled === true;
  const [lastNDraft, setLastNDraft] = useState(() => asDraft(config.retention_last_n, DEFAULT_RETENTION_LAST_N));
  const [maxAgeDraft, setMaxAgeDraft] = useState(() => asDraft(config.retention_max_age_days, DEFAULT_RETENTION_MAX_AGE_DAYS));

  const lastNError = validateRetentionInteger(lastNDraft, MAX_KEEP);
  const maxAgeError = validateRetentionInteger(maxAgeDraft, MAX_DAYS);
  const invalid = enabled && Boolean(lastNError || maxAgeError);

  useEffect(() => {
    onInvalidChange(invalid);
  }, [invalid, onInvalidChange]);

  // Leaving the editor must never leave the parent stuck in an invalid state.
  useEffect(() => () => onInvalidChange(false), [onInvalidChange]);

  const updateNumber = (
    key: 'retention_last_n' | 'retention_max_age_days',
    raw: string,
    max: number,
    setDraft: (v: string) => void,
  ) => {
    setDraft(raw);
    if (validateRetentionInteger(raw, max) === null) {
      onChange({ ...config, [key]: Number.parseInt(raw.trim(), 10) });
    }
  };

  const rule = enabled
    ? `After each successful, verified backup, ECM keeps the newest ${lastNError ? '…' : Number.parseInt(lastNDraft.trim(), 10)} backups ` +
      `and deletes older ones only when they are more than ${maxAgeError ? '…' : Number.parseInt(maxAgeDraft.trim(), 10)} days old. ` +
      'A backup within the newest set is never deleted, however old. Local copies and each cloud destination are pruned separately.'
    : 'Retention is off: old backups are never deleted automatically.';

  return (
    <div className="config-section">
      <label className="section-label">Backup Retention</label>
      <label className="config-checkbox">
        <input
          type="checkbox"
          checked={enabled}
          onChange={(e) => onChange({ ...config, retention_enabled: e.target.checked })}
        />
        <span>Prune old backups after each successful backup</span>
      </label>
      {enabled && (
        <div className="retention-grid">
          <div className="retention-item">
            <label htmlFor="backup-retention-last-n">Keep the newest (backups)</label>
            <input
              id="backup-retention-last-n"
              type="number"
              inputMode="numeric"
              min={1}
              max={MAX_KEEP}
              step={1}
              value={lastNDraft}
              aria-invalid={lastNError ? 'true' : undefined}
              aria-describedby={lastNError ? 'backup-retention-last-n-error' : undefined}
              onChange={(e) => updateNumber('retention_last_n', e.target.value, MAX_KEEP, setLastNDraft)}
            />
            {lastNError && (
              <small id="backup-retention-last-n-error" role="alert" className="form-hint form-hint-error">
                {lastNError}
              </small>
            )}
          </div>
          <div className="retention-item">
            <label htmlFor="backup-retention-max-age">Also prune older than (days)</label>
            <input
              id="backup-retention-max-age"
              type="number"
              inputMode="numeric"
              min={1}
              max={MAX_DAYS}
              step={1}
              value={maxAgeDraft}
              aria-invalid={maxAgeError ? 'true' : undefined}
              aria-describedby={maxAgeError ? 'backup-retention-max-age-error' : undefined}
              onChange={(e) => updateNumber('retention_max_age_days', e.target.value, MAX_DAYS, setMaxAgeDraft)}
            />
            {maxAgeError && (
              <small id="backup-retention-max-age-error" role="alert" className="form-hint form-hint-error">
                {maxAgeError}
              </small>
            )}
          </div>
        </div>
      )}
      <small className="form-hint" data-testid="backup-retention-rule">{rule}</small>
    </div>
  );
}

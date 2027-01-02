/**
 * AutoHideBrokenChannelsSection (bead enhancedchannelmanager-vw2e3, GH #1269).
 *
 * Settings -> Stream Probing: hide channels whose streams all fail probes,
 * and show them again when one recovers. Off by default.
 *
 * Self-contained like StreamWarningExclusionsSection: it loads from and saves
 * to /api/channel-health-visibility/settings on each change, outside the
 * page's Save Settings button. When the connected Dispatcharr cannot hide
 * channels (older than 0.25, or its version unreadable) the switch is
 * disabled and the reason is shown under it. The preview says what a probe
 * run would do now, changing nothing; the list shows the channels ECM hid and
 * offers "Show now", which records an operator override.
 */
import { useCallback, useEffect, useState } from 'react';

import * as api from '../../services/api';
import { logger } from '../../utils/logger';
import './AutoHideBrokenChannelsSection.css';

const FLAG_LABELS: Record<api.AutoHideBrokenFlag, string> = {
  black_screen: 'Black screen',
  low_fps: 'Low FPS',
  low_bitrate: 'Low bitrate',
};

interface AutoHideBrokenChannelsSectionProps {
  /** The settings apply to every user, so the backend refuses a non-admin change. */
  readOnly?: boolean;
}

// An answer without the expected shape (an older backend, a proxy error page
// read as JSON, a harness that answers unknown routes with []) must not crash
// the whole Settings tab: it is reported as a failed load, save or preview.
function readSettings(value: unknown): api.AutoHideSettings {
  const candidate = value as Partial<api.AutoHideSettings> | null;
  if (
    !candidate || typeof candidate !== 'object' || Array.isArray(candidate)
    || typeof candidate.enabled !== 'boolean'
    || !Array.isArray(candidate.broken_flags)
    || !Array.isArray(candidate.available_flags)
    || typeof candidate.outage_guard_percent !== 'number'
    || !candidate.support || typeof candidate.support !== 'object'
  ) {
    throw new Error('ECM sent an unexpected answer for the auto-hide settings');
  }
  return candidate as api.AutoHideSettings;
}

const PREVIEW_LISTS = [
  'would_hide', 'blocked_by_guard', 'would_show', 'overrides_kept', 'overrides_cleared', 'hidden_by_hand',
] as const;

function readPreview(value: unknown): api.AutoHidePreview {
  const candidate = value as Partial<api.AutoHidePreview> | null;
  if (
    !candidate || typeof candidate !== 'object' || Array.isArray(candidate)
    || !candidate.guard || typeof candidate.guard !== 'object'
    || PREVIEW_LISTS.some(key => !Array.isArray(candidate[key]))
  ) {
    throw new Error('ECM sent an unexpected answer for the preview');
  }
  return candidate as api.AutoHidePreview;
}

function channelLabel(entry: { channel_name: string; channel_number: number | null }) {
  return entry.channel_number !== null && entry.channel_number !== undefined
    ? `${entry.channel_number} ${entry.channel_name}`
    : entry.channel_name;
}

function PreviewList({ title, entries }: { title: string; entries: api.AutoHidePreviewChannel[] }) {
  if (entries.length === 0) return null;
  return (
    <div className="auto-hide-preview-group">
      <p className="form-hint"><strong>{title} ({entries.length})</strong></p>
      <ul className="auto-hide-preview-list">
        {entries.slice(0, 100).map(entry => (
          <li key={entry.channel_id}>
            <strong>{channelLabel(entry)}</strong>: {entry.reason}
          </li>
        ))}
      </ul>
    </div>
  );
}

export function AutoHideBrokenChannelsSection({ readOnly = false }: AutoHideBrokenChannelsSectionProps) {
  const [settings, setSettings] = useState<api.AutoHideSettings | null>(null);
  const [guardDraft, setGuardDraft] = useState('');
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [preview, setPreview] = useState<api.AutoHidePreview | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [channels, setChannels] = useState<api.AutoHiddenChannel[]>([]);
  const [showingId, setShowingId] = useState<number | null>(null);

  const loadChannels = useCallback(async () => {
    try {
      const result = await api.getAutoHiddenChannels();
      setChannels(result?.channels ?? []);
    } catch (err) {
      logger.warn('Could not read the auto-hidden channels', err);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const current = readSettings(await api.getAutoHideSettings());
        if (cancelled) return;
        setSettings(current);
        setGuardDraft(String(current.outage_guard_percent));
      } catch (err) {
        logger.error('Failed to load the auto-hide settings', err);
        if (!cancelled) setLoadError(err instanceof Error ? err.message : 'Failed to load the auto-hide settings');
      }
    })();
    void loadChannels();
    return () => { cancelled = true; };
  }, [loadChannels]);

  const save = useCallback(async (update: api.AutoHideSettingsUpdate) => {
    setSaving(true);
    setSaveError(null);
    try {
      const next = readSettings(await api.updateAutoHideSettings(update));
      setSettings(next);
      setGuardDraft(String(next.outage_guard_percent));
    } catch (err) {
      logger.error('Failed to save the auto-hide settings', err);
      setSaveError(err instanceof Error ? err.message : 'Failed to save the auto-hide settings');
      setGuardDraft(settings ? String(settings.outage_guard_percent) : '');
    } finally {
      setSaving(false);
    }
  }, [settings]);

  const commitGuard = useCallback(() => {
    if (!settings) return;
    const value = Number(guardDraft);
    if (!Number.isInteger(value) || value < 1 || value > 100) {
      setSaveError('The outage guard must be a whole number from 1 to 100.');
      setGuardDraft(String(settings.outage_guard_percent));
      return;
    }
    if (value !== settings.outage_guard_percent) void save({ outage_guard_percent: value });
  }, [guardDraft, save, settings]);

  const runPreview = useCallback(async () => {
    setPreviewing(true);
    setPreviewError(null);
    try {
      setPreview(readPreview(await api.previewAutoHide()));
    } catch (err) {
      logger.error('Auto-hide preview failed', err);
      setPreviewError(err instanceof Error ? err.message : 'The preview failed');
    } finally {
      setPreviewing(false);
    }
  }, []);

  const showNow = useCallback(async (channelId: number) => {
    setShowingId(channelId);
    setSaveError(null);
    try {
      await api.showAutoHiddenChannel(channelId);
      await loadChannels();
    } catch (err) {
      logger.error('Failed to show the channel', err);
      setSaveError(err instanceof Error ? err.message : 'Failed to show the channel');
    } finally {
      setShowingId(null);
    }
  }, [loadChannels]);

  const support = settings?.support;
  const unsupported = support !== undefined && !support.supported;
  // An unsupported Dispatcharr may still have the feature stored on; let an
  // admin turn it off, never on.
  const toggleDisabled = readOnly || settings === null || saving || (unsupported && !settings?.enabled);
  const controlsDisabled = readOnly || settings === null || saving;
  const hidden = channels.filter(row => row.state !== 'operator_shown');
  const overrides = channels.filter(row => row.state === 'operator_shown');

  return (
    <div className="settings-section" data-section-id="settings-maintenance-section-auto-hide-broken-channels">
      <div className="settings-section-header">
        <span className="material-icons">visibility_off</span>
        <h3>Hide Channels Whose Streams All Fail</h3>
      </div>
      <p className="form-hint">
        After a complete probe run, ECM hides each channel whose streams were all probed in that run
        and all failed, timed out, or showed one of the flags below. It uses Dispatcharr&apos;s
        &quot;hidden&quot; setting, so the channel is left out of every client&apos;s M3U, EPG, HDHR and
        XC output; it keeps its number and keeps being probed. When one of its streams probes
        healthy again, ECM shows it again. ECM never shows a channel someone hid by hand. Changes
        save immediately.
      </p>

      {loadError ? (
        <p className="form-hint form-hint-warning" role="alert">
          Could not load the auto-hide settings: {loadError}
        </p>
      ) : (
        <>
          <div className="form-group-vertical">
            <label className="checkbox-label">
              <input
                type="checkbox"
                checked={settings?.enabled ?? false}
                disabled={toggleDisabled}
                aria-describedby="auto-hide-enabled-hint"
                onChange={(e) => { void save({ enabled: e.target.checked }); }}
              />
              Hide channels whose streams all fail probes
            </label>
            <span className="form-description" id="auto-hide-enabled-hint">
              Off by default. Re-probing chosen streams or a cancelled run changes nothing; a stream
              that was not probed in the run, or whose probe hit an ECM-side error, counts as unknown
              and keeps its channel as it is.
            </span>
            {unsupported && (
              <p className="form-hint form-hint-warning" role="note" data-testid="auto-hide-unsupported">
                {support?.reason}
              </p>
            )}
          </div>

          <fieldset className="form-group-vertical auto-hide-flags" disabled={controlsDisabled}>
            <legend className="form-label">Also count a stream as broken when its probe shows</legend>
            {(settings?.available_flags ?? (Object.keys(FLAG_LABELS) as api.AutoHideBrokenFlag[])).map(flag => (
              <label className="checkbox-label" key={flag}>
                <input
                  type="checkbox"
                  checked={settings?.broken_flags.includes(flag) ?? false}
                  onChange={(e) => {
                    if (!settings) return;
                    const next = e.target.checked
                      ? [...settings.broken_flags, flag]
                      : settings.broken_flags.filter(f => f !== flag);
                    void save({ broken_flags: next });
                  }}
                />
                {FLAG_LABELS[flag]}
              </label>
            ))}
            <span className="form-description">
              A failed or timed-out probe always counts as broken.
            </span>
          </fieldset>

          <div className="form-group">
            <div className="threshold-label-row">
              <label htmlFor="autoHideOutageGuard">Outage guard</label>
              <div className="threshold-input-group">
                <input
                  id="autoHideOutageGuard"
                  type="number"
                  min="1"
                  max="100"
                  step="1"
                  value={guardDraft}
                  disabled={controlsDisabled}
                  onChange={(e) => setGuardDraft(e.target.value)}
                  onBlur={commitGuard}
                  onKeyDown={(e) => { if (e.key === 'Enter') commitGuard(); }}
                  className="threshold-input"
                  aria-describedby="auto-hide-guard-hint"
                />
                <span className="threshold-percent">%</span>
              </div>
            </div>
            <p className="form-hint" id="auto-hide-guard-hint">
              If one probe run would hide more than this share of the channels it checked, ECM hides
              none of them and warns you (a notification and a journal entry): that many channels
              breaking at once usually means a provider or network outage. Channels that recovered
              are still shown again. 1 to 100; default 25.
            </p>
          </div>

          <p className="form-hint">
            Showing a channel ECM hid while it is still broken (with Show now below, or in
            Dispatcharr) is an override: ECM leaves it shown while it stays broken. Once one of its
            streams probes healthy, the override clears and normal auto-hide applies again. Every
            hide, show and override is in the Journal with each stream&apos;s result and the channel
            number it had.
          </p>

          {readOnly && <p className="form-hint">Only an administrator can change these settings.</p>}
          {saveError && (
            <p className="form-hint form-hint-warning" role="alert">Not saved: {saveError}</p>
          )}

          <div className="form-group-vertical">
            <button
              type="button"
              className="btn-secondary"
              disabled={previewing || settings === null}
              onClick={() => { void runPreview(); }}
            >
              {previewing ? 'Previewing…' : 'Preview'}
            </button>
            <span className="form-description">
              What a probe run would hide and show now, by each stream&apos;s latest probe result.
              Changes nothing.
            </span>
            {previewError && (
              <p className="form-hint form-hint-warning" role="alert">Preview failed: {previewError}</p>
            )}
            {preview && (
              <div className="auto-hide-preview" role="status" data-testid="auto-hide-preview">
                <p className="form-hint">
                  {preview.guard.would_hide} of {preview.guard.checked} channels checked would be hidden
                  ({preview.guard.share_percent}%; the outage guard allows {preview.guard.threshold_percent}%).
                  {preview.guard.blocked && ' The outage guard would hide none of them.'}
                </p>
                <PreviewList title="Would hide" entries={preview.would_hide} />
                <PreviewList title="Broken, but held back by the outage guard" entries={preview.blocked_by_guard} />
                <PreviewList title="Would show again" entries={preview.would_show} />
                <PreviewList title="Broken, left shown (override)" entries={preview.overrides_kept} />
                <PreviewList title="Override would clear" entries={preview.overrides_cleared} />
                <PreviewList title="Broken and hidden by hand (ECM never touches these)" entries={preview.hidden_by_hand} />
                {preview.would_hide.length + preview.blocked_by_guard.length + preview.would_show.length === 0 && (
                  <p className="form-hint">Nothing would change.</p>
                )}
              </div>
            )}
          </div>

          <div className="form-group-vertical" data-testid="auto-hidden-channels">
            <p className="form-hint">
              <strong>Channels ECM hid ({hidden.length})</strong>
            </p>
            {hidden.length === 0 ? (
              <p className="form-hint">None.</p>
            ) : (
              <ul className="auto-hide-preview-list">
                {hidden.map(row => (
                  <li key={row.channel_id}>
                    <strong>{channelLabel(row)}</strong>: {row.reason}
                    {!readOnly && (
                      <button
                        type="button"
                        className="btn-secondary auto-hide-show-now"
                        disabled={showingId !== null}
                        onClick={() => { void showNow(row.channel_id); }}
                        aria-label={`Show ${row.channel_name} now`}
                      >
                        {showingId === row.channel_id ? 'Showing…' : 'Show now'}
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            )}
            {overrides.length > 0 && (
              <>
                <p className="form-hint">
                  <strong>Shown again while broken ({overrides.length})</strong>: ECM will not hide these
                  until one of their streams probes healthy.
                </p>
                <ul className="auto-hide-preview-list">
                  {overrides.map(row => (
                    <li key={row.channel_id}><strong>{channelLabel(row)}</strong></li>
                  ))}
                </ul>
              </>
            )}
          </div>
        </>
      )}
    </div>
  );
}

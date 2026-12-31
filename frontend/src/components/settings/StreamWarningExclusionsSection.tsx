/**
 * StreamWarningExclusionsSection (bead enhancedchannelmanager-r8wd3)
 *
 * Settings → Channel Defaults: the channel groups the Channels pane's
 * "channels without streams" warning skips. Meant for groups whose channels
 * sit without streams on purpose, such as event channels between events.
 *
 * Self-contained: it loads from and saves to
 * /api/channel-groups/stream-warning-exclusions on each change, outside the
 * page's Save Settings button. The backend checks the list against
 * Dispatcharr on every read and drops entries whose group is gone (or whose id
 * now names a different group); those show here with the reason until
 * dismissed. Channels with no group ("Ungrouped") are not a group and always
 * count, so they are not offered.
 */
import { useCallback, useEffect, useMemo, useState } from 'react';

import * as api from '../../services/api';
import type { ChannelGroup } from '../../types';
import { GroupMultiSelectDropdown } from '../GroupMultiSelectDropdown';
import { logger } from '../../utils/logger';

interface StreamWarningExclusionsSectionProps {
  /** The list applies to every user, so the backend refuses a non-admin save. */
  readOnly?: boolean;
}

export function StreamWarningExclusionsSection({ readOnly = false }: StreamWarningExclusionsSectionProps) {
  const [groups, setGroups] = useState<ChannelGroup[]>([]);
  const [exclusions, setExclusions] = useState<api.StreamWarningExclusions | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const [groupList, current] = await Promise.all([
          api.getChannelGroups(),
          api.getStreamWarningExclusions(),
        ]);
        if (cancelled) return;
        setGroups(groupList ?? []);
        setExclusions(current ?? { groups: [], dropped: [] });
      } catch (err) {
        logger.error('Failed to load the stream warning exclusions', err);
        if (!cancelled) setLoadError(err instanceof Error ? err.message : 'Failed to load the excluded groups');
      }
    })();
    return () => { cancelled = true; };
  }, []);

  const save = useCallback(async (update: Parameters<typeof api.updateStreamWarningExclusions>[0]) => {
    setSaving(true);
    setSaveError(null);
    try {
      setExclusions(await api.updateStreamWarningExclusions(update));
    } catch (err) {
      logger.error('Failed to save the stream warning exclusions', err);
      setSaveError(err instanceof Error ? err.message : 'Failed to save the excluded groups');
    } finally {
      setSaving(false);
    }
  }, []);

  const selectedIds = useMemo(() => (exclusions?.groups ?? []).map(group => group.id), [exclusions]);
  const options = useMemo(() => {
    const byId = new Map<number, { id: number; name: string }>();
    for (const group of groups) byId.set(group.id, { id: group.id, name: group.name });
    // An excluded group the group list no longer shows (hidden in ECM) stays
    // visible so it can be removed.
    for (const group of exclusions?.groups ?? []) if (!byId.has(group.id)) byId.set(group.id, group);
    return [...byId.values()].sort((a, b) => a.name.localeCompare(b.name));
  }, [groups, exclusions]);

  const count = selectedIds.length;
  const dropped = exclusions?.dropped ?? [];

  return (
    <div className="settings-section" data-section-id="settings-channel-defaults-section-stream-warning-exclusions">
      <div className="settings-section-header">
        <span className="material-icons">warning</span>
        <h3>Channels Without Streams Warning</h3>
      </div>
      <div className="form-group">
        <label htmlFor="stream-warning-exclusions">Groups the warning skips</label>
        <p className="form-hint" id="stream-warning-exclusions-hint">
          Channels in these groups are not counted in the Channels pane&apos;s &quot;channels without
          streams&quot; warning, and their rows show &quot;0 streams&quot; without the warning style. Use it
          for groups whose channels sit without streams on purpose, such as event channels between
          events. Probing and other diagnostics still count them. Channels with no group always count.
          Changes save immediately.
        </p>
        {loadError ? (
          <p className="form-hint form-hint-warning" role="alert">
            Could not load the excluded groups: {loadError}
          </p>
        ) : (
          <GroupMultiSelectDropdown
            id="stream-warning-exclusions"
            label={`Groups the channels-without-streams warning skips (${count})`}
            summary={count === 0 ? 'No groups excluded' : `${count} group${count !== 1 ? 's' : ''} excluded`}
            options={options}
            selectedIds={selectedIds}
            disabled={readOnly || exclusions === null || saving}
            emptyMessage={exclusions === null ? 'Loading groups…' : 'No channel groups.'}
            itemLabelSingular="group"
            itemLabelPlural="groups"
            onChange={(ids) => { void save({ group_ids: ids }); }}
          />
        )}
        {readOnly && (
          <p className="form-hint">Only an administrator can change this list.</p>
        )}
        {saveError && (
          <p className="form-hint form-hint-warning" role="alert">
            Not saved: {saveError}
          </p>
        )}
        {dropped.length > 0 && (
          <div className="form-hint form-hint-warning" role="status" data-testid="stream-warning-dropped">
            <p>
              ECM stopped excluding {dropped.length} group{dropped.length !== 1 ? 's' : ''} because
              {dropped.length !== 1 ? ' they' : ' it'} no longer match a channel group in Dispatcharr:
            </p>
            <ul>
              {dropped.map((entry, index) => (
                <li key={`${entry.id}-${entry.name}-${index}`}>
                  <strong>{entry.name}</strong>: {entry.reason}
                </li>
              ))}
            </ul>
            {!readOnly && (
              <button
                type="button"
                className="btn-secondary"
                disabled={saving}
                onClick={() => { void save({ dismiss_dropped: true }); }}
              >
                Dismiss
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

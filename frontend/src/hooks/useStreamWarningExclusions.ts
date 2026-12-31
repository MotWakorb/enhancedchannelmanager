/**
 * The channel groups the Channels pane's "channels without streams" warning
 * skips (bead enhancedchannelmanager-r8wd3).
 *
 * Read once on mount and again whenever the Settings page saves the list.
 * A failed read excludes nothing: the warning then counts every channel, as it
 * did before the feature, rather than trusting ids it could not check.
 */
import { useEffect, useState } from 'react';
import {
  getStreamWarningExclusions,
  STREAM_WARNING_EXCLUSIONS_CHANGED_EVENT,
  type StreamWarningExcludedGroup,
} from '../services/api';
import { logger } from '../utils/logger';

export function useStreamWarningExclusions(): StreamWarningExcludedGroup[] {
  const [groups, setGroups] = useState<StreamWarningExcludedGroup[]>([]);

  useEffect(() => {
    let cancelled = false;
    let latest = 0;
    const load = async () => {
      const seq = ++latest;
      try {
        const result = await getStreamWarningExclusions();
        if (!cancelled && seq === latest) setGroups(Array.isArray(result?.groups) ? result.groups : []);
      } catch (err) {
        logger.warn('[StreamWarningExclusions] Could not read the excluded groups', err);
        if (!cancelled && seq === latest) setGroups([]);
      }
    };
    void load();
    const onChanged = () => { void load(); };
    window.addEventListener(STREAM_WARNING_EXCLUSIONS_CHANGED_EVENT, onChanged);
    return () => {
      cancelled = true;
      window.removeEventListener(STREAM_WARNING_EXCLUSIONS_CHANGED_EVENT, onChanged);
    };
  }, []);

  return groups;
}

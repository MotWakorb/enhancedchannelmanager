/**
 * useAutoHiddenChannel (bead enhancedchannelmanager-vw2e3).
 *
 * The channels ECM auto-hid, read once and shared by every badge on the page:
 * a Channels pane with hundreds of hidden channels makes one request, not one
 * per row. Only a hidden channel asks, so a page with none never fetches.
 * Refreshed on `AUTO_HIDE_CHANGED_EVENT` and at most once a minute otherwise.
 */
import { useEffect, useState } from 'react';

import { AUTO_HIDE_CHANGED_EVENT } from '../constants/autoHide';
import * as api from '../services/api';
import { logger } from '../utils/logger';

const MAX_AGE_MS = 60_000;

type Listener = () => void;

let byChannel: Map<number, api.AutoHiddenChannel> | null = null;
let loadedAt = 0;
let inFlight: Promise<void> | null = null;
const listeners = new Set<Listener>();

function notify() {
  for (const listener of listeners) listener();
}

function load(force = false): Promise<void> {
  if (inFlight) return inFlight;
  if (!force && byChannel && Date.now() - loadedAt < MAX_AGE_MS) return Promise.resolve();
  // Through a resolved promise, so a missing or throwing reader (a test's
  // partial api mock) lands in catch instead of escaping the effect.
  inFlight = Promise.resolve()
    .then(() => api.getAutoHiddenChannels())
    .then((result) => {
      byChannel = new Map((result?.channels ?? []).map(row => [row.channel_id, row]));
      loadedAt = Date.now();
    })
    .catch((err) => {
      logger.warn('Could not read the auto-hidden channels', err);
      byChannel = byChannel ?? new Map();
      loadedAt = Date.now();
    })
    .finally(() => {
      inFlight = null;
      notify();
    });
  return inFlight;
}

if (typeof window !== 'undefined') {
  window.addEventListener(AUTO_HIDE_CHANGED_EVENT, () => { void load(true); });
}

/** Test hook: forget the shared cache. */
export function resetAutoHiddenChannelsCache() {
  byChannel = null;
  loadedAt = 0;
  inFlight = null;
}

/** ECM's auto-hide row for `channelId`, or undefined. Fetches only when `active`. */
export function useAutoHiddenChannel(channelId: number | undefined, active: boolean) {
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!active || channelId === undefined) return undefined;
    const listener = () => setTick(tick => tick + 1);
    listeners.add(listener);
    void load();
    return () => { listeners.delete(listener); };
  }, [active, channelId]);
  if (!active || channelId === undefined || !byChannel) return undefined;
  return byChannel.get(channelId);
}
